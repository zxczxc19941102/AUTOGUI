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
            "countdown_var", "streak_var", "month_var", "total_var", "start_btn",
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

        self.sign.assert_called_once_with("test-user", "test-password", self.app.cancel_event, self.app.logger)
        self.app.start_scheduler_thread.assert_called_once()
        self.assertFalse(self.app.signing)
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.next_due))
        self.app.today_var.set.assert_called_with("已签到")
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
        self.assertEqual(self.app.state["next_sign_time"], main.fmt(self.due + timedelta(minutes=30)))

    def test_new_day_clears_previous_status_before_due(self) -> None:
        with patch.object(main, "now_bj", return_value=self.due - timedelta(milliseconds=200)):
            self.app.refresh_countdown()
        self.app.today_var.set.assert_called_once_with("未签到")
        self.app.reward_var.set.assert_called_once_with("—")
        self.app.countdown_var.set.assert_called_once_with("0天 00:00:01")
        self.sign.assert_not_called()


if __name__ == "__main__":
    unittest.main()
