"""五分钟刷新、服务器状态与自动签到的离线回归；所有 Tk 窗口保持隐藏。"""
from __future__ import annotations

import configparser
import queue
import threading
import time
import tkinter as tk
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

import main


def status_response(checked: bool = True) -> dict:
    """创建当前服务器北京时间的福利响应，不依赖本地缓存日期。"""
    return {"success": True, "data": {"enabled": True, "stats": {
        "checked_in_today": checked,
        "server_time_ms": int(main.now_bj().timestamp() * 1000),
        "total_checkins": 40, "total_quota": 1000000,
        "records": [{"checkin_date": main.now_bj().date().isoformat(), "quota_awarded": 50000}] if checked else [],
    }}}


class SnapshotTests(unittest.TestCase):
    """只有明确的服务器状态才能决定是否自动签到。"""

    def test_full_snapshot_with_today_reward_and_zero_month(self) -> None:
        snapshot = main.parse_welfare_snapshot(status_response())
        self.assertIs(snapshot["checked"], True)
        self.assertEqual(snapshot["reward"], "$0.1000")
        self.assertEqual(snapshot["stats"], {"streak": "40", "month": "$0.1000", "total": "$2.0000"})
        snapshot = main.parse_welfare_snapshot(status_response(False))
        self.assertIs(snapshot["checked"], False)
        self.assertEqual(snapshot["reward"], "—")
        self.assertEqual(snapshot["stats"]["month"], "$0.0000")

    def test_missing_boolean_not_false(self) -> None:
        for invalid in (None, "false", 0, 1, "true"):
            response = status_response(False)
            response["data"]["stats"]["checked_in_today"] = invalid
            with self.subTest(value=invalid), self.assertRaises(main.SignError):
                main.parse_welfare_snapshot(response)

    def test_uses_beijing_day_for_reward_not_server_day(self) -> None:
        response = status_response()
        yesterday = main.now_bj() - timedelta(days=1)
        response["data"]["stats"]["records"].append({"checkin_date": yesterday.date().isoformat(), "quota_awarded": 999999})
        with patch.object(main, "now_bj", return_value=yesterday):
            snapshot = main.parse_welfare_snapshot(response)
        self.assertEqual(snapshot["reward"], "$2.0000")
        self.assertEqual(snapshot["sign_date"], yesterday.date().isoformat())

    def test_old_record_does_not_become_todays_reward(self) -> None:
        response = status_response()
        response["data"]["stats"]["records"][0]["checkin_date"] = (main.now_bj() - timedelta(days=1)).date().isoformat()
        snapshot = main.parse_welfare_snapshot(response)
        self.assertEqual(snapshot["reward"], "—")
        self.assertIs(snapshot["checked"], False)

    def test_failed_disabled_or_incomplete_response_is_error(self) -> None:
        disabled = status_response()
        disabled["data"]["enabled"] = False
        no_records = status_response()
        no_records["data"]["stats"].pop("records")
        for response in ({"success": False, "code": "DENIED", "message": "denied"},
                         {"success": True, "data": {}}, disabled, no_records):
            with self.subTest(response=response), self.assertRaises(main.SignError):
                main.parse_welfare_snapshot(response)


class RefreshApiTests(unittest.TestCase):
    """刷新只调用 GET，会话过期最多重新登录一次，不会重放签到提交。"""

    def setUp(self) -> None:
        self.cancel = threading.Event()
        self.logger = Mock()
        self.session = main.ApiSession(("test-user", "test-secret"), self.cancel, self.logger)
        self.addCleanup(self.session.close)
        self.login = {"success": True, "data": {"access_token": "test-token"}}
        self.referral = {"success": True, "data": {"aff_count": 37, "aff_quota": 20088}}
        self.calls = []

    def transport(self, direct, proxy, path, method, payload, token, cancel, logger, **kwargs):
        self.calls.append((path, method))
        if path == main.LOGIN_API:
            return self.login
        if path == main.CHECKIN_API:
            self.assertEqual(method, "GET", "刷新不可提交签到")
            return status_response()
        self.assertEqual(path, main.REFERRAL_API)
        self.assertEqual(method, "GET")
        return self.referral

    def test_two_full_refreshes_reuse_login_and_only_get_server_info(self) -> None:
        with patch.object(main, "request_with_fallback", side_effect=self.transport), \
             patch.object(main.urllib.request, "getproxies", return_value={}):
            first = main.refresh_once(self.session, self.cancel, self.logger)
            second = main.refresh_once(self.session, self.cancel, self.logger)
        self.assertEqual(first, second)
        self.assertEqual(first["invited_users"], "37 人")
        self.assertEqual(first["value"], "$0.0402")
        self.assertEqual(first["errors"], [])
        self.assertEqual(self.calls, [(main.LOGIN_API, "POST"), (main.CHECKIN_API, "GET"),
                                    (main.REFERRAL_API, "GET"), (main.CHECKIN_API, "GET"), (main.REFERRAL_API, "GET")])

    def test_401_relogin_once_403_does_not_relogin(self) -> None:
        self.session.token = "expired"
        for code, expected_calls in ((401, 3), (403, 1)):
            with self.subTest(code=code):
                responses = [main.HttpStatusError(code, "rejected"), self.login, status_response()]
                with patch.object(main, "request_with_fallback", side_effect=responses) as request, \
                     patch.object(main.urllib.request, "getproxies", return_value={}):
                    if code == 401:
                        self.assertTrue(self.session.get(main.CHECKIN_API)["success"])
                    else:
                        with self.assertRaises(main.HttpStatusError):
                            self.session.get(main.CHECKIN_API)
                    self.assertEqual(request.call_count, expected_calls)

    def test_repeated_401_stops_after_single_relogin(self) -> None:
        self.session.token = "expired"
        with patch.object(main, "request_with_fallback", side_effect=[
            main.HttpStatusError(401, "expired"), self.login, main.HttpStatusError(401, "still expired"),
        ]) as request, patch.object(main.urllib.request, "getproxies", return_value={}):
            with self.assertRaises(main.HttpStatusError):
                self.session.get(main.CHECKIN_API)
        self.assertEqual(request.call_count, 3)

    def test_welfare_failure_not_unsigned_and_referral_still_refreshes(self) -> None:
        self.session.token = "existing"
        with patch.object(main, "request_with_fallback", side_effect=[main.NetworkError("timeout"), self.referral]):
            result = main.refresh_once(self.session, self.cancel, self.logger)
        self.assertIsNone(result["checked"])
        self.assertEqual(result["reward"], "读取失败")
        self.assertEqual(result["invited_users"], "37 人")
        self.assertEqual(len(result["errors"]), 1)

    def test_referral_failure_does_not_hide_unsigned_state(self) -> None:
        self.session.token = "existing"
        with patch.object(main, "request_with_fallback", side_effect=[status_response(False), main.SignError("denied")]):
            result = main.refresh_once(self.session, self.cancel, self.logger)
        self.assertIs(result["checked"], False)
        self.assertEqual(result["invited_users"], "读取失败")
        self.assertEqual(len(result["errors"]), 1)

    def test_cancelled_refresh_never_requests_or_posts(self) -> None:
        self.session.token = "existing"
        self.cancel.set()
        with patch.object(main, "request_with_fallback") as request:
            with self.assertRaises(main.SignError):
                main.refresh_once(self.session, self.cancel, self.logger)
        request.assert_not_called()


class RefreshGuiTests(unittest.TestCase):
    """真实隐藏 Tk 主线程与后台线程链路，不使用真实账号或网络。"""

    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        config = configparser.ConfigParser()
        config.read_string("[account]\nusername = test-user\npassword = test-secret\n[settings]\n")
        self.logger = Mock()
        self.patches = [patch.object(main, "make_logger", return_value=self.logger),
                        patch.object(main, "load_config", return_value=config),
                        patch.object(main, "read_state", return_value={**main.EMPTY_STATE,
                            "last_sign_date": main.now_bj().date().isoformat(), "last_amount": "$9.9999",
                            "next_sign_time": main.fmt(main.now_bj() + timedelta(days=1))}),
                        patch.object(main, "write_state"), patch.object(main, "save_config")]
        for item in self.patches:
            item.start()
        self.app = main.App(self.root)

    def tearDown(self) -> None:
        self.app.stop_refresh(log=False)
        self.app.closing = True
        self.app.cancel_event.set()
        self.app.stop_event.set()
        for thread in threading.enumerate():
            if thread.name in ("RiverNexusSign", "RiverNexusRefresh", "RiverNexusScheduler"):
                thread.join(timeout=2)
        for item in reversed(self.patches):
            item.stop()
        for after_id in self.root.tk.call("after", "info"):
            self.root.after_cancel(after_id)
        self.root.destroy()

    def enable_fake_refresh(self) -> None:
        self.app.refresh_enabled = True
        self.app.refresh_version = 4
        self.app.refresh_stop.clear()

    def event(self, checked=True) -> dict:
        snapshot = main.parse_welfare_snapshot(status_response(checked))
        snapshot.update(value="$0.0402", invited_users="37 人", errors=[])
        return {"type": "refreshed", "version": 4, "epoch": self.app.sign_epoch, "account": "test-user",
                "result": snapshot, "received_at": time.monotonic()}

    def test_refresh_button_removed_and_countdown_owns_300_second_cadence(self) -> None:
        self.assertEqual(main.REFRESH_INTERVAL_SECONDS, 300)
        self.assertFalse(hasattr(self.app, "refresh_btn"))
        self.assertFalse(hasattr(self.app, "refresh_time_var"))
        self.app.scheduler_enabled = True
        self.enable_fake_refresh()
        self.app.next_refresh_at = 1000.0
        with patch.object(main.time, "monotonic", return_value=999.0):
            self.app.refresh_countdown()
        self.assertFalse(self.app.refresh_wake.is_set())
        with patch.object(main.time, "monotonic", return_value=1000.0):
            self.app.refresh_countdown()
        self.assertTrue(self.app.refresh_wake.is_set())
        self.assertEqual(self.app.next_refresh_at, 1300.0)
        self.app.stop_scheduler()
        self.assertFalse(self.app.refresh_enabled)
        self.assertTrue(self.app.refresh_stop.is_set())

    def test_all_fields_refresh_without_rerandomizing_saved_schedule(self) -> None:
        self.enable_fake_refresh()
        before = dict(self.app.state)
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(self.event())
        self.assertEqual(self.app.today_var.get(), "今日已签到")
        self.assertEqual(self.app.reward_var.get(), "$0.1000")
        self.assertEqual(self.app.streak_var.get(), "40")
        self.assertEqual(self.app.month_var.get(), "$0.1000")
        self.assertEqual(self.app.total_var.get(), "$2.0000")
        self.assertEqual(self.app.pending_balance_var.get(), "$0.0402")
        self.assertEqual(self.app.invited_users_var.get(), "37 人")
        self.assertEqual(self.app.next_var.get(), before["next_sign_time"])
        self.assertEqual(self.app.state, before)
        sign.assert_not_called()

    def test_server_unsigned_overrides_local_signed_and_calls_manual_command(self) -> None:
        self.enable_fake_refresh()
        self.assertEqual(self.app.today_var.get(), "待核验")
        def mark_signing():
            self.app.signing = True
        with patch.object(self.app, "manual_sign", side_effect=mark_signing) as sign:
            self.app.apply_refresh(self.event(False))
            self.app.apply_refresh(self.event(False))
        sign.assert_called_once_with()
        self.assertEqual(self.app.today_var.get(), "签到失败")

    def test_unknown_state_does_not_trigger_sign(self) -> None:
        self.enable_fake_refresh()
        event = self.event()
        event["result"]["checked"] = None
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(event)
        sign.assert_not_called()
        self.assertEqual(self.app.today_var.get(), "读取失败")

    def test_unsigned_refresh_respects_one_hour_sign_failure_backoff(self) -> None:
        self.enable_fake_refresh()
        self.app.auto_retry_at = main.now_bj() + timedelta(hours=1)
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(self.event(False))
            sign.assert_not_called()
            self.app.auto_retry_at = main.now_bj() - timedelta(seconds=1)
            self.app.apply_refresh(self.event(False))
        sign.assert_called_once_with()

    def test_old_versions_accounts_epochs_and_delayed_results_are_ignored(self) -> None:
        self.enable_fake_refresh()
        for field, value in (("version", 3), ("epoch", -1), ("account", "other-account"),
                             ("received_at", time.monotonic() - 61)):
            event = self.event(False)
            event[field] = value
            with self.subTest(field=field), patch.object(self.app, "manual_sign") as sign:
                self.app.apply_refresh(event)
                sign.assert_not_called()
                self.assertEqual(self.app.today_var.get(), "待核验")

    def test_global_stop_rejects_pending_unsigned_snapshot(self) -> None:
        self.enable_fake_refresh()
        event = self.event(False)
        self.app.immediate_stop()
        with patch.object(self.app, "manual_sign") as sign:
            self.app.apply_refresh(event)
        self.assertFalse(self.app.refresh_enabled)
        self.assertTrue(self.app.cancel_event.is_set())
        self.assertTrue(self.app.refresh_stop.is_set())
        sign.assert_not_called()

    def test_refresh_worker_waits_for_countdown_signal_and_stops_immediately(self) -> None:
        self.enable_fake_refresh()
        wake = Mock()
        def tick_then_stop():
            if wake.wait.call_count > 2:
                self.app.refresh_stop.set()
        wake.wait.side_effect = tick_then_stop
        session = Mock()
        session.credentials = ("test-user", "test-secret")
        snapshot = self.event()["result"]
        with patch.object(main, "ApiSession", return_value=session), \
             patch.object(main, "refresh_once", return_value=snapshot) as refresh:
            self.app.refresh_loop(4, self.app.refresh_stop, session.credentials, wake)
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(wake.wait.call_args_list, [unittest.mock.call()] * 3)
        session.close.assert_called_once_with()

    def test_stop_while_sign_waits_for_refresh_lock_never_submits(self) -> None:
        self.app.network_lock.acquire()
        with patch.object(main, "sign_once") as sign:
            try:
                self.assertTrue(self.app.launch_sign("手动"))
                self.app.immediate_stop()
                deadline = time.monotonic() + 2
                while self.app.signing and time.monotonic() < deadline:
                    self.root.update()
                    threading.Event().wait(0.01)
                self.assertFalse(self.app.signing)
            finally:
                self.app.network_lock.release()
            sign.assert_not_called()
        self.assertEqual(self.app.state["last_amount"], "$9.9999")

    def test_start_refresh_cannot_revive_cancelled_sign(self) -> None:
        self.app.signing = True
        self.app.cancel_event.set()
        with patch.object(main.threading, "Thread") as thread:
            self.app.start_refresh(("test-user", "test-secret"))
        thread.assert_not_called()
        self.assertTrue(self.app.cancel_event.is_set())
        self.assertFalse(self.app.refresh_enabled)

    def test_failed_auto_sign_is_not_retried_every_five_minutes(self) -> None:
        calls = []
        def transport(opener, path, method, payload, token, cancel):
            calls.append((path, method))
            if path == main.LOGIN_API:
                return {"success": True, "data": {"access_token": "test-token"}}
            if path == main.REFERRAL_API:
                return {"success": True, "data": {"aff_quota": 0, "aff_count": 37}}
            if method == "POST":
                return {"success": False, "code": "SERVER_BUSY", "message": "Try later"}
            return status_response(False)
        with patch.object(main, "request_json", side_effect=transport), \
             patch.object(main.urllib.request, "getproxies", return_value={}), \
             patch.object(main, "REFRESH_INTERVAL_SECONDS", 0.03):
            self.app.scheduler_enabled = True
            self.app.start_refresh(("test-user", "test-secret"))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                self.app.refresh_countdown()
                self.root.update()
                if (self.app.auto_retry_at is not None and not self.app.signing
                        and calls.count((main.CHECKIN_API, "GET")) >= 4):
                    break
                threading.Event().wait(0.01)
            self.app.stop_refresh(log=False)
            if self.app.refresh_thread:
                self.app.refresh_thread.join(timeout=1)
        self.assertEqual(calls.count((main.CHECKIN_API, "POST")), 2)
        self.assertGreater(self.app.auto_retry_at, main.now_bj() + timedelta(minutes=59))
        self.assertEqual(self.app.state["last_amount"], "$9.9999")
        self.assertFalse(self.app.signing)

    def test_background_refresh_to_auto_login_sign_and_repeat_without_duplicate(self) -> None:
        calls = []
        checked = False
        sign_count = 0
        def transport(opener, path, method, payload, token, cancel):
            nonlocal checked, sign_count
            calls.append((path, method, threading.get_ident()))
            if path == main.LOGIN_API:
                return {"success": True, "data": {"access_token": "test-token"}}
            if path == main.REFERRAL_API:
                return {"success": True, "data": {"aff_quota": 20088, "aff_count": 37}}
            if method == "POST":
                checked = True
                sign_count += 1
                return {"success": True, "message": "Check-in successful", "data": {"quota_awarded": 50000}}
            return status_response(checked)
        with patch.object(main, "request_json", side_effect=transport), \
             patch.object(main.urllib.request, "getproxies", return_value={}), \
             patch.object(main, "REFRESH_INTERVAL_SECONDS", 0.03):
            self.app.scheduler_enabled = True
            self.app.start_refresh(("test-user", "test-secret"))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                self.app.refresh_countdown()
                self.root.update()
                if (sign_count == 1 and not self.app.signing and self.app.reward_var.get() == "$0.1000"
                        and len([c for c in calls if c[:2] == (main.CHECKIN_API, "GET")]) >= 4):
                    break
                threading.Event().wait(0.01)
            self.app.stop_refresh(log=False)
            if self.app.refresh_thread:
                self.app.refresh_thread.join(timeout=1)
        self.assertEqual(sign_count, 1)
        self.assertEqual(self.app.today_var.get(), "今日已签到")
        self.assertEqual(self.app.reward_var.get(), "$0.1000")
        self.assertEqual(self.app.invited_users_var.get(), "37 人")
        self.assertTrue(all(ident != threading.get_ident() for _, _, ident in calls))
        self.assertEqual(sum(p == main.LOGIN_API for p, _, _ in calls), 2)
        self.assertGreater(main.parse_bj(self.app.state["next_sign_time"]).date(), main.now_bj().date())
        messages = [str(call.args[0]) % call.args[1:] for call in self.logger.info.call_args_list]
        self.assertIn("签到成功，当前签到金额：$0.1000", messages)
        self.assertFalse(any("服务器提示" in message or "原文：" in message for message in messages))


if __name__ == "__main__":
    unittest.main()
