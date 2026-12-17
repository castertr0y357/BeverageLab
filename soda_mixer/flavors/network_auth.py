"""Network-based authentication bypass evaluation utilities."""

import ipaddress
import logging
import re
from typing import List, Optional, Sequence, Tuple, Union

from django.db import DatabaseError
from django.http import HttpRequest

from .models import SystemConfiguration

logger = logging.getLogger(__name__)

IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def _unwrap_ip(ip_obj: IPAddress) -> IPAddress:
    """Unwrap IPv4-mapped IPv6 addresses (e.g., ::ffff:192.168.1.1) to IPv4."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _parse_ip(ip_str: str) -> Optional[IPAddress]:
    """Parse a string into an IPv4/IPv6 address, unwrapping IPv4-mapped IPv6."""
    cleaned = ip_str.strip()
    if not cleaned:
        return None
    try:
        return _unwrap_ip(ipaddress.ip_address(cleaned))
    except ValueError:
        return None


def parse_networks(raw: str) -> Tuple[List[IPNetwork], List[str]]:
    """
    Parse a comma- or newline-separated string of IP addresses or CIDR subnets.

    Returns a tuple of (valid_networks, invalid_entries).
    """
    valid_networks: List[IPNetwork] = []
    invalid_entries: List[str] = []

    if not raw:
        return valid_networks, invalid_entries

    tokens = re.split(r'[,\r\n]+', raw)
    for token in tokens:
        entry = token.strip()
        if not entry:
            continue
        try:
            net = ipaddress.ip_network(entry, strict=False)
            valid_networks.append(net)
        except ValueError:
            invalid_entries.append(entry)

    return valid_networks, invalid_entries


def _ip_in_networks(ip_obj: IPAddress, networks: Sequence[IPNetwork]) -> bool:
    """Check whether an IP address belongs to any network in the sequence."""
    unwrapped = _unwrap_ip(ip_obj)
    for net in networks:
        if unwrapped.version == net.version and unwrapped in net:
            return True
    return False


def get_client_ip(request: HttpRequest, trusted_proxies: Sequence[IPNetwork]) -> Optional[str]:
    """
    Determine the effective client IP address for a request.

    Only inspects X-Forwarded-For when REMOTE_ADDR belongs to a configured
    trusted proxy network, walking right-to-left to prevent header spoofing.
    """
    remote_raw = (request.META.get('REMOTE_ADDR') or '').strip()
    remote_ip = _parse_ip(remote_raw)
    if remote_ip is None:
        return None

    if trusted_proxies and _ip_in_networks(remote_ip, trusted_proxies):
        xff_raw = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
        if xff_raw:
            hops = [part.strip() for part in xff_raw.split(',') if part.strip()]
            parsed_hops: List[IPAddress] = []
            for hop in reversed(hops):
                hop_ip = _parse_ip(hop)
                if hop_ip is None:
                    continue
                parsed_hops.append(hop_ip)
                if not _ip_in_networks(hop_ip, trusted_proxies):
                    return str(hop_ip)
            if parsed_hops:
                # All hops were trusted proxies; fall back to the leftmost valid hop.
                return str(parsed_hops[-1])

    return str(remote_ip)


def is_local_ip(ip_str: str) -> bool:
    """Return True if the IP address is private (RFC 1918/4193), loopback, or link-local."""
    ip_obj = _parse_ip(ip_str)
    if ip_obj is None:
        return False
    return bool(ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local)


def is_auth_bypassed(
    request: HttpRequest,
    config: Optional[SystemConfiguration] = None,
) -> bool:
    """
    Evaluate whether authentication should be bypassed for the given request
    based on the active SystemConfiguration network rules.
    """
    if config is None:
        try:
            config = SystemConfiguration.get_config()
        except DatabaseError as exc:
            logger.warning(f"[NetworkAuth] - [Warning] - [Unable to load SystemConfiguration: {exc}]")
            return False

    mode = getattr(config, 'auth_bypass_mode', 'ALWAYS') or 'ALWAYS'
    if mode == 'ALWAYS':
        return False

    trusted_proxies, invalid_proxies = parse_networks(getattr(config, 'auth_trusted_proxies', '') or '')
    if invalid_proxies:
        logger.warning(f"[NetworkAuth] - [Warning] - [Ignoring invalid trusted proxy entries: {', '.join(invalid_proxies)}]")

    client_ip = get_client_ip(request, trusted_proxies)
    if client_ip is None:
        return False

    if mode == 'LOCAL':
        return is_local_ip(client_ip)

    if mode == 'SUBNETS':
        bypass_nets, invalid_subnets = parse_networks(getattr(config, 'auth_bypass_subnets', '') or '')
        if invalid_subnets:
            logger.warning(f"[NetworkAuth] - [Warning] - [Ignoring invalid bypass subnet entries: {', '.join(invalid_subnets)}]")
        ip_obj = _parse_ip(client_ip)
        if ip_obj is None:
            return False
        return _ip_in_networks(ip_obj, bypass_nets)

    return False
