"""北京时间当日奖励核验与今日状态配色，全部离线且隐藏 GUI。"""
from __future__ import annotations

import configparser
import logging
import queue
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import main
from test_refresh import status_response


class BeijingAwardTests(unittest.TestCase):
    """记录日期是成功依据，服务器旧时钟和缓存标志不是依据。"""
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 1, 0, 0, 1, tzinfo=main.BJ)
        clock = patch.object(main, "now_bj", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_current_award_confirms_success_even_when_flag_false(self) -> None:
        response = status_response(True)
        response["data"]["stats"]["checked_in_today"] = False
        snapshot = main.parse_welfare_snapshot(response)
        self.assertTrue(snapshot["checked"])
        self.assertEqual(snapshot["reward"], "$0.1000")
        self.assertEqual(snapshot["sign_date"], "2026-12-01")

    def test_current_award_is_sufficient_when_boolean_missing(self) -> None:
        response = status_response(True)
        response["data"]["stats"].pop("checked_in_today")
        self.assertTrue(main.parse_welfare_snapshot(response)["checked"])

    def test_yesterday_reward_does_not_confirm_today_even_when_flag_true(self) -> None:
        response = status_response(True)
        response["data"]["stats"]["records"][0]["checkin_date"] = "2026-11-30"
        response["data"]["stats"]["server_time_ms"] = int((self.now - timedelta(days=1)).timestamp() * 1000)
        snapshot = main.parse_welfare_snapshot(response)
        self.assertFalse(snapshot["checked"])
        self.assertEqual(snapshot["sign_date"], "")
        self.assertEqual(snapshot["reward"], "—")
        self.assertEqual(snapshot["stats"]["month"], "$0.0000")

    def test_old_server_clock_does_not_hide_real_today_award(self) -> None:
        response = status_response(True)
        response["data"]["stats"]["server_time_ms"] = int((self.now - timedelta(days=1)).timestamp() * 1000)
        self.assertEqual(main.parse_welfare_snapshot(response)["sign_date"], "2026-12-01")

    def test_zero_is_valid_but_malformed_today_amount_is_not(self) -> None:
        response = status_response(True)
        for invalid in (None, True, "-1", "NaN", "Infinity", "oops"):
            response["data"]["stats"]["records"][0]["quota_awarded"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(main.SignError):
                main.parse_welfare_snapshot(response)
        response["data"]["stats"]["records"][0]["quota_awarded"] = 0
        snapshot = main.parse_welfare_snapshot(response)
        self.assertTrue(snapshot["checked"])
        self.assertEqual(snapshot["reward"], "$0.0000")

    def test_future_record_and_stale_true_flag_are_not_today(self) -> None:
        response = status_response(True)
        response["data"]["stats"]["records"][0]["checkin_date"] = "2026-12-02"
        self.assertFalse(main.parse_welfare_snapshot(response)["checked"])

    def test_utc_clock_representation_is_converted_to_beijing(self) -> None:
        response = status_response(True)
        with patch.object(main, "now_bj", return_value=self.now.astimezone(timezone.utc)):
            self.assertEqual(main.parse_welfare_snapshot(response)["sign_date"], "2026-12-01")

    def test_query_explicitly_requests_beijing_month_and_no_cache(self) -> None:
        opener = MagicMock()
        response = MagicMock()
        response.status = 200
        response.headers = {}
        response.read.return_value = b'{"success": true}'
        opener.open.return_value.__enter__.return_value = response
        main.request_json(opener, main.CHECKIN_API, "GET", None, "synthetic-token", threading.Event())
        request = opener.open.call_args.args[0]
        params = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(params["month"], ["2026-12"])
        self.assertIn("_fresh", params)
        self.assertIn("no-cache", request.get_header("Cache-control"))


class AlreadySignedApiTests(unittest.TestCase):
    """复现主域提示已签到而www证书失败；主域当天奖励足够时不访问www。"""
    def setUp(self) -> None:
        self.cancel = threading.Event()
        self.calls = []
        self.logger = Mock(spec=logging.Logger)
        self.today_response = status_response(True)
        self.post = {"success": False, "message": "今日已签到", "_http_status": 200}
        proxies = patch.object(main.urllib.request, "getproxies", return_value={})
        proxies.start()
        self.addCleanup(proxies.stop)

    def transport(self, opener, path, method, payload, token, cancel):
        self.calls.append((main.API_ORIGIN.get(), path, method))
        if main.API_ORIGIN.get() == main.FALLBACK_HOME:
            raise main.NetworkError("SSL: CERTIFICATE_VERIFY_FAILED")
        if path == main.LOGIN_API:
            return {"success": True, "data": {"access_token": "test-token"}}
        if path == main.REFERRAL_API:
            return {"success": True, "data": {"aff_quota": 0, "aff_count": 37}}
        if method == "POST":
            if isinstance(self.post, Exception):
                raise self.post
            return self.post
        return self.today_response

    def test_already_signed_response_plus_today_award_is_success_without_www(self) -> None:
        with patch.object(main, "request_json", side_effect=self.transport):
            result = main.sign_once("test-user", "test-password", self.cancel, self.logger)
        self.assertTrue(result["already"])
        self.assertEqual(result["reward"], "$0.1000")
        self.assertTrue(all(origin == main.SITE_HOME for origin, _, _ in self.calls))
        self.assertEqual(sum(path == main.CHECKIN_API and method == "POST" for _, path, method in self.calls), 1)

    def test_only_already_signed_text_without_today_award_still_fails(self) -> None:
        self.today_response["data"]["stats"]["records"] = []
        with patch.object(main, "request_json", side_effect=self.transport), self.assertRaisesRegex(main.SignError, "今日无签到奖励记录"):
            main.sign_once("test-user", "test-password", self.cancel, self.logger)

    def test_post_success_without_today_award_is_not_confirmed(self) -> None:
        self.post = {"success": True, "message": "签到成功", "data": {"quota_awarded": 50000}}
        self.today_response["data"]["stats"]["records"] = []
        with patch.object(main, "request_json", side_effect=self.transport), self.assertRaises(main.SignError):
            main.sign_on_origin("test-user", "test-password", self.cancel, self.logger)

    def test_timeout_can_be_reconciled_by_fresh_today_record(self) -> None:
        self.post = main.NetworkError("response timed out")
        with patch.object(main, "request_json", side_effect=self.transport):
            result = main.sign_once("test-user", "test-password", self.cancel, self.logger)
        self.assertTrue(result["already"])
        self.assertEqual(result["reward"], "$0.1000")
        self.assertTrue(all(origin == main.SITE_HOME for origin, _, _ in self.calls))


class TodayStatusGuiTests(unittest.TestCase):
    """隐藏真实ttk标签，验证失败红色及成功恢复默认颜色。"""
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.config = configparser.ConfigParser()
        self.config.read_string("[account]\nusername=test-user\npassword=test-password\n[settings]\n")
        self.patches = [patch.object(main, "load_config", return_value=self.config),
                        patch.object(main, "make_logger", return_value=Mock()),
                        patch.object(main, "read_state", return_value=dict(main.EMPTY_STATE)),
                        patch.object(main, "write_state"), patch.object(main, "save_config")]
        for item in self.patches:
            item.start()
        self.app = main.App(self.root)
        self.app.username.set("test-user")
        self.app.refresh_enabled = True
        self.app.refresh_version = 3
        self.app.auto_retry_at = main.now_bj() + timedelta(hours=1)

    def tearDown(self) -> None:
        self.app.closing = True
        self.app.stop_refresh(log=False)
        self.app.stop_event.set()
        self.app.cancel_event.set()
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()
        for item in reversed(self.patches):
            item.stop()

    def refresh_event(self, checked: bool) -> dict:
        result = main.parse_welfare_snapshot(status_response(checked))
        result.update(value="$0.0000", invited_users="37 人", errors=[])
        return {"version": 3, "epoch": self.app.sign_epoch, "account": "test-user",
                "received_at": time.monotonic(), "result": result}

    def test_missing_today_shows_red_failure_without_popup(self) -> None:
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(self.refresh_event(False))
        self.assertEqual(self.app.today_var.get(), "签到失败")
        self.assertEqual(str(self.app.today_label.cget("foreground")), "#c00000")
        self.assertEqual(self.app.reward_var.get(), "—")
        sign.assert_not_called()

    def test_current_award_restores_default_color_and_next_day_plan(self) -> None:
        self.app.set_today_status("签到失败", failed=True)
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(self.refresh_event(True))
        self.assertEqual(self.app.today_var.get(), "今日已签到")
        self.assertEqual(str(self.app.today_label.cget("foreground")), "")
        self.assertEqual(self.app.reward_var.get(), "$0.1000")
        self.assertIsNone(self.app.auto_retry_at)
        target = main.parse_bj(self.app.state["next_sign_time"])
        self.assertEqual(target.date(), main.now_bj().date() + timedelta(days=1))
        self.assertLess(target.hour, 12)
        sign.assert_not_called()

    def test_generic_failed_event_is_red_and_clears_previous_reward(self) -> None:
        self.app.reward_var.set("$9.9999")
        self.app.events.put({"type": "failed", "error": "no today's record", "timer": False,
                             "next": main.fmt(main.now_bj() + timedelta(hours=1))})
        self.app.consume_events()
        self.assertEqual(str(self.app.today_label.cget("foreground")), "#c00000")
        self.assertEqual(self.app.reward_var.get(), "—")

    def test_signed_event_restores_default_color_after_failure(self) -> None:
        self.app.set_today_status("签到失败", failed=True)
        self.app.events.put({"type": "signed", "sign_date": main.now_bj().date().isoformat(),
                             "reward": "$0.1000", "stats": {"streak": "40", "month": "$0.1000", "total": "$2.0000"},
                             "next": main.fmt(main.random_next_day(main.now_bj()))})
        self.app.consume_events()
        self.assertEqual(self.app.today_var.get(), "今日已签到")
        self.assertEqual(str(self.app.today_label.cget("foreground")), "")

    def test_unknown_query_is_not_reported_as_confirmed_missing_today(self) -> None:
        event = self.refresh_event(True)
        event["result"].update(checked=None, reward="读取失败", errors=["offline"])
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(event)
        self.assertEqual(self.app.today_var.get(), "读取失败")
        sign.assert_not_called()

    def test_previous_day_snapshot_cannot_set_today_success(self) -> None:
        event = self.refresh_event(True)
        event["result"]["checked_date"] = (main.now_bj() - timedelta(days=1)).date().isoformat()
        self.app.apply_refresh(event)
        self.assertEqual(self.app.today_var.get(), "未签到")
        self.assertEqual(self.app.reward_var.get(), "—")

    def test_previous_day_signed_event_is_ignored(self) -> None:
        self.app.events.put({"type": "signed", "sign_date": (main.now_bj() - timedelta(days=1)).date().isoformat()})
        self.app.consume_events()
        self.assertEqual(self.app.today_var.get(), "未签到")
        self.assertEqual(self.app.reward_var.get(), "—")


if __name__ == "__main__":
    unittest.main()
