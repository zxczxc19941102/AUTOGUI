"""离线验证定时到期、手动接管、跨日和停止，不访问签到网站。"""
from __future__ import annotations

import configparser
import queue
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import main


class SchedulerTests(unittest.TestCase):
    """使用真实调度和签到分发逻辑，仅替换时钟、界面和网络。"""

    def patch_context(self, patcher):
        """启动测试替换，并在用例退出时恢复原对象。"""
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self) -> None:
        self.due = datetime(2026, 11, 24, 5, 7, 46, tzinfo=main.BJ)
        self.app = app = main.App.__new__(main.App)
        app.events = queue.Queue()
        app.guard = threading.RLock()
        app.network_lock = threading.Lock()
        app.refresh_enabled = False
        app.refresh_version = app.sign_epoch = 0
        app.refresh_stop = threading.Event()
        app.auto_retry_at = None
        app.stop_event = threading.Event()
        app.cancel_event = threading.Event()
        app.closing = app.signing = False
        app.scheduler_enabled = True
        app.schedule_version = 7
        app.displayed_day = self.due.date() - timedelta(days=1)
        app.config = configparser.ConfigParser()
        app.state = {
            **main.EMPTY_STATE,
            "last_sign_date": app.displayed_day.isoformat(),
            "next_sign_time": main.fmt(self.due),
        }
        for attr in (
            "root", "logger", "today_var", "reward_var", "status_var", "next_var",
            "countdown_var", "streak_var", "month_var", "total_var", "pending_balance_var", "invited_users_var", "start_btn",
            "stop_btn", "random_btn", "sign_btn", "cancel_btn",
        ):
            setattr(app, attr, Mock())
        app.save_credentials = Mock(return_value=("test-user", "test-password"))
        app.start_scheduler_thread = Mock()
        self.result = {
            "already": False, "reward": "$0.0402", "message": "签到成功",
            "stats": {"streak": "31", "month": "$2.48", "total": "$3.44"},
        }
        self.next_due = self.due + timedelta(days=1)
        self.patch_context(patch.object(main, "write_state"))
        self.patch_context(patch.object(main, "now_bj", return_value=self.due))
        self.patch_context(patch.object(main, "random_next_day", return_value=self.next_due))
        self.sign = self.patch_context(patch.object(main, "sign_once", return_value=self.result))

        # 同步执行目标函数，使测试不依赖操作系统的线程调度速度；事件仍通过队列消费。
        def start_worker(*, target, args, **kwargs):
            return Mock(start=lambda: target(*args))

        self.patch_context(patch.object(main.threading, "Thread", side_effect=start_worker))

    def test_due_reaches_shared_worker_and_rearms_next_day(self) -> None:
        self.app.scheduler_loop(7)
        self.sign.assert_not_called()
        self.app.consume_events()

        self.sign.assert_called_once_with("test-user", "test-password", self.app.cancel_event, self.app.logger, events=self.app.events)
        self.app.start_scheduler_thread.assert_called_once()
        self.assertFalse(self.app.signing)
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.next_due))
        self.app.today_var.set.assert_called_with("今日已签到")
        self.app.streak_var.set.assert_called_with("31")
        self.app.month_var.set.assert_called_with("$2.48")

    def test_manual_takeover_runs_once_and_restarts_schedule(self) -> None:
        self.app.scheduler_loop(7)  # 旧到期事件已经在队列中。
        self.app.manual_sign()
        self.app.consume_events()

        self.assertEqual(self.app.schedule_version, 8)
        self.app.save_credentials.assert_called_once()
        self.sign.assert_called_once()
        self.app.start_scheduler_thread.assert_called_once()
        self.app.next_var.set.assert_called_once_with(main.fmt(self.next_due))

    def test_overdue_plan_runs_even_when_local_state_says_signed_today(self) -> None:
        self.app.state["last_sign_date"] = self.due.date().isoformat()
        self.app.state["next_sign_time"] = main.fmt(self.due - timedelta(minutes=2))

        with patch.object(main, "random_today") as randomize, patch.object(main, "random_next_day") as next_day:
            self.app.scheduler_loop(7)
            randomize.assert_not_called()
            next_day.assert_not_called()
        self.app.consume_events()

        self.sign.assert_called_once_with("test-user", "test-password", self.app.cancel_event, self.app.logger, events=self.app.events)
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.next_due))

    def test_future_saved_plan_is_kept_even_when_local_state_says_signed_today(self) -> None:
        later = self.due + timedelta(hours=1)
        self.app.state["last_sign_date"] = self.due.date().isoformat()
        self.app.state["next_sign_time"] = main.fmt(later)
        self.app.stop_event.wait = lambda _timeout: (self.app.stop_event.set() or True)

        self.app.scheduler_loop(7)

        self.assertEqual(self.app.state["next_sign_time"], main.fmt(later))
        self.assertEqual(self.app.events.get_nowait(), {
            "type": "schedule", "next": main.fmt(later), "version": 7,
        })
        self.sign.assert_not_called()

    def test_expired_plan_is_not_replaced_by_random_time(self) -> None:
        self.app.state["next_sign_time"] = main.fmt(self.due - timedelta(hours=1))
        with patch.object(main, "random_today") as randomize:
            self.app.scheduler_loop(7)
        randomize.assert_not_called()
        self.app.consume_events()
        self.sign.assert_called_once()

    def test_stop_rejects_queued_due_without_changing_status(self) -> None:
        self.app.scheduler_loop(7)
        self.app.stop_scheduler()
        self.app.consume_events()

        self.sign.assert_not_called()
        self.app.start_scheduler_thread.assert_not_called()
        self.app.status_var.set.assert_called_once_with("已停止")

    def test_unlaunchable_due_stops_scheduler_with_explicit_status(self) -> None:
        self.app.save_credentials.side_effect = main.SignError("请填写账号和密码")
        self.app.scheduler_loop(7)
        self.app.consume_events()

        self.sign.assert_not_called()
        self.assertFalse(self.app.scheduler_enabled)
        self.app.status_var.set.assert_called_with("签到未启动，定时已停止")
        self.app.logger.error.assert_called_once()

    def test_timer_failure_rearms_retry(self) -> None:
        self.sign.side_effect = main.NetworkError("offline")
        self.app.scheduler_loop(7)
        self.app.consume_events()

        self.app.status_var.set.assert_called_with("等待重试")
        self.app.start_scheduler_thread.assert_called_once()
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.due + timedelta(hours=1)))

    def test_login_failure_keeps_scheduler_and_retries_in_one_hour(self) -> None:
        self.sign.side_effect = main.SignError("账号或密码错误/登录失败（HTTP 200）：invalid credentials")
        self.app.config.add_section("settings")
        self.app.config.set("settings", "retry_interval_minutes", "30")
        self.app.scheduler_loop(7)
        self.app.consume_events()

        self.assertTrue(self.app.scheduler_enabled)
        self.assertFalse(self.app.stop_event.is_set())
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.due + timedelta(hours=1)))
        self.assertEqual(self.app.state["last_sign_date"], self.app.displayed_day.isoformat())
        self.app.start_scheduler_thread.assert_called_once()
        self.app.start_btn.configure.assert_called_with(state="disabled")
        self.app.stop_btn.configure.assert_called_with(state="normal")
        self.app.status_var.set.assert_called_with("等待重试")

    def test_failures_continue_hourly_until_success_then_resume_next_day(self) -> None:
        self.sign.side_effect = [
            main.NetworkError("network offline"),
            main.SignError("账号或密码错误/登录失败（HTTP 200）：invalid credentials"),
            self.result,
        ]
        previous_date = self.app.state["last_sign_date"]
        for index in range(3):
            current = self.due + timedelta(hours=index)
            with patch.object(main, "now_bj", return_value=current):
                self.app.scheduler_loop(7)
                self.app.consume_events()
            if index < 2:
                self.assertEqual(self.app.state["last_sign_date"], previous_date)
                self.assertEqual(self.app.state["next_sign_time"], main.fmt(current + timedelta(hours=1)))
            else:
                self.assertEqual(self.app.state["last_sign_date"], current.date().isoformat())
                self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.next_due))
            self.assertTrue(self.app.scheduler_enabled)
        self.assertEqual(self.sign.call_count, 3)
        self.assertEqual(self.app.start_scheduler_thread.call_count, 3)
        self.app.today_var.set.assert_called_with("今日已签到")

    def test_cancelled_round_does_not_write_success_or_rearm(self) -> None:
        before = dict(self.app.state)

        def cancel_request(*_args, **_kwargs):
            self.app.cancel_event.set()
            raise main.SignError("操作已停止")

        self.sign.side_effect = cancel_request
        self.app.scheduler_loop(7)
        self.app.consume_events()

        self.assertEqual(self.app.state, before)
        self.app.start_scheduler_thread.assert_not_called()
        self.app.status_var.set.assert_called_with("已停止")
        self.assertFalse(self.app.signing)

    def test_stop_during_failed_round_prevents_scheduler_restart(self) -> None:
        def fail_after_stop(*_args, **_kwargs):
            self.app.stop_scheduler()
            raise main.NetworkError("offline")

        self.sign.side_effect = fail_after_stop
        self.app.scheduler_loop(7)
        self.app.consume_events()

        self.assertFalse(self.app.scheduler_enabled)
        self.app.start_scheduler_thread.assert_not_called()
        self.app.start_btn.configure.assert_called_with(state="normal")
        self.app.stop_btn.configure.assert_called_with(state="disabled")

    def test_referral_event_is_applied_by_main_event_consumer(self) -> None:
        self.app.events.put({"type": "pending_balance", "value": "$1.2346"})
        self.app.consume_events()
        self.app.pending_balance_var.set.assert_called_once_with("$1.2346")
        self.sign.assert_not_called()

    def test_cancelled_referral_event_cannot_replace_display(self) -> None:
        self.app.cancel_event.set()
        self.app.events.put({"type": "pending_balance", "value": "$1.2346"})
        self.app.consume_events()
        self.app.pending_balance_var.set.assert_not_called()

    def test_new_day_clears_previous_status_before_due(self) -> None:
        with patch.object(main, "now_bj", return_value=self.due - timedelta(milliseconds=200)):
            self.app.refresh_countdown()
        self.app.today_var.set.assert_called_once_with("未签到")
        self.app.reward_var.set.assert_called_once_with("—")
        self.app.countdown_var.set.assert_called_once_with("0天 00:00:01")
        self.sign.assert_not_called()


class RandomWindowTests(unittest.TestCase):
    """随机时间必须落在次日北京时间的半开区间内。"""

    def test_next_day_window_includes_midnight_and_excludes_noon(self) -> None:
        base = datetime(2026, 11, 30, 23, 59, 59, tzinfo=main.BJ)
        for seconds in (0, 43199):
            with self.subTest(seconds=seconds), patch.object(main.random, "randint", return_value=seconds) as rng:
                target = main.random_next_day(base)
                rng.assert_called_once_with(0, 43199)
                self.assertEqual(target.date().isoformat(), "2026-12-01")
                self.assertEqual(target.hour * 3600 + target.minute * 60 + target.second, seconds)
                self.assertEqual(target.tzinfo, main.BJ)

    def test_next_day_uses_beijing_not_input_timezone(self) -> None:
        from datetime import timezone

        # UTC 16 点已经是北京时间次日零点，不能按 UTC 日期排错一天。
        base = datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc)
        with patch.object(main.random, "randint", return_value=0):
            self.assertEqual(main.fmt(main.random_next_day(base)), "2026-11-28 00:00:00")


if __name__ == "__main__":
    unittest.main()
