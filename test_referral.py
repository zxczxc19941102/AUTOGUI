"""邀请返佣余额字段、只读查询和缓存控制的离线回归测试。"""
from __future__ import annotations

import configparser
import io
import json
import logging
import threading
import tkinter as tk
import unittest
import urllib.error
from unittest.mock import Mock, patch

import main


class ReferralBalanceTests(unittest.TestCase):
    """只接受用户信息中的 aff_quota，绝不把累计收益或 API 可用余额当作待转入。"""

    def test_exact_pending_field_is_used_not_total_or_available(self) -> None:
        response = {"success": True, "data": {
            "aff_quota": 20088, "aff_history_quota": 9000000,
            "quota": 8000000, "used_quota": 7000000,
        }}
        self.assertEqual(main.parse_pending_api_balance(response), "$0.0402")

    def test_zero_is_valid_and_not_treated_as_missing(self) -> None:
        self.assertEqual(main.parse_pending_api_balance({"success": True, "data": {"aff_quota": 0}}), "$0.0000")

    def test_numeric_strings_and_rounding_use_decimal(self) -> None:
        for raw, expected in (("500000", "$1.0000"), ("617283", "$1.2346"), (25, "$0.0001"), (24, "$0.0000")):
            with self.subTest(raw=raw):
                self.assertEqual(main.parse_pending_api_balance({"success": True, "data": {"aff_quota": raw}}), expected)

    def test_missing_pending_field_cannot_fall_back_to_other_amounts(self) -> None:
        for data in ({"quota": 100}, {"aff_history_quota": 100}, {"other": {"aff_quota": 100}}, [], None):
            with self.subTest(data=data), self.assertRaisesRegex(main.SignError, "缺少 data.aff_quota"):
                main.parse_pending_api_balance({"success": True, "data": data})

    def test_invalid_amounts_do_not_crash_decimal_formatter(self) -> None:
        for raw in (None, True, False, "NaN", "sNaN", "Infinity", "-Infinity", -1, "invalid", [], {}):
            with self.subTest(raw=raw), self.assertRaises(main.SignError):
                main.parse_pending_api_balance({"success": True, "data": {"aff_quota": raw}})

    def test_business_failure_preserves_server_code(self) -> None:
        with self.assertRaisesRegex(main.SignError, "HTTP 200.*denied.*REFERRAL_DISABLED"):
            main.parse_pending_api_balance({"success": False, "message": "denied", "code": "REFERRAL_DISABLED", "_http_status": 200})

    def test_query_is_authenticated_get_without_transfer_payload(self) -> None:
        direct, proxy = object(), object()
        cancel, logger = threading.Event(), logging.getLogger("test-referral")
        with patch.object(main, "request_with_fallback", return_value={"success": True, "data": {"aff_quota": 500000}}) as request:
            result = main.query_pending_api_balance(direct, proxy, "session-token", cancel, logger)
        self.assertEqual(result, "$1.0000")
        request.assert_called_once_with(direct, proxy, main.REFERRAL_API, "GET", None, "session-token", cancel, logger)

    def test_cancel_before_query_makes_no_request(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with patch.object(main, "request_with_fallback") as request:
            with self.assertRaisesRegex(main.SignError, "操作已停止"):
                main.query_pending_api_balance(object(), None, "token", cancel, logging.getLogger("test-referral"))
        request.assert_not_called()

    def test_self_query_has_fresh_url_no_cache_headers_and_authentication(self) -> None:
        response = Mock()
        response.status = 200
        response.read.return_value = json.dumps({"success": True, "data": {"aff_quota": 0}}).encode()
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        result = main.request_json(opener, main.REFERRAL_API, "GET", None, "token", threading.Event())
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith(main.SITE_HOME.rstrip("/") + "/api/user/self?_fresh="))
        self.assertEqual(request.get_header("Authorization"), "Bearer token")
        self.assertEqual(request.get_header("Cache-control"), "no-cache, no-store, max-age=0")
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual(result["data"]["aff_quota"], 0)

    def test_http_failure_logs_message_and_code_without_dumping_response(self) -> None:
        body = {"success": False, "code": "AUTH_SESSION_LIMIT", "message": "Conflict", "data": {"secret": "private-value"}}
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            main.SITE_HOME + "api/user/self", 409, "Conflict", {}, io.BytesIO(json.dumps(body).encode()),
        )
        with self.assertRaises(main.HttpStatusError) as raised:
            main.request_json(opener, main.REFERRAL_API, "GET", None, "token", threading.Event())
        self.assertIn("HTTP 409", str(raised.exception))
        self.assertIn("AUTH_SESSION_LIMIT", str(raised.exception))
        self.assertNotIn("private-value", str(raised.exception))


class InvitedUsersTests(unittest.TestCase):
    """验证邀请人数原始字段、异常数据、共享请求与错误隔离。"""

    def test_exact_count_field_not_money_or_history(self) -> None:
        response = {"success": True, "data": {"aff_count": 12, "aff_quota": 999999,
                                              "aff_history_quota": 888888, "count": 777}}
        self.assertEqual(main.parse_invited_users(response), "12 人")

    def test_zero_numeric_strings_and_grouped_integer(self) -> None:
        for value, expected in ((0, "0 人"), ("0", "0 人"), ("1234", "1,234 人"), (12, "12 人")):
            with self.subTest(value=value):
                self.assertEqual(main.parse_invited_users({"success": True, "data": {"aff_count": value}}), expected)

    def test_invalid_values_never_become_zero(self) -> None:
        for value in (None, True, False, -1, "-1", "", "invalid", "NaN", "Infinity", 1.5, "1.5", "1e100", [], {}):
            with self.subTest(value=value):
                with self.assertRaises(main.SignError):
                    main.parse_invited_users({"success": True, "data": {"aff_count": value}})

    def test_missing_field_or_business_failure_reports_server_message(self) -> None:
        for response in ({"success": True, "data": {}}, {"success": True, "data": []},
                         {"success": True, "data": {"count": 12}}):
            with self.subTest(response=response):
                with self.assertRaisesRegex(main.SignError, "aff_count"):
                    main.parse_invited_users(response)
        with self.assertRaisesRegex(main.SignError, "HTTP 200.*FORBIDDEN"):
            main.parse_invited_users({"success": False, "message": "Denied", "code": "FORBIDDEN", "_http_status": 200})

    def test_one_request_refreshes_both_fields(self) -> None:
        cancel = threading.Event()
        logger = Mock(spec=logging.Logger)
        with patch.object(main, "request_with_fallback", return_value={
            "success": True, "data": {"aff_count": 1234, "aff_quota": 20088},
        }) as request:
            result = main.query_referral_summary("direct", "proxy", "token", cancel, logger)
        self.assertEqual(result, {"invited_users": "1,234 人", "value": "$0.0402"})
        request.assert_called_once_with("direct", "proxy", main.REFERRAL_API, "GET", None, "token", cancel, logger)

    def test_each_bad_field_does_not_hide_valid_sibling(self) -> None:
        for data, expected in (({"aff_count": 0}, {"invited_users": "0 人", "value": "读取失败"}),
                               ({"aff_quota": 0}, {"invited_users": "读取失败", "value": "$0.0000"}),
                               ({"aff_count": -1, "aff_quota": 20088},
                                {"invited_users": "读取失败", "value": "$0.0402"})):
            with self.subTest(data=data):
                with patch.object(main, "request_with_fallback", return_value={"success": True, "data": data}):
                    logger = Mock(spec=logging.Logger)
                    result = main.query_referral_summary(None, None, "token", threading.Event(), logger)
                self.assertEqual(result, expected)
                logger.warning.assert_called_once()

    def test_cancelled_query_does_not_request(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with patch.object(main, "request_with_fallback") as request:
            with self.assertRaises(main.SignError):
                main.query_referral_summary(None, None, "token", cancel, Mock(spec=logging.Logger))
        request.assert_not_called()


class ReferralGuiTests(unittest.TestCase):
    """以隐藏真实 Tk 控件验证红框位置及后台查询到主线程刷新的完整路径。"""

    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        config = configparser.ConfigParser()
        config.read_string(main.CONFIG_TEMPLATE)
        for patcher in (
            patch.object(main, "load_config", return_value=config),
            patch.object(main, "read_state", return_value=dict(main.EMPTY_STATE)),
            patch.object(main, "make_logger", return_value=Mock(spec=logging.Logger)),
            patch.object(main, "write_state"),
            patch.object(main.urllib.request, "getproxies", return_value={}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = main.App(self.root)
        self.calls = []

    def tearDown(self) -> None:
        self.app.closing = True
        self.app.cancel_event.set()
        self.app.stop_event.set()
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()

    def transport(self, opener, path, method, payload, token, cancel):
        """保留真实线程与队列，仅以模拟数据替换网络，不发送真实签到或转入。"""
        self.calls.append((path, method, threading.get_ident()))
        if path == main.LOGIN_API:
            return {"success": True, "data": {"access_token": "test-token"}}
        if path == main.REFERRAL_API:
            return {"success": True, "data": {"aff_quota": 20088, "aff_count": 12}}
        if method == "POST":
            return {"success": True, "message": "签到成功", "data": {"quota_awarded": 10000}}
        return {"success": True, "data": {"stats": {"total_checkins": 2, "monthly_quota": 10000, "total_quota": 10000, "checked_in_today": True,
               "records": [{"checkin_date": main.now_bj().date().isoformat(), "quota_awarded": 10000}]}}}

    def test_pending_balance_label_occupies_screenshot_empty_grid_cell(self) -> None:
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)

        label = next(widget for widget in children(self.root)
                     if isinstance(widget, main.ttk.Label) and widget.cget("text") == "待转入 API 余额：")
        self.assertEqual((label.grid_info()["row"], label.grid_info()["column"]), (3, 2))
        value_label = next(widget for widget in label.master.winfo_children()
                           if isinstance(widget, main.ttk.Label)
                           and str(widget.cget("textvariable")) == str(self.app.pending_balance_var))
        self.assertEqual((value_label.grid_info()["row"], value_label.grid_info()["column"]), (3, 3))
        self.assertEqual(self.app.pending_balance_var.get(), "—")
        self.assertEqual(str(self.app.stop_btn.cget("state")), "disabled")
        self.assertEqual(self.root.state(), "withdrawn")

    def test_invited_users_and_pending_balance_are_on_same_grid_row(self) -> None:
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        labels = {widget.cget("text"): widget for widget in children(self.root)
                  if isinstance(widget, main.ttk.Label)}
        invited = labels["已邀请用户："]
        balance = labels["待转入 API 余额："]
        self.assertEqual(invited.grid_info()["row"], balance.grid_info()["row"])
        self.assertEqual(invited.grid_info()["column"], 0)
        self.assertEqual(balance.grid_info()["column"], 2)
        self.assertEqual(self.app.invited_users_var.get(), "—")

    def test_cancelled_response_does_not_refresh_invited_users_or_balance(self) -> None:
        self.app.cancel_event.set()
        self.app.events.put({"type": "pending_balance", "value": "$99.0000", "invited_users": "99 人"})
        self.app.consume_events()
        self.assertEqual(self.app.invited_users_var.get(), "—")
        self.assertEqual(self.app.pending_balance_var.get(), "—")

    def test_real_background_worker_queues_balance_until_main_thread_consumes_it(self) -> None:
        self.app.pending_balance_var.set("$9.9999")
        self.app.invited_users_var.set("99 人")
        workers = []
        real_thread = threading.Thread

        def create_worker(*args, **kwargs):
            worker = real_thread(*args, **kwargs)
            workers.append(worker)
            return worker

        with patch.object(main, "request_json", side_effect=self.transport), \
             patch.object(main.threading, "Thread", side_effect=create_worker):
            self.assertTrue(self.app.launch_sign("手动", ("test-user", "test-password")))
            for worker in workers:
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive(), "后台查询未正常结束")

        # 后台返回后 Tk 变量仍为重置值，直到主线程显式消费事件才更新。
        self.assertEqual(self.app.pending_balance_var.get(), "—")
        self.assertEqual(self.app.invited_users_var.get(), "—")
        self.app.consume_events()
        self.assertEqual(self.app.pending_balance_var.get(), "$0.0402")
        self.assertEqual(self.app.invited_users_var.get(), "12 人")
        self.assertEqual(self.app.reward_var.get(), "$0.0200")
        self.assertEqual(self.app.today_var.get(), "今日已签到")
        self.assertFalse(self.app.signing)
        self.assertTrue(all(ident != threading.get_ident() for _, _, ident in self.calls))
        self.assertEqual([(path, method) for path, method, _ in self.calls], [
            (main.LOGIN_API, "POST"), (main.REFERRAL_API, "GET"),
            (main.CHECKIN_API, "POST"), (main.CHECKIN_API, "GET"),
        ])


if __name__ == "__main__":
    unittest.main()
