import json
import unittest
from unittest.mock import patch

from tools import inform_check as edge


def expected(port, method, path):
    if port == 443:
        return 404, None, "no-store, no-transform"
    if (port, method, path) == edge.CASES["inform"]:
        return 415, None, "no-store, no-transform"
    return 301, f"https://{edge.HOST}{path}", ""


class InformCheckTest(unittest.TestCase):
    def test_zone_gets_only_and_helpdesk_precedence(self):
        def serving(port, method, path, *, host=edge.HOST):
            if host == edge.HOST:
                return expected(port, method, path)
            self.assertEqual((port, method), (80, "GET"))
            return 301, f"https://{host}{path}", ""

        self.assertFalse(edge.ZONE.keys() & edge.collect(serving).keys())
        results = edge.collect(serving, zone=True)
        self.assertEqual(
            {key for key, row in results.items() if not row["ok"]},
            {"helpdesk_home", "helpdesk_query"},
        )

    def test_zone_outage_does_not_leak_exception_or_target(self):
        def unavailable(port, method, path, *, host=edge.HOST):
            if host == edge.HOST:
                return expected(port, method, path)
            if host.startswith("helpdesk."):
                raise TimeoutError("private")
            return 301, "https://other.invalid/private", ""

        results = edge.collect(unavailable, zone=True)
        self.assertTrue(all(not results[key]["ok"] for key in edge.ZONE))
        self.assertNotIn("private", json.dumps(results))

    def test_only_the_device_endpoint_can_skip_redirect(self):
        self.assertTrue(all(r["ok"] for r in edge.collect(expected).values()))
        bad = edge.collect(lambda *args: (415, None, "no-store"))
        self.assertEqual([key for key, row in bad.items() if row["ok"]], ["inform"])

    def test_redirect_is_reported_without_echoing_location(self):
        result = edge.collect(lambda *args: (301, "https://other.invalid/private", ""))
        self.assertEqual(result["inform"]["reason"], "device_post_redirected")
        self.assertFalse(any(r["ok"] for r in result.values()))
        self.assertNotIn("private", json.dumps(result))

    def test_exact_redirect_path_and_cache_policy(self):
        self.assertFalse(edge.collect(lambda *args: (415, None, ""))["inform"]["ok"])
        stripped = edge.collect(lambda *args: (301, f"https://{edge.HOST}/inform", ""))
        self.assertFalse(stripped["query"]["ok"])
        self.assertTrue(stripped["port"]["ok"])

    def test_no_device_frames_retries_or_redirect_following(self):
        with patch.object(edge.http, "HTTPConnection") as client:
            conn = client.return_value
            reply = conn.getresponse.return_value
            reply.status = 301
            reply.getheader.return_value = "https://other.invalid/"
            edge.request(*edge.CASES["inform"])
            client.assert_called_once_with(edge.HOST, port=8080, timeout=8)
            conn.request.assert_called_once_with(
                "POST", "/inform", b"inform-check", {"Content-Type": "text/plain"}
            )
            conn.close.assert_called_once()

    def test_unavailable_is_not_a_pass(self):
        def offline(*args):
            raise TimeoutError("internal details")

        result = edge.collect(offline)
        self.assertTrue(all(not r["ok"] for r in result.values()))
        self.assertNotIn("internal", json.dumps(result))
