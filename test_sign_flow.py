"""离线验证新会话登录、签到 POST 和统计刷新，不使用真实账号或网站。"""
from __future__ import annotations

import http.cookiejar
import logging
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import main


class FreshSessionTests(unittest.TestCase):
    """保留真实 CookieJar/opener/签到函数，只模拟网络响应。"""

    def setUp(self) -> None:
        self.cancel = threading.Event()
        self.logger = Mock(spec=logging.Logger)
        self.detail_log = patch.object(main, "diagnostic_event").start()
        self.addCleanup(patch.stopall)
        self.jars = []
        self.calls = []
        self.login_count = 0
        self.post_result = {
            "success": True, "message": "签到成功", "_http_status": 200,
            "data": {"quota_awarded": 20088},
        }
        self.status_result = {
            "success": True,
            "data": {
                "checked_in_today": True,
                "stats": {"total_checkins": 31, "monthly_quota": 1000000,
                          "total_quota": 2000000, "checked_in_today": True,
                          "records": [{"checkin_date": main.now_bj().date().isoformat(), "quota_awarded": 20088}]},
                # 历史记录中有已签到字样，不能作为本轮是否提交的判断。
                "history": [{"already_signed": True, "message": "今日已签到"}],
            },
        }
        proxies = patch.object(main.urllib.request, "getproxies", return_value={})
        proxies.start()
        self.addCleanup(proxies.stop)

    def transport(self, opener, path, method, payload, token, cancel):
        """记录每个请求使用的 Cookie 和令牌，返回离线响应。"""
        jar = next(handler.cookiejar for handler in opener.handlers
                   if isinstance(handler, main.urllib.request.HTTPCookieProcessor))
        self.calls.append((path, method, payload, token, jar))
        if path == main.LOGIN_API:
            self.assertEqual(method, "POST")
            self.assertEqual(token, "")
            self.assertEqual(len(jar), 0)
            self.jars.append(jar)
            self.login_count += 1
            jar.set_cookie(http.cookiejar.Cookie(
                version=0, name="session", value=f"session-{self.login_count}",
                port=None, port_specified=False, domain="rivernexus.vip",
                domain_specified=False, domain_initial_dot=False, path="/",
                path_specified=True, secure=True, expires=None, discard=True,
                comment=None, comment_url=None, rest={},
            ))
            return {"success": True, "data": {"access_token": f"token-{self.login_count}"}}
        self.assertEqual(token, f"token-{self.login_count}")
        if path == main.REFERRAL_API:
            self.assertEqual(method, "GET")
            self.assertIsNone(payload)
            return {"success": True, "data": {"aff_quota": 20088, "aff_count": 12}}
        if method == "POST":
            return self.post_result
        return self.status_result

    def sign(self):
        """执行实际签到流程，仅替换 HTTP 传输。"""
        with patch.object(main, "request_json", side_effect=self.transport):
            return main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)

    def test_posts_before_status_read_and_ignores_stale_checked_flags(self) -> None:
        result = self.sign()
        self.assertEqual([(c[0], c[1]) for c in self.calls], [
            (main.LOGIN_API, "POST"), (main.REFERRAL_API, "GET"),
            (main.CHECKIN_API, "POST"), (main.CHECKIN_API, "GET"),
        ])
        self.assertFalse(result["already"])
        self.assertEqual(result["reward"], "$0.0402")
        self.assertEqual(result["stats"], {"streak": "31", "month": "$0.0402", "total": "$4.0000"})
        self.assertEqual(len(self.jars[0]), 0)

    def test_each_round_has_fresh_cookies_and_new_login_token(self) -> None:
        self.sign()
        self.sign()
        self.assertEqual(self.login_count, 2)
        self.assertIsNot(self.jars[0], self.jars[1])
        self.assertTrue(all(len(jar) == 0 for jar in self.jars))
        self.assertEqual([c[3] for c in self.calls], ["", "token-1", "token-1", "token-1", "", "token-2", "token-2", "token-2"])

    def test_failed_already_signed_message_is_not_success(self) -> None:
        self.post_result = {"success": False, "message": "今日已签到", "code": "ALREADY_SIGNED", "_http_status": 200}
        self.status_result["data"]["stats"]["records"] = []
        with self.assertRaisesRegex(main.SignError, r"HTTP 200.*今日已签到.*ALREADY_SIGNED"):
            self.sign()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.jars[0]), 0)

    def test_post_success_flag_without_today_record_cannot_confirm_sign(self) -> None:
        self.status_result["data"]["stats"]["records"] = []
        for value in (False, None, 1, "true"):
            with self.subTest(value=value):
                self.post_result = {"success": value, "message": "签到成功"}
                with self.assertRaises(main.SignError):
                    self.sign()

    def test_explicit_success_may_report_already_signed(self) -> None:
        self.post_result["message"] = "今日已签到"
        self.assertTrue(self.sign()["already"])
        self.assertEqual(len(self.calls), 4)

    def test_bad_credentials_stop_before_checkin_and_clear_cookies(self) -> None:
        def deny(*args):
            self.transport(*args)
            return {"success": False, "message": "Username or password is incorrect", "_http_status": 200}

        with patch.object(main, "request_json", side_effect=deny):
            with self.assertRaisesRegex(main.SignError, "账号或密码错误/登录失败（HTTP 200）"):
                main.sign_on_origin("test-user", "invalid", self.cancel, self.logger)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.jars[0]), 0)

    def test_missing_login_token_does_not_submit_checkin(self) -> None:
        with patch.object(main, "request_json", return_value={"success": True, "data": {}}) as request:
            with self.assertRaisesRegex(main.SignError, "未包含有效令牌"):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        request.assert_called_once()

    def test_missing_verification_cannot_confirm_successful_post(self) -> None:
        for error in (main.NetworkError("offline"), ValueError("invalid stats")):
            with self.subTest(error=error):
                def fail_stats(*args):
                    response = self.transport(*args)
                    if args[1] == main.CHECKIN_API and args[2] == "GET":
                        raise error
                    return response

                with patch.object(main, "request_json", side_effect=fail_stats):
                    with self.assertRaisesRegex(main.SignError, "核验失败"):
                        main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        self.assertEqual(sum(call.args[0] == "当日奖励核验失败" for call in self.detail_log.call_args_list), 2)

    def test_business_query_failure_cannot_confirm_today(self) -> None:
        self.status_result = {"success": False, "message": "stats unavailable"}
        with self.assertRaisesRegex(main.SignError, "核验失败"):
            self.sign()
        self.assertTrue(any(call.args[0] == "当日奖励核验失败" for call in self.detail_log.call_args_list))

    def test_cancellation_before_login_never_calls_network(self) -> None:
        self.cancel.set()
        with patch.object(main, "request_json") as request:
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        request.assert_not_called()

    def test_cancellation_after_login_does_not_submit_checkin(self) -> None:
        def cancel_login(*args):
            response = self.transport(*args)
            self.cancel.set()
            return response

        with patch.object(main, "request_json", side_effect=cancel_login):
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.jars[0]), 0)

    def test_cancellation_after_post_does_not_read_stats_or_report_success(self) -> None:
        def cancel_post(*args):
            response = self.transport(*args)
            if args[0] is not None and args[1] == main.CHECKIN_API:
                self.cancel.set()
            return response

        with patch.object(main, "request_json", side_effect=cancel_post):
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(self.jars[0]), 0)

    def test_failed_post_cleans_session(self) -> None:
        def fail_post(*args):
            response = self.transport(*args)
            if args[1] == main.CHECKIN_API:
                raise main.NetworkError("offline")
            return response

        with patch.object(main, "request_json", side_effect=fail_post):
            with self.assertRaises(main.NetworkError):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)
        self.assertEqual(len(self.jars[0]), 0)

    def test_referral_balance_is_queued_even_if_checkin_reports_failure(self) -> None:
        events = queue.Queue()
        self.status_result["data"]["stats"]["records"] = []
        self.post_result = {"success": False, "message": "今日已签到", "_http_status": 200}
        with patch.object(main, "request_json", side_effect=self.transport):
            with self.assertRaises(main.SignError):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger, events=events)
        self.assertEqual(events.get_nowait(), {"type": "pending_balance", "value": "$0.0402", "invited_users": "12 人"})
        self.assertTrue(events.empty())
        self.assertEqual(len(self.jars[0]), 0)

    def test_failed_referral_query_does_not_skip_or_fail_checkin(self) -> None:
        for failure in (main.NetworkError("offline"), main.HttpStatusError(500, "HTTP 500"),
                        ValueError("invalid balance response")):
            with self.subTest(failure=failure):
                events = queue.Queue()
                before = len(self.calls)

                def fail_referral(*args):
                    response = self.transport(*args)
                    if args[1] == main.REFERRAL_API:
                        raise failure
                    return response

                with patch.object(main, "request_json", side_effect=fail_referral):
                    result = main.sign_on_origin("test-user", "test-password", self.cancel, self.logger, events=events)
                self.assertEqual(result["reward"], "$0.0402")
                self.assertEqual(events.get_nowait(), {"type": "pending_balance", "value": "读取失败", "invited_users": "读取失败"})
                self.assertEqual([(call[0], call[1]) for call in self.calls[before:]], [
                    (main.LOGIN_API, "POST"), (main.REFERRAL_API, "GET"),
                    (main.CHECKIN_API, "POST"), (main.CHECKIN_API, "GET"),
                ])
                self.assertEqual(len(self.jars[-1]), 0)

    def test_cancelling_referral_query_does_not_submit_checkin(self) -> None:
        events = queue.Queue()

        def cancel_referral(*args):
            response = self.transport(*args)
            if args[1] == main.REFERRAL_API:
                self.cancel.set()
            return response

        with patch.object(main, "request_json", side_effect=cancel_referral):
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.sign_on_origin("test-user", "test-password", self.cancel, self.logger, events=events)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(events.empty())
        self.assertEqual(len(self.jars[0]), 0)

    def test_existing_config_uses_fixed_hourly_retry(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.ini"
            config_path.write_text(
                "[account]\nusername = local-user\npassword = local-secret\n"
                "[settings]\nretry_interval_minutes = 30\n",
                encoding="utf-8",
            )
            with patch.object(main, "CONFIG_PATH", config_path):
                config = main.load_config()
            self.assertEqual(config.get("settings", "retry_interval_minutes"), "60")
            self.assertEqual(config.get("account", "username"), "local-user")
            self.assertEqual(config.get("account", "password"), "local-secret")

    def test_error_message_does_not_dump_full_response_or_secret(self) -> None:
        response = {"success": False, "data": {"access_token": "private-token"}}
        self.assertEqual(main.api_message(response, "服务器拒绝请求"), "服务器拒绝请求")
        self.assertEqual(main.api_message({"error": {"message": "Conflict", "code": "AUTH_SESSION_LIMIT"}}, "error"),
                         "Conflict（错误代码：AUTH_SESSION_LIMIT）")


if __name__ == "__main__":
    unittest.main()
