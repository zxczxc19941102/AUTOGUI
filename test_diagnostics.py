"""验证 AppData 诊断、分阶段服务器反馈、脱敏和隐藏 Tk 日志入口；不访问网络。"""
from __future__ import annotations

import configparser
import io
import json
import logging
import os
import queue
import tempfile
import threading
import tkinter as tk
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import main


class DiagnosticTests(unittest.TestCase):
    """通过真实文件处理器验证错误可追踪，同时不泄漏登录数据。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="rivernexus_diagnostic_test_")
        self.base = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"APPDATA": str(self.base / "roaming")})
        env.start()
        self.addCleanup(env.stop)
        root_log = patch.object(main, "LOG_DIR", self.base / "normal")
        root_log.start()
        self.addCleanup(root_log.stop)
        self.events = queue.Queue()
        self.existing_logger = logging.getLogger("rivernexus")
        self.old_handlers = self.existing_logger.handlers[:]
        self.old_level = self.existing_logger.level
        self.old_propagate = self.existing_logger.propagate
        self.existing_logger.handlers = []
        self.logger = main.make_logger(self.events)
        self.context_token = main.DIAGNOSTIC_CONTEXT.set({
            "run_id": "test-run-001", "source": "timer", "secrets": ["test-user@example.com", "local-secret"]
        })
        self.cancel = threading.Event()

    def tearDown(self) -> None:
        main.DIAGNOSTIC_CONTEXT.reset(self.context_token)
        for handler in self.logger.handlers[:]:
            handler.close()
        self.logger.handlers = self.old_handlers
        self.logger.setLevel(self.old_level)
        self.logger.propagate = self.old_propagate

    def diagnostic_text(self) -> str:
        return "\n".join(path.read_text(encoding="utf-8") for path in main.error_log_dir().glob("error_*.log"))

    def gui_text(self) -> str:
        texts = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if event.get("type") == "log":
                texts.append(event["text"])
        return "\n".join(texts)

    def response(self, data, status=200, headers=None):
        """构造传输响应，不跳过真实 request_json 的解析与记录。"""
        response = Mock()
        response.status = status
        response.headers = headers or {"Content-Type": "application/json"}
        response.read.return_value = json.dumps(data).encode("utf-8") if not isinstance(data, bytes) else data
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        return opener

    def test_appdata_directory_not_executable_directory(self) -> None:
        expected = self.base / "roaming" / "RiverNexus" / "logs"
        self.assertEqual(main.error_log_dir(), expected)
        self.assertTrue(expected.is_dir())
        self.assertIn("诊断日志已启用", self.diagnostic_text())
        self.assertNotIn(str(expected), self.gui_text())

    def test_missing_appdata_has_windows_home_fallback(self) -> None:
        with patch.dict(os.environ, {"APPDATA": ""}), patch.object(Path, "home", return_value=self.base):
            self.assertEqual(main.error_log_dir(), self.base / "AppData" / "Roaming" / "RiverNexus" / "logs")

    def test_business_login_failure_keeps_http_200_code_message_and_run(self) -> None:
        opener = self.response({"success": False, "code": "INVALID_CREDENTIALS",
                                "message": "Username or password is incorrect"})
        result = main.request_attempt(opener, main.LOGIN_API, "POST", {"username": "test-user@example.com", "password": "local-secret"}, "", self.cancel, "直连")
        self.assertIs(result["success"], False)
        content = self.diagnostic_text()
        for value in ("登录", "直连", "test-run-001", "INVALID_CREDENTIALS", "Username or password is incorrect", '\"http_status\": 200'):
            self.assertIn(value, content)
        self.assertEqual(self.gui_text(), "")
        self.assertNotIn("local-secret", content)
        self.assertNotIn("test-user@example.com", content)

    def test_http_409_records_server_code_trace_headers_and_stage(self) -> None:
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            main.SITE_HOME + "api/user/login", 409, "Conflict",
            {"X-Request-ID": "request-123", "CF-Ray": "ray-abc", "Set-Cookie": "private-session"},
            io.BytesIO(json.dumps({"success": False, "code": "AUTH_SESSION_LIMIT", "message": "Conflict", "access_token": "server-secret"}).encode()),
        )
        with self.assertRaises(main.HttpStatusError):
            main.request_attempt(opener, main.LOGIN_API, "POST", {}, "", self.cancel, "直连")
        content = self.diagnostic_text()
        for value in ("AUTH_SESSION_LIMIT", "409", "request-123", "ray-abc", "登录", "直连"):
            self.assertIn(value, content)
        for secret in ("private-session", "server-secret"):
            self.assertNotIn(secret, content)
        self.assertEqual(self.gui_text(), "")

    def test_checkin_403_is_not_mislabelled_as_wrong_password(self) -> None:
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            main.SITE_HOME + "api/user/checkin", 403, "Forbidden", {},
            io.BytesIO(b'{"success":false,"code":"ACCESS_DENIED","message":"Forbidden"}'),
        )
        with self.assertRaises(main.SignError) as raised:
            main.request_attempt(opener, main.CHECKIN_API, "POST", {}, "private-token", self.cancel, "直连")
        content = self.diagnostic_text()
        self.assertIn("签到提交", content)
        self.assertIn("ACCESS_DENIED", content)
        self.assertNotIn("账号或密码错误", str(raised.exception))
        self.assertNotIn("private-token", content)

    def test_failed_direct_then_proxy_are_distinguishable_in_same_run(self) -> None:
        direct = Mock()
        direct.open.side_effect = urllib.error.URLError(TimeoutError("TLS handshake timed out"))
        proxy = self.response({"success": True})
        main.request_with_fallback(direct, proxy, main.LOGIN_API, "POST", {}, "", self.cancel, self.logger)
        content = self.diagnostic_text()
        for value in ("TLS handshake timed out", "直连", "系统代理", "test-run-001", '"http_status": null'):
            self.assertIn(value, content)
        self.assertIn("未收到完整服务器响应", content)
        self.assertIn("Traceback", content)
        self.assertNotIn("Traceback", self.gui_text())

    def test_response_body_timeout_keeps_received_http_status_and_request_id(self) -> None:
        opener = self.response({}, headers={"X-Request-ID": "partial-response-123"})
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = TimeoutError("response read timed out")
        with self.assertRaises(main.NetworkError):
            main.request_attempt(opener, main.CHECKIN_API, "POST", {}, "", self.cancel, "直连")
        content = self.diagnostic_text()
        self.assertIn('"http_status": 200', content)
        self.assertIn("partial-response-123", content)
        self.assertIn("response read timed out", content)
        self.assertIn("签到提交", content)

    def test_non_json_response_logs_visible_summary_not_html_source(self) -> None:
        opener = self.response(b'<html><script>private-script</script><h1>Cloudflare challenge</h1><p>Request blocked</p></html>', headers={"Content-Type": "text/html", "CF-Ray": "ray-block"})
        with self.assertRaises(main.SignError) as raised:
            main.request_attempt(opener, main.LOGIN_API, "POST", {}, "", self.cancel, "直连")
        content = self.diagnostic_text()
        self.assertIn("Cloudflare challenge", content)
        self.assertIn("Request blocked", content)
        self.assertIn("ray-block", content)
        self.assertNotIn("private-script", content)
        self.assertNotIn("<html>", content)
        self.assertNotIn("Cloudflare challenge", str(raised.exception))

    def test_sensitive_echoes_are_redacted_in_details_and_stack(self) -> None:
        opener = self.response({"success": False, "message": 'local-secret test-user@example.com Bearer private-token password="another-secret" https://proxyuser:proxypass@127.0.0.1:10808',
                                "error": {"code": "BAD_AUTH", "message": "access_token=echo-token"}})
        main.request_attempt(opener, main.LOGIN_API, "POST", {"username": "test-user@example.com", "password": "local-secret"}, "private-token", self.cancel, "直连")
        try:
            raise ValueError("local-secret test-user@example.com Bearer private-token")
        except ValueError:
            self.logger.exception("Unexpected local-secret error")
        content = self.diagnostic_text()
        for secret in ("local-secret", "test-user@example.com", "private-token", "another-secret", "proxypass", "echo-token"):
            self.assertNotIn(secret, content)
        self.assertIn("BAD_AUTH", content)
        self.assertIn("ValueError", content)
        self.assertNotIn("Traceback", self.gui_text())

    def test_json_escaped_password_is_redacted(self) -> None:
        secret = 'quote"pass\\word'
        context = main.DIAGNOSTIC_CONTEXT.get()
        context["secrets"].append(secret)
        main.diagnostic_event("模拟服务器回显", error=secret)
        content = self.diagnostic_text()
        self.assertNotIn(secret, content)
        self.assertNotIn(json.dumps(secret)[1:-1], content)

    def test_successful_login_does_not_dump_tokens_or_user_data(self) -> None:
        opener = self.response({"success": True, "data": {"access_token": "never-log-token", "user": {"email": "private-person@example.com"}}})
        main.request_attempt(opener, main.LOGIN_API, "POST", {}, "", self.cancel, "直连")
        self.assertNotIn("never-log-token", self.diagnostic_text())
        self.assertNotIn("private-person", self.diagnostic_text())

    def test_daily_rotation_uses_beijing(self) -> None:
        day = datetime(2026, 12, 1, 23, 59, 59, tzinfo=main.BJ)
        for current in (day, day + timedelta(seconds=1)):
            with patch.object(main, "now_bj", return_value=current):
                self.logger.error("按北京日期滚动")
        self.assertTrue((main.error_log_dir() / "error_20261201.log").exists())
        self.assertTrue((main.error_log_dir() / "error_20261202.log").exists())

    def test_broken_diagnostic_directory_reports_once_without_crash_or_popup(self) -> None:
        handler = main.DailyFileHandler(self.base / "broken", "error", self.events)
        handler.setFormatter(main.SafeFormatter(diagnostic=True))
        record = self.logger.makeRecord("rivernexus", logging.ERROR, "test", 1, "Failure", (), None)
        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            handler.emit(record)
            handler.emit(record)
        handler.close()
        content = self.gui_text()
        self.assertEqual(content.count("错误日志保存失败"), 1)

    def test_real_failed_worker_persists_stage_and_retries_one_hour(self) -> None:
        app = main.App.__new__(main.App)
        app.events, app.logger = self.events, self.logger
        app.cancel_event, app.guard = self.cancel, threading.RLock()
        app.network_lock = threading.Lock()
        app.state = dict(main.EMPTY_STATE)
        failed = self.response({"success": False, "code": "INVALID_CREDENTIALS", "message": "Credentials rejected"})
        with patch.object(main.urllib.request, "build_opener", return_value=failed), \
             patch.object(main.urllib.request, "getproxies", return_value={}), \
             patch.object(main, "write_state"):
            before = main.now_bj()
            app.sign_worker("test-user@example.com", "local-secret", "timer", 7)
            after = main.now_bj()
        content = self.diagnostic_text()
        self.assertIn("登录", content)
        self.assertIn("INVALID_CREDENTIALS", content)
        self.assertIn("Credentials rejected", content)
        self.assertIn("签到任务失败", content)
        self.assertIn("Traceback", content)
        self.assertNotIn("local-secret", content)
        retry = main.parse_bj(app.state["next_sign_time"])
        self.assertGreaterEqual(retry, (before + main.RETRY_INTERVAL).replace(microsecond=0))
        self.assertLessEqual(retry, after + main.RETRY_INTERVAL)
        self.assertEqual(app.state["last_sign_date"], "")
        self.assertNotIn("Traceback", self.gui_text())


class DiagnosticGuiTests(unittest.TestCase):
    """隐藏真实 Tk 窗口，验证链接文案、绑定和打开目录逻辑。"""

    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        config = configparser.ConfigParser()
        config.read_string(main.CONFIG_TEMPLATE)
        self.logger = Mock(spec=logging.Logger)
        for patcher in (patch.object(main, "load_config", return_value=config),
                        patch.object(main, "read_state", return_value=dict(main.EMPTY_STATE)),
                        patch.object(main, "make_logger", return_value=self.logger)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = main.App(self.root)

    def tearDown(self) -> None:
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()

    def test_link_text_and_mouse_keyboard_bindings(self) -> None:
        self.assertEqual(self.app.error_log_link.cget("text"), "错误日志点我查看")
        for event in ("<Button-1>", "<Return>", "<space>"):
            self.assertTrue(self.app.error_log_link.bind(event))
        self.assertEqual(self.root.state(), "withdrawn")

    def test_link_opens_only_appdata_logs_no_browser_or_popup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "RiverNexus" / "logs"
            with patch.object(main, "error_log_dir", return_value=target), patch.object(main.os, "startfile") as start:
                self.app.open_error_log_directory()
            self.assertTrue(target.is_dir())
            start.assert_called_once_with(str(target))

    def test_open_failure_only_logs_error(self) -> None:
        with patch.object(main, "error_log_dir", return_value=Path("unused")), \
             patch.object(Path, "mkdir"), \
             patch.object(main.os, "startfile", side_effect=OSError("Explorer unavailable")):
            self.app.open_error_log_directory()
        self.logger.error.assert_called_once()


if __name__ == "__main__":
    unittest.main()
