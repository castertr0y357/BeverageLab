"""Tests for network-based authentication bypass and trusted proxy resolution."""

import json
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from ..models import SystemConfiguration
from ..network_auth import get_client_ip, is_local_ip, parse_networks

User = get_user_model()


class NetworkAuthUnitTests(SimpleTestCase):
    """Unit tests for IP parsing, trusted proxy resolution, and local IP detection."""

    def setUp(self) -> None:
        self.factory = RequestFactory()

    def test_parse_networks_mixed_valid_and_invalid(self) -> None:
        raw = "192.168.1.0/24, 10.0.0.5\nfd00::/64, not-an-ip, 999.999.1.1"
        valid, invalid = parse_networks(raw)
        self.assertEqual(len(valid), 3)
        self.assertEqual(invalid, ["not-an-ip", "999.999.1.1"])

    def test_is_local_ip(self) -> None:
        self.assertTrue(is_local_ip("127.0.0.1"))
        self.assertTrue(is_local_ip("192.168.1.42"))
        self.assertTrue(is_local_ip("10.10.0.5"))
        self.assertTrue(is_local_ip("172.16.5.10"))
        self.assertTrue(is_local_ip("169.254.1.10"))
        self.assertTrue(is_local_ip("::1"))
        self.assertTrue(is_local_ip("fc00::1"))
        self.assertTrue(is_local_ip("::ffff:192.168.1.50"))
        self.assertFalse(is_local_ip("8.8.8.8"))
        self.assertFalse(is_local_ip("2001:4860:4860::8888"))
        self.assertFalse(is_local_ip("invalid"))

    def test_get_client_ip_direct_ignores_xff_without_trusted_proxy(self) -> None:
        req = self.factory.get(
            "/",
            REMOTE_ADDR="8.8.8.8",
            HTTP_X_FORWARDED_FOR="192.168.1.50",
        )
        self.assertEqual(get_client_ip(req, []), "8.8.8.8")

    def test_get_client_ip_untrusted_proxy_ignores_spoofed_xff(self) -> None:
        trusted, _ = parse_networks("10.0.0.0/8")
        req = self.factory.get(
            "/",
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR="192.168.1.50",
        )
        self.assertEqual(get_client_ip(req, trusted), "203.0.113.10")

    def test_get_client_ip_trusted_proxy_uses_rightmost_untrusted_hop(self) -> None:
        trusted, _ = parse_networks("10.0.0.0/8, 172.16.0.0/12")
        req = self.factory.get(
            "/",
            REMOTE_ADDR="10.42.0.5",
            HTTP_X_FORWARDED_FOR="192.168.1.100, 172.16.0.10",
        )
        self.assertEqual(get_client_ip(req, trusted), "192.168.1.100")


class NetworkAuthMiddlewareIntegrationTests(TestCase):
    """Integration tests for LaboratoryAccessMiddleware and auth settings API."""

    def setUp(self) -> None:
        self.client = Client()
        self.staff_user = User.objects.create_user(
            username="director_net",
            password="secure_password_123",
            is_staff=True,
        )
        self.standard_user = User.objects.create_user(
            username="tech_net",
            password="secure_password_123",
            is_staff=False,
        )
        self.config = SystemConfiguration.get_config()
        self.config.auth_bypass_mode = "ALWAYS"
        self.config.auth_bypass_subnets = ""
        self.config.auth_trusted_proxies = ""
        self.config.save()

    def test_always_mode_redirects_local_unauthenticated_client(self) -> None:
        response = self.client.get(reverse("dashboard"), REMOTE_ADDR="192.168.1.50")
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_local_mode_allows_private_and_loopback_blocks_public(self) -> None:
        self.config.auth_bypass_mode = "LOCAL"
        self.config.save()

        resp_lan = self.client.get(reverse("dashboard"), REMOTE_ADDR="192.168.1.50")
        self.assertEqual(resp_lan.status_code, 200)
        self.assertContains(resp_lan, reverse("login"))

        resp_loopback = self.client.get(reverse("dashboard"), REMOTE_ADDR="127.0.0.1")
        self.assertEqual(resp_loopback.status_code, 200)

        resp_public = self.client.get(reverse("dashboard"), REMOTE_ADDR="8.8.8.8")
        self.assertEqual(resp_public.status_code, 302)
        self.assertIn(reverse("login"), resp_public.url)

    def test_subnets_mode_allows_matching_cidr_and_blocks_outside(self) -> None:
        self.config.auth_bypass_mode = "SUBNETS"
        self.config.auth_bypass_subnets = "192.168.50.0/24\n10.20.30.40/32"
        self.config.save()

        self.assertEqual(
            self.client.get(reverse("dashboard"), REMOTE_ADDR="192.168.50.12").status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("dashboard"), REMOTE_ADDR="10.20.30.40").status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("dashboard"), REMOTE_ADDR="192.168.1.12").status_code,
            302,
        )

    def test_reverse_proxy_xff_handling(self) -> None:
        self.config.auth_bypass_mode = "LOCAL"
        self.config.auth_trusted_proxies = "10.0.0.0/8"
        self.config.save()

        # Public client behind trusted ingress should still be redirected
        resp_public = self.client.get(
            reverse("dashboard"),
            REMOTE_ADDR="10.42.0.9",
            HTTP_X_FORWARDED_FOR="8.8.8.8",
        )
        self.assertEqual(resp_public.status_code, 302)

        # Local client behind trusted ingress should bypass login
        resp_local = self.client.get(
            reverse("dashboard"),
            REMOTE_ADDR="10.42.0.9",
            HTTP_X_FORWARDED_FOR="192.168.1.42",
        )
        self.assertEqual(resp_local.status_code, 200)

    def test_staff_only_endpoints_still_protected_for_bypassed_clients(self) -> None:
        self.config.auth_bypass_mode = "LOCAL"
        self.config.save()

        resp_settings = self.client.get(reverse("settings"), REMOTE_ADDR="192.168.1.50")
        self.assertEqual(resp_settings.status_code, 302)

        resp_add_ing = self.client.post(reverse("add_ingredient"), REMOTE_ADDR="192.168.1.50")
        self.assertEqual(resp_add_ing.status_code, 302)

    def test_save_auth_config_api_validation_and_persistence(self) -> None:
        # Unauthenticated / non-staff cannot save auth settings
        resp_unauth = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({"auth_bypass_mode": "LOCAL"}),
            content_type="application/json",
            REMOTE_ADDR="192.168.1.50",
        )
        self.assertEqual(resp_unauth.status_code, 302)

        self.client.force_login(self.standard_user)
        resp_non_staff = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({"auth_bypass_mode": "LOCAL"}),
            content_type="application/json",
        )
        self.assertEqual(resp_non_staff.status_code, 302)

        # Staff user: invalid CIDR returns 400
        self.client.force_login(self.staff_user)
        resp_bad = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({
                "auth_bypass_mode": "SUBNETS",
                "auth_bypass_subnets": "not-a-cidr",
                "auth_trusted_proxies": "",
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_bad.status_code, 400)
        self.assertIn("Invalid subnet/IP entries", resp_bad.json()["error"])

        # Staff user: valid payload persists
        resp_ok = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({
                "auth_bypass_mode": "SUBNETS",
                "auth_bypass_subnets": "192.168.1.0/24",
                "auth_trusted_proxies": "10.0.0.0/8",
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.config.refresh_from_db()
        self.assertEqual(self.config.auth_bypass_mode, "SUBNETS")
        self.assertEqual(self.config.auth_bypass_subnets, "192.168.1.0/24")
        self.assertEqual(self.config.auth_trusted_proxies, "10.0.0.0/8")

    def test_save_auth_config_api_reports_xff_ignored_and_suggested_proxy_cidr(self) -> None:
        self.client.force_login(self.staff_user)

        resp_ignored = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({
                "auth_bypass_mode": "LOCAL",
                "auth_bypass_subnets": "",
                "auth_trusted_proxies": "",
            }),
            content_type="application/json",
            REMOTE_ADDR="10.0.2.161",
            HTTP_X_FORWARDED_FOR="174.238.101.121",
        )
        self.assertEqual(resp_ignored.status_code, 200)
        payload_ignored = resp_ignored.json()
        self.assertTrue(payload_ignored["xff_ignored"])
        self.assertEqual(payload_ignored["suggested_proxy_cidr"], "10.0.0.0/8")
        self.assertEqual(payload_ignored["detected_client_ip"], "10.0.2.161")
        self.assertTrue(payload_ignored["current_request_would_bypass"])

        resp_trusted = self.client.post(
            reverse("save_auth_config_api"),
            data=json.dumps({
                "auth_bypass_mode": "LOCAL",
                "auth_bypass_subnets": "",
                "auth_trusted_proxies": "10.0.0.0/8",
            }),
            content_type="application/json",
            REMOTE_ADDR="10.0.2.161",
            HTTP_X_FORWARDED_FOR="174.238.101.121",
        )
        self.assertEqual(resp_trusted.status_code, 200)
        payload_trusted = resp_trusted.json()
        self.assertFalse(payload_trusted["xff_ignored"])
        self.assertEqual(payload_trusted["detected_client_ip"], "174.238.101.121")
        self.assertFalse(payload_trusted["current_request_would_bypass"])
