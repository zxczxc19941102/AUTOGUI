# -*- coding: utf-8 -*-
"""RiverNexus 自动签到：Tkinter GUI、北京时间随机定时及标准库 HTTP API。"""
from __future__ import annotations

import configparser
import copy
import html
from contextvars import ContextVar
import http.cookiejar
import http.client
import json
import logging
import math
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import uuid
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tkinter import END, Menu, StringVar, Tk, TclError
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_TITLE = "RiverNexus 自动签到工具"
SITE_HOME = "https://rivernexus.vip/"
FALLBACK_HOME = "https://www.rivernexus.vip/"
API_ORIGIN: ContextVar[str] = ContextVar("rivernexus_origin", default=SITE_HOME)
WELFARE_URL = "https://rivernexus.vip/welfare"
LOGIN_API = "/api/user/login"
CHECKIN_API = "/api/user/checkin"
REFERRAL_API = "/api/user/self"
API_TIMEOUT_SECONDS = 8
RETRY_INTERVAL = timedelta(hours=1)
REFRESH_INTERVAL_SECONDS = 300
MAX_GUI_LOG_LINES = 3000
QUOTA_UNITS_PER_USD = Decimal("500000")
USD_QUANTUM = Decimal("0.0001")
try:
    BJ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    BJ = timezone(timedelta(hours=8), name="Asia/Shanghai")

ROOT = Path(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)))
CONFIG_PATH = ROOT / "config.ini"
STATE_PATH = ROOT / "state.json"
LOG_DIR = ROOT / "logs"
EMPTY_STATE = {"last_sign_date": "", "last_sign_time": "", "last_amount": "", "next_sign_time": ""}
CONFIG_TEMPLATE = """[account]\nusername =\npassword =\n\n[settings]\nretry_interval_minutes = 60\n"""
DIAGNOSTIC_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar("rivernexus_diagnostic", default=None)


def error_log_dir() -> Path:
    """按当前运行账户解析漫游 AppData，不依赖 EXE 所在目录可写。"""
    appdata = os.environ.get("APPDATA")
    return (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / "RiverNexus" / "logs"


def redact_sensitive(text: str, secrets: tuple[str, ...] = ()) -> str:
    """脱敏凭据、Cookie、Bearer、邮箱与代理口令；不删除服务器错误码。"""
    context = DIAGNOSTIC_CONTEXT.get() or {}
    known = set(context.get("secrets", ())) | set(secrets)
    variants = set()
    for value in known:
        if value:
            value = str(value)
            variants.update((value, json.dumps(value, ensure_ascii=False)[1:-1], html.escape(value)))
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, "[已脱敏]")
    text = re.sub(r"(?i)Bearer\s+[^\s\"'<>;,]+", "Bearer [已脱敏]", text)
    text = re.sub(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[已脱敏]@", text)
    # JSON 或 key=value 文本中的常见敏感字段；Cookie 行整体隐藏。
    text = re.sub(r"(?im)((?:set-cookie|cookie|authorization)\s*[:=]\s*)[^\r\n]+", r"\1[已脱敏]", text)
    text = re.sub(
        r"(?i)([\"']?(?:password|passwd|access_token|refresh_token|token|api_key|session_id|sid)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)",
        r"\1[已脱敏]", text,
    )
    text = re.sub(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[邮箱已脱敏]", text)
    return text


def request_stage(path: str, method: str) -> str:
    """用实际请求区分登录、返佣查询、签到提交和统计刷新。"""
    if path == LOGIN_API:
        return "登录"
    if path == REFERRAL_API:
        return "邀请返佣查询"
    if path == CHECKIN_API:
        return "签到提交" if method == "POST" else "签到统计刷新"
    return "接口请求"


def diagnostic_event(event: str, *, level: int = logging.DEBUG,
                     exc_info: bool = False, secrets: tuple[str, ...] = (), **details: Any) -> None:
    """写入文件专用诊断事件，不把服务器详情或异常栈塞进 GUI。"""
    context = DIAGNOSTIC_CONTEXT.get() or {}
    logger = logging.getLogger("rivernexus")
    if not logger.handlers:
        return
    logger.log(
        level, event, exc_info=exc_info,
        extra={"diagnostic_only": True, "diagnostic_details": details,
               "diagnostic_context": {k: v for k, v in context.items() if k != "secrets"},
               "diagnostic_secrets": tuple(context.get("secrets", ())) + secrets},
    )


def server_error_details(data: dict[str, Any]) -> dict[str, Any]:
    """只保留错误描述与错误代码，绝不保存完整用户数据或登录响应。"""
    allowed = ("success", "code", "error_code", "message", "msg", "error", "detail", "errors", "type", "status", "status_code", "reason", "request_id", "trace_id")

    def select(value: Any, depth: int = 0) -> Any:
        if depth > 5:
            return "[嵌套过深，已截断]"
        if isinstance(value, dict):
            return {key: select(value[key], depth + 1) for key in allowed if key in value}
        if isinstance(value, list):
            return [select(item, depth + 1) for item in value[:20]]
        return str(value)[:4000] if isinstance(value, str) else value

    result = select(data)
    nested = data.get("data")
    if isinstance(nested, dict):
        safe_nested = select(nested)
        if safe_nested:
            result["data_error"] = safe_nested
    return result


def response_metadata(headers: Any) -> dict[str, str]:
    """仅采集排障响应头，不记录 Cookie、认证头或其他用户信息。"""
    if not headers:
        return {}
    return {key: str(headers.get(key))[:500] for key in
            ("Content-Type", "Server", "CF-Ray", "X-Request-ID", "X-Trace-ID", "Retry-After")
            if isinstance(headers.get(key), str)}


def non_json_summary(text: str) -> str:
    """非 JSON 响应只取可见摘要，不保存网页脚本和整页源代码。"""
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()[:1000]



def now_bj() -> datetime:
    """返回北京时间当前时刻，不读取系统本地时区。"""
    return datetime.now(BJ)


def fmt(value: datetime | None) -> str:
    """格式化北京时间，精确到秒。"""
    return value.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S") if value else ""


def parse_bj(value: str) -> datetime | None:
    """解析 state.json 中保存的北京时间。"""
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ) if value else None
    except (TypeError, ValueError):
        return None


def ensure_files() -> None:
    """创建仅含空凭据的本地配置模板和运行目录。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    if not STATE_PATH.exists():
        write_state(EMPTY_STATE)


def load_config() -> configparser.ConfigParser:
    """读取本地配置；账户密码不写入源代码。"""
    parser = configparser.ConfigParser()
    parser.read(CONFIG_PATH, encoding="utf-8-sig")
    for section in ("account", "settings"):
        if not parser.has_section(section):
            parser.add_section(section)
    for key, value in (("username", ""), ("password", "")):
        if not parser.has_option("account", key):
            parser.set("account", key, value)
    # 新规则固定每小时重试，覆盖旧版本配置里遗留的 30 分钟。
    parser.set("settings", "retry_interval_minutes", "60")
    return parser


def save_config(parser: configparser.ConfigParser) -> None:
    """原子写入账号配置文件。"""
    temp = CONFIG_PATH.with_suffix(".ini.tmp")
    with temp.open("w", encoding="utf-8", newline="") as stream:
        parser.write(stream)
    os.replace(temp, CONFIG_PATH)


def write_state(state: dict[str, str]) -> None:
    """通过临时文件原子更新签到状态。"""
    value = {key: str(state.get(key, "") or "") for key in EMPTY_STATE}
    temp = STATE_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, STATE_PATH)


def read_state(logger: logging.Logger) -> dict[str, str]:
    """读取本地状态；文件损坏时记录警告并恢复空状态。"""
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("state.json 顶层不是对象")
        return {key: str(value.get(key, "") or "") for key in EMPTY_STATE}
    except FileNotFoundError:
        write_state(EMPTY_STATE)
        return dict(EMPTY_STATE)
    except Exception:
        logger.exception("签到状态文件损坏，正在重建空状态")
        write_state(EMPTY_STATE)
        return dict(EMPTY_STATE)


class BeijingFormatter(logging.Formatter):
    """将日志时间固定为北京时间。"""
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created, BJ).strftime(datefmt or "%Y-%m-%d %H:%M:%S")


class SafeFormatter(BeijingFormatter):
    """统一脱敏；GUI 保持单行摘要，详细文件保留脱敏异常栈和诊断上下文。"""
    def __init__(self, *, diagnostic: bool = False, gui: bool = False) -> None:
        super().__init__("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        self.diagnostic = diagnostic
        self.gui = gui

    def format(self, record: logging.LogRecord) -> str:
        clone = copy.copy(record)
        clone.exc_text = None
        if self.gui:
            clone.exc_info = None
        text = super().format(clone)
        if self.diagnostic:
            context = getattr(record, "diagnostic_context", None)
            if context is None:
                context = {k: v for k, v in (DIAGNOSTIC_CONTEXT.get() or {}).items() if k != "secrets"}
            details = {**context, **getattr(record, "diagnostic_details", {})}
            text += "\n诊断：" + json.dumps(details, ensure_ascii=False, default=str)
        return redact_sensitive(text, getattr(record, "diagnostic_secrets", ()))


class NormalLogFilter(logging.Filter):
    """GUI 与普通日志不接收文件专用的详细诊断事件。"""
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(record, "diagnostic_only", False)


class DailyFileHandler(logging.Handler):
    """按北京时间日期写入每日 UTF-8 日志。"""
    def __init__(self, directory: Path | None = None, prefix: str = "log",
                 events: queue.Queue[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.directory = directory if directory is not None else LOG_DIR
        self.prefix = prefix
        self.events = events
        self.write_error_reported = False
        self.day = ""
        self.stream = None
        self.lock = threading.RLock()

    def emit(self, record: logging.LogRecord) -> None:
        with self.lock:
            try:
                day = now_bj().strftime("%Y%m%d")
                if day != self.day or self.stream is None:
                    if self.stream:
                        self.stream.close()
                    self.directory.mkdir(parents=True, exist_ok=True)
                    self.stream = (self.directory / f"{self.prefix}_{day}.log").open("a", encoding="utf-8")
                    self.day = day
                self.stream.write(self.format(record) + "\n")
                self.stream.flush()
            except Exception:
                # 日志磁盘故障不能递归写日志或把含凭据的原始记录输出到 stderr。
                if self.events is not None and not self.write_error_reported:
                    self.events.put({"type": "log", "text": "错误日志保存失败，请检查 AppData 目录权限及磁盘空间"})
                    self.write_error_reported = True

    def close(self) -> None:
        with self.lock:
            if self.stream:
                self.stream.close()
                self.stream = None
        super().close()


class GuiLogHandler(logging.Handler):
    """通过队列把日志发往 Tk 主线程。"""
    def __init__(self, events: queue.Queue[dict[str, Any]]) -> None:
        super().__init__()
        self.events = events

    def emit(self, record: logging.LogRecord) -> None:
        self.events.put({"type": "log", "text": self.format(record)})


def make_logger(events: queue.Queue[dict[str, Any]]) -> logging.Logger:
    """保留原日志，并向 AppData 每日诊断文件保存完整脱敏上下文。"""
    logger = logging.getLogger("rivernexus")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    file_handler = DailyFileHandler(events=events)
    gui_handler = GuiLogHandler(events)
    diagnostic_handler = DailyFileHandler(error_log_dir(), "error", events)
    for handler in (file_handler, gui_handler):
        handler.setLevel(logging.INFO)
        handler.addFilter(NormalLogFilter())
    file_handler.setFormatter(SafeFormatter())
    gui_handler.setFormatter(SafeFormatter(gui=True))
    diagnostic_handler.setFormatter(SafeFormatter(diagnostic=True))
    logger.addHandler(file_handler)
    logger.addHandler(gui_handler)
    logger.addHandler(diagnostic_handler)
    diagnostic_event("诊断日志已启用", source="startup")
    return logger


class SignError(RuntimeError):
    """登录、接口或签到操作失败。"""

    submission_uncertain: bool = False



class NetworkError(SignError):
    """网络连接、代理或请求超时。"""


class HttpStatusError(SignError):
    """保留服务器返回的 HTTP 状态码。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝跨源重定向，防止登录密码或 Bearer 令牌被转发至另一域名。"""
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> Any:
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            raise SignError(f"服务器返回跨域重定向（HTTP {code}），已阻止转发认证信息")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def api_message(data: dict[str, Any], default: str) -> str:
    """只提取服务器提示和错误代码，不向日志输出完整响应或令牌。"""
    error = data.get("error")
    nested = error if isinstance(error, dict) else {}
    message = data.get("message") or data.get("msg") or nested.get("message") or nested.get("detail")
    if not isinstance(message, str) or not message.strip():
        message = error if isinstance(error, str) and error.strip() else default
    code = data.get("code") or data.get("error_code") or nested.get("code") or nested.get("error_code")
    if isinstance(code, (str, int)) and not isinstance(code, bool):
        return f"{message}（错误代码：{code}）"
    return message


def request_json(opener: Any, path: str, method: str, payload: dict[str, Any] | None,
                 token: str = "", cancel: threading.Event | None = None) -> dict[str, Any]:
    """请求最新 JSON 数据，并在收发前后检查取消状态。"""
    if cancel and cancel.is_set():
        raise SignError("\u64cd\u4f5c\u5df2\u505c\u6b62")
    secrets = tuple(str(value) for value in ((payload or {}).get("username"), (payload or {}).get("password"), token) if value)
    context = DIAGNOSTIC_CONTEXT.get()
    if context is not None:
        for secret in secrets:
            if secret not in context["secrets"]:
                context["secrets"].append(secret)
    started_at = time.monotonic()
    origin = API_ORIGIN.get()
    details = {"stage": request_stage(path, method), "method": method, "path": path, "origin": origin}
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
        "Origin": origin.rstrip("/"),
        "Referer": origin,
        # 每次福利状态读取都要求源站返回最新结果，避免跨日沿用缓存。
        "Cache-Control": "no-cache, no-store, max-age=0",
        "Pragma": "no-cache",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request_url = origin.rstrip("/") + path
    if method == "GET" and path in {CHECKIN_API, REFERRAL_API}:
        # 签到状态和返佣余额均使用唯一查询参数，避免读取旧缓存。
        parameters = {"_fresh": str(time.time_ns())}
        if path == CHECKIN_API:
            parameters["month"] = now_bj().astimezone(BJ).strftime("%Y-%m")
        request_url += "?" + urllib.parse.urlencode(parameters)
    request = urllib.request.Request(request_url, data=body, headers=headers, method=method)
    def log_response(status: int, text: str, response_headers: Any) -> dict[str, Any] | None:
        """记录真实状态、错误描述及追踪标识，响应数据不整体落盘。"""
        try:
            parsed = json.loads(text) if text else {}
        except (json.JSONDecodeError, ValueError):
            parsed = None
        object_data = parsed if isinstance(parsed, dict) else None
        failed = status >= 400 or object_data is None or object_data.get("success") is False
        info: dict[str, Any] = {
            **details, "http_status": status,
            "elapsed_ms": round((time.monotonic() - started_at) * 1000),
            "response_headers": response_metadata(response_headers),
        }
        if object_data is not None:
            info["server_response"] = server_error_details(object_data)
        else:
            info["response_summary"] = non_json_summary(text)
            info["response_kind"] = "非 JSON 或非对象"
        diagnostic_event("服务器返回失败" if failed else "服务器响应", level=logging.ERROR if failed else logging.DEBUG,
                         secrets=secrets, **info)
        return object_data

    status = None
    response_headers = None
    try:
        with opener.open(request, timeout=API_TIMEOUT_SECONDS) as response:
            status = response.status
            response_headers = getattr(response, "headers", None)
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(65536).decode("utf-8", "replace")
        except (OSError, TimeoutError) as read_error:
            text = ""
            diagnostic_event("错误响应读取失败", level=logging.ERROR, exc_info=True, secrets=secrets,
                             **details, http_status=exc.code, error=str(read_error))
        finally:
            exc.close()
        body_data = log_response(exc.code, text, exc.headers) or {}
        message = api_message(body_data, str(exc.reason) or f"HTTP {exc.code}")
        if exc.code in (401, 403):
            if path == LOGIN_API:
                prefix = "登录接口认证或访问被拒绝，不能仅据 HTTP 状态判断密码错误"
            else:
                prefix = "当前接口认证或访问被拒绝（不是登录接口返回的密码校验结论）"
            raise HttpStatusError(exc.code, f"{prefix}（HTTP {exc.code}）：{message}") from exc
        raise HttpStatusError(exc.code, f"服务器错误（HTTP {exc.code}）：{message}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", None) or str(exc)
        diagnostic_event("网络请求失败（未收到完整服务器响应）", level=logging.ERROR, exc_info=True,
                         secrets=secrets, **details, http_status=status, response_headers=response_metadata(response_headers),
                         elapsed_ms=round((time.monotonic() - started_at) * 1000),
                         exception_type=type(exc).__name__, error=str(reason))
        raise NetworkError(f"网络连接失败：{reason}") from exc
    if cancel and cancel.is_set():
        raise SignError("操作已停止")
    data = log_response(status, text, response_headers)
    if data is None:
        raise SignError(f"服务器响应不是有效 JSON 对象（HTTP {status}），详情见错误日志")
    data["_http_status"] = status
    if status >= 400:
        raise HttpStatusError(status, f"服务器错误（HTTP {status}）：{api_message(data, '请求失败')}")
    return data


def request_attempt(opener: Any, path: str, method: str, payload: dict[str, Any] | None,
                    token: str, cancel: threading.Event, route: str) -> dict[str, Any]:
    """标记本轮请求的阶段与路由；直连、代理分别记录，不隐藏先前失败。"""
    context = DIAGNOSTIC_CONTEXT.get()
    context_token = None
    if context is None:
        context = {"run_id": uuid.uuid4().hex[:12], "source": "接口调用", "secrets": []}
        context_token = DIAGNOSTIC_CONTEXT.set(context)
    context.update(stage=request_stage(path, method), route=route, method=method, path=path, origin=API_ORIGIN.get())
    diagnostic_event("接口请求开始")
    try:
        response = request_json(opener, path, method, payload, token, cancel)
        diagnostic_event("接口请求结束", http_status=response.get("_http_status"), success=response.get("success"))
        return response
    except Exception as exc:
        if not cancel.is_set():
            diagnostic_event("接口请求异常", level=logging.ERROR, exc_info=True,
                             exception_type=type(exc).__name__, error=str(exc))
        raise
    finally:
        if context_token is not None:
            DIAGNOSTIC_CONTEXT.reset(context_token)


def request_with_fallback(direct_opener: Any, proxy_opener: Any | None, path: str, method: str,
                          payload: dict[str, Any] | None, token: str,
                          cancel: threading.Event, logger: logging.Logger,
                          retry_login_conflict_via_proxy: bool = False) -> dict[str, Any]:
    """\u4f18\u5148\u76f4\u8fde\uff1b\u76f4\u8fde\u7f51\u7edc\u5931\u8d25\u540e\u8bb0\u5f55\u9519\u8bef\u5e76\u5207\u6362\u672c\u5730\u4ee3\u7406\u3002"""
    try:
        logger.info("\u63a5\u53e3\u8bf7\u6c42\u4f18\u5148\u4f7f\u7528\u76f4\u8fde\uff08\u4e0d\u7ecf\u4ee3\u7406\uff09\uff1a%s %s", method, path)
        return request_attempt(direct_opener, path, method, payload, token, cancel, "直连")
    except HttpStatusError as direct_error:
        if (direct_error.status != 409 or not retry_login_conflict_via_proxy
                or path != LOGIN_API or method != "POST"):
            raise
        if proxy_opener is None:
            raise SignError(f"{direct_error}\uff1b\u672a\u68c0\u6d4b\u5230\u53ef\u7528\u7684\u7cfb\u7edf\u4ee3\u7406\uff0c\u65e0\u6cd5\u5207\u6362\u7f51\u7edc\u8def\u7531") from direct_error
        logger.warning("\u76f4\u8fde\u767b\u5f55\u8fd4\u56de HTTP 409\uff0c\u6539\u4f7f\u7528\u7cfb\u7edf\u4ee3\u7406\u91cd\u8bd5\u767b\u5f55")
        try:
            result = request_attempt(proxy_opener, path, method, payload, token, cancel, "系统代理")
            logger.info("\u7cfb\u7edf\u4ee3\u7406\u767b\u5f55\u8bf7\u6c42\u6210\u529f")
            return result
        except (NetworkError, HttpStatusError) as proxy_error:
            raise SignError(f"\u76f4\u8fde\u767b\u5f55\u8fd4\u56de HTTP 409\uff1b\u4f7f\u7528\u7cfb\u7edf\u4ee3\u7406\u91cd\u8bd5\u4ecd\u5931\u8d25\uff1a{proxy_error}") from proxy_error
    except NetworkError as direct_error:
        logger.error("\u76f4\u8fde\u8bf7\u6c42\u5931\u8d25\uff1a%s", direct_error)
        if proxy_opener is None:
            raise NetworkError(f"{direct_error}\uff1b\u672a\u68c0\u6d4b\u5230\u53ef\u7528\u7684\u7cfb\u7edf\u4ee3\u7406") from direct_error
        logger.info("\u5f00\u59cb\u4f7f\u7528\u7cfb\u7edf\u4ee3\u7406\u91cd\u8bd5\uff1a%s %s", method, path)
        try:
            result = request_attempt(proxy_opener, path, method, payload, token, cancel, "系统代理")
            logger.info("\u672c\u5730\u4ee3\u7406\u8bf7\u6c42\u6210\u529f\uff1a%s %s", method, path)
            return result
        except NetworkError as proxy_error:
            raise NetworkError(f"\u76f4\u8fde\u548c\u672c\u5730\u4ee3\u7406\u5747\u5931\u8d25\uff1b\u76f4\u8fde\uff1a{direct_error}\uff1b\u4ee3\u7406\uff1a{proxy_error}") from proxy_error


def walk_dicts(obj: Any):
    """深度遍历接口响应中的对象，便于兼容不同字段嵌套。"""
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_dicts(value)


def field_value(data: Any, keys: tuple[str, ...], labels: tuple[str, ...]) -> str:
    """???????????????????"""
    normalized = {key.casefold() for key in keys}
    for item in walk_dicts(data):
        for key, value in item.items():
            if str(key).casefold() in normalized and value is not None and not isinstance(value, (dict, list)):
                return str(value)
            if any(label in str(key) for label in labels) and value is not None and not isinstance(value, (dict, list)):
                return str(value)
    return "\u2014"


def as_decimal(value: Any) -> Decimal | None:
    """???????????? Decimal?"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def format_quota_usd(value: Any) -> str:
    """??? quota ?????????????????

    RiverNexus ? quota ????????????? 20088 ??
    20088 / 500000 = 0.040176??????????? $0.0402?
    """
    number = as_decimal(value)
    if number is None:
        return "\u672a\u8bc6\u522b"
    dollars = (number / QUOTA_UNITS_PER_USD).quantize(USD_QUANTUM, rounding=ROUND_HALF_UP)
    return f"${dollars:.4f}"


def find_quota_value(data: Any, keys: tuple[str, ...] = ("quota_awarded", "awarded_quota", "reward_quota", "checkin_reward_quota")) -> Decimal | None:
    """???????? quota ????????"""
    wanted = {key.casefold() for key in keys}
    for item in walk_dicts(data):
        for key, value in item.items():
            if str(key).casefold() in wanted:
                number = as_decimal(value)
                if number is not None:
                    return number
    return None


def find_stats_object(data: Any) -> dict[str, Any]:
    """?? /api/user/checkin ??? stats ???"""
    for item in walk_dicts(data):
        if isinstance(item.get("records"), list) and any(key in item for key in ("total_checkins", "total_quota", "checked_in_today")):
            return item
    return {}


def extract_reward(data: Any, text: str) -> str:
    """??????????? quota ??????????"""
    quota = find_quota_value(data)
    if quota is not None:
        return format_quota_usd(quota)
    match = re.search(r"(?:\u83b7\u5f97|\u5956\u52b1|\u8d60\u9001|\u7b7e\u5230\u6210\u529f[^0-9]*)\s*([0-9]+(?:\.[0-9]+)?)\s*(\u5143|\$|USD|USDT|RMB|\u91d1\u5e01|\u79ef\u5206|GTC)?", text, re.I)
    if not match:
        return "\u672a\u8bc6\u522b"
    unit = match.group(2) or ""
    if unit == "$":
        return f"${Decimal(match.group(1)).quantize(USD_QUANTUM):.4f}"
    return f"{match.group(1)} {unit}".strip()


def parse_welfare_stats(data: Any) -> dict[str, str]:
    """????????????????????????"""
    stats = find_stats_object(data)
    total_checkins = stats.get("total_checkins", stats.get("checkin_count", "?"))
    total_quota = stats.get("total_quota")
    month_quota = stats.get("monthly_quota", stats.get("month_quota", stats.get("monthly_total_quota")))
    records = stats.get("records") if isinstance(stats.get("records"), list) else []
    if month_quota is None:
        current_month = now_bj().strftime("%Y-%m")
        month_sum = Decimal("0")
        has_month_records = False
        for record in records:
            if not isinstance(record, dict) or not str(record.get("checkin_date", "")).startswith(current_month):
                continue
            quota = as_decimal(record.get("quota_awarded"))
            if quota is not None:
                month_sum += quota
                has_month_records = True
        if has_month_records:
            month_quota = month_sum
    return {
        "streak": str(total_checkins) if total_checkins is not None else "?",
        "month": format_quota_usd(month_quota) if month_quota is not None else "?",
        "total": format_quota_usd(total_quota) if total_quota is not None else "?",
    }

def parse_pending_api_balance(response: dict[str, Any]) -> str:
    """解析邀请返佣页的 data.aff_quota；零值有效，不用普通余额或累计返佣替代。"""
    if response.get("success") is not True:
        message = api_message(response, "服务器拒绝读取邀请返佣余额")
        raise SignError(f"返佣余额查询失败（HTTP {response.get('_http_status', '?')}）：{message}")
    data = response.get("data")
    if not isinstance(data, dict) or "aff_quota" not in data:
        raise SignError("返佣余额响应缺少 data.aff_quota，无法确认待转入 API 余额")
    quota = as_decimal(data["aff_quota"])
    if quota is None or not quota.is_finite() or quota < 0:
        raise SignError("返佣余额响应的 data.aff_quota 不是有效的非负额度")
    try:
        return format_quota_usd(quota)
    except InvalidOperation as exc:
        raise SignError("返佣余额额度超出支持的数值范围") from exc


def parse_invited_users(response: dict[str, Any]) -> str:
    """仅解析邀请返佣页 data.aff_count，零人数有效，缺失或异常不冒充零。"""
    if response.get("success") is not True:
        message = api_message(response, "服务器拒绝读取邀请人数")
        raise SignError(f"邀请人数查询失败（HTTP {response.get('_http_status', '?')}）：{message}")
    data = response.get("data")
    if not isinstance(data, dict) or "aff_count" not in data:
        raise SignError("邀请人数响应缺少 data.aff_count，无法确认已邀请用户")
    count = as_decimal(data["aff_count"])
    if count is None or not count.is_finite() or count < 0 or count != count.to_integral_value():
        raise SignError("邀请人数响应的 data.aff_count 不是有效的非负整数")
    # 人数不是额度，不能应用美元换算；限制异常超大响应，避免无限展开数字。
    if count >= Decimal("1e20"):
        raise SignError("邀请人数响应的 data.aff_count 超出支持的数值范围")
    return f"{int(count):,} 人"


def query_referral_response(direct_opener: Any, proxy_opener: Any | None, token: str,
                            cancel: threading.Event, logger: logging.Logger) -> dict[str, Any]:
    """复用本轮登录，只读请求一次用户资料，供邀请人数和待转入余额共同解析。"""
    if cancel.is_set():
        raise SignError("操作已停止")
    response = request_with_fallback(
        direct_opener, proxy_opener, REFERRAL_API, "GET", None, token, cancel, logger,
    )
    if cancel.is_set():
        raise SignError("操作已停止")
    return response


def query_pending_api_balance(direct_opener: Any, proxy_opener: Any | None, token: str,
                              cancel: threading.Event, logger: logging.Logger) -> str:
    """单独查询待转入余额的兼容入口；签到流程用共享查询同时获取邀请人数。"""
    return parse_pending_api_balance(query_referral_response(direct_opener, proxy_opener, token, cancel, logger))


def query_referral_summary(direct_opener: Any, proxy_opener: Any | None, token: str,
                           cancel: threading.Event, logger: logging.Logger) -> dict[str, str]:
    """一次查询分别校验两个字段，单个字段格式异常不影响另一个字段与签到。"""
    response = query_referral_response(direct_opener, proxy_opener, token, cancel, logger)
    values: dict[str, str] = {}
    for key, label, parser in (
        ("value", "待转入 API 余额", parse_pending_api_balance),
        ("invited_users", "已邀请用户", parse_invited_users),
    ):
        try:
            values[key] = parser(response)
            logger.info("%s：%s", label, values[key])
        except SignError as exc:
            values[key] = "读取失败"
            logger.warning("%s查询失败：%s", label, exc)
            diagnostic_event("邀请返佣字段解析失败", level=logging.WARNING,
                             stage="邀请返佣查询", field=key, error=str(exc))
    return values


class DetailLogger:
    """接口流程详情只写诊断文件，GUI 仅保留任务结果和可操作错误。"""
    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger

    def info(self, message: str, *args: Any) -> None:
        diagnostic_event("流程详情", message=message % args if args else message)

    def warning(self, message: str, *args: Any) -> None:
        diagnostic_event("流程警告", level=logging.WARNING, exc_info=sys.exc_info()[0] is not None,
                         message=message % args if args else message)

    def error(self, message: str, *args: Any) -> None:
        diagnostic_event("流程错误", level=logging.ERROR, exc_info=sys.exc_info()[0] is not None,
                         message=message % args if args else message)


class ApiSession:
    """内存会话：只读刷新可复用，实际签到每次创建新会话并重新校验登录。"""
    def __init__(self, credentials: tuple[str, str], cancel: threading.Event, logger: Any,
                 origin: str = SITE_HOME) -> None:
        if origin not in (SITE_HOME, FALLBACK_HOME):
            raise ValueError("不支持的接口域名")
        self.origin = origin
        self.credentials, self.cancel, self.logger = credentials, cancel, logger
        self.cookie_jar = http.cookiejar.CookieJar()
        self.token = ""
        self.direct_opener = self.proxy_opener = None

    def close(self) -> None:
        """清除本程序的 Cookie 和令牌，不操作其他客户端会话。"""
        self.cookie_jar.clear()
        self.token = ""
        self.direct_opener = self.proxy_opener = None

    def login(self) -> None:
        """重建本地会话并用网站登录接口验证凭据，不接受缺令牌的成功响应。"""
        cancel = self.cancel
        if cancel.is_set():
            raise SignError("操作已停止")
        self.close()
        cookie_jar = self.cookie_jar
        username, password = self.credentials
        cancel, logger = self.cancel, self.logger
        direct_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            SameOriginRedirectHandler(),
            urllib.request.HTTPCookieProcessor(cookie_jar),
        )
        system_proxies = urllib.request.getproxies()
        usable_proxies = {scheme: value for scheme, value in system_proxies.items()
                          if scheme in {"http", "https"} and value}
        proxy_opener = (
            urllib.request.build_opener(
                urllib.request.ProxyHandler(usable_proxies),
                SameOriginRedirectHandler(),
                urllib.request.HTTPCookieProcessor(cookie_jar),
            )
            if usable_proxies else None
        )
        logger.info("已创建全新登录会话，不复用 Cookie、令牌或旧签到查询结果")
        logger.info("正在登录 %s", self.origin + "sign-in")
        self.direct_opener, self.proxy_opener = direct_opener, proxy_opener
        login = self.request(
            LOGIN_API, "POST",
            {"username": username, "password": password},
            retry_login_conflict_via_proxy=True,
        )
        if cancel.is_set():
            raise SignError("操作已停止")
        if login.get("success") is not True:
            message = api_message(login, "服务器拒绝登录")
            raise SignError(f"账号或密码错误/登录失败（HTTP {login.get('_http_status', '?')}）：{message}")
        login_data = login.get("data") if isinstance(login.get("data"), dict) else {}
        token = str(login_data.get("access_token") or login_data.get("token") or "")
        if not token:
            raise SignError("登录响应未包含有效令牌，无法确认账号密码校验成功")
        logger.info("登录校验成功")

        self.direct_opener, self.proxy_opener, self.token = direct_opener, proxy_opener, token

    def request(self, path: str, method: str, payload: dict[str, Any] | None = None,
                *, retry_login_conflict_via_proxy: bool = False) -> dict[str, Any]:
        """把域名绑定到当前线程会话，请求完成后恢复上下文，禁止全局切换域名。"""
        context_token = API_ORIGIN.set(self.origin)
        try:
            return request_with_fallback(self.direct_opener, self.proxy_opener, path, method, payload,
                                         self.token, self.cancel, self.logger,
                                         retry_login_conflict_via_proxy=retry_login_conflict_via_proxy)
        finally:
            API_ORIGIN.reset(context_token)

    def get(self, path: str) -> dict[str, Any]:
        """只读查询；仅在会话明确过期时重新登录一次，不重放签到 POST。"""
        if self.cancel.is_set():
            raise SignError("操作已停止")
        if not self.token:
            self.login()
        try:
            return self.request(path, "GET")
        except HttpStatusError as exc:
            if exc.status != 401 or self.cancel.is_set():
                raise
            diagnostic_event("刷新登录已过期，重新登录一次", level=logging.WARNING)
            self.login()
            return self.request(path, "GET")


def parse_welfare_snapshot(response: dict[str, Any]) -> dict[str, Any]:
    """以北京时间当天的有效奖励记录核验成功，不信任旧标志或服务器偏移日期。"""
    if response.get("success") is not True:
        raise SignError(f"签到信息查询失败（HTTP {response.get('_http_status', '?')}）：{api_message(response, '查询失败')}")
    data = response.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("stats"), dict):
        raise SignError("签到状态响应缺少 data.stats")
    stats = data["stats"]
    if data.get("enabled") is False:
        raise SignError("服务器已关闭签到功能")
    records = stats.get("records")
    if not isinstance(records, list):
        raise SignError("签到统计响应缺少有效 records 列表")
    current = now_bj().astimezone(BJ)
    today = current.date().isoformat()
    month = current.strftime("%Y-%m")
    today_quotas: list[Decimal] = []
    month_quotas: list[Decimal] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        date_text = item.get("checkin_date")
        quota = as_decimal(item.get("quota_awarded"))
        valid = quota is not None and quota.is_finite() and quota >= 0
        if date_text == today:
            if not valid:
                raise SignError("今日奖励记录缺少有效奖励金额，无法核验签到结果")
            today_quotas.append(quota)
        if isinstance(date_text, str) and date_text.startswith(month + "-") and valid:
            month_quotas.append(quota)
    # 当天有效奖励记录优先于 checked_in_today，包括金额为零的真实记录。
    # 没有记录且布尔状态缺失时是查询不完整，不得当作未签到去提交。
    if not today_quotas and not isinstance(stats.get("checked_in_today"), bool):
        raise SignError("签到状态响应缺少明确的 checked_in_today 布尔值，禁止自动签到")
    checked = bool(today_quotas)
    values = parse_welfare_stats(response)
    values["month"] = format_quota_usd(sum(month_quotas, Decimal(0)))
    reward = format_quota_usd(sum(today_quotas, Decimal(0))) if checked else "—"
    return {"checked": checked, "reward": reward, "stats": values,
            "checked_date": today, "sign_date": today if checked else ""}


def refresh_once(session: ApiSession, cancel: threading.Event, logger: Any) -> dict[str, Any]:
    """只读刷新全部服务器信息，不提交签到或转入；字段失败分别记录。"""
    result: dict[str, Any] = {"checked": None, "reward": "读取失败", "stats": {
        "streak": "读取失败", "month": "读取失败", "total": "读取失败"},
        "value": "读取失败", "invited_users": "读取失败", "errors": []}
    if not session.token:
        session.login()
    try:
        response = session.get(CHECKIN_API)
        result.update(parse_welfare_snapshot(response))
        diagnostic_event("签到信息查询结果", checked=result["checked"], reward=result["reward"], stats=result["stats"])
    except Exception as exc:
        if cancel.is_set():
            raise SignError("操作已停止") from exc
        diagnostic_event("签到信息刷新失败", level=logging.ERROR, exc_info=True, error=str(exc))
        result["errors"].append(f"签到信息：{exc}")
    if cancel.is_set():
        raise SignError("操作已停止")
    try:
        response = session.get(REFERRAL_API)
        if response.get("success") is not True:
            raise SignError(api_message(response, "服务器拒绝读取邀请返佣信息"))
        for key, parser in (("value", parse_pending_api_balance), ("invited_users", parse_invited_users)):
            try:
                result[key] = parser(response)
            except SignError as exc:
                diagnostic_event("邀请字段刷新失败", level=logging.ERROR, error=str(exc))
                result["errors"].append(str(exc))
    except Exception as exc:
        if cancel.is_set():
            raise SignError("操作已停止") from exc
        diagnostic_event("邀请返佣刷新失败", level=logging.ERROR, exc_info=True, error=str(exc))
        result["errors"].append(f"邀请返佣：{exc}")
    if cancel.is_set():
        raise SignError("操作已停止")
    return result


def sign_on_origin(username: str, password: str, cancel: threading.Event, logger: logging.Logger,
                   *, events: queue.Queue[dict[str, Any]] | None = None,
                   origin: str = SITE_HOME, verify_uncertain: bool = False) -> dict[str, Any]:
    """全新登录真实提交签到，再按北京时间核验当日奖励记录。"""
    logger = DetailLogger(logger)
    session = ApiSession((username, password), cancel, logger, origin)
    origin_context = API_ORIGIN.set(origin)
    try:
        session.login()
        direct_opener, proxy_opener, token = session.direct_opener, session.proxy_opener, session.token
        # 邀请信息独立于签到结果；已签到或签到失败时也刷新，不额外发送第二次 GET。
        # 后台只投递事件，所有 Tk 变量仍由主线程修改。
        referral = {"value": "读取失败", "invited_users": "读取失败"}
        try:
            referral = query_referral_summary(direct_opener, proxy_opener, token, cancel, logger)
        except Exception as exc:
            if cancel.is_set():
                raise SignError("操作已停止") from exc
            logger.warning("邀请返佣查询失败（余额与已邀请用户）：%s", exc)
        if cancel.is_set():
            raise SignError("操作已停止")
        if events is not None:
            events.put({"type": "pending_balance", **referral})

        if verify_uncertain:
            # 上个域名 POST 超时可能已经落库；只信本次新登录后的无缓存服务端状态。
            snapshot = parse_welfare_snapshot(session.get(CHECKIN_API))
            if snapshot["checked"]:
                diagnostic_event("跨域核验确认今日已签到，不重复提交", origin=origin, reward=snapshot["reward"])
                return {"already": True, "reward": snapshot["reward"],
                        "message": "服务器最新状态确认今日已签到", "stats": snapshot["stats"],
                        "sign_date": snapshot["sign_date"]}

        # 不使用本地缓存短路：真实提交后，再以无缓存GET核对当天奖励记录。
        logger.info("执行立即签到接口：POST %s", CHECKIN_API)
        submission_error: Exception | None = None
        result: dict[str, Any] = {}
        try:
            result = session.request(CHECKIN_API, "POST", {})
        except Exception as exc:
            if cancel.is_set():
                raise SignError("操作已停止") from exc
            submission_error = exc
            if isinstance(exc, NetworkError):
                exc.submission_uncertain = True
        if cancel.is_set():
            raise SignError("操作已停止")
        message = api_message(result, "服务器未返回签到提示")
        diagnostic_event("签到提交响应", server_response=server_error_details(result),
                         error=str(submission_error) if submission_error else "")
        try:
            snapshot = parse_welfare_snapshot(session.get(CHECKIN_API))
        except Exception as verification_error:
            if cancel.is_set():
                raise SignError("操作已停止") from verification_error
            diagnostic_event("当日奖励核验失败", level=logging.ERROR, exc_info=True,
                             error=str(verification_error), submission_error=str(submission_error or ""))
            if submission_error is not None:
                raise submission_error from verification_error
            error = SignError(f"签到结果核验失败（HTTP {result.get('_http_status', '?')}）：{message}；{verification_error}")
            error.submission_uncertain = result.get("success") is True
            raise error from verification_error
        if cancel.is_set():
            raise SignError("操作已停止")
        if not snapshot["checked"]:
            if submission_error is not None:
                raise submission_error
            raise SignError(f"签到接口返回失败（HTTP {result.get('_http_status', '?')}）：{message}；北京时间今日无签到奖励记录")
        already = (submission_error is not None or result.get("success") is not True
                   or "已签到" in message or "已经签到" in message)
        diagnostic_event("北京时间当日奖励核验通过", sign_date=snapshot["sign_date"],
                         reward=snapshot["reward"], already=already)
        return {"already": already, "reward": snapshot["reward"],
                "message": message if result else "服务器当日奖励记录确认已签到",
                "stats": snapshot["stats"], "sign_date": snapshot["sign_date"]}

    finally:
        # 只清理本应用的会话，不影响网页浏览器或撤销账号的其他服务端会话。
        session.close()
        token = ""
        API_ORIGIN.reset(origin_context)



def sign_once(username: str, password: str, cancel: threading.Event, logger: logging.Logger,
              *, events: queue.Queue[dict[str, Any]] | None = None) -> dict[str, Any]:
    """主域失败后用 www 全新登录重试；取消不回退，两个域名错误分别保存。"""
    primary_error: SignError | None = None
    for origin in (SITE_HOME, FALLBACK_HOME):
        if cancel.is_set():
            raise SignError("操作已停止")
        try:
            result = sign_on_origin(username, password, cancel, logger, events=events, origin=origin,
                                    verify_uncertain=bool(getattr(primary_error, "submission_uncertain", False)))
            diagnostic_event("域名签到完成", origin=origin, already=result["already"], reward=result["reward"])
            return result
        except SignError as exc:
            if cancel.is_set():
                raise SignError("操作已停止") from exc
            diagnostic_event("域名签到失败", level=logging.ERROR, exc_info=True, origin=origin, error=str(exc))
            if primary_error is None:
                primary_error = exc
                logger.warning("主域签到未完成：%s；尝试 www.rivernexus.vip 独立登录签到", redact_sensitive(str(exc)))
            else:
                error_type = NetworkError if isinstance(primary_error, NetworkError) and isinstance(exc, NetworkError) else SignError
                raise error_type(f"两个域名均失败；rivernexus.vip：{primary_error}；www.rivernexus.vip：{exc}") from exc
    raise SignError("签到流程未返回结果")


def random_next_day(base: datetime) -> datetime:
    """生成次日 00:00:00 至 11:59:59 的北京时间随机时刻。"""
    midnight = (base.astimezone(BJ) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(seconds=random.randint(0, 43199))


def random_today(now: datetime) -> datetime:
    """在今天剩余 00:00-12:00 区间随机排程；窗口已过则立即签到。"""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = now.replace(hour=12, minute=0, second=0, microsecond=0)
    low = max(int((now + timedelta(minutes=1)).timestamp()), int(start.timestamp()))
    high = int((end - timedelta(seconds=1)).timestamp())
    if now >= end or low > high:
        return now.replace(microsecond=0)
    return datetime.fromtimestamp(random.randint(low, high), BJ)


class App:
    """简单界面控制器；网络和调度在线程运行，控件仅由主线程更新。"""
    def __init__(self, root: Tk) -> None:
        self.root = root
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.logger = make_logger(self.events)
        self.config = load_config()
        self.state = read_state(self.logger)
        self.guard = threading.RLock()
        self.network_lock = threading.Lock()
        self.refresh_enabled = False
        self.refresh_version = 0
        self.sign_epoch = 0
        self.refresh_stop = threading.Event()
        self.refresh_wake = threading.Event()
        self.next_refresh_at = 0.0
        self.refresh_thread: threading.Thread | None = None
        self.refresh_credentials: tuple[str, str] | None = None
        self.auto_retry_at: datetime | None = None
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()
        self.scheduler: threading.Thread | None = None
        self.signing = False
        self.scheduler_enabled = False
        self.schedule_version = 0
        self.closing = False
        self.displayed_day = now_bj().date()
        self.build_gui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(150, self.consume_events)
        self.root.after(500, self.refresh_countdown)
        self.root.minsize(680, 520)
        self.logger.info("程序启动，所有时间使用北京时间")
        self.logger.info("错误详情自动保存，点击“错误日志点我查看”可打开目录")

    def build_gui(self) -> None:
        """搭建简洁账号、状态统计、定时按钮和日志界面。"""
        self.root.title(APP_TITLE)
        self.root.geometry("760x620")
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        account = ttk.LabelFrame(outer, text="账号", padding=10)
        account.pack(fill="x")
        self.username = StringVar(value=self.config.get("account", "username", fallback=""))
        self.password = StringVar(value=self.config.get("account", "password", fallback=""))
        ttk.Label(account, text="邮箱").grid(row=0, column=0, sticky="w", padx=(0, 5), pady=4)
        ttk.Entry(account, textvariable=self.username, width=32).grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Label(account, text="密码").grid(row=0, column=2, sticky="w", padx=(16, 5), pady=4)
        ttk.Entry(account, textvariable=self.password, width=26, show="*").grid(row=0, column=3, sticky="ew", pady=4)
        account.columnconfigure(1, weight=1)
        account.columnconfigure(3, weight=1)

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=8)
        self.start_btn = ttk.Button(buttons, text="启动定时", command=self.start_scheduler)
        self.start_btn.pack(side="left", padx=(0, 6))
        self.stop_btn = ttk.Button(buttons, text="停止定时", command=self.stop_scheduler, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.random_btn = ttk.Button(buttons, text="\u968f\u673a\u65f6\u95f4", command=self.randomize_schedule, state="disabled")
        self.random_btn.pack(side="left", padx=6)
        self.sign_btn = ttk.Button(buttons, text="立即签到", command=self.manual_sign)
        self.sign_btn.pack(side="left", padx=6)
        self.cancel_btn = ttk.Button(buttons, text="立即停止", command=self.immediate_stop, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)
        self.status_var = StringVar(value="待机")
        ttk.Label(buttons, textvariable=self.status_var).pack(side="right")

        stats = ttk.LabelFrame(outer, text="签到信息", padding=10)
        stats.pack(fill="x", pady=(0, 8))
        signed_today = self.state.get("last_sign_date") == self.displayed_day.isoformat()
        self.today_var = StringVar(value="待核验" if signed_today else "未签到")
        self.reward_var = StringVar(value=(self.state.get("last_amount") or "—") if signed_today else "—")
        self.next_var = StringVar(value=self.state.get("next_sign_time") or "未安排")
        self.countdown_var = StringVar(value="未安排")
        self.streak_var = StringVar(value="—")
        self.month_var = StringVar(value="—")
        self.total_var = StringVar(value="—")
        self.pending_balance_var = StringVar(master=self.root, value="—")
        self.invited_users_var = StringVar(master=self.root, value="—")
        rows = (("今日签到", self.today_var), ("本次奖励", self.reward_var), ("累计签到", self.streak_var),
                ("本月获得", self.month_var), ("累计获得", self.total_var), ("下次签到", self.next_var), ("已邀请用户", self.invited_users_var),
                ("待转入 API 余额", self.pending_balance_var), ("倒计时", self.countdown_var))
        for idx, (label, var) in enumerate(rows):
            row, col = divmod(idx, 2)
            ttk.Label(stats, text=label + "：").grid(row=row, column=col * 2, sticky="w", padx=(4, 2), pady=3)
            value_label = ttk.Label(stats, textvariable=var)
            value_label.grid(row=row, column=col * 2 + 1, sticky="w", padx=(0, 15), pady=3)
            if var is self.today_var:
                self.today_label = value_label

        log_frame = ttk.LabelFrame(outer, text="运行日志", padding=8)
        log_frame.pack(fill="both", expand=True)
        error_link = ttk.Label(log_frame, text="错误日志点我查看", foreground="#0066cc", cursor="hand2",
                               takefocus=True, font=("Microsoft YaHei UI", 9, "underline"))
        error_link.pack(anchor="e", pady=(0, 5))
        error_link.bind("<Button-1>", self.open_error_log_directory)
        error_link.bind("<Return>", self.open_error_log_directory)
        error_link.bind("<space>", self.open_error_log_directory)
        self.error_log_link = error_link
        self.log = ScrolledText(log_frame, wrap="word", state="disabled", height=12, bg="#111111", fg="#b7f7b7", insertbackground="#b7f7b7", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)
        self.log_menu = Menu(self.root, tearoff=False)
        self.log_menu.add_command(label="\u590d\u5236", command=self.copy_log_selection)
        self.log_menu.add_command(label="\u6e05\u7a7a", command=self.clear_log)
        self.log.bind("<Button-3>", self.show_log_menu)

    def set_today_status(self, text: str, *, failed: bool = False) -> None:
        """仅在主线程更新今日状态；成功使用主题默认颜色，失败使用红色。"""
        self.today_var.set(text)
        label = getattr(self, "today_label", None)
        if label is not None:
            label.configure(foreground="#c00000" if failed else "")

    def open_error_log_directory(self, event: Any = None) -> None:
        """打开当前账户 AppData 中的错误日志目录；失败只记录日志，不弹窗。"""
        try:
            directory = error_log_dir()
            directory.mkdir(parents=True, exist_ok=True)
            os.startfile(str(directory))
        except Exception as exc:
            self.logger.error("无法打开错误日志目录：%s", exc)

    def emit_status(self, **values: Any) -> None:
        self.events.put({"type": "status", **values})

    def save_credentials(self) -> tuple[str, str]:
        """将 GUI 当前凭据单独写入被 Git 忽略的 config.ini。"""
        username, password = self.username.get().strip(), self.password.get()
        if not username or not password:
            raise SignError("请填写账号和密码")
        self.config.set("account", "username", username)
        self.config.set("account", "password", password)
        save_config(self.config)
        with self.guard:
            self.refresh_credentials = (username, password)
        return username, password

    def launch_sign(self, source: str, credentials: tuple[str, str] | None = None) -> bool:
        """从手动或定时入口启动同一个后台签到线程。"""
        if self.signing or self.closing:
            return False
        try:
            username, password = credentials if credentials is not None else self.save_credentials()
        except Exception as exc:
            self.logger.error("输入校验失败：%s", exc)
            self.status_var.set("输入错误，请查看日志")
            return False
        self.signing = True
        self.sign_epoch += 1
        self.sign_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        self.random_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.status_var.set("正在签到")
        self.pending_balance_var.set("—")
        self.invited_users_var.set("—")
        self.cancel_event.clear()
        source_version = self.schedule_version if source == "timer" else None
        worker = threading.Thread(
            target=self.sign_worker, args=(username, password, source, source_version),
            daemon=True, name="RiverNexusSign",
        )
        try:
            worker.start()
        except RuntimeError:
            self.logger.exception("无法启动签到线程")
            self.finish_sign()
            return False
        return True

    def manual_sign(self) -> None:
        """立即签到；定时开启时接管当前计划，并在签到后恢复定时。"""
        if self.signing:
            return
        if not self.scheduler_enabled:
            self.launch_sign("手动")
            return
        try:
            credentials = self.save_credentials()
        except Exception as exc:
            self.logger.error("输入校验失败：%s", exc)
            self.status_var.set("输入错误，请查看日志")
            return
        # 手动签到接管计划，拒绝旧定时线程可能已入队的到期事件。
        with self.guard:
            self.schedule_version += 1
        self.logger.info("定时运行期间手动触发签到：本次执行后将继续定时排程")
        self.launch_scheduled_sign(credentials)

    def launch_scheduled_sign(self, credentials: tuple[str, str] | None = None) -> None:
        """执行当前计划；无法启动时明确停止，不留下空转的倒计时。"""
        if not self.launch_sign("timer", credentials):
            self.stop_scheduler()
            self.status_var.set("签到未启动，定时已停止")

    def finish_sign(self) -> None:
        """由主线程恢复签到和定时按钮。"""
        self.signing = False
        self.sign_btn.configure(state="normal")
        self.cancel_btn.configure(state="normal" if self.refresh_enabled else "disabled")
        self.start_btn.configure(state="disabled" if self.scheduler_enabled else "normal")
        self.stop_btn.configure(state="normal" if self.scheduler_enabled else "disabled")
        self.random_btn.configure(state="normal" if self.scheduler_enabled else "disabled")

    def sign_worker(self, username: str, password: str, source: str, source_version: int | None = None) -> None:
        """共用登录签到流程；成功续排次日，任何未取消的失败一小时后再试。"""
        rearm = False
        context_token = DIAGNOSTIC_CONTEXT.set({
            "run_id": uuid.uuid4().hex[:12], "source": source, "stage": "初始化",
            "secrets": [username, password],
        })
        diagnostic_event("签到任务开始")
        try:
            while not self.network_lock.acquire(timeout=0.1):
                if self.cancel_event.is_set():
                    raise SignError("操作已停止")
            try:
                if self.cancel_event.is_set():
                    raise SignError("操作已停止")
                result = sign_once(username, password, self.cancel_event, self.logger, events=self.events)
            finally:
                self.network_lock.release()
            if self.cancel_event.is_set():
                raise SignError("签到任务已停止")
            context = DIAGNOSTIC_CONTEXT.get()
            if context is not None:
                context.update(stage="本地状态保存与次日排程", route="本地", method="", path="")
            finished_at = now_bj()
            today = finished_at.date().isoformat()
            if result.get("sign_date", today) != today:
                raise SignError("核验结果已跨越北京时间零点，需重新核验今日签到")
            target = random_next_day(finished_at)
            with self.guard:
                self.state.update(last_sign_date=today, last_sign_time=fmt(finished_at), last_amount=result["reward"], next_sign_time=fmt(target))
                write_state(self.state)
            self.events.put({"type": "signed", "already": result["already"], "reward": result["reward"], "message": result["message"], "stats": result["stats"], "next": fmt(target), "sign_date": today})
            self.logger.info("%s，当前签到金额：%s", "今日已签到" if result["already"] else "签到成功", result["reward"])
            rearm = source == "timer"
        except Exception as exc:
            if self.cancel_event.is_set():
                self.logger.info("签到任务已停止")
                self.emit_status(status="已停止")
            else:
                context = DIAGNOSTIC_CONTEXT.get() or {}
                stage = context.get("stage", "本地处理")
                error_text = redact_sensitive(f"[{stage}] {exc}").replace("\n", " ")[:400]
                diagnostic_event("签到任务失败", level=logging.ERROR, exc_info=True,
                                 exception_type=type(exc).__name__, error=str(exc))
                if isinstance(exc, SignError):
                    self.logger.error("签到失败：%s", error_text)
                else:
                    self.logger.error("签到失败：%s", error_text)
                # 最新规则固定一小时，旧配置中的 30 分钟不再影响定时失败重试。
                # 登录失败同样保留定时：用户修正账号后，下一轮会重新读取凭据。
                retry = now_bj() + RETRY_INTERVAL
                with self.guard:
                    self.state["next_sign_time"] = fmt(retry)
                    write_state(self.state)
                self.events.put({"type": "failed", "error": error_text, "next": fmt(retry), "timer": source == "timer"})
                rearm = source == "timer"
        finally:
            self.events.put({"type": "sign_done"})
            if rearm:
                self.events.put({"type": "restart_scheduler", "version": source_version})
            self.logger.info("签到任务执行结束")
            self.logger.info("-" * 60)
            DIAGNOSTIC_CONTEXT.reset(context_token)

    def scheduler_is_current(self, version: int) -> bool:
        """判断轮询是否仍属于当前启用的定时计划。"""
        return (version == self.schedule_version and self.scheduler_enabled
                and not self.stop_event.is_set() and not self.cancel_event.is_set()
                and not self.closing)

    def start_scheduler_thread(self) -> None:
        """在线程创建时捕获计划版本，避免旧线程接管新计划。"""
        self.scheduler = threading.Thread(
            target=self.scheduler_loop, args=(self.schedule_version,),
            daemon=True, name="RiverNexusScheduler",
        )
        self.scheduler.start()

    def scheduler_loop(self, version: int) -> None:
        """按北京时间轮询；计划到期时总是调用服务端实时核对。"""
        current = now_bj()
        with self.guard:
            if not self.scheduler_is_current(version):
                return
            saved = parse_bj(self.state.get("next_sign_time", ""))
            if saved is not None:
                # 保存的计划优先，即使已过期也必须触发，不能用旧的签到日期跳过。
                target = saved
            elif self.state.get("last_sign_date") == current.date().isoformat():
                target = random_next_day(current)
            else:
                target = random_today(current)
            self.state["next_sign_time"] = fmt(target)
            write_state(self.state)
        self.events.put({"type": "schedule", "next": fmt(target), "version": version})

        while self.scheduler_is_current(version):
            current = now_bj()
            if current >= target:
                with self.guard:
                    if not self.scheduler_is_current(version):
                        return
                # 到期只分发事件；主线程会调用与立即签到相同的新登录、POST 流程。
                self.events.put({"type": "timer_due", "version": version})
                return
            # 最多每秒检查一次；停止事件能立即唤醒，不使用忙等。
            self.stop_event.wait(min(1.0, max(0.05, (target - current).total_seconds())))

    def start_scheduler(self) -> None:
        """保存凭据并开始定时线程。"""
        if self.signing or self.scheduler_enabled:
            return
        try:
            credentials = self.save_credentials()
        except Exception as exc:
            self.logger.error("\u8f93\u5165\u6821\u9a8c\u5931\u8d25\uff1a%s", exc)
            self.status_var.set("\u8f93\u5165\u9519\u8bef\uff0c\u8bf7\u67e5\u770b\u65e5\u5fd7")
            return
        self.stop_event.clear()
        self.cancel_event.clear()
        self.scheduler_enabled = True
        self.schedule_version += 1
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.random_btn.configure(state="normal")
        self.start_scheduler_thread()
        self.start_refresh(credentials)
        self.status_var.set("定时运行中")
        self.logger.info("定时任务已启动")

    def stop_scheduler(self) -> None:
        """停止定时轮询，不影响手动签到。"""
        self.scheduler_enabled = False
        self.schedule_version += 1
        self.stop_event.set()
        self.stop_refresh(log=False)
        self.stop_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled" if self.signing else "normal")
        self.random_btn.configure(state="disabled")
        self.status_var.set("已停止")
        self.logger.info("定时任务已停止")

    def randomize_schedule(self) -> None:
        """\u5b9a\u65f6\u8fd0\u884c\u671f\u95f4\u91cd\u65b0\u751f\u6210\u6b21\u65e5 00:00-12:00 \u7684\u968f\u673a\u7b7e\u5230\u65f6\u95f4\u3002"""
        if self.signing or not self.scheduler_enabled:
            return
        target = random_next_day(now_bj())
        with self.guard:
            self.schedule_version += 1
            self.state["next_sign_time"] = fmt(target)
            write_state(self.state)
        self.next_var.set(fmt(target))
        self.status_var.set("\u968f\u673a\u65f6\u95f4\u5df2\u66f4\u65b0")
        self.start_scheduler_thread()

#     def test_10s_schedule(self) -> None:
#         """临时测试：沿用定时签到逻辑，把下一次签到安排在 10 秒后。"""
#         if self.signing:
#             return
#         try:
#             self.save_credentials()
#         except Exception as exc:
#             self.logger.error("输入校验失败：%s", exc)
#             self.status_var.set("输入错误，请查看日志")
#             return
#         target = (now_bj() + timedelta(seconds=10)).replace(microsecond=0)
#         self.stop_event.clear()
#         self.cancel_event.clear()
#         with self.guard:
#             self.state["next_sign_time"] = fmt(target)
#             write_state(self.state)
#         self.scheduler_enabled = True
#         self.schedule_version += 1
#         self.start_btn.configure(state="disabled")
#         self.stop_btn.configure(state="normal")
#         self.random_btn.configure(state="normal")
#         self.next_var.set(fmt(target))
#         self.status_var.set("测试签到已安排")
#         self.logger.info("【测试】签到时间：%s（10 秒后）", fmt(target))
#         self.start_scheduler_thread()
#
    def start_refresh(self, credentials: tuple[str, str]) -> None:
        """启动隐藏刷新服务；五分钟节拍只由倒计时投递，不新增界面按钮。"""
        if self.refresh_enabled or self.cancel_event.is_set() or self.closing:
            return
        self.refresh_enabled = True
        self.refresh_version += 1
        self.refresh_credentials = credentials
        self.refresh_stop = threading.Event()
        self.refresh_wake = threading.Event()
        self.next_refresh_at = time.monotonic() + REFRESH_INTERVAL_SECONDS
        self.cancel_btn.configure(state="normal")
        self.refresh_thread = threading.Thread(
            target=self.refresh_loop, args=(self.refresh_version, self.refresh_stop, credentials, self.refresh_wake),
            daemon=True, name="RiverNexusRefresh",
        )
        try:
            self.refresh_thread.start()
        except RuntimeError:
            diagnostic_event("刷新线程启动失败", level=logging.ERROR, exc_info=True)
            self.stop_refresh(log=False)
            self.logger.error("后台刷新未能启动，详情见错误日志")

    def stop_refresh(self, *, log: bool = True) -> None:
        """使旧快照失效并唤醒等待线程，不影响正在执行的手动签到。"""
        self.refresh_enabled = False
        self.refresh_version += 1
        self.refresh_stop.set()
        if hasattr(self, "refresh_wake"):
            self.refresh_wake.set()
        self.cancel_btn.configure(state="normal" if self.signing else "disabled")

    def refresh_is_current(self, version: int) -> bool:
        """确认刷新结果属于当前有效开关，防止停止后延迟结果触发签到。"""
        return (self.refresh_enabled and version == self.refresh_version and not self.closing
                and not self.refresh_stop.is_set() and not self.cancel_event.is_set())

    def refresh_loop(self, version: int, stop: threading.Event, credentials: tuple[str, str],
                     wake: threading.Event) -> None:
        """只在倒计时发出刷新事件后工作，网络与签到串行且复用有效会话。"""
        session = ApiSession(credentials, stop, DetailLogger(self.logger))
        try:
            while self.refresh_is_current(version) and not stop.is_set():
                wake.wait()
                wake.clear()
                if stop.is_set() or not self.refresh_is_current(version):
                    break
                if not self.signing:
                    with self.guard:
                        current_credentials = self.refresh_credentials or credentials
                        epoch = self.sign_epoch
                    if current_credentials != session.credentials:
                        session.close()
                        session = ApiSession(current_credentials, stop, DetailLogger(self.logger))
                    context_token = DIAGNOSTIC_CONTEXT.set({
                        "run_id": uuid.uuid4().hex[:12], "source": "五分钟刷新", "stage": "刷新初始化",
                        "secrets": list(current_credentials),
                    })
                    try:
                        while not self.network_lock.acquire(timeout=0.1):
                            if stop.is_set() or not self.refresh_is_current(version):
                                return
                        try:
                            if stop.is_set() or not self.refresh_is_current(version):
                                return
                            # 等锁期间若签到已启动，本次不再读取可能过期的签到前快照。
                            if not self.signing and epoch == self.sign_epoch:
                                result = refresh_once(session, stop, DetailLogger(self.logger))
                                self.events.put({"type": "refreshed", "version": version, "epoch": epoch,
                                                 "account": current_credentials[0], "result": result,
                                                 "received_at": time.monotonic()})
                        finally:
                            self.network_lock.release()
                    except Exception as exc:
                        if not stop.is_set() and self.refresh_is_current(version):
                            diagnostic_event("定时刷新失败", level=logging.ERROR, exc_info=True, error=str(exc))
                            error = redact_sensitive(str(exc)).replace("\n", " ")[:300]
                            self.events.put({"type": "refresh_error", "version": version, "error": error})
                    finally:
                        DIAGNOSTIC_CONTEXT.reset(context_token)
        finally:
            session.close()

    def apply_refresh(self, event: dict[str, Any]) -> None:
        """主线程显示服务器快照；只有明确未签到才调用立即签到的同一命令。"""
        if not self.refresh_is_current(event["version"]):
            return
        if (self.signing or event["epoch"] != self.sign_epoch
                or event["account"] != self.username.get().strip()
                or time.monotonic() - event["received_at"] > 60):
            return
        result = event["result"]
        checked = result["checked"]
        current = now_bj()
        today = current.date().isoformat()
        if result.get("checked_date", today) != today:
            self.set_today_status("未签到")
            self.reward_var.set("—")
            return
        self.set_today_status("今日已签到" if checked is True else "签到失败" if checked is False else "读取失败",
                              failed=checked is False)
        if checked is True:
            with self.guard:
                target = parse_bj(self.state.get("next_sign_time", ""))
                if (self.state.get("last_sign_date") != today or self.auto_retry_at is not None
                        or target is None or target.date() <= current.date()):
                    self.state.update(last_sign_date=today, last_sign_time=fmt(current),
                                      last_amount=result["reward"], next_sign_time=fmt(random_next_day(current)))
                    write_state(self.state)
            self.auto_retry_at = None
        self.reward_var.set(result["reward"])
        self.streak_var.set(result["stats"]["streak"])
        self.month_var.set(result["stats"]["month"])
        self.total_var.set(result["stats"]["total"])
        self.invited_users_var.set(result["invited_users"])
        self.pending_balance_var.set(result["value"])
        # 已确认今日成功时才修正失败重试计划，正常次日计划不会因刷新重新随机。
        with self.guard:
            self.next_var.set(self.state.get("next_sign_time") or "未安排")
        if result["errors"]:
            self.logger.warning("签到信息部分刷新失败，详情见错误日志")
        else:
            self.logger.info("签到信息已刷新")
        if checked is False and (self.auto_retry_at is None or now_bj() >= self.auto_retry_at):
            self.logger.info("服务器显示今日未签到，开始立即签到")
            self.manual_sign()

    def immediate_stop(self) -> None:
        """\u7acb\u5373\u8bf7\u6c42\u505c\u6b62\u5f53\u524d\u7b7e\u5230\u53ca\u5b9a\u65f6\u8f6e\u8be2\u3002"""
        self.cancel_event.set()
        self.stop_refresh(log=False)
        self.scheduler_enabled = False
        self.schedule_version += 1
        self.stop_event.set()
        self.start_btn.configure(state="disabled" if self.signing else "normal")
        self.stop_btn.configure(state="disabled")
        self.random_btn.configure(state="disabled")
        self.status_var.set("正在停止")
        self.logger.warning("\u5df2\u8bf7\u6c42\u7acb\u5373\u505c\u6b62")

    def consume_events(self) -> None:
        """由主线程消费后台线程事件并刷新界面。"""
        if self.closing:
            return
        try:
            while True:
                event = self.events.get_nowait()
                kind = event.get("type")
                if kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert(END, event["text"] + "\n")
                    lines = int(self.log.index("end-1c").split(".")[0])
                    if lines > MAX_GUI_LOG_LINES:
                        self.log.delete("1.0", f"{lines - MAX_GUI_LOG_LINES + 1}.0")
                    self.log.see(END)
                    self.log.configure(state="disabled")
                elif kind == "schedule":
                    if self.scheduler_is_current(event["version"]):
                        self.next_var.set(event["next"])
                elif kind == "pending_balance":
                    if not self.cancel_event.is_set():
                        self.pending_balance_var.set(event["value"])
                        if "invited_users" in event:
                            self.invited_users_var.set(event["invited_users"])
                elif kind == "refreshed":
                    self.apply_refresh(event)
                elif kind == "refresh_error":
                    if self.refresh_is_current(event["version"]):
                        self.logger.error("刷新失败：%s；详情见错误日志", event["error"])
                elif kind == "signed":
                    if event.get("sign_date", now_bj().date().isoformat()) != now_bj().date().isoformat():
                        self.set_today_status("未签到")
                        self.reward_var.set("—")
                        self.events.task_done()
                        continue
                    self.set_today_status("今日已签到")
                    self.reward_var.set(event["reward"])
                    stats = event["stats"]
                    self.streak_var.set(stats["streak"])
                    self.month_var.set(stats["month"])
                    self.total_var.set(stats["total"])
                    self.next_var.set(event["next"])
                    self.status_var.set("今日已签到")
                    self.auto_retry_at = None
                    if not self.stop_event.is_set() and self.scheduler_enabled:
                        self.stop_btn.configure(state="normal")
                        self.random_btn.configure(state="normal")
                elif kind == "auth_failed":
                    self.set_today_status("登录失败", failed=True)
                    self.status_var.set("\u8d26\u53f7\u6216\u5bc6\u7801\u9519\u8bef")
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    self.random_btn.configure(state="disabled")
                elif kind == "failed":
                    self.auto_retry_at = parse_bj(event["next"])
                    self.set_today_status("签到失败", failed=True)
                    self.reward_var.set("—")
                    self.status_var.set("等待重试" if event["timer"] else "失败")
                    self.next_var.set(event["next"])
                    self.logger.error("签到失败，将于 %s 重试", event["next"])
                elif kind == "sign_done":
                    self.finish_sign()
                    if self.cancel_event.is_set():
                        self.status_var.set("已停止")
                elif kind == "timer_due":
                    if self.scheduler_is_current(event["version"]) and not self.signing:
                        self.logger.info("倒计时到达，开始执行定时签到")
                        self.launch_scheduled_sign()
                elif kind == "restart_scheduler":
                    if self.scheduler_is_current(event["version"]) and not self.signing:
                        self.start_scheduler_thread()
                self.events.task_done()
        except queue.Empty:
            pass
        self.root.after(150, self.consume_events)

    def show_log_menu(self, event: Any) -> None:
        """\u663e\u793a\u65e5\u5fd7\u6846\u53f3\u952e\u83dc\u5355\u3002"""
        try:
            self.log_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.log_menu.grab_release()

    def copy_log_selection(self) -> None:
        """\u590d\u5236\u65e5\u5fd7\u9009\u4e2d\u6587\u672c\uff1b\u672a\u9009\u62e9\u65f6\u590d\u5236\u5168\u90e8\u65e5\u5fd7\u3002"""
        try:
            try:
                text = self.log.get("sel.first", "sel.last")
            except TclError:
                text = self.log.get("1.0", "end-1c")
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            self.logger.info("\u5df2\u590d\u5236\u65e5\u5fd7\u5185\u5bb9")
        except Exception as exc:
            self.logger.error("\u590d\u5236\u65e5\u5fd7\u5931\u8d25\uff1a%s", exc)

    def clear_log(self) -> None:
        """\u6e05\u7a7a GUI \u65e5\u5fd7\uff0c\u4e0d\u5220\u9664\u65e5\u5fd7\u6587\u4ef6\u3002"""
        try:
            self.log.configure(state="normal")
            self.log.delete("1.0", END)
            self.log.configure(state="disabled")
            self.logger.info("GUI \u65e5\u5fd7\u5df2\u6e05\u7a7a")
        except TclError:
            pass

    def refresh_countdown(self) -> None:
        """每秒使用北京时间刷新下次签到倒计时。"""
        if self.closing:
            return
        current = now_bj()
        with self.guard:
            target = parse_bj(self.state.get("next_sign_time", ""))
            signed_today = self.state.get("last_sign_date") == current.date().isoformat()
        if current.date() != self.displayed_day:
            self.displayed_day = current.date()
            if not signed_today:
                self.set_today_status("未签到")
                self.reward_var.set("—")
                if self.scheduler_enabled and not self.signing:
                    self.status_var.set("等待定时签到")
        if not target:
            self.countdown_var.set("未安排")
        else:
            remaining = max(0, math.ceil((target - current).total_seconds()))
            days, rem = divmod(remaining, 86400)
            hours, rem = divmod(rem, 3600)
            minutes, seconds = divmod(rem, 60)
            self.countdown_var.set(f"{days}天 {hours:02d}:{minutes:02d}:{seconds:02d}")
        # 使用单调时间驱动五分钟刷新，不受系统校时或跨日影响；到期签到优先。
        if (self.scheduler_enabled and self.refresh_enabled and not self.signing
                and not self.cancel_event.is_set() and not self.refresh_stop.is_set()
                and (target is None or current < target)
                and time.monotonic() >= self.next_refresh_at):
            self.next_refresh_at = time.monotonic() + REFRESH_INTERVAL_SECONDS
            self.refresh_wake.set()
        self.root.after(1000, self.refresh_countdown)

    def close(self) -> None:
        """设置停止事件并关闭程序。"""
        self.closing = True
        self.stop_refresh(log=False)
        self.cancel_event.set()
        self.stop_event.set()
        self.logger.info("程序退出")
        for thread in threading.enumerate():
            if thread.name in ("RiverNexusSign", "RiverNexusScheduler", "RiverNexusRefresh") and thread is not threading.current_thread():
                thread.join(timeout=1)
        for callback_id in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback_id)
        logging.shutdown()
        self.root.destroy()


def main() -> None:
    """初始化本地运行文件并启动 Tk 主循环。"""
    ensure_files()
    root = Tk()
    try:
        App(root)
        root.mainloop()
    except Exception:
        logger = logging.getLogger("rivernexus")
        logger.exception("GUI 启动失败")
        logger.error("\u7a0b\u5e8f\u542f\u52a8\u5931\u8d25\uff0c\u8bf7\u68c0\u67e5\u7a0b\u5e8f\u76ee\u5f55\u6743\u9650")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        from release_smoke import run_runtime_smoke
        raise SystemExit(run_runtime_smoke(sys.modules[__name__], Path(sys.argv[2]).resolve()))
    main()
