import re
import json
import logging
import random
from typing import Dict, Any, List, Set, Union, Optional, Callable
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.template.loader import render_to_string
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.db.models import Q
from ...models import (
    Ingredient, Recipe, RecipeIngredient, RecipeCategory,
    SystemConfiguration, LLMProvider, BackgroundExecutionTask, CachedQuickDrink,
    HolidayTheme
)
from ...quick_cache_service import (
    draw_quick_drinks, compute_flavor_signature, resolve_generated_ingredients,
    BUCKET_TARGETS, normalize_drink_type
)
from ...tasks_registry import submit_task
from ...recommendations import (
    suggest_categories, calculate_recipe_stats
)
from ...ai_service import AIAssistant
from .helpers import *

def generate_name_api(request: HttpRequest) -> JsonResponse:
    """Return a suggested recipe name for a list of ingredient IDs using LLM."""
    try:
        data = json.loads(request.body)
        ingredient_ids = data.get('ingredient_ids', [])
        ingredient_ids = [0 if i == 'virtual_water' else int(i) for i in ingredient_ids if str(i).isdigit() or i == 'virtual_water']
        drink_type = data.get('drink_type', 'SODA')
        
        ingredients = []
        for i_id in ingredient_ids:
            if i_id == 0:
                ingredients.append("Water")
            else:
                ing = Ingredient.objects.filter(id=i_id).first()
                if ing:
                    ingredients.append(ing.name)
                    
        name = AIAssistant.generate_recipe_name(ingredients, drink_type=drink_type)
        return JsonResponse({'name': name})
    except json.JSONDecodeError as e:
        logger.warning(f"GenerateNameAPI - Warning - Invalid JSON payload: {e}")
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

def ai_chat_api(request: HttpRequest) -> HttpResponse:
    """Bridge the user to the Creative Mixologist AI Assistant."""
    try:
        data = json.loads(request.body)
        user_message = data.get('message', '').strip()
        history = data.get('history', [])
        current_ingredients = data.get('current_ingredients', []) # List of names
        
        if not user_message and not current_ingredients:
            return JsonResponse({'error': 'No input provided'}, status=400)
            
        # Enrich prompt with laboratory context
        lab_context = ""
        if current_ingredients:
            lab_context = f"\n\n[Laboratory Context: Current Compound Contains: {', '.join(current_ingredients)}]"
        
        # Get active system/drink type to filter inventory context
        drink_type = data.get('drink_type')
        if drink_type and drink_type.upper() == 'CRYO':
            drink_type = 'SLUSHIE'
        if not drink_type and current_ingredients:
            first_ing = Ingredient.objects.filter(Q(name__iexact=current_ingredients[0]) | Q(brand__iexact=current_ingredients[0])).first()
            if first_ing and first_ing.compatible_systems:
                systems = [s.strip().upper() for s in first_ing.compatible_systems.split(',')]
                if systems:
                    drink_type = systems[0]
        if not drink_type:
            drink_type = 'SODA'

        inventory_context = AIAssistant.get_static_ingredients_context(drink_type=drink_type)
        prompt = user_message + lab_context
        
        # Bridge to the streaming generator
        response_generator = AIAssistant.chat_stream(prompt, history=history, context=inventory_context, drink_type=drink_type)
        return StreamingHttpResponse(response_generator, content_type='text/event-stream')
        
    except Exception as e:
        logger.error(f"AIChat - Error - Laboratory Communication Failure: {e}", exc_info=True)
        return JsonResponse({'error': f"Laboratory Communication Failure: {str(e)}"}, status=500)

def ai_suggest_api(request: HttpRequest) -> HttpResponse:
    """Get proactive, structured multi-suggestions from the assistant, streaming progress first."""
    try:
        data = json.loads(request.body)
        ingredients = data.get('ingredients', [])
        mode = data.get('mode', 'standard')
        exclude = data.get('exclude', [])
        exclude_types = data.get('exclude_types', [])
        drink_type = data.get('drink_type', 'SODA').upper()
        if drink_type == 'CRYO':
            drink_type = 'SLUSHIE'
        force_type = data.get('force_type')
        
        logger.warning(f"AISuggestion - Info - Suggestion request. Ingredients: {ingredients}, drink_type: {drink_type}, force_type: {force_type}, exclude_types: {exclude_types}")
        
        if not ingredients:
            ingredients = ["NONE - Initial Synthesis"]
            
        def generator():
            def send_progress(msg: str):
                return f"event: progress\ndata: {json.dumps({'status': 'progress', 'message': msg})}\n\n"

            yield send_progress("Scanning current compound registry...")
            
            # Get full static inventory context
            inventory_context = AIAssistant.get_static_ingredients_context(drink_type=drink_type)

            # Filter the candidate pool for this step
            candidate_pool = AIAssistant.get_filtered_inventory(
                drink_type=drink_type,
                force_type=force_type,
                exclude_types=exclude_types
            )

            # Merge active ingredients into exclusions to prevent duplicate suggestions
            active_names = [name.strip().lower() for name in ingredients if name and name != "NONE - Initial Synthesis"]
            exclude_names = [name.strip().lower() for name in exclude]
            
            # Determine actual exclusion based on candidate pool availability
            remaining = []
            for ing in candidate_pool:
                display_name = f"{ing.brand} {ing.name}" if ing.brand else ing.name
                if ing.name.strip().lower() in exclude_names or display_name.strip().lower() in exclude_names or ing.name.strip().lower() in active_names or display_name.strip().lower() in active_names:
                    continue
                remaining.append(ing)
                
            # Create a combined exclude list for context prompts
            combined_exclude = list(exclude)
            for act_n in ingredients:
                if act_n and act_n != "NONE - Initial Synthesis" and act_n not in combined_exclude:
                    combined_exclude.append(act_n)
                    
            if remaining:
                actual_exclude = combined_exclude
            else:
                actual_exclude = []
            yield send_progress("Locating matching flavor affinity groups...")
            yield send_progress("Querying Mixology Oracle...")

            raw_suggestion = ""
            retry_note = None
            
            import time
            from django.template.loader import render_to_string
            lab_system = 'SLUSHIE' if drink_type == 'CRYO' else drink_type
            inventory_items = list(Ingredient.objects.filter(is_in_inventory=True, compatible_systems__icontains=lab_system))
            multibrand_names = get_multibrand_names_in_inventory()
            enriched = []
            final_data = None
            sanitized_rebalancing = {}
            
            for attempt in range(3):
                retry_note = None
                if attempt == 2:
                     retry_note = "CRITICAL DATA MISMATCH: STOP all prose. Provide ONLY the JSON array of ingredients from the registry. [RAW JSON ONLY]"
                
                try:
                    stream = AIAssistant.suggest_autonomous_stream(
                        ingredients, mode, 
                        drink_type=drink_type,
                        inventory=inventory_context, 
                        exclude=actual_exclude,
                        exclude_types=exclude_types,
                        retry_note=retry_note,
                        force_type=force_type
                    )
                    
                    for chunk in stream:
                        if chunk['type'] == 'suggestion':
                            item = chunk['data']
                            ing_name = item.get('name', '')
                            target_obj = find_ingredient_by_name(ing_name, inventory_items)
                            
                            if target_obj:
                                is_match = True
                                if force_type:
                                    ft = force_type.upper()
                                    if ft == 'COFFEE_BEAN':
                                        is_match = (target_obj.physical_state == 'SOLID_EXTRACTABLE')
                                    elif ft == 'DAIRY':
                                        is_match = (target_obj.mixology_function == 'VOLUME_BASE' and target_obj.physical_state == 'LIQUID')
                                    elif ft == 'SODA_SYRUP':
                                        is_match = (target_obj.physical_state == 'SYRUP' and target_obj.mixology_function == 'FLAVORING')
                                    elif ft == 'ADDITIVE':
                                        is_match = (target_obj.mixology_function in ['FLAVORING', 'SWEETENER', 'TEXTURIZER', 'GARNISH'])
                                    else:
                                        is_match = (target_obj.ingredient_type == force_type)
                                if not is_match:
                                    logger.warning(f"AISuggestion - Warning - LLM suggested '{target_obj.name}' which does not match force_type '{force_type}'")
                                    continue
                                    
                                if exclude_types:
                                    is_excluded = False
                                    for et in exclude_types:
                                        et = et.upper()
                                        if et == 'COFFEE_BEAN' and target_obj.physical_state == 'SOLID_EXTRACTABLE':
                                            is_excluded = True
                                        elif et == 'DAIRY' and target_obj.mixology_function == 'VOLUME_BASE' and target_obj.physical_state == 'LIQUID':
                                            is_excluded = True
                                        elif target_obj.ingredient_type == et:
                                            is_excluded = True
                                    if is_excluded:
                                        logger.warning(f"AISuggestion - Warning - LLM suggested '{target_obj.name}' which is excluded by type")
                                        continue
                                
                                intensity_delta = 0
                                active_ingredients = []
                                for ing_name_active in ingredients:
                                    if ing_name_active and ing_name_active != "NONE - Initial Synthesis":
                                        ing_clean = ing_name_active.strip().lower()
                                        ing_obj = next((inv for inv in inventory_items if inv.name.lower() == ing_clean), None)
                                        if not ing_obj:
                                            ing_obj = Ingredient.objects.filter(Q(name__iexact=ing_clean) | Q(brand__iexact=ing_clean)).first()
                                        if ing_obj:
                                            active_ingredients.append(ing_obj)
                                
                                if active_ingredients:
                                    avg_intensity = sum(ing.intensity for ing in active_ingredients) / len(active_ingredients)
                                    intensity_delta = abs(target_obj.intensity - avg_intensity)
                                else:
                                    intensity_delta = 3
                                
                                amount = item.get('parts', item.get('amount'))
                                if drink_type == 'COFFEE':
                                    amount = sanitize_coffee_amount(target_obj, amount)

                                enriched_item = {
                                    'id': target_obj.id,
                                    'name': get_display_name(target_obj, multibrand_names),
                                    'category': target_obj.category,
                                    'type': target_obj.ingredient_type,
                                    'intensity': target_obj.intensity,
                                    'sweetness': target_obj.sweetness,
                                    'acidity': target_obj.acidity,
                                    'bitterness': target_obj.bitterness,
                                    'complexity': target_obj.complexity,
                                    'base_suitability': target_obj.base_suitability,
                                    'accent_suitability': target_obj.accent_suitability,
                                    'physical_state': target_obj.physical_state,
                                    'mixology_function': target_obj.mixology_function,
                                    'is_ready_to_drink': target_obj.is_ready_to_drink,
                                    'is_dry': target_obj.is_dry,
                                    'favorite': target_obj.favorite,
                                    'reason': item.get('reason', 'Molecular Affinity Match'),
                                    'amount': amount,
                                    'profile': item.get('profile', None)
                                }
                                enriched.append(enriched_item)
                                
                                card_class = 'border-success border-opacity-25'
                                text_class = 'text-gradient-lab'
                                icon_html = ''
                                if enriched_item['favorite']:
                                    card_class = 'border-favorite glow-favorite'
                                    text_class = 'text-warning'
                                    icon_html = '<i class="bi bi-star-fill text-warning me-1" style="filter: drop-shadow(0 0 5px var(--fizz-amber));"></i>'
                                elif mode == 'experimental':
                                    card_class = 'border-neural glow-neural'
                                    text_class = 'text-lab-accent'
                                    icon_html = '<i class="bi bi-flask me-1"></i>'
                                else:
                                    card_class = 'border-neural glow-neural'
                                    text_class = 'text-lab-accent'
                                    icon_html = ''

                                html_str = render_to_string('flavors/_recommendation_card.html', {
                                    'card_type': 'ingredient',
                                    'rec': enriched_item,
                                    'card_class': card_class,
                                    'text_class': text_class,
                                    'icon_html': icon_html,
                                    'profile_json': json.dumps(enriched_item.get('profile') or {})
                                })
                                html_str = html_str.replace('\n', '')
                                yield f"event: message\ndata: {html_str}\n\n"
                                
                        elif chunk['type'] == 'complete':
                            final_data = chunk['data']
                            rebalancing_raw = final_data.get('rebalancing', {})
                            
                            if isinstance(rebalancing_raw, list):
                                rebalancing = {item.get('name'): item.get('parts', item.get('amount')) for item in rebalancing_raw if item.get('name') is not None}
                            else:
                                rebalancing = rebalancing_raw
                            
                            if drink_type == 'COFFEE' and rebalancing:
                                beans_in_rebal = {}
                                dairy_in_rebal = {}
                                other_in_rebal = {}
                                
                                for key, val in rebalancing.items():
                                    target_obj = find_ingredient_by_name(key, inventory_items)
                                    if target_obj:
                                        val_float = float(val) if val is not None else 0.0
                                        if target_obj.physical_state == 'SOLID_EXTRACTABLE':
                                            beans_in_rebal[key] = val_float
                                        elif target_obj.mixology_function == 'VOLUME_BASE' and target_obj.physical_state == 'LIQUID':
                                            dairy_in_rebal[key] = val_float
                                        else:
                                            other_in_rebal[key] = val_float
                                            
                                if beans_in_rebal:
                                    total_bean_val = sum(beans_in_rebal.values())
                                    if total_bean_val > 0:
                                        for key, val in beans_in_rebal.items():
                                            sanitized_rebalancing[key] = round((val / total_bean_val) * 18.0, 1)
                                    else:
                                        num_beans = len(beans_in_rebal)
                                        for key in beans_in_rebal:
                                            sanitized_rebalancing[key] = round(18.0 / num_beans, 1)
                                            
                                if dairy_in_rebal:
                                    total_dairy_val = sum(dairy_in_rebal.values())
                                    if total_dairy_val > 0:
                                        for key, val in dairy_in_rebal.items():
                                            sanitized_rebalancing[key] = round((val / total_dairy_val) * 50.0, 1)
                                    else:
                                        num_dairy = len(dairy_in_rebal)
                                        for key in dairy_in_rebal:
                                            sanitized_rebalancing[key] = round(50.0 / num_dairy, 1)
                                            
                                for key, val in other_in_rebal.items():
                                    sanitized_rebalancing[key] = round(val, 1)
                            else:
                                sanitized_rebalancing = rebalancing
                                
                            rebalancing = sanitized_rebalancing
                            
                            if enriched:
                                logger.info(f"AISuggestion - Info - Successfully fetched {len(enriched)} suggestions on attempt {attempt+1}")
                                yield f"event: remove_spinner\ndata: \n\n"
                                yield f"event: json\ndata: {json.dumps({'status': 'success', 'suggestions': enriched, 'rebalancing': rebalancing, 'seal_recommended': final_data.get('seal_recommended', False), 'reasoning': final_data.get('reasoning', '')})}\n\n"
                                return
                            
                            break # Exit chunk loop
                    
                except Exception as e:
                    logger.error(f"AISuggestion - Error - Stream attempt {attempt+1} failed: {e}", exc_info=True)
                    if attempt == 2:
                        raise e

            # Fallback to empty recommendations if AI returned nothing
            logger.warning("AISuggestion - Warning - AI returned no matches. Returning empty suggestions.")
            yield f"event: remove_spinner\ndata: \n\n"
            yield f"event: json\ndata: {json.dumps({'status': 'success', 'suggestions': [], 'rebalancing': {}, 'seal_recommended': False,  'reasoning': 'AI suggestions fallback.'})}\n\n"

        response = StreamingHttpResponse(generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response

    except Exception as e:
        logger.error(f"AISuggestion - Error - Autonomous Suggestion Failed: {e}", exc_info=True)
        def error_generator():
            yield f"event: remove_spinner\ndata: \n\n"
            yield f"event: json\ndata: {json.dumps({'status': 'error', 'message': f'Autonomous Suggestion Failed: {str(e)}'})}\n\n"
        response = StreamingHttpResponse(error_generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response

def ai_synthesize_api(request: HttpRequest) -> HttpResponse:
    """Generate a flavor synthesis report for a finalized compound (supports streaming)."""
    try:
        if request.method == "POST":
            data = json.loads(request.body)
            ingredients = data.get('ingredients', [])
            drink_type = data.get('drink_type', 'SODA').upper()
            barista_notes = data.get('barista_notes', '')
        else:
            ingredients_str = request.GET.get('ingredients', '[]')
            try:
                ingredients = json.loads(ingredients_str)
            except Exception:
                ingredients = []
            drink_type = request.GET.get('drink_type', 'SODA').upper()
            barista_notes = request.GET.get('barista_notes', '')
        
        if not ingredients:
            return JsonResponse({'error': 'No ingredients provided.'}, status=400)
        
        def sse_generator():
            import time
            stream = AIAssistant.synthesize_flavor_summary_stream(ingredients, drink_type, barista_notes=barista_notes)
            current_event = 'mixologist_notes'
            buffer = ""
            for chunk_json in stream:
                if chunk_json.startswith('data: '):
                    try:
                        data_str = chunk_json[6:].strip()
                        if not data_str or data_str == '[DONE]': continue
                        parsed = json.loads(data_str)
                        if 'chunk' in parsed:
                            chunk_text = parsed['chunk']
                            buffer += chunk_text
                            
                            # Clean up start marker
                            if '[MIXOLOGIST_NOTES]' in buffer:
                                buffer = buffer.replace('[MIXOLOGIST_NOTES]', '')
                                if buffer.startswith('\n'):
                                    buffer = buffer.lstrip('\n')
                                    
                            if '[PROFILE_DESCRIPTION]' in buffer:
                                parts = buffer.split('[PROFILE_DESCRIPTION]')
                                if parts[0]:
                                    c = parts[0].strip('\n').replace('\n', '<br>')
                                    if c:
                                        yield f"event: mixologist_notes\ndata: {c}\n\n"
                                
                                current_event = 'message'
                                buffer = parts[1]
                                if buffer.startswith('\n'):
                                    buffer = buffer.lstrip('\n')
                                
                                if buffer:
                                    c = buffer.replace('\n', '<br>')
                                    yield f"event: {current_event}\ndata: {c}\n\n"
                                    buffer = ""
                            else:
                                last_bracket = buffer.rfind('[')
                                if last_bracket != -1 and current_event == 'mixologist_notes':
                                    safe_part = buffer[:last_bracket]
                                    buffer = buffer[last_bracket:]
                                else:
                                    safe_part = buffer
                                    buffer = ""
                                
                                if safe_part:
                                    c = safe_part.replace('\n', '<br>')
                                    if c:
                                        yield f"event: {current_event}\ndata: {c}\n\n"
                    except:
                        pass
            
            if buffer:
                c = buffer.replace('[MIXOLOGIST_NOTES]', '').replace('\n', '<br>')
                if c:
                    yield f"event: {current_event}\ndata: {c}\n\n"
                    
            yield "event: remove_spinner\ndata: \n\n"
            
        response = StreamingHttpResponse(sse_generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response
    except Exception as e:
        logger.error(f"SynthesisAPI - Error: {e}", exc_info=True)
        def error_generator():
            yield f"event: message\ndata: <span class='text-danger'>Error: {str(e)}</span>\n\n"
        response = StreamingHttpResponse(error_generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response

def ai_quick_recommendations_api(request: HttpRequest) -> HttpResponse:
    try:
        drink_type = request.GET.get('lab_mode', request.GET.get('drink_type', 'SODA')).upper()
        if drink_type == 'CRYO':
            drink_type = 'SLUSHIE'
        
        mode = request.GET.get('mode', 'standard')
        profile = request.GET.get('profile', None)
        
        def sse_generator():
            try:
                inventory_context = AIAssistant.get_static_ingredients_context(drink_type=drink_type)
                
                # Fetch existing saved recipe ingredient structures to prevent ratio-clones
                existing_qs = Recipe.objects.filter(drink_type=drink_type).prefetch_related('recipe_ingredients__ingredient')
                existing_recipes_data = []
                for er in existing_qs:
                    ings = []
                    for ring in er.recipe_ingredients.all():
                        if ring.ingredient:
                            ings.append({'name': ring.ingredient.name, 'parts': float(ring.amount)})
                    if ings:
                        existing_recipes_data.append({'name': er.name, 'ingredients': ings})

                holiday_obj = None
                effective_profile_prompt = profile
                if profile and profile.strip().lower().startswith('holiday:'):
                    slug_part = profile.strip().split(':', 1)[1].strip().lower()
                    holiday_obj = HolidayTheme.objects.filter(slug__iexact=slug_part).first()
                    if holiday_obj:
                        effective_profile_prompt = f"{holiday_obj.name} ({holiday_obj.flavor_directives})"

                stream = AIAssistant.stream_quick_recommendations(
                    inventory_context, 
                    drink_type=drink_type, 
                    mode=mode, 
                    profile=effective_profile_prompt,
                    existing_recipes=existing_recipes_data
                )
                
                in_stock_pool = list(Ingredient.objects.filter(is_in_inventory=True, compatible_systems__icontains=drink_type))
                for index, recipe in enumerate(stream):
                    recipe['index'] = index
                    for ing in recipe.get('ingredients', []):
                        raw_name = ing.get('name', '')
                        ing['name'] = re.sub(r'\s*[\[\(].*?[\]\)]\s*', '', str(raw_name)).strip()
                    # Also persist live-generated recipes into CachedQuickDrink if profile is present
                    if profile:
                        try:
                            resolved_ings = resolve_generated_ingredients(recipe.get('ingredients', []), in_stock_pool, drink_type)
                            if resolved_ings:
                                recipe['ingredients'] = resolved_ings
                            sig, actual_count, _ = compute_flavor_signature(resolved_ings, drink_type)
                            if sig and not CachedQuickDrink.objects.filter(drink_type=drink_type, flavor_signature=sig).exists():
                                bucket_cnt = max(2, min(5, actual_count or len(resolved_ings)))
                                if drink_type == 'COFFEE' and bucket_cnt < 3:
                                    bucket_cnt = 3
                                cache_profile_key = f"holiday:{holiday_obj.slug}" if holiday_obj else profile.strip().title()
                                cqd = CachedQuickDrink.objects.create(
                                    drink_type=drink_type,
                                    mode=mode.lower(),
                                    profile=cache_profile_key,
                                    holiday_theme=holiday_obj,
                                    ingredient_count=bucket_cnt,
                                    name=str(recipe.get('name') or 'Synthesized Elixir')[:120],
                                    description=str(recipe.get('description') or ''),
                                    ingredients_json=resolved_ings,
                                    flavor_signature=sig,
                                )
                                recipe['cached_uuid'] = str(cqd.uuid)
                                if holiday_obj:
                                    recipe['holiday_theme_id'] = str(holiday_obj.uuid)
                                    recipe['holiday_theme_name'] = holiday_obj.name
                        except Exception as cache_err:
                            logger.warning(f"ai_quick_recommendations_api - Could not cache streamed recipe: {cache_err}")
                    yield f"event: recipe\ndata: {json.dumps(recipe)}\n\n"
                
                yield "event: close\ndata: {}\n\n"
            except Exception as e:
                logger.error(f"ai_quick_recommendations_api - Generator Error: {e}", exc_info=True)
                yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"
            
        response = StreamingHttpResponse(sse_generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response
    except Exception as e:
        logger.error(f"ai_quick_recommendations_api - Error: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)

def ai_vibe_creation_api(request: HttpRequest) -> HttpResponse:
    try:
        drink_type = request.GET.get('lab_mode', request.GET.get('drink_type', 'SODA')).upper()
        if drink_type == 'CRYO':
            drink_type = 'SLUSHIE'
        vibe_prompt = request.GET.get('prompt', request.GET.get('vibe_prompt', ''))
        logger.info(f"Vibe creation request: GET={request.GET}, vibe_prompt={vibe_prompt}")
        
        mode = request.GET.get('mode', 'standard')
        
        if not vibe_prompt:
             return JsonResponse({'error': 'No vibe prompt provided.'}, status=400)
             
        def sse_generator():
            try:
                inventory_context = AIAssistant.get_static_ingredients_context(drink_type=drink_type)
                stream = AIAssistant.stream_vibe_drink(vibe_prompt, inventory_context, drink_type=drink_type, mode=mode)
                
                for index, recipe in enumerate(stream):
                    recipe['index'] = index
                    yield f"event: recipe\ndata: {json.dumps(recipe)}\n\n"
                
                yield "event: close\ndata: {}\n\n"
            except Exception as e:
                logger.error(f"ai_vibe_creation_api - Generator Error: {e}", exc_info=True)
                yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"
            
        response = StreamingHttpResponse(sse_generator(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response
    except Exception as e:
        logger.error(f"ai_vibe_creation_api - Error: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)

def quick_existing_recipes_api(request: HttpRequest) -> JsonResponse:
    """Return up to 5 randomly selected matching saved recipes for a Quick Drinks profile."""
    try:
        import random
        drink_type = request.GET.get('lab_mode', request.GET.get('drink_type', 'SODA')).upper()
        if drink_type == 'CRYO':
            drink_type = 'SLUSHIE'
        profile = (request.GET.get('profile') or '').strip()

        # Query all recipes of this drink type whose ingredients are all in inventory
        qs = Recipe.objects.filter(drink_type=drink_type).prefetch_related(
            'recipe_ingredients__ingredient', 'categories'
        )

        matching_recipes = []
        for r in qs:
            rings = list(r.recipe_ingredients.all())
            if not rings:
                continue
            # Check all ingredients in stock
            if not all(ring.ingredient and ring.ingredient.is_in_inventory for ring in rings):
                continue

            # Check profile match
            matched = False
            if not profile:
                matched = True
            else:
                p_lower = profile.lower()
                # Check category tag
                if any(cat.name.lower() == p_lower for cat in r.categories.all()):
                    matched = True
                else:
                    for ring in rings:
                        ing = ring.ingredient
                        if not ing: continue
                        # In Coffee, match on non-structural modifiers unless profile is Coffee or Dairy
                        if drink_type == 'COFFEE' and p_lower not in ('coffee', 'dairy'):
                            if ing.ingredient_type in ('COFFEE_BEAN',) or ing.mixology_function == 'COFFEE_BASE' or ing.mixology_function == 'DAIRY':
                                continue
                        if ing.category and ing.category.lower() == p_lower:
                            matched = True
                            break

            if matched:
                matching_recipes.append(r)

        total_matching = len(matching_recipes)
        selected = random.sample(matching_recipes, min(5, total_matching)) if total_matching > 0 else []

        payload = []
        for r in selected:
            ings_summary = []
            for ring in r.recipe_ingredients.all():
                if ring.ingredient:
                    ings_summary.append({
                        'id': ring.ingredient.id,
                        'name': ring.ingredient.name,
                        'amount': float(ring.amount),
                        'category': ring.ingredient.category,
                        'is_primary': ring.is_primary
                    })
            payload.append({
                'uuid': str(r.uuid),
                'name': r.name,
                'description': r.description or '',
                'rating': r.rating,
                'drink_type': r.drink_type,
                'ingredients': ings_summary
            })

        return JsonResponse({
            'status': 'success',
            'total_matching': total_matching,
            'recipes': payload
        })
    except Exception as e:
        logger.error(f"quick_existing_recipes_api - Error: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)


def quick_drinks_draw_api(request: HttpRequest) -> JsonResponse:
    """Unified Quick Drinks draw endpoint returning up to `count` items from
    Official Saved Recipes + CachedQuickDrink according to complexity bucket distribution.
    """
    try:
        drink_type = request.GET.get('lab_mode', request.GET.get('drink_type', 'SODA')).upper()
        profile = (request.GET.get('profile') or '').strip()
        mode = (request.GET.get('mode') or 'experimental').strip().lower()
        raw_exclude = (request.GET.get('exclude_ids') or '').strip()
        exclude_ids = {s.strip() for s in raw_exclude.split(',') if s.strip()}
        try:
            count = max(1, min(10, int(request.GET.get('count', 5))))
        except (ValueError, TypeError):
            count = 5

        result = draw_quick_drinks(
            drink_type=drink_type,
            profile=profile,
            mode=mode,
            exclude_ids=exclude_ids,
            count=count,
        )
        return JsonResponse({
            'status': 'success',
            **result,
        })
    except Exception as e:
        logger.error(f"quick_drinks_draw_api - Error: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(["POST"])
def dismiss_cached_quick_drink_api(request: HttpRequest, uuid: str) -> JsonResponse:
    """Manually dismiss/delete a CachedQuickDrink entry so the nightly job replaces it."""
    try:
        deleted_count, _ = CachedQuickDrink.objects.filter(uuid=uuid).delete()
        if deleted_count == 0:
            return JsonResponse({'error': 'Cached drink not found'}, status=404)
        logger.info(f"QuickCacheDismiss - Info - Dismissed CachedQuickDrink UUID {uuid}")
        return JsonResponse({'status': 'dismissed', 'uuid': str(uuid)})
    except Exception as e:
        logger.error(f"dismiss_cached_quick_drink_api - Error: {e}", exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)

