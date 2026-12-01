"""冻结程序专用离线冒烟入口；隔离配置、日志和会话，不访问网络。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any


def run_runtime_smoke(module: Any, report_path: Path) -> int:
    """隐藏运行真实 GUI、倒计时分发与签到线程，生成不含凭据的机器报告。"""
    report: dict[str, Any] = {"success": False, "network": "offline simulated transport", "hidden": True}
    root = app = None
    originals = {name: getattr(module, name) for name in ("ROOT", "CONFIG_PATH", "STATE_PATH", "LOG_DIR", "request_json")}
    appdata = os.environ.get("APPDATA")
    try:
        with tempfile.TemporaryDirectory(prefix="rivernexus_release_smoke_") as directory:
            base = Path(directory)
            module.ROOT, module.CONFIG_PATH = base, base / "config.ini"
            module.STATE_PATH, module.LOG_DIR = base / "state.json", base / "logs"
            os.environ["APPDATA"] = str(base / "roaming")
            module.ensure_files()
            root = module.Tk()
            root.withdraw()
            app = module.App(root)
            if hasattr(app, "refresh_btn"):
                raise AssertionError("Unexpected refresh button")
            if str(app.stop_btn.cget("state")) != "disabled":
                raise AssertionError("Stop button must initially be disabled")
            calls: list[tuple[str, str, str]] = []
            def transport(opener: Any, path: str, method: str, payload: Any,
                          token: str, cancel: threading.Event) -> dict[str, Any]:
                calls.append((module.API_ORIGIN.get(), path, method))
                if path == module.LOGIN_API:
                    return {"success": True, "data": {"access_token": "offline-smoke-token"}}
                if path == module.REFERRAL_API:
                    return {"success": True, "data": {"aff_quota": 0, "aff_count": 3}}
                if method == "POST":
                    return {"success": True, "message": "Check-in successful", "data": {"quota_awarded": 20088}}
                return {"success": True, "data": {"stats": {"checked_in_today": True,
                        "total_checkins": 3, "total_quota": 60000, "checkin_count": 3,
                        "records": [{"checkin_date": module.now_bj().date().isoformat(), "quota_awarded": 20088}]}}}
            module.request_json = transport
            app.username.set("offline-smoke-user")
            app.password.set("offline-smoke-password")
            app.state["next_sign_time"] = module.fmt(module.now_bj() + timedelta(seconds=1))
            app.start_scheduler()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if app.today_var.get() == "今日已签到" and not app.signing:
                    break
                threading.Event().wait(0.02)
            target = module.parse_bj(app.state["next_sign_time"])
            if app.today_var.get() != "今日已签到" or app.reward_var.get() != "$0.0402":
                raise AssertionError("Scheduled sign did not update GUI")
            if str(app.today_label.cget("foreground")) != "":
                raise AssertionError("Successful check-in must restore default text color")
            if not target or target.date() != (module.now_bj() + timedelta(days=1)).date() or target.hour >= 12:
                raise AssertionError("Next-day random schedule is invalid")
            if sum(path == module.CHECKIN_API and method == "POST" for _, path, method in calls) != 1:
                raise AssertionError("Expected exactly one sign submission")
            if not app.scheduler_enabled or not app.refresh_enabled:
                raise AssertionError("Schedule did not rearm")
            app.stop_scheduler()
            if app.refresh_enabled or str(app.start_btn.cget("state")) != "normal":
                raise AssertionError("Stopping scheduler did not stop refresh")
            report.update(success=True, scheduled_post_count=1, reward="$0.0402",
                          next_day_window="00:00:00-11:59:59 Asia/Shanghai", refresh_button=False,
                          isolated_runtime_files=True, today_status="今日已签到", today_color="theme-default")
            app.close()
            root = app = None
            module.request_json = originals["request_json"]
    except Exception as exc:
        report["success"] = False
        report["error_type"] = type(exc).__name__
        report["error"] = str(exc)
    finally:
        try:
            if app is not None:
                app.close()
            elif root is not None:
                root.destroy()
        except Exception as exc:
            report["success"] = False
            report["cleanup_error_type"] = type(exc).__name__
            report["cleanup_error"] = str(exc)
        for name, value in originals.items():
            setattr(module, name, value)
        if appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = appdata
        logging.shutdown()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["success"] else 1
