import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


# These tests exercise delivery/state logic without installing a browser or
# making HTTP calls. Replace only the external modules during module loading.
spec = importlib.util.spec_from_file_location("watcher_under_test", Path(__file__).with_name("check_codes.py"))
watcher = importlib.util.module_from_spec(spec)
playwright_api = types.ModuleType("playwright.sync_api")
playwright_api.sync_playwright = Mock()
with patch.dict(sys.modules, {
    "requests": types.ModuleType("requests"),
    "playwright": types.ModuleType("playwright"),
    "playwright.sync_api": playwright_api,
}):
    spec.loader.exec_module(watcher)


def response(status, body=None, headers=None):
    return Mock(status_code=status, json=Mock(return_value=body or {}),
                headers=headers or {}, text="test response")


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.sleep = Mock()
        self.patches = [patch.object(watcher, "requests", self.http),
                        patch.object(watcher.time, "sleep", self.sleep),
                        patch.object(watcher, "WEBHOOK", "https://example.invalid/webhook")]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_fractional_rate_limit_retries_same_message(self):
        self.http.post.side_effect = [response(429, {"retry_after": 0.85}), response(204)]
        watcher.send_discord("CODE12345")
        self.assertEqual(self.http.post.call_count, 2)
        self.assertEqual(self.http.post.call_args_list[0], self.http.post.call_args_list[1])
        self.assertAlmostEqual(self.sleep.call_args_list[0].args[0], 0.95)

    def test_retry_header_fallback(self):
        self.http.post.side_effect = [response(429, headers={"Retry-After": "2"}), response(204)]
        watcher.send_discord("CODE12345")
        self.assertAlmostEqual(self.sleep.call_args_list[0].args[0], 2.1)

    def test_repeated_rate_limits_are_bounded(self):
        self.http.post.return_value = response(429, {"retry_after": 0.85})
        with self.assertRaisesRegex(RuntimeError, "after 5 retries"):
            watcher.send_discord("CODE12345")
        self.assertEqual(self.http.post.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)

    def test_invalid_json_still_respects_retry_header(self):
        limited = response(429, headers={"Retry-After": "3"})
        limited.json.side_effect = ValueError("invalid JSON")
        self.http.post.side_effect = [limited, response(204)]
        watcher.send_discord("CODE12345")
        self.assertAlmostEqual(self.sleep.call_args_list[0].args[0], 3.1)

    def test_non_rate_limit_error_is_not_retried(self):
        self.http.post.return_value = response(404)
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            watcher.send_discord("CODE12345")
        self.http.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_long_delay_stops_without_retrying_early(self):
        self.http.post.return_value = response(429, {"retry_after": 120})
        with self.assertRaisesRegex(RuntimeError, "long retry delay"):
            watcher.send_discord("CODE12345")
        self.http.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_partial_failure_resumes_only_unsent_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "codes.json"
            with patch.object(watcher, "STATE_FILE", state_path), \
                 patch.object(watcher, "TEST_NOTIFICATION", False), \
                 patch.object(watcher, "scrape_active_codes", return_value=["NEW111", "NEW222"]), \
                 patch.object(watcher, "send_discord") as send:
                watcher.save_state(["OLD111"])
                send.side_effect = [None, RuntimeError("delivery failed")]
                with self.assertRaisesRegex(RuntimeError, "delivery failed"):
                    watcher.main()
                self.assertEqual(json.loads(state_path.read_text())["active_codes"], ["OLD111", "NEW111"])
                send.reset_mock(side_effect=True)
                self.assertEqual(watcher.main(), 0)
                send.assert_called_once_with("NEW222")
                self.assertEqual(json.loads(state_path.read_text())["active_codes"], ["NEW111", "NEW222"])


if __name__ == "__main__":
    unittest.main()
