"""双域签到、会话隔离及认证重定向回归；全部离线，不触发真实签到。"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import queue
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import main
from test_refresh import status_response


class DomainFallbackTests(unittest.TestCase):
    """测试实际会话与签到流程，只替换底层 JSON 传输。"""
    def setUp(self) -> None:
        self.cancel = threading.Event()
        self.logger = logging.getLogger("domain-test")
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False
        self.calls: list[tuple] = []
        self.jars: list[http.cookiejar.CookieJar] = []
        self.primary_failure: Exception | dict | None = {"success": False, "message": "upstream failure", "code": "CHECKIN_BUSY", "_http_status": 200}
        self.www_failure: Exception | dict | None = None
        self.www_checked = False
        self.signed_origins = set()
        self.response = {"success": True, "message": "Check-in successful", "data": {"quota_awarded": 20088}}
        proxies = patch.object(main.urllib.request, "getproxies", return_value={})
        proxies.start()
        self.addCleanup(proxies.stop)

    def transport(self, opener, path, method, payload, token, cancel):
        origin = main.API_ORIGIN.get()
        self.calls.append((origin, path, method, token))
        if path == main.LOGIN_API:
            jar = next(h.cookiejar for h in opener.handlers if isinstance(h, urllib.request.HTTPCookieProcessor))
            self.assertEqual(len(jar), 0)
            self.jars.append(jar)
            return {"success": True, "data": {"access_token": "root-token" if origin == main.SITE_HOME else "www-token"}}
        self.assertEqual(token, "root-token" if origin == main.SITE_HOME else "www-token")
        if path == main.REFERRAL_API:
            return {"success": True, "data": {"aff_quota": 0, "aff_count": 37}}
        if method == "GET":
            response = status_response(origin in self.signed_origins or (origin == main.FALLBACK_HOME and self.www_checked))
            for record in response["data"]["stats"]["records"]:
                record["quota_awarded"] = 20088
            return response
        failure = self.primary_failure if origin == main.SITE_HOME else self.www_failure
        if isinstance(failure, Exception):
            raise failure
        if failure is None:
            self.signed_origins.add(origin)
        return failure or self.response

    def sign(self):
        with patch.object(main, "request_json", side_effect=self.transport):
            return main.sign_once("test-user", "test-secret", self.cancel, self.logger)

    def test_primary_success_never_contacts_www(self) -> None:
        self.primary_failure = None
        self.assertEqual(self.sign()["reward"], "$0.0402")
        self.assertTrue(all(c[0] == main.SITE_HOME for c in self.calls))
        self.assertEqual(len(self.jars), 1)
        self.assertEqual(main.API_ORIGIN.get(), main.SITE_HOME)

    def test_primary_business_failure_relogs_www_then_posts(self) -> None:
        result = self.sign()
        self.assertEqual(result["reward"], "$0.0402")
        self.assertEqual([(c[0], c[1], c[2]) for c in self.calls], [
            (main.SITE_HOME, main.LOGIN_API, "POST"), (main.SITE_HOME, main.REFERRAL_API, "GET"),
            (main.SITE_HOME, main.CHECKIN_API, "POST"), (main.SITE_HOME, main.CHECKIN_API, "GET"), (main.FALLBACK_HOME, main.LOGIN_API, "POST"),
            (main.FALLBACK_HOME, main.REFERRAL_API, "GET"), (main.FALLBACK_HOME, main.CHECKIN_API, "POST"),
            (main.FALLBACK_HOME, main.CHECKIN_API, "GET")])
        self.assertIsNot(self.jars[0], self.jars[1])
        self.assertTrue(all(len(j) == 0 for j in self.jars))

    def test_both_failures_include_hosts_server_codes_and_diagnostics(self) -> None:
        self.www_failure = main.HttpStatusError(503, "HTTP 503: WWW_UNAVAILABLE")
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(main, "LOG_DIR", Path(tmp) / "normal"), \
             patch.object(main, "error_log_dir", return_value=Path(tmp) / "details"):
            logger = logging.getLogger("rivernexus")
            previous = (logger.handlers[:], logger.level, logger.propagate)
            logger.handlers = []
            try:
                self.logger = main.make_logger(queue.Queue())
                with self.assertRaisesRegex(main.SignError, "rivernexus.vip.*CHECKIN_BUSY.*www.rivernexus.vip.*503.*WWW_UNAVAILABLE"):
                    self.sign()
                text = "\n".join(p.read_text("utf-8") for p in (Path(tmp) / "details").glob("*.log"))
                self.assertIn(main.SITE_HOME, text)
                self.assertIn(main.FALLBACK_HOME, text)
                self.assertIn("CHECKIN_BUSY", text)
                self.assertIn("WWW_UNAVAILABLE", text)
                self.assertNotIn("test-secret", text)
            finally:
                for handler in logger.handlers:
                    handler.close()
                logger.handlers, logger.level, logger.propagate = previous

    def test_uncertain_primary_post_www_checked_avoids_second_post(self) -> None:
        self.primary_failure = main.NetworkError("response timed out")
        self.www_checked = True
        self.assertTrue(self.sign()["already"])
        www_calls = [c for c in self.calls if c[0] == main.FALLBACK_HOME]
        self.assertEqual(sum(c[1:] == (main.CHECKIN_API, "POST", "www-token") for c in www_calls), 0)
        self.assertEqual(sum(c[1] == main.CHECKIN_API and c[2] == "GET" for c in www_calls), 1)

    def test_uncertain_primary_post_www_unsigned_queries_then_posts_once(self) -> None:
        self.primary_failure = main.NetworkError("response timed out")
        self.assertFalse(self.sign()["already"])
        www_checkins = [(c[2]) for c in self.calls if c[0] == main.FALLBACK_HOME and c[1] == main.CHECKIN_API]
        self.assertEqual(www_checkins, ["GET", "POST", "GET"])

    def test_uncertain_primary_post_with_invalid_status_never_reposts(self) -> None:
        self.primary_failure = main.NetworkError("timeout")
        original = self.transport
        def transport(*args):
            if main.API_ORIGIN.get() == main.FALLBACK_HOME and args[1:3] == (main.CHECKIN_API, "GET"):
                return {"success": True, "data": {"stats": {}}}
            return original(*args)
        with patch.object(main, "request_json", side_effect=transport):
            with self.assertRaises(main.SignError):
                main.sign_once("test-user", "test-secret", self.cancel, self.logger)
        self.assertFalse(any(c[0] == main.FALLBACK_HOME and c[1:3] == (main.CHECKIN_API, "POST") for c in self.calls))

    def test_cancellation_after_primary_failure_never_logs_in_www(self) -> None:
        original = self.transport
        def transport(*args):
            response = original(*args)
            if args[1:3] == (main.CHECKIN_API, "POST"):
                self.cancel.set()
            return response
        with patch.object(main, "request_json", side_effect=transport):
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.sign_once("test-user", "test-secret", self.cancel, self.logger)
        self.assertTrue(all(c[0] == main.SITE_HOME for c in self.calls))

    def test_actual_request_url_origin_and_referer_bound_to_session(self) -> None:
        session = main.ApiSession(("test-user", "secret"), self.cancel, self.logger, main.FALLBACK_HOME)
        response = MagicMock()
        response.status = 200
        response.read.return_value = b'{"success":true}'
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        session.direct_opener = opener
        session.request(main.CHECKIN_API, "GET")
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith(main.FALLBACK_HOME))
        self.assertEqual(request.get_header("Origin"), main.FALLBACK_HOME.rstrip("/"))
        self.assertEqual(request.get_header("Referer"), main.FALLBACK_HOME)
        self.assertEqual(main.API_ORIGIN.get(), main.SITE_HOME)

    def test_cross_origin_redirects_never_forward_authentication(self) -> None:
        handler = main.SameOriginRedirectHandler()
        request = urllib.request.Request(main.SITE_HOME + "api/user/self", headers={"Authorization": "Bearer private"})
        for url in (main.FALLBACK_HOME + "api/user/self", "https://example.org/", "http://rivernexus.vip/"):
            with self.subTest(url=url), self.assertRaisesRegex(main.SignError, "跨域重定向"):
                handler.redirect_request(request, None, 302, "Found", {}, url)
        redirected = handler.redirect_request(request, None, 302, "Found", {}, main.SITE_HOME + "api/other")
        self.assertEqual(redirected.get_header("Authorization"), "Bearer private")

    def test_domain_context_is_thread_local(self) -> None:
        barrier = threading.Barrier(2)
        observed = []
        def read(origin):
            session = main.ApiSession(("test-user", "secret"), threading.Event(), self.logger, origin)
            session.direct_opener = object()
            session.request(main.REFERRAL_API, "GET")
        def transport(*args):
            first = main.API_ORIGIN.get()
            barrier.wait(timeout=2)
            observed.append((first, main.API_ORIGIN.get()))
            return {"success": True}
        with patch.object(main, "request_json", side_effect=transport):
            threads = [threading.Thread(target=read, args=(origin,)) for origin in (main.SITE_HOME, main.FALLBACK_HOME)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
        self.assertCountEqual(observed, [(main.SITE_HOME, main.SITE_HOME), (main.FALLBACK_HOME, main.FALLBACK_HOME)])


if __name__ == "__main__":
    unittest.main()
