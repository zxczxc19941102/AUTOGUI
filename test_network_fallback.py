import io
import json
import logging
import threading
import unittest
from unittest.mock import patch

import main


class NetworkFallbackTests(unittest.TestCase):
    def test_manual_sign_during_scheduler_takes_over_and_invalidates_timer_event(self):
        app = main.App.__new__(main.App)
        app.scheduler_enabled = True
        app.signing = False
        app.schedule_version = 7
        app.guard = threading.RLock()
        app.logger = logging.getLogger("test")
        app.save_credentials = lambda: ("user", "password")
        with patch.object(app, "launch_sign", autospec=True, return_value=True) as launch:
            app.manual_sign()

        self.assertEqual(app.schedule_version, 8)
        launch.assert_called_once_with("timer", ("user", "password"))

    def test_checkin_status_get_disables_cache_and_uses_fresh_query(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"{\"success\":true,\"data\":{\"checked_in_today\":false}}"

        class Opener:
            request = None

            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return Response()

        opener = Opener()
        result = main.request_json(
            opener, main.CHECKIN_API, "GET", None, "token", threading.Event(),
        )

        self.assertFalse(result["data"]["checked_in_today"])
        self.assertIn("_fresh=", opener.request.full_url)
        self.assertEqual(opener.request.get_header("Cache-control"), "no-cache, no-store, max-age=0")
        self.assertEqual(opener.request.get_header("Pragma"), "no-cache")

    def test_connection_failure_retries_through_system_proxy(self):
        direct, proxy = object(), object()
        expected = {"success": True}
        with patch.object(main, "request_json", side_effect=[main.NetworkError("offline"), expected]) as request:
            actual = main.request_with_fallback(
                direct, proxy, "/api/user/login", "POST", {}, "",
                threading.Event(), logging.getLogger("test"),
            )
        self.assertEqual(actual, expected)
        self.assertEqual(request.call_count, 2)
        self.assertIs(request.call_args_list[0].args[0], direct)
        self.assertIs(request.call_args_list[1].args[0], proxy)

    def test_http_conflict_is_not_replayed_through_proxy(self):
        direct, proxy = object(), object()
        conflict = main.SignError("server returned HTTP 409 Conflict")
        with patch.object(main, "request_json", side_effect=conflict) as request:
            with self.assertRaisesRegex(main.SignError, "HTTP 409"):
                main.request_with_fallback(
                    direct, proxy, "/api/user/login", "POST", {}, "",
                    threading.Event(), logging.getLogger("test"),
                )
        request.assert_called_once()
        self.assertIs(request.call_args.args[0], direct)

    def test_login_http_409_retries_once_through_system_proxy(self):
        direct, proxy = object(), object()
        expected = {"success": True}
        conflict = main.HttpStatusError(409, "server returned HTTP 409 Conflict")
        with patch.object(main, "request_json", side_effect=[conflict, expected]) as request:
            actual = main.request_with_fallback(
                direct, proxy, main.LOGIN_API, "POST", {"username": "u", "password": "p"}, "",
                threading.Event(), logging.getLogger("test"), retry_login_conflict_via_proxy=True,
            )
        self.assertEqual(actual, expected)
        self.assertEqual(request.call_count, 2)
        self.assertIs(request.call_args_list[0].args[0], direct)
        self.assertIs(request.call_args_list[1].args[0], proxy)

    def test_http_409_elsewhere_is_not_replayed(self):
        conflict = main.HttpStatusError(409, "server returned HTTP 409 Conflict")
        with patch.object(main, "request_json", side_effect=conflict) as request:
            with self.assertRaisesRegex(main.HttpStatusError, "HTTP 409"):
                main.request_with_fallback(
                    object(), object(), main.CHECKIN_API, "POST", {}, "token",
                    threading.Event(), logging.getLogger("test"), retry_login_conflict_via_proxy=True,
                )
        request.assert_called_once()

    def test_network_failure_without_configured_proxy_is_reported(self):
        with patch.object(main, "request_json", side_effect=main.NetworkError("offline")) as request:
            with self.assertRaisesRegex(main.NetworkError, r"\u672a\u68c0\u6d4b\u5230\u53ef\u7528\u7684\u7cfb\u7edf\u4ee3\u7406"):
                main.request_with_fallback(
                    object(), None, "/api/user/login", "POST", {}, "",
                    threading.Event(), logging.getLogger("test"),
                )
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()

