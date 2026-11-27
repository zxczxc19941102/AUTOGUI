# -*- coding: utf-8 -*-
"""RiverNexus 自动签到：Tkinter GUI、北京时间随机定时及标准库 HTTP API。"""
from __future__ import annotations

import configparser
import http.cookiejar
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
import urllib.error
import urllib.request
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
WELFARE_URL = "https://rivernexus.vip/welfare"
LOGIN_API = "/api/user/login"
CHECKIN_API = "/api/user/checkin"
API_TIMEOUT_SECONDS = 8
RETRY_INTERVAL = timedelta(hours=1)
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


class DailyFileHandler(logging.Handler):
    """按北京时间日期写入每日 UTF-8 日志。"""
    def __init__(self) -> None:
        super().__init__()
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
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    self.stream = (LOG_DIR / f"log_{day}.log").open("a", encoding="utf-8")
                    self.day = day
                self.stream.write(self.format(record) + "\n")
                self.stream.flush()
            except Exception:
                self.handleError(record)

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
    """配置文件与 GUI 双通道日志。"""
    logger = logging.getLogger("rivernexus")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    formatter = BeijingFormatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler, gui_handler = DailyFileHandler(), GuiLogHandler(events)
    file_handler.setFormatter(formatter)
    gui_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(gui_handler)
    return logger


class SignError(RuntimeError):
    """登录、接口或签到操作失败。"""



class NetworkError(SignError):
    """网络连接、代理或请求超时。"""


class HttpStatusError(SignError):
    """保留服务器返回的 HTTP 状态码。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def api_message(data: dict[str, Any], default: str) -> str:
    """只提取服务器提示和错误代码，不向日志输出完整响应或令牌。"""
    error = data.get("error")
    nested = error if isinstance(error, dict) else {}
    message = data.get("message") or nested.get("message")
    if not isinstance(message, str) or not message.strip():
        message = error if isinstance(error, str) and error.strip() else default
    code = data.get("code") or nested.get("code")
    if isinstance(code, (str, int)) and not isinstance(code, bool):
        return f"{message}（错误代码：{code}）"
    return message


def request_json(opener: Any, path: str, method: str, payload: dict[str, Any] | None,
                 token: str = "", cancel: threading.Event | None = None) -> dict[str, Any]:
    """请求最新 JSON 数据，并在收发前后检查取消状态。"""
    if cancel and cancel.is_set():
        raise SignError("\u64cd\u4f5c\u5df2\u505c\u6b62")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
        "Origin": SITE_HOME.rstrip("/"),
        "Referer": SITE_HOME,
        # 每次福利状态读取都要求源站返回最新结果，避免跨日沿用缓存。
        "Cache-Control": "no-cache, no-store, max-age=0",
        "Pragma": "no-cache",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request_url = SITE_HOME.rstrip("/") + path
    if method == "GET" and path == CHECKIN_API:
        # 唯一查询参数可绕过 CDN/反向代理对今日签到状态的旧缓存。
        request_url += f"?_fresh={time.time_ns()}"
    request = urllib.request.Request(request_url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=API_TIMEOUT_SECONDS) as response:
            status = response.status
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            body_data = json.loads(text)
        except json.JSONDecodeError:
            body_data = {}
        if not isinstance(body_data, dict):
            body_data = {}
        message = api_message(body_data, exc.reason or f"HTTP {exc.code}")
        if exc.code in (401, 403):
            raise SignError(f"\u8d26\u53f7\u6216\u5bc6\u7801\u9519\u8bef\uff0c\u6216\u767b\u5f55\u5df2\u5931\u6548\uff08HTTP {exc.code}\uff09\uff1a{message}") from exc
        raise HttpStatusError(exc.code, f"\u670d\u52a1\u5668\u9519\u8bef\uff08HTTP {exc.code}\uff09\uff1a{message}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None) or str(exc)
        raise NetworkError(f"\u7f51\u7edc\u8fde\u63a5\u5931\u8d25\uff1a{reason}") from exc
    if cancel and cancel.is_set():
        raise SignError("操作已停止")
    try:
        data = json.loads(text) if text else {}
    except json.JSONDecodeError as exc:
        raise SignError(f"\u670d\u52a1\u5668\u8fd4\u56de\u975e JSON \u6570\u636e\uff08HTTP {status}\uff09\uff1a{text[:300]}") from exc
    if not isinstance(data, dict):
        raise SignError("\u670d\u52a1\u5668\u54cd\u5e94\u683c\u5f0f\u9519\u8bef\uff1a\u9884\u671f JSON \u5bf9\u8c61")
    data.setdefault("_http_status", status)
    if status >= 400:
        raise SignError(f"\u670d\u52a1\u5668\u9519\u8bef\uff08HTTP {status}\uff09\uff1a{data.get('message') or data.get('error') or '\u8bf7\u6c42\u5931\u8d25'}")
    return data


def request_with_fallback(direct_opener: Any, proxy_opener: Any | None, path: str, method: str,
                          payload: dict[str, Any] | None, token: str,
                          cancel: threading.Event, logger: logging.Logger,
                          retry_login_conflict_via_proxy: bool = False) -> dict[str, Any]:
    """\u4f18\u5148\u76f4\u8fde\uff1b\u76f4\u8fde\u7f51\u7edc\u5931\u8d25\u540e\u8bb0\u5f55\u9519\u8bef\u5e76\u5207\u6362\u672c\u5730\u4ee3\u7406\u3002"""
    try:
        logger.info("\u63a5\u53e3\u8bf7\u6c42\u4f18\u5148\u4f7f\u7528\u76f4\u8fde\uff08\u4e0d\u7ecf\u4ee3\u7406\uff09\uff1a%s %s", method, path)
        return request_json(direct_opener, path, method, payload, token, cancel)
    except HttpStatusError as direct_error:
        if (direct_error.status != 409 or not retry_login_conflict_via_proxy
                or path != LOGIN_API or method != "POST"):
            raise
        if proxy_opener is None:
            raise SignError(f"{direct_error}\uff1b\u672a\u68c0\u6d4b\u5230\u53ef\u7528\u7684\u7cfb\u7edf\u4ee3\u7406\uff0c\u65e0\u6cd5\u5207\u6362\u7f51\u7edc\u8def\u7531") from direct_error
        logger.warning("\u76f4\u8fde\u767b\u5f55\u8fd4\u56de HTTP 409\uff0c\u6539\u4f7f\u7528\u7cfb\u7edf\u4ee3\u7406\u91cd\u8bd5\u767b\u5f55")
        try:
            result = request_json(proxy_opener, path, method, payload, token, cancel)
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
            result = request_json(proxy_opener, path, method, payload, token, cancel)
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

def sign_once(username: str, password: str, cancel: threading.Event, logger: logging.Logger) -> dict[str, Any]:
    """每轮全新登录并提交一次签到；状态查询只用于刷新统计，不能跳过提交。"""
    cookie_jar = http.cookiejar.CookieJar()
    token = ""
    try:
        if cancel.is_set():
            raise SignError("操作已停止")
        # Cookie、令牌和 opener 只属于本轮；不从文件或上一轮恢复登录态。
        direct_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(cookie_jar),
        )
        system_proxies = urllib.request.getproxies()
        usable_proxies = {scheme: value for scheme, value in system_proxies.items()
                          if scheme in {"http", "https"} and value}
        proxy_opener = (
            urllib.request.build_opener(
                urllib.request.ProxyHandler(usable_proxies),
                urllib.request.HTTPCookieProcessor(cookie_jar),
            )
            if usable_proxies else None
        )
        logger.info("已创建全新登录会话，不复用 Cookie、令牌或旧签到查询结果")
        logger.info("正在登录 %s", "https://rivernexus.vip/sign-in")
        login = request_with_fallback(
            direct_opener, proxy_opener, LOGIN_API, "POST",
            {"username": username, "password": password}, "", cancel, logger,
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

        # 不读取本地日期或 GET 的已签到标志来短路，直接执行与手动按钮相同的 POST。
        logger.info("执行立即签到接口：POST %s", CHECKIN_API)
        result = request_with_fallback(
            direct_opener, proxy_opener, CHECKIN_API, "POST", {}, token, cancel, logger,
        )
        if cancel.is_set():
            raise SignError("操作已停止")
        message = api_message(result, "服务器未返回签到提示")
        # 含“已签到”的失败响应也不是成功证据，不能将它记为今天成功或排到次日。
        if result.get("success") is not True:
            raise SignError(f"签到接口返回失败（HTTP {result.get('_http_status', '?')}）：{message}")
        already = "已签到" in message or "已经签到" in message
        reward_data = result.get("data") if result.get("data") is not None else result
        reward = extract_reward(reward_data, message)
        stats = parse_welfare_stats(result)
        if already:
            logger.info("服务器确认今日已签到：%s；本次奖励：%s", message, reward)
        else:
            logger.info("签到成功，奖励：%s；服务器提示：%s", reward, message)

        # POST 已成功后才重新拉取无缓存统计；统计失败不应抹掉已确认的签到结果。
        try:
            logger.info("刷新福利签到统计：%s", WELFARE_URL)
            status = request_with_fallback(
                direct_opener, proxy_opener, CHECKIN_API, "GET", None, token, cancel, logger,
            )
            if cancel.is_set():
                raise SignError("操作已停止")
            if status.get("success") is not True:
                raise SignError(api_message(status, "服务器拒绝读取签到统计"))
            refreshed = parse_welfare_stats(status)
            for key, value in refreshed.items():
                if value not in {"—", "?", "N/A", "未识别"}:
                    stats[key] = value
        except Exception as exc:
            if cancel.is_set():
                raise SignError("操作已停止") from exc
            logger.warning("签到已成功，统计刷新失败：%s", exc)
        return {"already": already, "reward": reward, "message": message, "stats": stats}
    finally:
        # 只清理本应用的会话，不影响网页浏览器或撤销账号的其他服务端会话。
        cookie_jar.clear()
        token = ""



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
        self.today_var = StringVar(value="已签到" if signed_today else "未签到")
        self.reward_var = StringVar(value=(self.state.get("last_amount") or "—") if signed_today else "—")
        self.next_var = StringVar(value=self.state.get("next_sign_time") or "未安排")
        self.countdown_var = StringVar(value="未安排")
        self.streak_var = StringVar(value="—")
        self.month_var = StringVar(value="—")
        self.total_var = StringVar(value="—")
        rows = (("今日签到", self.today_var), ("本次奖励", self.reward_var), ("累计签到", self.streak_var),
                ("本月获得", self.month_var), ("累计获得", self.total_var), ("下次签到", self.next_var), ("倒计时", self.countdown_var))
        for idx, (label, var) in enumerate(rows):
            row, col = divmod(idx, 2)
            ttk.Label(stats, text=label + "：").grid(row=row, column=col * 2, sticky="w", padx=(4, 2), pady=3)
            ttk.Label(stats, textvariable=var).grid(row=row, column=col * 2 + 1, sticky="w", padx=(0, 15), pady=3)

        log_frame = ttk.LabelFrame(outer, text="运行日志", padding=8)
        log_frame.pack(fill="both", expand=True)
        self.log = ScrolledText(log_frame, wrap="word", state="disabled", height=12, bg="#111111", fg="#b7f7b7", insertbackground="#b7f7b7", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)
        self.log_menu = Menu(self.root, tearoff=False)
        self.log_menu.add_command(label="\u590d\u5236", command=self.copy_log_selection)
        self.log_menu.add_command(label="\u6e05\u7a7a", command=self.clear_log)
        self.log.bind("<Button-3>", self.show_log_menu)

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
        return username, password

    def launch_sign(self, source: str, credentials: tuple[str, str] | None = None) -> bool:
        """从手动或定时入口启动同一个后台签到线程。"""
        if self.signing:
            return False
        try:
            username, password = credentials if credentials is not None else self.save_credentials()
        except Exception as exc:
            self.logger.error("输入校验失败：%s", exc)
            self.status_var.set("输入错误，请查看日志")
            return False
        self.signing = True
        self.sign_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        self.random_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.status_var.set("正在签到")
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
        self.cancel_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled" if self.scheduler_enabled else "normal")
        self.stop_btn.configure(state="normal" if self.scheduler_enabled else "disabled")
        self.random_btn.configure(state="normal" if self.scheduler_enabled else "disabled")

    def sign_worker(self, username: str, password: str, source: str, source_version: int | None = None) -> None:
        """共用登录签到流程；成功续排次日，任何未取消的失败一小时后再试。"""
        rearm = False
        try:
            result = sign_once(username, password, self.cancel_event, self.logger)
            if self.cancel_event.is_set():
                raise SignError("签到任务已停止")
            finished_at = now_bj()
            today = finished_at.date().isoformat()
            target = random_next_day(finished_at)
            with self.guard:
                self.state.update(last_sign_date=today, last_sign_time=fmt(finished_at), last_amount=result["reward"], next_sign_time=fmt(target))
                write_state(self.state)
            self.events.put({"type": "signed", "already": result["already"], "reward": result["reward"], "message": result["message"], "stats": result["stats"], "next": fmt(target)})
            rearm = source == "timer"
        except Exception as exc:
            if self.cancel_event.is_set():
                self.logger.info("签到任务已停止")
                self.emit_status(status="已停止")
            else:
                error_text = str(exc)
                if isinstance(exc, SignError):
                    self.logger.error("签到失败：%s", error_text)
                else:
                    self.logger.exception("签到失败：%s", error_text)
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
            self.save_credentials()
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
        self.status_var.set("定时运行中")
        self.logger.info("定时任务已启动")

    def stop_scheduler(self) -> None:
        """停止定时轮询，不影响手动签到。"""
        self.scheduler_enabled = False
        self.schedule_version += 1
        self.stop_event.set()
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
    def immediate_stop(self) -> None:
        """\u7acb\u5373\u8bf7\u6c42\u505c\u6b62\u5f53\u524d\u7b7e\u5230\u53ca\u5b9a\u65f6\u8f6e\u8be2\u3002"""
        self.cancel_event.set()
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
                elif kind == "signed":
                    self.today_var.set("已签到")
                    self.reward_var.set(event["reward"])
                    stats = event["stats"]
                    self.streak_var.set(stats["streak"])
                    self.month_var.set(stats["month"])
                    self.total_var.set(stats["total"])
                    self.next_var.set(event["next"])
                    self.status_var.set("今日已签到")
                    self.logger.info("签到状态：%s；本次奖励：%s；原文：%s", "此前已签到" if event["already"] else "签到成功", event["reward"], event["message"])
                    if not self.stop_event.is_set() and self.scheduler_enabled:
                        self.stop_btn.configure(state="normal")
                        self.random_btn.configure(state="normal")
                elif kind == "auth_failed":
                    self.today_var.set("\u767b\u5f55\u5931\u8d25")
                    self.status_var.set("\u8d26\u53f7\u6216\u5bc6\u7801\u9519\u8bef")
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    self.random_btn.configure(state="disabled")
                elif kind == "failed":
                    self.today_var.set("签到失败")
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
                self.today_var.set("未签到")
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
        self.root.after(1000, self.refresh_countdown)

    def close(self) -> None:
        """设置停止事件并关闭程序。"""
        self.closing = True
        self.cancel_event.set()
        self.stop_event.set()
        self.logger.info("程序退出")
        for thread in threading.enumerate():
            if thread.name in ("RiverNexusSign", "RiverNexusScheduler") and thread is not threading.current_thread():
                thread.join(timeout=1)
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
        logging.exception("GUI 启动失败")
        logging.error("\u7a0b\u5e8f\u542f\u52a8\u5931\u8d25\uff0c\u8bf7\u68c0\u67e5\u7a0b\u5e8f\u76ee\u5f55\u6743\u9650")


if __name__ == "__main__":
    main()
