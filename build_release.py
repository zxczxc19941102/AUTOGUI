"""RiverNexus 成功后才递增版本的独立 EXE 发布入口。"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "release_version.json"
FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def run(command: list[str], *, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    """隐藏启动子进程并在首个失败门禁终止发布，输出不包含用户配置。"""
    result = subprocess.run(command, cwd=ROOT, text=True, encoding="utf-8", errors="replace",
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                            creationflags=FLAGS, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if result.returncode:
        raise RuntimeError(f"门禁失败：{command[1:3]}\n{result.stdout[-12000:]}")
    return result


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    """先写临时文件并 fsync，再原子替换发布元数据。"""
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def current_tenths() -> int:
    """优先读取权威状态；首次接管时从现有编号产物发现历史版本。"""
    if STATE.exists():
        value = json.loads(STATE.read_text("utf-8"))["version_tenths"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 10:
            raise ValueError("发布版本状态无效")
        return value
    historical = []
    for path in (ROOT / "dist").glob("RiverNexus自动签到*.exe"):
        match = re.fullmatch(r"RiverNexus自动签到(?:V)?(\d+)\.(\d)\.exe", path.name)
        if match:
            historical.append(int(match[1]) * 10 + int(match[2]))
    return max(historical, default=9)


def verify_archive(executable: Path) -> dict[str, Any]:
    """验证 Windows GUI 子系统及冻结归档不包含本地凭据、状态或日志。"""
    from PyInstaller.archive.readers import CArchiveReader
    raw = executable.read_bytes()
    offset = struct.unpack_from("<I", raw, 0x3C)[0]
    if raw[offset:offset + 4] != b"PE\x00\x00":
        raise ValueError("不是有效 PE 文件")
    machine = struct.unpack_from("<H", raw, offset + 4)[0]
    subsystem = struct.unpack_from("<H", raw, offset + 24 + 68)[0]
    if subsystem != 2 or machine != 0x8664:
        raise ValueError("必须是 x64 无黑窗 GUI 程序")
    archive = CArchiveReader(str(executable))
    names = list(archive.toc)
    forbidden = {"config.ini", "state.json", "release_version.json"}
    for name in names:
        parts = name.replace("\\", "/").lower().split("/")
        if any(part in forbidden or part in {"logs", "browser_data", "screenshots"} for part in parts):
            raise ValueError(f"冻结归档包含私有运行数据：{name}")
    return {"pe_subsystem": subsystem, "architecture": "x64", "archive_entries": len(names),
            "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}


def verify_version(executable: Path, tenths: int) -> str:
    """读取冻结 EXE 的 Win32 版本资源，拒绝文件名与实际版本不一致。"""
    version = ctypes.WinDLL("version", use_last_error=True)
    size = version.GetFileVersionInfoSizeW(str(executable), None)
    if not size:
        raise OSError("EXE 缺少版本资源")
    buffer = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(executable), 0, size, buffer):
        raise OSError("读取 EXE 版本资源失败")
    pointer = ctypes.c_void_p()
    length = ctypes.c_uint()
    if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
        raise OSError("读取固定版本信息失败")
    fixed = (ctypes.c_uint32 * 13).from_address(pointer.value)
    expected = ((tenths // 10) << 16) | tenths % 10
    if fixed[0] != 0xFEEF04BD or fixed[2] != expected or fixed[3] != 0:
        raise ValueError("EXE 文件版本不匹配")
    return f"{tenths // 10}.{tenths % 10}.0.0"


def main() -> None:
    """测试、构建、冻结冒烟全部成功之后，才登记下一版本。"""
    # 防止两个发布进程争用同一候选版本，锁文件只在本次运行期间持有。
    lock = ROOT / ".release.lock"
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        previous = current_tenths()
        candidate = max(10, previous + 1)
        version = f"{candidate // 10}.{candidate % 10}"
        name = f"RiverNexus自动签到V{version}"
        executable = ROOT / "dist" / f"{name}.exe"
        report_path = ROOT / "dist" / f"{name}.release.json"
        if executable.exists() or report_path.exists():
            raise FileExistsError("候选产物已存在，禁止覆盖；请核查上次发布结果")
        tests = run([sys.executable, "-m", "unittest", "-q"])
        work = ROOT / f"build_release_{version.replace('.', '_')}"
        work.mkdir(exist_ok=True)
        resource = work / "version_info.txt"
        resource.write_text(f'''VSVersionInfo(
  ffi=FixedFileInfo(filevers=({candidate // 10}, {candidate % 10}, 0, 0), prodvers=({candidate // 10}, {candidate % 10}, 0, 0),
                   mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('080404B0', [StringStruct('FileDescription', 'RiverNexus 自动签到工具'),
    StringStruct('FileVersion', '{version}.0.0'), StringStruct('ProductVersion', '{version}.0.0'),
    StringStruct('ProductName', 'RiverNexus'), StringStruct('OriginalFilename', '{name}.exe')])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])])''', encoding="utf-8")
        run([sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile", "--windowed", "--noupx",
             "--name", name, "--distpath", str(ROOT / "dist"), "--workpath", str(work / "work"),
             "--specpath", str(work), "--version-file", str(resource), str(ROOT / "main.py")], timeout=240)
        verification = verify_archive(executable)
        verification["file_version"] = verify_version(executable, candidate)
        # 在隔离临时目录中启动冻结产物，不读取 dist 中已有的账号配置。
        with tempfile.TemporaryDirectory(prefix="rivernexus_frozen_smoke_") as directory:
            output = Path(directory) / "smoke.json"
            run([str(executable), "--self-test", str(output)], timeout=30)
            smoke = json.loads(output.read_text("utf-8"))
            if smoke.get("success") is not True:
                raise RuntimeError(f"冻结冒烟失败：{smoke}")
        report = {"version": f"V{version}", "version_tenths": candidate,
                  "previous_version": None if previous < 10 else f"V{previous // 10}.{previous % 10}",
                  "artifact": executable.name, "built_at_utc": datetime.now(timezone.utc).isoformat(),
                  "verification": verification, "tests": tests.stdout.strip(), "frozen_smoke": smoke,
                  "signing": "unsigned", "upx": "disabled", "real_server_checkin_tested": False}
        atomic_json(report_path, report)
        # 权威状态是最后一个提交动作；失败/取消不消费候选版本。
        atomic_json(STATE, {"version_tenths": candidate, "version": f"V{version}",
                            "artifact": str(executable.relative_to(ROOT)), "sha256": verification["sha256"],
                            "report": str(report_path.relative_to(ROOT))})
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        os.close(fd)
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
