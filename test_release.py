"""发布版本候选与失败不消费版本的离线回归测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build_release
import main
import release_smoke


class ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "release_version.json"
        for target, value in (("ROOT", self.root), ("STATE", self.state)):
            item = patch.object(build_release, target, value)
            item.start()
            self.addCleanup(item.stop)
        (self.root / "dist").mkdir()

    def test_new_history_starts_at_one_zero(self) -> None:
        self.assertEqual(build_release.current_tenths(), 9)

    def test_existing_history_is_discovered_without_overwriting(self) -> None:
        (self.root / "dist" / "RiverNexus自动签到1.0.exe").touch()
        (self.root / "dist" / "RiverNexus自动签到V1.9.exe").touch()
        self.assertEqual(build_release.current_tenths(), 19)
        self.assertFalse(self.state.exists())

    def test_authoritative_state_takes_precedence(self) -> None:
        self.state.write_text(json.dumps({"version_tenths": 19}), "utf-8")
        self.assertEqual(build_release.current_tenths(), 19)
        self.assertEqual(f"{20 // 10}.{20 % 10}", "2.0")

    def test_invalid_state_cannot_silently_reset_history(self) -> None:
        for value in (True, 1.1, "19", 3):
            with self.subTest(value=value):
                self.state.write_text(json.dumps({"version_tenths": value}), "utf-8")
                with self.assertRaises(ValueError):
                    build_release.current_tenths()

    def test_failed_gate_preserves_version_and_releases_lock(self) -> None:
        previous = '{"version_tenths": 10, "version": "V1.0"}'
        self.state.write_text(previous, "utf-8")
        with patch.object(build_release, "run", side_effect=RuntimeError("test gate failed")):
            with self.assertRaisesRegex(RuntimeError, "test gate failed"):
                build_release.main()
        self.assertEqual(self.state.read_text("utf-8"), previous)
        self.assertFalse((self.root / ".release.lock").exists())

    def test_existing_candidate_is_never_overwritten(self) -> None:
        self.state.write_text('{"version_tenths": 10}', "utf-8")
        artifact = self.root / "dist" / "RiverNexus自动签到V1.1.exe"
        artifact.write_bytes(b"previous failed artifact")
        with self.assertRaises(FileExistsError):
            build_release.main()
        self.assertEqual(artifact.read_bytes(), b"previous failed artifact")
        self.assertEqual(build_release.current_tenths(), 10)


class SmokeFailureTests(unittest.TestCase):
    """自检清理出错必须使发布门禁失败，而不是仍然报告success。"""
    def test_cleanup_error_fails_report(self) -> None:
        original_close = main.App.close
        first = True
        def fail_first_close(app):
            nonlocal first
            result = original_close(app)
            if first:
                first = False
                raise RuntimeError("synthetic cleanup failure")
            return result
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "smoke.json"
            with patch.object(main.App, "close", new=fail_first_close):
                result = release_smoke.run_runtime_smoke(main, report_path)
            report = json.loads(report_path.read_text("utf-8"))
            self.assertEqual(result, 1)
            self.assertFalse(report["success"])
            self.assertEqual(report["error_type"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
