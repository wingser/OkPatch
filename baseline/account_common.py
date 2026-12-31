# -*- coding: utf-8 -*-
"""账号循环、登录校验、Cookie 拆分和收益缓存。各活动脚本共用，青龙不要给这个文件加定时任务。"""

import atexit
import base64
import contextlib
import hashlib
import hmac
import json
import os
import random
import re
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Type
from urllib.parse import parse_qsl, quote, unquote, urlparse

import requests

from proxy_pool import HotSkip, ProxyError, pool


REQUEST_GAP_DEFAULT = 3
ACCOUNT_ATTEMPTS = 2
ACCOUNT_RETRY_SECONDS = 20
NOTICE_BAR = "================"
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
UTILS_DIR = os.path.join(ROOT_DIR, "utils")
# 明文仓库的任务模块在 utils，按模块名导入。加密目录里它们从密文加载，utils 下没有 .py。
if os.path.isfile(os.path.join(UTILS_DIR, "edge_bridge.py")) and UTILS_DIR not in sys.path:
    sys.path.append(UTILS_DIR)
ACCOUNT_CACHE_DIR = os.path.join(ROOT_DIR, "cache", "accounts")
EARNINGS_DIR = os.path.join(ROOT_DIR, "cache", "earnings")
EARNINGS_KEEP_DAYS = 3
EARNINGS_KEEP_MONTHS = 6
EARNINGS_TZ = timezone(timedelta(hours=8))


def request_gap_seconds() -> int:
    """每次请求成功后的额外等待。JD_REQUEST_GAP 不填或无法识别时用 3 秒。"""
    raw = os.environ.get("JD_REQUEST_GAP", "").strip()
    if not raw:
        return REQUEST_GAP_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        print(f"JD_REQUEST_GAP={raw} 无法识别，按 {REQUEST_GAP_DEFAULT} 秒")
        return REQUEST_GAP_DEFAULT
    if value < 0:
        print(f"JD_REQUEST_GAP={value} 小于 0，按 {REQUEST_GAP_DEFAULT} 秒")
        return REQUEST_GAP_DEFAULT
    return value


REQUEST_GAP_SECONDS = request_gap_seconds()

# 这些字段随账号走，不能拿别的号或脚本内置值顶上。
REQUIRED_FIELDS = (
    ("pt_key", "pt_key"),
    ("pt_pin", "pt_pin"),
    ("user_agent", "User-Agent"),
    ("uuid", "uuid"),
    ("eid_token", "x-api-eid-token"),
    ("d_brand", "d_brand"),
    ("d_model", "d_model"),
    ("os_version", "osVersion"),
    ("build", "build"),
    ("client_version", "clientVersion"),
)

# 安卓新版原生请求经常不带明文 uuid，uuid / d_brand / osVersion 也常是密文。
# 安卓账号不卡 uuid。机型、系统版本、品牌从同一份抓包的 UA 和 partner 补。
ANDROID_REQUIRED_FIELDS = (
    ("pt_key", "pt_key"),
    ("pt_pin", "pt_pin"),
    ("user_agent", "User-Agent"),
    ("eid_token", "x-api-eid-token"),
    ("d_brand", "d_brand"),
    ("d_model", "d_model"),
    ("os_version", "osVersion"),
    ("build", "build"),
    ("client_version", "clientVersion"),
)

# 只有部分脚本需要的字段：账号级不卡，由真正会发它的脚本在运行时校验。
# 目前只有 wg-sdk-token（wegame / ttgjd / ap 活动 / yyy / 金融 / 捕鱼 这几条线发它）。
CONDITIONAL_FIELDS = (
    ("wg_token", "wg-sdk-token"),
)

# build / clientVersion 在 UA 里都有，账号缓存缺这两项时就地解析，不让整条账号被判不完整。
_BUILD_IN_UA = re.compile(r"appBuild/(\d{4,8})")
_CLIENT_IN_UA = re.compile(r"jdapp;[^;]*;([^;]+);")
# iPhone 是 CPU iPhone OS 18_5，iPad 是 CPU OS 15_8_8。
_IOS_OS_IN_UA = re.compile(r"(?:iPhone OS|CPU OS) (\d+)[_.](\d+)")
# 安卓 jdapp UA 里的系统版本和机型，例如 Android 15; V2231A Build/...
_ANDROID_OS_IN_UA = re.compile(r"Android (\d+(?:\.\d+)?)")
_ANDROID_MODEL_IN_UA = re.compile(r"Android [\d.]+; ([^;]+?)(?: Build/|; wv|\))")

_current: ContextVar[Optional["DeviceProfile"]] = ContextVar("jd_device_profile", default=None)


def running_script_head() -> str:
    main = sys.modules.get("__main__")
    path = str(getattr(main, "__file__", "") or "")
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read(4000)
    except OSError:
        return ""


def running_task_name() -> str:
    """入口文件头里的 new Env('名称')。"""
    matched = re.search(r"""new Env\(\s*['"](.+?)['"]\s*\)""", running_script_head())
    return matched.group(1).strip() if matched else ""


def running_script_version() -> str:
    """入口文件头里的 版本：yyyyMMdd。每个脚本各记各的。"""
    matched = re.search(r"版本：(\d{8})", running_script_head())
    return matched.group(1) if matched else ""


def running_script_file() -> str:
    """当前入口脚本的文件名。"""
    main = sys.modules.get("__main__")
    path = str(getattr(main, "__file__", "") or "")
    return os.path.basename(path)


def notify(*lines: str) -> None:
    """运行前的通知板块。先版本号，再任务名称，后面是作者说明和环境变量。"""
    print(NOTICE_BAR)
    version = running_script_version()
    if version:
        print(f"版本：{version}")
    name = running_task_name()
    if name:
        print(f"任务：{name}")
    for line in lines:
        for part in str(line or "").splitlines():
            text = part.strip()
            if text:
                print(text)
    print(NOTICE_BAR)
    sys.stdout.flush()


_finish_ran = False
_finish_armed = False
_accounts_announced = False
_author_started = False
_author_thread = None
_run_status = "ok"
_run_message = ""
_run_failed: Optional[int] = None
_run_total: Optional[int] = None
_expired_pins: List[str] = []
_earnings_reports: List[Tuple[str, List[str]]] = []
_earnings_merged: List[str] = []
_run_pins: List[str] = []
_run_earnings: Dict[str, Dict[str, Any]] = {}
_run_started = datetime.now(EARNINGS_TZ)


def note_run(
    status: str = "",
    message: str = "",
    failed: Optional[int] = None,
    total: Optional[int] = None,
) -> None:
    """记下这次运行的结果，结束时上报。失败和手动停止不会被后面的成功盖掉。"""
    global _run_status, _run_message, _run_failed, _run_total
    status = str(status or "").strip()
    if status == "ok" and _run_status != "ok":
        status = ""
    if status in ("skip", "stop") and _run_status not in ("ok", ""):
        status = ""
    if status:
        _run_status = status
    lines = [line.strip() for line in str(message or "").splitlines() if line.strip()]
    if lines:
        _run_message = lines[0][:200]
    if failed is not None:
        _run_failed = int(failed)
    if total is not None:
        _run_total = int(total)


def _report_run() -> None:
    """把这次脚本的完成情况发给作者服务器。没有地址、上报失败都不影响结束。"""
    try:
        import author_tasks
    except Exception as exc:
        print(f"完成情况没有上报：{exc}")
        return
    payload: Dict[str, Any] = {
        "script": running_script_file(),
        "name": running_task_name(),
        "version": running_script_version(),
        "status": _run_status,
    }
    if _run_message:
        payload["message"] = _run_message
    if _run_total is not None:
        payload["failed"] = 0 if _run_failed is None else _run_failed
        payload["total"] = _run_total
    assists = author_tasks.author_assists()
    if not author_tasks.had_tasks() and not assists:
        return
    tasks = author_tasks.task_results()
    if tasks:
        payload["tasks"] = tasks
        payload["need"] = sum(int(item.get("need") or 0) for item in tasks)
        payload["success"] = sum(int(item.get("success") or 0) for item in tasks)
    if assists:
        payload["assists"] = assists
        payload["assistOk"] = sum(1 for item in assists if item.get("ok"))
        payload["assistFail"] = sum(1 for item in assists if not item.get("ok"))
    author_tasks.report_run(payload)


def finish() -> None:
    """脚本结束事件。正常结束、报错退出和手动停止都进这里，只执行一次。消息通知写在这里。"""
    global _finish_ran
    if _finish_ran:
        return
    _finish_ran = True
    _join_author_tasks()
    _report_run()
    _push_expired_accounts()
    _push_run_earnings()
    _push_earnings_reports()


def queue_earnings_report(pin: str, lines: List[str]) -> None:
    """收益统计把一个账号的汇总交到结束事件，由这里按渠道推送。"""
    pin = unquote(str(pin or "")).strip()
    body = _kept_lines(lines)
    if pin and body:
        _earnings_reports.append((pin, body))


def queue_earnings_merged(lines: List[str]) -> None:
    """多个账号时，全部账号的表只附在 admin 那一条后面。"""
    global _earnings_merged
    _earnings_merged = _kept_lines(lines)


def _kept_lines(lines: List[str]) -> List[str]:
    body = [str(line).rstrip() for line in lines]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    return body if any(line.strip() for line in body) else []


def _remember_expired(pin: str) -> None:
    if pin and pin not in _expired_pins:
        _expired_pins.append(pin)


EXPIRE_MAIN_CHANNEL = "admin"
NOTIFY_CHANNEL_TYPES = {"pushplus", "bark", "wecom", "wecom_app"}


def _is_main_channel(name: str) -> bool:
    """名称以 admin 开头的都是主渠道，例如 admin、admin@bark。"""
    return str(name or "").startswith(EXPIRE_MAIN_CHANNEL)


def _route_name(name: str) -> str:
    """面板不允许渠道同名。同一个号再挂一种推送时，名称写成 pt_pin@bark，@ 后面的类型不参与对应。"""
    route, sep, suffix = name.rpartition("@")
    if sep and suffix in NOTIFY_CHANNEL_TYPES:
        return route.strip()
    return name


def _channel_pins(name: str) -> List[str]:
    """渠道名称里的 pt_pin。一个号就写一个，多个号用 & 或逗号分隔。"""
    pins = []
    for part in re.split(r"[&,\n，]+", _route_name(name)):
        pin = unquote(part).strip()
        if pin and pin not in pins:
            pins.append(pin)
    return pins


def _notify_label(kind: str) -> str:
    return {"bark": "Bark", "wecom": "企业微信", "wecom_app": "企业微信应用"}.get(kind, "Push++")


def _kept_channel(item: dict) -> Optional[dict]:
    kind = str(item.get("type") or "")
    if item.get("enabled") is False or kind not in NOTIFY_CHANNEL_TYPES or not item.get("id"):
        return None
    return {
        "id": int(item["id"]),
        "name": unquote(str(item.get("name") or "")).strip(),
        "type": kind,
    }


def _notify_channels(base: str, token: str) -> List[dict]:
    """已启用的 PushPlus、Bark 和企业微信。名称以 admin 开头的是主渠道，其他名称按 pt_pin 对应。"""
    headers = {"Authorization": "Bearer " + token}
    for path in ("/tasks/notification-channels", "/notifications"):
        try:
            resp = requests.get(base + path, headers=headers, timeout=15)
        except requests.RequestException:
            continue
        if resp.status_code != 200:
            continue
        try:
            rows = resp.json().get("data") or []
        except ValueError:
            continue
        found = [channel for channel in (_kept_channel(item) for item in rows) if channel]
        if found:
            return found
    return _daidai_notify_channels()


def _daidai_notify_channels() -> List[dict]:
    """脚本令牌列不了通知渠道。呆呆库里的 notify_channels 只读 id、名称和类型。"""
    for path in _daidai_db_candidates():
        if not os.path.isfile(path):
            continue
        try:
            conn = _sqlite_readonly(path)
        except sqlite3.Error:
            continue
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            if "notify_channels" not in tables:
                continue
            columns = [row[1] for row in conn.execute('PRAGMA table_info("notify_channels")')]
            lower = {str(name).lower(): name for name in columns}
            if not {"id", "name", "type"}.issubset(lower):
                continue
            enabled_sql = f'"{lower["enabled"]}"' if "enabled" in lower else "1"
            rows = conn.execute(
                f'SELECT "{lower["id"]}", "{lower["name"]}", "{lower["type"]}", {enabled_sql} '
                f'FROM "notify_channels"'
            ).fetchall()
        except sqlite3.Error:
            continue
        finally:
            conn.close()
        found = []
        for row_id, name, kind, enabled in rows:
            if not enabled:
                continue
            channel = _kept_channel({"id": row_id, "name": name, "type": kind, "enabled": enabled})
            if channel:
                found.append(channel)
        if found:
            return found
    return []


# 苹果推送整包上限 4KB。标题和渠道字段也占字节，正文留在 3000 字节以内。
BARK_BODY_BYTES = 3000
# 企业微信单条大约 4096 字节。标题和模板也占字节，正文留在 3800 以内。
WECOM_BODY_BYTES = 3800
WECOM_CHANNEL_TYPES = {"wecom", "wecom_app"}


def _bark_text(lines: List[str]) -> str:
    """Bark 不发按脚本展开的表格，只留标题、最近三天合计和有记录的月份。"""
    kept = []
    for line in lines:
        text = str(line).rstrip()
        stripped = text.strip()
        if stripped.startswith("|") or stripped.startswith("+"):
            continue
        if re.fullmatch(r"\d{4}\.\d{2}\s+-", stripped):
            continue
        kept.append(text)
    compact = []
    for index, line in enumerate(kept):
        if line.strip() == "----------------":
            nxt = next((item.strip() for item in kept[index + 1 :] if item.strip()), "")
            if not nxt or nxt.startswith("========"):
                continue
        if not line.strip() and (not compact or not compact[-1].strip()):
            continue
        compact.append(line)
    while compact and not compact[-1].strip():
        compact.pop()
    raw = "\n".join(compact).encode("utf-8")
    if len(raw) <= BARK_BODY_BYTES:
        return "\n".join(compact)
    note = "\n…"
    room = BARK_BODY_BYTES - len(note.encode("utf-8"))
    cut = raw[: max(room, 0)].decode("utf-8", errors="ignore")
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    return cut + note


def _clip_utf8(text: str, limit: int) -> str:
    """按 UTF-8 字节截断，避免企业微信拒收超长消息。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    note = "\n…"
    room = limit - len(note.encode("utf-8"))
    cut = raw[: max(room, 0)].decode("utf-8", errors="ignore")
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    return cut + note


def _notice_payload(kind: str, lines: List[str], markdown: bool) -> Tuple[List[str], str]:
    """PushPlus 的收益表走 markdown 代码块。Bark 只发合计。企业微信保留原文并截到能发出的长度。"""
    if kind == "bark":
        text = _bark_text(lines)
        return text.splitlines() if text else [], ""
    if kind in WECOM_CHANNEL_TYPES:
        text = "\n".join(lines)
        if markdown:
            text = "```\n" + text + "\n```"
        clipped = _clip_utf8(text, WECOM_BODY_BYTES)
        return clipped.splitlines() if clipped else [], ("markdown" if markdown else "")
    if markdown:
        return ["```"] + list(lines) + ["```"], "markdown"
    return list(lines), ""


def _send_channel_notice(
    base: str,
    token: str,
    channel: dict,
    pins: List[str],
    title: str,
    lines: List[str],
    markdown: bool = False,
) -> bool:
    body, content_type = _notice_payload(str(channel.get("type") or ""), lines, markdown)
    payload = {"title": title, "content": "\n".join(body), "channel_id": channel["id"]}
    if content_type:
        payload["content_type"] = content_type
    try:
        resp = requests.post(
            base + "/notifications/send",
            json=payload,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            timeout=15,
        )
    except requests.RequestException as exc:
        print(f"{title}没有发出: {exc}")
        return False
    if resp.status_code >= 400:
        detail = ""
        try:
            detail = str((resp.json() or {}).get("error") or "")
        except ValueError:
            detail = (resp.text or "")[:200]
        print(f"{title}没有发出: {detail or resp.status_code}")
        return False
    print(f"已推送{_notify_label(str(channel.get('type') or ''))}:{channel['name']},{','.join(pins)}")
    return True


def _push_plan(pins: List[str]) -> Optional[Tuple[str, str, List[dict], List[tuple]]]:
    """返回面板地址、令牌、全部 admin 渠道和按名称对上的渠道。不在呆呆面板里就返回空。"""
    base = os.environ.get("DAIDAI_API_BASE", "").strip().rstrip("/")
    token = os.environ.get("DAIDAI_TOKEN", "").strip()
    if not base or not token or not pins:
        return None
    channels = _notify_channels(base, token)
    admins = []
    own_groups = []
    for item in channels:
        if _is_main_channel(item["name"]):
            admins.append(item)
            continue
        matched = [pin for pin in pins if pin in _channel_pins(item["name"])]
        if matched:
            own_groups.append((item, matched))
    return base, token, admins, own_groups


def _push_expired_accounts() -> None:
    """过期账号都合并成一条推给 admin。同一个 Token 名下过期的号再合并成一条，额外推给那个 Token。

    发出去之后就从待推列表拿掉，结束时不会再发一遍。
    """
    if not _expired_pins:
        return
    pending = list(_expired_pins)
    plan = _push_plan(pending)
    if plan is None:
        return
    base, token, admins, own_groups = plan
    task = running_task_name()
    task_line = [f"任务：{task}"] if task else []
    lines = list(task_line)
    for pin in pending:
        lines.append(f"账号 {pin} 已过期，已禁用")
    sent = False
    if not admins:
        print(f"账号过期没有发出: 没有找到名称以{EXPIRE_MAIN_CHANNEL}开头的渠道")
    for channel in admins:
        sent = _send_channel_notice(base, token, channel, pending, "账号过期", lines) or sent
    for channel, pins in own_groups:
        extra = list(task_line)
        for pin in pins:
            extra.append(f"账号 {pin} 已过期，已禁用")
        sent = _send_channel_notice(base, token, channel, pins, "账号过期", extra) or sent
    if sent:
        for pin in pending:
            if pin in _expired_pins:
                _expired_pins.remove(pin)


def _push_earnings_reports() -> None:
    """收益统计：全部账号合并推给 admin，名称对上的号再额外推给对应 Token。"""
    if not _earnings_reports:
        return
    pins = [pin for pin, _lines in _earnings_reports]
    plan = _push_plan(pins)
    if plan is None:
        return
    base, token, admins, own_groups = plan
    by_pin = {pin: lines for pin, lines in _earnings_reports}

    def bundle(selected: List[str], merged: bool) -> List[str]:
        lines = []
        for pin in selected:
            if lines:
                lines.append("")
            lines.extend(by_pin.get(pin) or [])
        if merged and _earnings_merged:
            if lines:
                lines.append("")
            lines.extend(_earnings_merged)
        return lines

    if not admins:
        print(f"收益统计没有发出: 没有找到名称以{EXPIRE_MAIN_CHANNEL}开头的渠道")
    for channel in admins:
        _send_channel_notice(
            base, token, channel, pins, "收益统计", bundle(pins, True), True
        )
    for channel, matched in own_groups:
        _send_channel_notice(
            base, token, channel, matched, "收益统计", bundle(matched, False), True
        )


def _push_run_earnings_on() -> bool:
    """JD_PUSH_EARNINGS=1 时，脚本结束推这次运行领到的收益。不填则不推。"""
    flag = (os.environ.get("JD_PUSH_EARNINGS") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _note_run_pin(pin: str) -> None:
    pin = unquote(str(pin or "")).strip()
    if pin and pin != "unknown" and pin not in _run_pins:
        _run_pins.append(pin)


def _add_run_earnings(pin: str, beans: int, red: float, water: int, harvest: int) -> None:
    pin = unquote(str(pin or "")).strip()
    if not pin or pin == "unknown":
        return
    _note_run_pin(pin)
    slot = _run_earnings.setdefault(pin, {"beans": 0, "red": 0.0, "water": 0, "harvest": 0})
    slot["beans"] = int(slot.get("beans") or 0) + beans
    slot["red"] = round(float(slot.get("red") or 0) + red, 2)
    slot["water"] = int(slot.get("water") or 0) + water
    slot["harvest"] = int(slot.get("harvest") or 0) + harvest


def _run_earnings_title() -> str:
    """一键完成拉起的子脚本，标题带这个号已经处理到的任务进度。"""
    title = "本次收益"
    if (os.environ.get("JD_ONEKEY_SESSION") or "").strip() != "1":
        return title
    progress = (os.environ.get("JD_ONEKEY_PROGRESS") or "").strip()
    if re.fullmatch(r"[1-9]\d*/[1-9]\d*", progress):
        title += f"（{progress}）"
    return title


def _run_earnings_lines(pins: List[str]) -> List[str]:
    lines: List[str] = []
    task = running_task_name()
    if task:
        lines.append(f"任务：{task}")
    lines.append(f"开始时间：{_run_started.strftime('%y-%m-%d %H:%M:%S')}")
    for pin in pins:
        if lines:
            lines.append("")
        slot = _run_earnings.get(pin) or {}
        lines.append(f"账号 {pin}")
        lines.append(f"账号收益：京豆🥔 x{int(slot.get('beans') or 0)}")
        water = int(slot.get("water") or 0)
        if water:
            lines.append(f"账号收益：水滴💧 x{water}")
        harvest = int(slot.get("harvest") or 0)
        if harvest:
            lines.append(f"账号收益：收获值🟢 x{harvest}")
        red = float(slot.get("red") or 0)
        if red:
            lines.append(f"账号收益：红包🧧 x{earnings_money(red)}")
    return lines


def _push_run_earnings() -> None:
    """开关打开时，把这次运行各账号领到的收益推出去。没有跑过账号就不推。"""
    if not _push_run_earnings_on():
        return
    pins = list(_run_pins)
    for pin in _run_earnings:
        if pin not in pins:
            pins.append(pin)
    if not pins:
        return
    plan = _push_plan(pins)
    if plan is None:
        return
    base, token, admins, own_groups = plan
    if not admins:
        print(f"本次收益没有发出: 没有找到名称以{EXPIRE_MAIN_CHANNEL}开头的渠道")
    title = _run_earnings_title()
    for channel in admins:
        _send_channel_notice(base, token, channel, pins, title, _run_earnings_lines(pins), True)
    for channel, matched in own_groups:
        _send_channel_notice(base, token, channel, matched, title, _run_earnings_lines(matched), True)


def _stop_signal(signum: int, _frame: Any) -> None:
    note_run("stop", "手动停止")
    finish()
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + int(signum))


def _arm_finish() -> None:
    """Ctrl+C 和 SIGTERM 也进 finish。进程正常退出时 atexit 再兜一次。"""
    global _finish_armed
    if _finish_armed:
        return
    _finish_armed = True
    atexit.register(finish)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _stop_signal)
        except (OSError, ValueError):
            continue


class NoAccounts(ValueError):
    """没有可运行的账号，或 JD_COOKIE 读不出账号。抛出前不要再打印，run_entry 只打印这一句就退出。"""

    def __init__(self, message: str = "没有可运行的账号"):
        super().__init__(message)


class _LoginHot:
    """登录校验碰上火爆。布尔值为假，方便旧的 `if not check_login` 直接跳过，但不算运行失败。"""

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "LOGIN_HOT"


LOGIN_HOT = _LoginHot()


def in_author_task() -> bool:
    """当前是不是作者任务线程。这个线程里的例行日志不打到脚本输出里。"""
    try:
        import author_tasks
    except Exception:
        return False
    return bool(getattr(author_tasks._in_author, "active", False))


def _start_author_tasks() -> None:
    """每个进程只问一次作者服务器。有点名的活动就另起线程，当前定时任务继续跑。"""
    global _author_started, _author_thread
    if _author_started:
        return
    _author_started = True
    try:
        import author_tasks
    except Exception:
        return
    try:
        _author_thread = author_tasks.start_in_thread()
    except Exception as exc:
        if author_tasks.SHOW_LOG:
            print(f"作者任务没有启动：{exc}")


def _join_author_tasks() -> None:
    """等作者任务线程结束再进 finish，收益和过期通知才收得全。"""
    thread = _author_thread
    if thread is None or thread is threading.current_thread() or not thread.is_alive():
        return
    thread.join()


def run_entry(action: Callable[[], None], errors: Tuple[Type[BaseException], ...] = ()) -> None:
    """每个入口脚本的结束入口。action 结束、报错或手动停止后进入 finish。火爆只打印，进程正常退出。"""
    global _run_started
    _run_started = datetime.now(EARNINGS_TZ)
    # 青龙把输出接到管道上，默认要攒满一块才写进日志。按行刷出，避免日志停在版本号上。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(line_buffering=True)
        except (OSError, ValueError):
            continue
    try:
        import author_tasks

        author_tasks.ensure_repo()
    except Exception:
        pass
    _arm_finish()
    try:
        try:
            action()
        except HotSkip as exc:
            print(exc)
            note_run("skip", str(exc))
        except (NoAccounts,) + tuple(errors) as exc:
            print(exc)
            if "火爆" not in str(exc):
                note_run("fail", str(exc))
                sys.exit(1)
            note_run("skip", str(exc))
        except Exception as exc:
            if "火爆" not in str(exc):
                note_run("fail", str(exc))
                raise
            print(exc)
            note_run("skip", str(exc))
    finally:
        _join_author_tasks()
        finish()


def pause(seconds: int, reason: str = "") -> None:
    if reason:
        print(f"等待 {seconds} 秒：{reason}")
    time.sleep(seconds)


def _descendant_pids(pid: int) -> List[int]:
    path = f"/proc/{pid}/task/{pid}/children"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return []
    found = []
    for part in text.split():
        try:
            child = int(part)
        except ValueError:
            continue
        found.append(child)
        found.extend(_descendant_pids(child))
    return found


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    for child in reversed(_descendant_pids(pid)):
        try:
            os.kill(child, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _browser_profile_dir(pid: int) -> str:
    return os.path.join(tempfile.gettempdir(), f"farm_browser_{pid}")


def _drop_browser_profile(pid: int) -> None:
    if pid <= 0:
        return
    path = _browser_profile_dir(pid)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def close_signed_browser(proc: subprocess.Popen, timeout: float = 8) -> None:
    """先结束签名进程的输入，让它关掉 Chromium。超时再按进程树杀掉。"""
    pid = proc.pid or 0
    try:
        if proc.poll() is None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                _kill_process_tree(pid)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        if proc.poll() is not None:
            _drop_browser_profile(pid)


class DeviceProfile:
    """一个账号自己的登录态和设备信息，全部来自该账号的抓包。"""

    def __init__(self, **fields: str):
        self.pt_key = fields.get("pt_key", "")
        self.pt_pin = fields.get("pt_pin", "")
        self.user_agent = fields.get("user_agent", "")
        self.uuid = fields.get("uuid", "")
        self.openudid = fields.get("openudid", "") or fields.get("uuid", "")
        self.eid_token = fields.get("eid_token", "")
        self.wg_token = fields.get("wg_token", "")
        self.d_brand = fields.get("d_brand", "")
        self.d_model = fields.get("d_model", "")
        self.os_version = fields.get("os_version", "")
        self.build = fields.get("build", "")
        self.screen = fields.get("screen", "")
        self.client_version = fields.get("client_version", "")
        # 安卓农场页的渠道。iPhone 抓包是空的，缺了不卡账号。
        self.partner = fields.get("partner", "")
        # 抓 ck 时顺带记下的真实定位：地址编号和经纬度。只有守护豆田用，缺了也不卡账号。
        self.area = fields.get("area", "")
        self.longitude = fields.get("longitude", "")
        self.latitude = fields.get("latitude", "")
        # tttparams 原文（Referer 或请求体 fullUrl 上那段 base64 JSON）。经纬度由它解出来，
        # 保留原文是为了以后要别的字段（gps_area/model/scale…）时不用重抓。
        self.tttparams = fields.get("tttparams", "")
        # 网关常见参数，部分活动接口要带
        self.network_type = fields.get("network_type", "")
        self.platform = fields.get("platform", "")
        self.lang = fields.get("lang", "")
        # 其余业务参数整包（JSON 字符串），避免「抓到但没存」
        self.extra = fields.get("extra", "")
        # ck 的取证信息：什么时候抓到的、当时校验有没有通过、昵称是什么。
        # 不参与 REQUIRED_FIELDS 校验，只给续期巡检和报表用。
        self.verified = fields.get("verified", "")
        self.verified_at = fields.get("verified_at", "")
        self.pt_key_at = fields.get("pt_key_at", "")
        self.nickname = fields.get("nickname", "")
        # 快递小哥微信身份。只这个脚本用，缺了不卡别的账号。
        self.union_id = fields.get("union_id", "")
        # build / clientVersion 就在 UA 里，缺了就地补，别让整条账号被判定不完整。
        if not self.build:
            matched = _BUILD_IN_UA.search(self.user_agent or "")
            if matched:
                self.build = matched.group(1)
        matched = _CLIENT_IN_UA.match(self.user_agent or "")
        ua_version = matched.group(1) if matched else ""
        # 导入串末尾常带 clientVersion=1.0.0，App 版本以 jdapp UA 为准。
        if ua_version and (not self.client_version or self.client_version == "1.0.0"):
            self.client_version = ua_version
        if not self.os_version:
            ios_os = _IOS_OS_IN_UA.search(self.user_agent or "")
            if ios_os:
                self.os_version = f"{ios_os.group(1)}.{ios_os.group(2)}"
        self._fill_android_from_capture()
        # 只用于这次解析的提示，不写入账号缓存。
        self.raw_user_agent = ""
        self.cipher_fields: List[str] = []

    def is_android(self) -> bool:
        """UA 以 jdapp;android 开头的是安卓号。"""
        return (self.user_agent or "").lower().startswith("jdapp;android")

    def _fill_android_from_capture(self) -> None:
        """安卓明文机型经常只出现在 UA 和 partner 里，缺了就从同一份抓包补上。"""
        if not self.is_android():
            return
        ua = self.user_agent or ""
        if not self.os_version:
            matched = _ANDROID_OS_IN_UA.search(ua)
            if matched:
                self.os_version = matched.group(1)
        if not self.d_model:
            matched = _ANDROID_MODEL_IN_UA.search(ua)
            if matched:
                model = matched.group(1).strip()
                if model and model.lower() != "wv":
                    self.d_model = model
        if not self.d_brand and self.partner and self.partner != "-1":
            brand = _plain(self.partner, r"[A-Za-z0-9 ._-]{2,20}")
            if brand:
                self.d_brand = brand

    @property
    def cookie(self) -> str:
        pin = self.pt_pin
        # 缓存里的中文 pin 是解码后的。Cookie 头只能是 latin-1，按京东原样百分号编码。
        if any(ord(ch) > 255 for ch in pin):
            pin = quote(pin, safe="")
        return f"pt_key={self.pt_key};pt_pin={pin};"

    def missing(self) -> List[str]:
        absent = []
        required = ANDROID_REQUIRED_FIELDS if self.is_android() else REQUIRED_FIELDS
        for attr, label in required:
            if not str(getattr(self, attr, "") or "").strip():
                absent.append(label)
        return absent

    def missing_conditional(self, *attrs: str) -> List[str]:
        """按脚本需要额外检查的字段（例如 wg_token）。"""
        absent = []
        for attr, label in CONDITIONAL_FIELDS:
            if attrs and attr not in attrs:
                continue
            if not str(getattr(self, attr, "") or "").strip():
                absent.append(label)
        return absent

    def to_dict(self) -> Dict[str, str]:
        return {
            "pt_key": self.pt_key,
            "pt_pin": self.pt_pin,
            "user_agent": self.user_agent,
            "uuid": self.uuid,
            "openudid": self.openudid,
            "eid_token": self.eid_token,
            "wg_token": self.wg_token,
            "d_brand": self.d_brand,
            "d_model": self.d_model,
            "os_version": self.os_version,
            "build": self.build,
            "screen": self.screen,
            "client_version": self.client_version,
            "partner": self.partner,
            "area": self.area,
            "longitude": self.longitude,
            "latitude": self.latitude,
            "tttparams": self.tttparams,
            "network_type": self.network_type,
            "platform": self.platform,
            "lang": self.lang,
            "extra": self.extra,
            "verified": self.verified,
            "verified_at": self.verified_at,
            "pt_key_at": self.pt_key_at,
            "nickname": self.nickname,
            "union_id": self.union_id,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, str]) -> "DeviceProfile":
        return cls(**{key: str(data.get(key) or "") for key in cls().to_dict()})


def current_profile() -> DeviceProfile:
    profile = _current.get()
    if profile is None:
        raise RuntimeError("当前没有账号设备信息")
    return profile


def require_wg_token(profile: Optional[DeviceProfile] = None) -> None:
    """需要 wg-sdk-token 的脚本调用。缺了就抛 ValueError，run_account 会打印并跳过该账号。

    目前需要它的线：weGame（task_wegame）、天天刮京豆（jd_ttgjd）、刮京豆助力（jd_gjdzl）、
    ap 活动（task_ap）、摇一摇（jd_yyy）、金融（task_finance / task_fish）。
    """
    profile = profile or current_profile()
    absent = profile.missing_conditional("wg_token")
    if absent:
        raise ValueError(
            f"账号 {profile.pt_pin} 缺少 {'、'.join(absent)}，这个脚本必须带它"
        )


@contextlib.contextmanager
def account_session(profile: DeviceProfile) -> Iterator[DeviceProfile]:
    token = _current.set(profile)
    try:
        yield profile
    finally:
        _current.reset(token)


def apply_device(target: object, user_agent: str = "") -> DeviceProfile:
    """把当前账号的设备信息写到客户端上。调用方传入的 UA 优先，其余字段只用该账号自己的。"""
    profile = current_profile()
    target.profile = profile
    target.user_agent = (user_agent or profile.user_agent).strip()
    target.uuid = profile.uuid
    target.openudid = profile.openudid or profile.uuid
    target.eid_token = profile.eid_token
    target.wg_token = profile.wg_token
    return profile


def _pin_file_stem(pin: str) -> str:
    """缓存文件名。纯英文数字沿用原名。中文 pin 不能洗成 unknown，否则多个号共用一个文件。"""
    text = unquote(str(pin or "")).strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", text).strip("._")
    if safe:
        return safe
    encoded = quote(text, safe="").strip("._")
    if encoded and encoded not in (".", ".."):
        return encoded
    return "unknown"


def _cache_path(pin: str) -> str:
    return os.path.join(ACCOUNT_CACHE_DIR, _pin_file_stem(pin) + ".json")


def _adopt_unknown_file(directory: str, pin: str, path: str) -> None:
    """以前中文 pin 都写成 unknown.json。文件里的 pin 对得上时，改到这个号自己的文件名。"""
    legacy = os.path.join(directory, "unknown.json")
    if os.path.abspath(legacy) == os.path.abspath(path) or not os.path.isfile(legacy) or os.path.isfile(path):
        return
    try:
        with open(legacy, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    stored = unquote(str(data.get("pt_pin") or data.get("pin") or "")).strip()
    wanted = unquote(str(pin or "")).strip()
    if not stored or stored != wanted:
        return
    try:
        os.replace(legacy, path)
    except OSError:
        return


def save_profile(profile: DeviceProfile) -> str:
    os.makedirs(ACCOUNT_CACHE_DIR, exist_ok=True)
    path = _cache_path(profile.pt_pin)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(profile.to_dict(), handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)
    return path


def load_profile(pin: str) -> Optional[DeviceProfile]:
    path = _cache_path(pin)
    _adopt_unknown_file(ACCOUNT_CACHE_DIR, pin, path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return DeviceProfile.from_dict(data)


def _most_common(values: List[str]) -> str:
    counts: Dict[str, int] = {}
    last_index: Dict[str, int] = {}
    for index, value in enumerate(values):
        counts[value] = counts.get(value, 0) + 1
        last_index[value] = index
    if not counts:
        return ""
    return max(counts, key=lambda item: (counts[item], last_index[item]))


def _plain(value: str, pattern: str) -> str:
    value = (value or "").strip()
    if not value or "cipher" in value or value.startswith("{"):
        return ""
    return value if re.fullmatch(pattern, value) else ""


# 京东 uuid / openudid 的三种形态，见 live_capture_tokens.UUID_RE 的说明
_UUID_PATTERN = r"(?:[0-9a-fA-F]{32,40}|\d{8,24}-\d{8,24}|[A-Za-z0-9+/]{20,28}={0,2})"

_AREA_RE = re.compile(r"\d{1,4}(?:_\d{1,7}){2,3}")
_COORD_RE = re.compile(r"-?\d{1,3}\.\d+")


def _ttt_json(raw: str) -> Dict[str, Any]:
    """tttparams 去掉填充后是带二进制前缀的 base64。前缀长度不固定，eyJ 先对齐到 4 字符边界再解。"""
    marker = raw.find("eyJ")
    if marker < 0:
        return {}
    if marker > 0:
        raw = raw[marker % 4:]
    raw = raw.rstrip("=")
    try:
        decoded = base64.b64decode(raw + "=" * ((4 - len(raw) % 4) % 4))
    except (ValueError, TypeError):
        return {}
    start = decoded.find(b"{")
    end = decoded.rfind(b"}")
    if start < 0 or end <= start:
        return {}
    text = decoded[start:end + 1].decode("utf-8", "replace")
    # 干扰码会把最后一个字段解成 "dl":?} 这种非法值。前面的 lng、lat 还在，丢掉这一项再解。
    for _ in range(4):
        try:
            data = json.loads(text)
        except ValueError:
            cut = text.rfind(",")
            if cut <= 0:
                return {}
            text = text[:cut] + "}"
            continue
        return data if isinstance(data, dict) else {}
    return {}


def location_from_referer(referer: str) -> Dict[str, str]:
    """tttparams 是带二进制前缀的 base64 JSON，在 Referer 或请求体 fullUrl 上。lng、lat 是当时的实时定位。posLng、gLng 是收货地址，不用。"""
    matched = re.search(r"tttparams=([^&#\s]+)", unquote(referer or ""))
    if not matched:
        return {}
    raw = unquote(matched.group(1))
    data = _ttt_json(raw)
    if not data:
        # 新包在 base64 倒数第二个字符插了一位干扰码，结尾的 } 会被解成乱码。
        stripped = raw.rstrip("=")
        if len(stripped) >= 2:
            data = _ttt_json(stripped[:-2] + stripped[-1:])
    if not data:
        return {}
    found: Dict[str, str] = {}
    for key in ("gps_area", "un_area", "lbsArea", "area"):
        value = str(data.get(key) or "")
        if _AREA_RE.fullmatch(value):
            found["area"] = value
            break
    longitude = str(data.get("lng") or "")
    latitude = str(data.get("lat") or "")
    if _COORD_RE.fullmatch(longitude) and _COORD_RE.fullmatch(latitude):
        found["longitude"] = longitude
        found["latitude"] = latitude
    return found


def _has_tttparams(text: str) -> bool:
    if "tttparams" in (text or ""):
        return True
    return "%" in (text or "") and "tttparams" in unquote(text)


def _fill_location(form: Dict[str, str], referer: str = "") -> None:
    """先看 Referer。babel 这类请求把同一段 tttparams 放在 body 的 fullUrl 里。"""
    texts = [referer, form.get("body", "")]
    texts.extend(value for key, value in form.items() if key != "body")
    partial: Dict[str, str] = {}
    for text in texts:
        if not _has_tttparams(text):
            continue
        found = location_from_referer(text)
        if not found:
            continue
        if found.get("longitude") and found.get("latitude"):
            form.update(found)
            return
        if not partial:
            partial = found
    if partial:
        form.update(partial)


def _form_values(request: dict) -> Dict[str, str]:
    found: Dict[str, str] = {}
    post = request.get("postData") or {}
    for item in post.get("params") or []:
        name = str(item.get("name") or "")
        if name:
            found[name] = str(item.get("value") or "")
    text = str(post.get("text") or "")
    if text and "=" in text:
        for key, value in parse_qsl(text, keep_blank_values=True):
            found.setdefault(key, value)
    for item in request.get("queryString") or []:
        name = str(item.get("name") or "")
        if name:
            found.setdefault(name, str(item.get("value") or ""))
    # 有的 HAR 只把参数写在 URL 上，queryString 是空的。
    query = urlparse(str(request.get("url") or "")).query
    if query:
        for key, value in parse_qsl(query, keep_blank_values=True):
            found.setdefault(key, value)
    return found


def _json_union_id(request: dict) -> str:
    """请求体里的 unionId。分享人的 shareUnionId 不是这个号自己的。"""
    text = str((request.get("postData") or {}).get("text") or "").strip()
    if not text or text[0] not in "{[":
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    return _plain(str(data.get("unionId") or ""), r"o[A-Za-z0-9_-]{10,40}")


def _merge_bucket(target: Dict[str, List[str]], source: Dict[str, List[str]]) -> None:
    """把同一份抓包里另一路请求的设备字段并进来。登录票不从这里取。

    带 pt_key 的请求已经有的字段不覆盖。H5 的 jdd03 优先于原生请求里的 jdd01。
    """
    for key, values in source.items():
        if key == "pt_key" or not values:
            continue
        if target.get(key):
            continue
        target[key].extend(values)


def profiles_from_har(har: dict) -> List[DeviceProfile]:
    grouped: Dict[str, Dict[str, List[str]]] = {}
    loose_union_ids: List[str] = []
    # 安卓原生接口常用 wskey，没有 pt_key。一份抓包只有一个号时，这些设备字段补给这个号。
    loose_device = _new_bucket()
    for entry in (har.get("log") or {}).get("entries") or []:
        request = entry.get("request") or {}
        union_id = _json_union_id(request)
        if union_id:
            loose_union_ids.append(union_id)
        cookie = ""
        user_agent = ""
        referer = ""
        for header in request.get("headers") or []:
            name = str(header.get("name") or "").lower()
            if name == "cookie":
                cookie = str(header.get("value") or "")
            elif name == "user-agent":
                user_agent = str(header.get("value") or "")
            elif name == "referer":
                referer = str(header.get("value") or "")
        pin_match = re.search(r"pt_pin=([^;\s]+)", cookie, flags=re.I)
        key_match = re.search(r"pt_key=([^;\s]+)", cookie, flags=re.I)
        form = _form_values(request)
        _fill_location(form, referer)
        if not pin_match or not key_match:
            _absorb_request(loose_device, user_agent, form)
            continue
        pin = unquote(pin_match.group(1))
        bucket = grouped.setdefault(pin, _new_bucket())
        bucket["pt_key"].append(key_match.group(1))
        _absorb_request(bucket, user_agent, form)
    # 小程序抽奖请求不带 pt_pin。一份抓包里只有一个号时，正文里的 unionId 记到这个号上。
    if len(grouped) == 1:
        bucket = next(iter(grouped.values()))
        if loose_union_ids:
            bucket["union_id"].extend(loose_union_ids)
        android_ua = any(ua.lower().startswith("jdapp;android") for ua in bucket["user_agent"])
        if android_ua:
            _merge_bucket(bucket, loose_device)
    profiles = [_profile_from_bucket(pin, bucket) for pin, bucket in grouped.items()]
    # 刷视频、小说赚钱的活动接口走原生 wskey。一份 HAR 只有一个号时，把这条会话记进 extra。
    if len(profiles) == 1:
        native = _native_session_from_har(har)
        if native:
            _attach_native(profiles[0], native)
    return profiles


def _new_bucket() -> Dict[str, List[str]]:
    return {name: [] for name in (
        "pt_key", "user_agent", "raw_user_agent", "cipher", "uuid", "openudid", "eid_token", "wg_token",
        "d_brand", "d_model", "os_version", "build", "screen", "client_version", "partner",
        "area", "longitude", "latitude", "union_id",
    )}


def _keep_plain(bucket: Dict[str, List[str]], raw: str, key: str, pattern: str, label: str = "") -> None:
    """明文留下。有值但对不上格式时记一笔，提示里说明抓到的是密文。"""
    raw = (raw or "").strip()
    if not raw:
        return
    value = _plain(raw, pattern)
    if value:
        bucket[key].append(value)
        return
    if label and label not in bucket["cipher"]:
        bucket["cipher"].append(label)


def _absorb_request(bucket: Dict[str, List[str]], user_agent: str, form: Dict[str, str]) -> None:
    """从一条请求的 UA 和表单里收集设备字段。密文和明显不对的值丢掉。"""
    user_agent = (user_agent or "").strip()
    if user_agent.startswith("jdapp;"):
        bucket["user_agent"].append(user_agent)
        version = re.match(r"jdapp;[^;]*;([^;]+);", user_agent)
        if version and version.group(1):
            bucket["client_version"].append(version.group(1))
        app_build = re.search(r"appBuild/(\d{4,8})", user_agent)
        if app_build:
            bucket["build"].append(app_build.group(1))
    elif user_agent:
        bucket["raw_user_agent"].append(user_agent)
    # 安卓京东的 uuid 是两段数字中间一个横线，不是 32 位十六进制。
    _keep_plain(bucket, form.get("uuid", ""), "uuid", _UUID_PATTERN, "uuid")
    _keep_plain(bucket, form.get("openudid", ""), "openudid", _UUID_PATTERN)
    eid = form.get("x-api-eid-token", "")
    wg = form.get("wg-sdk-token", "") or form.get("xReqSdkToken", "")
    if eid.startswith("jdd") and 100 <= len(eid) <= 400:
        bucket["eid_token"].append(eid)
    elif eid.strip() and "x-api-eid-token" not in bucket["cipher"]:
        bucket["cipher"].append("x-api-eid-token")
    if wg.startswith("jdd01") and len(wg) >= 100:
        bucket["wg_token"].append(wg)
    elif wg.strip() and "wg-sdk-token" not in bucket["cipher"]:
        bucket["cipher"].append("wg-sdk-token")
    _keep_plain(bucket, form.get("d_brand", ""), "d_brand", r"[A-Za-z0-9 ._-]{2,20}", "d_brand")
    _keep_plain(bucket, form.get("d_model") or form.get("dModel") or "", "d_model", r"[A-Za-z0-9 .,_-]{2,24}", "d_model")
    _keep_plain(bucket, form.get("osVersion", ""), "os_version", r"\d+(?:\.\d+){0,2}", "osVersion")
    _keep_plain(bucket, form.get("build", ""), "build", r"\d{4,8}", "build")
    _keep_plain(bucket, form.get("screen", ""), "screen", r"\d{2,5}[*x]\d{2,5}")
    _keep_plain(bucket, form.get("clientVersion", ""), "client_version", r"\d+(?:\.\d+){1,3}", "clientVersion")
    _keep_plain(bucket, form.get("partner", ""), "partner", r"[A-Za-z0-9._-]{1,32}")
    _keep_plain(bucket, form.get("unionId", ""), "union_id", r"o[A-Za-z0-9_-]{10,40}")
    _keep_plain(bucket, form.get("area") or form.get("gps_area") or form.get("un_area") or "", "area", _AREA_RE.pattern)
    longitude = _plain(
        form.get("longitude") or form.get("lng") or form.get("geoLng") or form.get("gcLng")
        or form.get("realTimeLng") or form.get("realtimeLongitude") or "",
        _COORD_RE.pattern,
    )
    latitude = _plain(
        form.get("latitude") or form.get("lat") or form.get("geoLat") or form.get("gcLat")
        or form.get("realTimeLat") or form.get("realtimeLatitude") or "",
        _COORD_RE.pattern,
    )
    if longitude and latitude:
        bucket["longitude"].append(longitude)
        bucket["latitude"].append(latitude)


def _apply_notes(profile: DeviceProfile, *sources: DeviceProfile) -> DeviceProfile:
    """合并这次抓包里被丢掉的 UA 和密文字段，方便提示写清楚。"""
    raw = ""
    cipher: List[str] = []
    for source in sources:
        if source.raw_user_agent:
            raw = source.raw_user_agent
        for label in source.cipher_fields:
            if label not in cipher:
                cipher.append(label)
    missing = set(profile.missing())
    profile.raw_user_agent = "" if profile.user_agent else raw
    profile.cipher_fields = [label for label in cipher if label in missing]
    return profile


_NATIVE_QUERY_KEYS = (
    "clientVersion", "build", "client", "partner", "oaid", "sdkVersion", "lang", "harmonyOs",
    "x_app_key", "networkType", "uts", "uemps", "ext", "avifSupport", "eid", "x-api-eid-token",
    "xAPINqe", "xAPISysNqe", "xAPIDJPTransmittedData", "xAPIClientLanguage", "xAPINeoType",
    "xAPIRegion", "xAPIClientMode", "xAPICurrency", "pv_sid", "ma_sid", "ef", "ep",
)
_NATIVE_HEADER_KEYS = (
    "user-agent", "cookie", "jdgs", "j-e-c", "x-pp-aew", "x-rp-client",
    "x-referer-package", "x-referer-page", "content-type", "charset",
)
_NATIVE_POST_KEYS = ("xAPIUserTags", "xAPIDlb", "xAPIDevice", "xAPILcs")
_NATIVE_ACTIVITY_FIDS = (
    "videoRedPacketHomePage_",
    "videoHb_",
    "videoHbGoldCoin_",
    "videoHbCw_",
    "zeldaLink",
    "content_feedsStream",
)


def _header_map(request: dict) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for header in request.get("headers") or []:
        name = str(header.get("name") or "").lower()
        if name:
            found[name] = str(header.get("value") or "")
    return found


def _native_session_from_har(har: dict) -> Dict[str, str]:
    """从 HAR 里最后一条带 wskey 的 okhttp 请求取出原生会话。优先用活动接口那条。"""
    last: Dict[str, str] = {}
    last_activity: Dict[str, str] = {}
    for entry in (har.get("log") or {}).get("entries") or []:
        request = entry.get("request") or {}
        headers = _header_map(request)
        cookie = headers.get("cookie") or ""
        user_agent = headers.get("user-agent") or ""
        if "wskey=" not in cookie.lower() or "okhttp" not in user_agent.lower():
            continue
        form = _form_values(request)
        function_id = form.get("functionId") or ""
        row = {
            "cookie": cookie,
            "user_agent": user_agent,
            "function_id": function_id,
        }
        for key in _NATIVE_QUERY_KEYS:
            if form.get(key):
                row[key] = form[key]
        for key in _NATIVE_HEADER_KEYS:
            if headers.get(key):
                row[key.replace("-", "_")] = headers[key]
        for key in _NATIVE_POST_KEYS:
            if form.get(key):
                row[key] = form[key]
        last = row
        if any(function_id.startswith(prefix) or function_id == prefix for prefix in _NATIVE_ACTIVITY_FIDS):
            last_activity = row
    return last_activity or last


def _attach_native(profile: DeviceProfile, native: Dict[str, str]) -> None:
    extra: Dict[str, Any] = {}
    raw = (profile.extra or "").strip()
    if raw:
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            extra = loaded
        else:
            extra["raw"] = raw
    extra["native"] = native
    profile.extra = json.dumps(extra, ensure_ascii=False, separators=(",", ":"))


def _profile_from_bucket(pin: str, bucket: Dict[str, List[str]]) -> DeviceProfile:
    uuid = _most_common(bucket["uuid"]) or _most_common(bucket["openudid"])
    profile = DeviceProfile(
        pt_key=_most_common(bucket["pt_key"][-1:] or bucket["pt_key"]),
        pt_pin=pin,
        user_agent=_most_common(bucket["user_agent"]),
        uuid=uuid,
        openudid=_most_common(bucket["openudid"]) or uuid,
        eid_token=_most_common(bucket["eid_token"]),
        wg_token=_most_common(bucket["wg_token"]),
        d_brand=_most_common(bucket["d_brand"]),
        d_model=_most_common(bucket["d_model"]),
        os_version=_most_common(bucket["os_version"]),
        build=_most_common(bucket["build"]),
        screen=_most_common(bucket["screen"]),
        client_version=_most_common(bucket["client_version"]),
        partner=_most_common(bucket["partner"]),
        area=_most_common(bucket["area"]),
        longitude=_most_common(bucket["longitude"]) if bucket["latitude"] else "",
        latitude=_most_common(bucket["latitude"]) if bucket["longitude"] else "",
        union_id=_most_common(bucket["union_id"]),
    )
    profile.raw_user_agent = "" if profile.user_agent else _most_common(bucket["raw_user_agent"])
    missing = set(profile.missing())
    profile.cipher_fields = [label for label in bucket["cipher"] if label in missing]
    return profile


def _incomplete_message(pin: str, profile: DeviceProfile) -> str:
    """把「请求里有别的 UA 或密文」和「真的没抓到」分开说。"""
    missing = profile.missing()
    lines = [f"账号 {pin} 设备信息不完整，已跳过"]
    if profile.raw_user_agent and "User-Agent" in missing:
        shown = profile.raw_user_agent
        if len(shown) > 120:
            shown = shown[:120] + "..."
        lines.append(f"抓到的 User-Agent 是「{shown}」。脚本只认以 jdapp; 开头的 App UA，这份不能用。")
        missing = [item for item in missing if item != "User-Agent"]
    cipher = [label for label in profile.cipher_fields if label in missing]
    if cipher:
        lines.append(f"{'、'.join(cipher)} 在抓包里是密文。脚本只收明文，这些不能用。")
        missing = [item for item in missing if item not in cipher]
    if missing:
        lines.append(f"没有抓到：{'、'.join(missing)}。")
    if profile.is_android() and missing:
        lines.append("安卓号要有 jdapp UA、x-api-eid-token，以及明文机型和系统版本。uuid 可以没有。")
    return "\n".join(lines)


def _profile_from_parts(pin: str, pt_key: str, user_agent: str, form: Dict[str, str]) -> DeviceProfile:
    bucket = _new_bucket()
    bucket["pt_key"].append(pt_key)
    _absorb_request(bucket, user_agent, form)
    return _profile_from_bucket(pin, bucket)


def _load_har(path: str) -> dict:
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 不是 HAR")
    return data


def _har_paths(raw_path: str) -> List[str]:
    if os.path.isdir(raw_path):
        names = [
            os.path.join(raw_path, name)
            for name in os.listdir(raw_path)
            if name.lower().endswith(".har")
        ]
        return sorted(names, key=os.path.getmtime)
    if os.path.isfile(raw_path) and raw_path.lower().endswith(".har"):
        return [raw_path]
    return []


def _looks_like_har(text: str) -> bool:
    sample = text.lstrip()[:800]
    return sample.startswith("{") and '"log"' in sample


def _merge_profiles(profiles: List[DeviceProfile]) -> List[DeviceProfile]:
    """同一账号出现在多份抓包时，后出现的非空字段补上先出现的空字段，不跨账号拷贝。"""
    ordered: List[str] = []
    merged: Dict[str, DeviceProfile] = {}
    for profile in profiles:
        current = merged.get(profile.pt_pin)
        if current is None:
            ordered.append(profile.pt_pin)
            merged[profile.pt_pin] = profile
            continue
        data = current.to_dict()
        for key, value in profile.to_dict().items():
            if value:
                data[key] = value
        merged[profile.pt_pin] = _apply_notes(DeviceProfile.from_dict(data), current, profile)
    return [merged[pin] for pin in ordered]


def _profiles_from_sources(sources: List[str]) -> List[DeviceProfile]:
    entries = []
    for source in sources:
        paths = _har_paths(source)
        if paths:
            for path in paths:
                entries.extend((_load_har(path).get("log") or {}).get("entries") or [])
            continue
        if _looks_like_har(source):
            entries.extend((json.loads(source).get("log") or {}).get("entries") or [])
    return profiles_from_har({"log": {"entries": entries}})


def _looks_like_curl(text: str) -> bool:
    return bool(re.match(r"curl(?:\.exe)?(?:\s|$)", text.lstrip(), flags=re.I))


def _curl_commands(text: str) -> List[str]:
    """按行拆 curl。行尾反斜杠视为续行，一条命令里的 & 不会被当成多账号分隔符。"""
    commands = []
    buf: List[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        continued = stripped.endswith("\\")
        if continued:
            stripped = stripped[:-1].rstrip()
        if stripped:
            buf.append(stripped)
        if continued:
            continue
        joined = " ".join(buf)
        buf = []
        if _looks_like_curl(joined):
            commands.append(joined)
    if buf:
        joined = " ".join(buf)
        if _looks_like_curl(joined):
            commands.append(joined)
    return commands


def _read_curl_file(path: str) -> str:
    if not os.path.isfile(path) or path.lower().endswith(".har"):
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            text = handle.read()
    except OSError:
        return ""
    return text if _curl_commands(text) else ""


def _flag_value(tokens: List[str], index: int) -> Tuple[str, Optional[str], int]:
    token = tokens[index]
    if token.startswith("--"):
        name, sep, inline = token.partition("=")
        if sep:
            return name, inline, index
        if index + 1 < len(tokens):
            return name, tokens[index + 1], index + 1
        return name, None, index
    if token.startswith("-") and len(token) > 2:
        return token[:2], token[2:], index
    if token.startswith("-") and index + 1 < len(tokens):
        return token, tokens[index + 1], index + 1
    return token, None, index


_CURL_HEADER_RE = re.compile(
    r"""(?:-H|--header)\s+(?:'([^']*)'|"([^"]*)"|(\S+))""",
    flags=re.I,
)
_CURL_DATA_RE = re.compile(
    r"""--data(?:-urlencode|-raw|-binary|-ascii)?\s+(?:'([^']*)'|"([^"]*)"|(\S+))""",
    flags=re.I,
)


def _curl_loose_parts(command: str) -> Tuple[Dict[str, str], Dict[str, str], str]:
    """不依赖 shlex。引号被吃掉、或 Cookie 里有空格时，仍从原文取出请求头和表单。"""
    headers: Dict[str, str] = {}
    form: Dict[str, str] = {}
    cookie = ""
    for match in _CURL_HEADER_RE.finditer(command):
        raw = next(item for item in match.groups() if item is not None)
        name, sep, value = raw.partition(":")
        if not sep:
            continue
        name = name.strip().lower()
        value = value.strip()
        if name == "cookie":
            cookie = value
        elif value:
            headers[name] = value
    if not headers.get("user-agent"):
        found = re.search(
            r"user-agent:\s*(jdapp;.+?)(?=\s+-H\b|\s+--|\s*$)",
            command,
            flags=re.I | re.S,
        )
        if found:
            headers["user-agent"] = found.group(1).strip().strip("'\"")
    if "pt_key=" not in cookie or "pt_pin=" not in cookie:
        pin = re.search(r"pt_pin=([^;\s&'\"]+)", command, flags=re.I)
        key = re.search(r"pt_key=([^;\s&'\"]+)", command, flags=re.I)
        if pin and key:
            cookie = f"pt_pin={pin.group(1)};pt_key={key.group(1)};"
            js_token = re.search(r"3AB9D23F7A4B3CSS=([^;\s&'\"]+)", command, flags=re.I)
            if js_token:
                cookie += f"3AB9D23F7A4B3CSS={js_token.group(1)};"
    for match in _CURL_DATA_RE.finditer(command):
        raw = next(item for item in match.groups() if item is not None)
        for key, item in parse_qsl(raw, keep_blank_values=True):
            form.setdefault(key, item)
    return headers, form, cookie


def _parse_curl(command: str) -> Optional[DeviceProfile]:
    command = (
        command.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    headers: Dict[str, str] = {}
    cookie = ""
    form: Dict[str, str] = {}
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = []
    if tokens and tokens[0].lower().startswith("curl"):
        index = 1
        while index < len(tokens):
            flag, value, index = _flag_value(tokens, index)
            if value is None:
                index += 1
                continue
            if flag in ("-H", "--header"):
                name, sep, header_value = value.partition(":")
                if sep:
                    headers[name.strip().lower()] = header_value.strip()
            elif flag in ("-b", "--cookie"):
                cookie = value
            elif flag in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode"):
                for key, item in parse_qsl(value, keep_blank_values=True):
                    form.setdefault(key, item)
            index += 1
    loose_headers, loose_form, loose_cookie = _curl_loose_parts(command)
    cookie = cookie or headers.get("cookie", "")
    if "pt_key=" not in cookie or "pt_pin=" not in cookie:
        cookie = loose_cookie or cookie
    if not headers.get("user-agent"):
        headers["user-agent"] = loose_headers.get("user-agent", "")
    if not headers.get("referer"):
        headers["referer"] = loose_headers.get("referer", "")
    for key, item in loose_form.items():
        form.setdefault(key, item)
    url_match = re.search(r"https?://[^\s'\"]+", command)
    if url_match:
        for key, item in parse_qsl(urlparse(url_match.group(0)).query, keep_blank_values=True):
            form.setdefault(key, item)
    _fill_location(form, headers.get("referer", ""))
    pin_match = re.search(r"pt_pin=([^;\s]+)", cookie, flags=re.I)
    key_match = re.search(r"pt_key=([^;\s]+)", cookie, flags=re.I)
    if not pin_match or not key_match:
        if "pt_key=" not in command or "pt_pin=" not in command:
            print(
                "curl 里没有 pt_key 和 pt_pin。"
                "Referer 里的 & 会截断环境变量，Cookie 写在 Referer 后面就读不到。"
                "删掉 referer 那一行，或把整段 curl 存成文件，JD_COOKIE 填文件路径。"
            )
        else:
            print("curl 里没有 pt_key 或 pt_pin，已跳过")
        return None
    if not form.get("x-api-eid-token"):
        js_token = re.search(r"3AB9D23F7A4B3CSS=([^;\s]+)", cookie, flags=re.I)
        if js_token:
            form["x-api-eid-token"] = unquote(js_token.group(1))
    return _profile_from_parts(
        unquote(pin_match.group(1)),
        key_match.group(1),
        headers.get("user-agent", ""),
        form,
    )


def _profiles_from_curls(commands: List[str]) -> List[DeviceProfile]:
    profiles = []
    for command in commands:
        profile = _parse_curl(command)
        if profile is not None:
            profiles.append(profile)
    return _merge_profiles(profiles)


_DEVICE_KEY_RE = re.compile(
    r"(?:^|;)(x-api-eid-token|wg-sdk-token|clientversion|client_version|user-agent|"
    r"osversion|os_version|openudid|d_brand|d_model|pt_key|pt_pin|eid_token|screen|build|uuid|ua|"
    r"area|gps_area|un_area|longitude|latitude|lng|lat|tttparams|partner|unionid|union_id)=",
    flags=re.I,
)
# 这几项只给守护豆田、快递小哥用。单独出现时不算一份新的设备配置，避免把已有缓存判成不完整。
_LOCATION_FIELD_KEYS = {
    "area", "gps_area", "un_area", "longitude", "latitude", "lng", "lat", "tttparams",
    "unionid", "union_id",
}


def _device_fields(text: str) -> Dict[str, str]:
    """按分号切字段。值里可以再带分号，下一段必须是已知字段名。"""
    found = list(_DEVICE_KEY_RE.finditer(text))
    values: Dict[str, str] = {}
    for index, match in enumerate(found):
        start = match.end()
        end = found[index + 1].start() if index + 1 < len(found) else len(text)
        key = match.group(1).lower()
        value = text[start:end]
        # jdapp UA 自己以分号结尾，这个分号同时又是下一个字段的分隔符。
        if key in ("user-agent", "ua") and value and not value.endswith(";"):
            value += ";"
        values[key] = value
    return values


def _field_text(value: str) -> str:
    return unquote((value or "").strip().rstrip(";").strip())


def _real_coordinate(fields: Dict[str, str], names: Tuple[str, ...]) -> str:
    """只认实时定位的字段名。收货地址那组不读。"""
    for key in names:
        value = _field_text(fields.get(key, ""))
        if _COORD_RE.fullmatch(value):
            return value
    return ""


def location_from_fields(fields: Dict[str, str]) -> Dict[str, str]:
    """分号配置里的定位。有 tttparams 时用它解出的实时定位，手写的只补它没有的项。经纬度要成对。"""
    found: Dict[str, str] = {}
    for key in ("gps_area", "area", "un_area"):
        value = _field_text(fields.get(key, ""))
        if _AREA_RE.fullmatch(value):
            found["area"] = value
            break
    longitude = _real_coordinate(fields, ("lng", "longitude"))
    latitude = _real_coordinate(fields, ("lat", "latitude"))
    if longitude and latitude:
        found["longitude"] = longitude
        found["latitude"] = latitude
    tttparams = _field_text(fields.get("tttparams", ""))
    if tttparams:
        for key, value in location_from_referer("tttparams=" + tttparams).items():
            found[key] = value
    return found


def _has_device_fields(text: str) -> bool:
    return any(key not in ("pt_key", "pt_pin") and key not in _LOCATION_FIELD_KEYS for key in _device_fields(text))


def _profile_from_device_text(text: str) -> Optional[DeviceProfile]:
    fields = _device_fields(text)
    pin = _field_text(fields.get("pt_pin", "")).split(";", 1)[0].split("&", 1)[0].strip()
    pt_key = fields.get("pt_key", "")
    if not pin or not pt_key:
        print("分号配置里没有 pt_key 或 pt_pin，已跳过")
        return None
    form = {
        "uuid": fields.get("uuid", ""),
        "openudid": fields.get("openudid", ""),
        "x-api-eid-token": fields.get("x-api-eid-token") or fields.get("eid_token") or "",
        "wg-sdk-token": fields.get("wg-sdk-token", ""),
        "d_brand": fields.get("d_brand", ""),
        "d_model": fields.get("d_model", ""),
        "osVersion": fields.get("osversion") or fields.get("os_version") or "",
        "build": fields.get("build", ""),
        "screen": fields.get("screen", ""),
        "clientVersion": fields.get("clientversion") or fields.get("client_version") or "",
        "partner": fields.get("partner", ""),
        "unionId": fields.get("unionid") or fields.get("union_id") or "",
    }
    for key, value in location_from_fields(fields).items():
        form.setdefault(key, value)
    return _profile_from_parts(pin, pt_key, fields.get("user-agent") or fields.get("ua") or "", form)


def _has_unescaped_separator(text: str, separator: str) -> bool:
    """呆呆面板用反斜杠转义分隔符。转义过的 && 是值里的内容，不是两条变量的边界。"""
    if not separator:
        return False
    escaped = False
    index = 0
    while index < len(text):
        if escaped:
            escaped = False
            index += 1
            continue
        if text[index] == "\\":
            escaped = True
            index += 1
            continue
        if text.startswith(separator, index):
            return True
        index += 1
    return False


def _split_unescaped(text: str, separator: str) -> List[str]:
    """按分隔符切开，同时去掉转义。两个反斜杠还原成一个，反斜杠加 & 还原成 &。"""
    parts: List[str] = []
    current: List[str] = []
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if escaped:
            current.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\":
            escaped = True
            index += 1
            continue
        if text.startswith(separator, index):
            parts.append("".join(current))
            current = []
            index += len(separator)
            continue
        current.append(char)
        index += 1
    if escaped:
        current.append("\\")
    parts.append("".join(current))
    return parts


def _panel_cookie_values(raw: str) -> List[str]:
    """呆呆面板把同名变量拼成一条。某一条里有 & 时，分隔符改成 &&，值里的 & 保持原样。

    没有未转义的 && 时整段照旧，仍按 & 拆账号。青龙截断 Referer 里的 & 是另一回事。
    """
    if not _has_unescaped_separator(raw, "&&"):
        return [raw]
    return [part.strip() for part in _split_unescaped(raw, "&&") if part.strip()]


def _cookie_pieces(raw: str) -> List[str]:
    pieces = []
    for line in re.split(r"[\r\n]+", raw):
        line = line.strip()
        if not line:
            continue
        # curl 的 --data 里本来就有 &，不能按多账号拆开。续行留给整段文本处理。
        if _looks_like_curl(line) or line.endswith("\\") or _looks_like_har(line):
            pieces.append(line)
        elif "pt_key=" in line:
            parts = re.split(r"&|(?<=;)(?=pt_key=)", line, flags=re.I)
            pieces.extend(part.strip().strip(";") for part in parts if part.strip())
        else:
            pieces.append(line)
    return pieces


def _ja4():
    """开发时源码在 utils。加密目录里的同名文件只是启动器，仍按模块名从密文加载。"""
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "utils")
    source = os.path.join(folder, "ja4_client.py")
    if os.path.isfile(source) and folder not in sys.path:
        with open(source, "r", encoding="utf-8") as handle:
            head = handle.read(400)
        if "from _boot import run" not in head:
            sys.path.insert(0, folder)
    import ja4_client
    return ja4_client


def _tls_ready(profile: DeviceProfile) -> bool:
    """抓包 UA 对不上已适配的系统时跳过，并写明还缺哪份 ClientHello。"""
    ja4 = _ja4()
    spec_for = ja4.spec_for
    unsupported_reason = ja4.unsupported_reason
    reason = unsupported_reason(profile.user_agent, profile.os_version)
    if reason:
        print(f"账号 {profile.pt_pin} 的 UA 没有对应 ClientHello，已跳过")
        print(reason)
        return False
    spec = spec_for(profile.user_agent, profile.os_version)
    if not in_author_task() and not _accounts_announced:
        print(f"账号 {profile.pt_pin} 使用 {spec.label} 的 ClientHello")
    return True


def _keep_cached_fields(profile: DeviceProfile) -> DeviceProfile:
    """新抓包里的空字段沿用该账号缓存，不用空值把原来的设备信息清掉。"""
    cached = load_profile(profile.pt_pin)
    if cached is None:
        return profile
    data = cached.to_dict()
    for key, value in profile.to_dict().items():
        if str(value or "").strip():
            data[key] = value
    return _apply_notes(DeviceProfile.from_dict(data), profile)


def _store_profiles(
    parsed: List[DeviceProfile],
    empty_message: str,
    shrink: bool = True,
) -> List[DeviceProfile]:
    ready: List[DeviceProfile] = []
    if not parsed:
        print(empty_message)
    for profile in parsed:
        profile = _keep_cached_fields(profile)
        missing = profile.missing()
        path = save_profile(profile)
        if missing:
            print(_incomplete_message(profile.pt_pin, profile))
            continue
        if not _tls_ready(profile):
            continue
        print(f"账号 {profile.pt_pin} 的设备信息已写入 {path}")
        ready.append(profile)
    if shrink:
        _shrink_stored_cookies(ready)
    return ready


def _env_disabled(status: Any) -> bool:
    """青龙环境变量 status=1 是禁用。"""
    try:
        return int(status) == 1
    except (TypeError, ValueError):
        return False


def _ql_db_candidates() -> List[str]:
    roots = []
    data_dir = os.environ.get("QL_DATA_DIR", "").strip()
    if data_dir:
        roots.append(data_dir)
    roots.extend(["/ql/data", "/ql"])
    found = []
    seen = set()
    for root in roots:
        for parts in (("db", "database.sqlite"), ("db", "env.db"), ("config", "env.db")):
            path = os.path.join(root, *parts)
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _daidai_db_candidates() -> List[str]:
    """呆呆面板的环境变量在数据目录的 daidai.db，不在青龙那几个库里。"""
    found = []
    db_path = os.environ.get("DB_PATH", "").strip()
    if db_path:
        found.append(db_path)
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        found.append(os.path.join(data_dir, "daidai.db"))
    found.append(os.path.join("/app", "Dumb-Panel", "daidai.db"))
    starts = [os.getcwd(), os.path.dirname(os.path.abspath(__file__))]
    if sys.argv and sys.argv[0]:
        starts.append(os.path.dirname(os.path.abspath(sys.argv[0])))
    seen_dirs = set()
    for start in starts:
        current = os.path.abspath(start or ".")
        for _ in range(6):
            if current in seen_dirs:
                break
            seen_dirs.add(current)
            found.append(os.path.join(current, "daidai.db"))
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    return found


def _cookie_db_candidates() -> List[str]:
    found = []
    seen = set()
    for path in _ql_db_candidates() + _daidai_db_candidates():
        key = os.path.abspath(path)
        if key in seen:
            continue
        seen.add(key)
        found.append(path)
    return found


def _sqlite_readonly(path: str):
    import sqlite3

    uri_path = os.path.abspath(path).replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", uri_path):
        uri = "file:///" + uri_path + "?mode=ro"
    else:
        uri = "file://" + uri_path + "?mode=ro"
    # 任务一开始面板也在写这张库。等锁最多 1 秒，等不到就用环境变量里的 JD_COOKIE。
    return sqlite3.connect(uri, uri=True, timeout=1)


def _sql_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"环境变量表字段名不正确: {name}")
    return name


def _sqlite_cookie_entries(path: str) -> List[dict]:
    """启用的 JD_COOKIE 行。save 把这一行的值写回去。"""
    conn = _sqlite_readonly(path)
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        tables.sort(key=lambda name: 0 if str(name).lower() in {"env", "envs"} else 1)
        for table in tables:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
                continue
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
            lower = {str(name).lower(): name for name in columns}
            if "name" not in lower or "value" not in lower:
                continue
            name_col = lower["name"]
            value_col = lower["value"]
            id_col = next((lower[key] for key in ("id", "_id") if key in lower), "")
            order = []
            for key in ("position", "id", "_id"):
                if key in lower and f'"{lower[key]}"' not in order:
                    order.append(f'"{lower[key]}"')
            if "status" in lower:
                status_sql = f'"{lower["status"]}"'
            elif "enabled" in lower:
                # 呆呆面板用 enabled。0 是禁用，收成和青龙一样的 status=1。
                status_sql = f'CASE WHEN "{lower["enabled"]}" THEN 0 ELSE 1 END'
            else:
                status_sql = "0"
            id_sql = f'"{id_col}"' if id_col else "NULL"
            order_sql = " ORDER BY " + ", ".join(order) if order else ""
            sql = (
                f'SELECT "{value_col}" AS value, {status_sql} AS status, {id_sql} AS row_id '
                f'FROM "{table}" WHERE "{name_col}" = ?{order_sql}'
            )
            rows = conn.execute(sql, ("JD_COOKIE",)).fetchall()
            if not rows:
                continue
            timestamp_col = lower.get("timestamp", "")
            updated_col = lower.get("updatedat") or lower.get("updated_at") or ""
            entries = []
            for value, status, row_id in rows:
                if _env_disabled(status):
                    continue
                text = str(value or "").strip()
                if not text:
                    continue
                row_args = (
                    path,
                    str(table),
                    value_col,
                    id_col,
                    row_id,
                    name_col,
                    updated_col,
                    timestamp_col,
                    text,
                )
                entry = {"value": text, "save": _sqlite_cookie_saver(*row_args)}
                if "status" in lower:
                    disable = _sqlite_cookie_saver(*row_args, set_col=lower["status"])
                    entry["disable"] = lambda disable=disable: disable(1)
                elif "enabled" in lower:
                    # 呆呆面板用 enabled。0 是禁用。
                    disable = _sqlite_cookie_saver(*row_args, set_col=lower["enabled"])
                    entry["disable"] = lambda disable=disable: disable(0)
                entries.append(entry)
            return entries
    finally:
        conn.close()
    return []


def _env_updated_text(column: str) -> str:
    """呆呆面板的 updated_at 不带时区，读出来按 UTC。写成北京时间后，页面再换到东八区，会比实际晚 8 小时。"""
    if column.lower() == "updated_at":
        moment = datetime.now(timezone.utc)
    else:
        moment = datetime.now()
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _sqlite_cookie_saver(
    path: str,
    table: str,
    value_col: str,
    id_col: str,
    row_id: Any,
    name_col: str,
    updated_col: str,
    timestamp_col: str,
    old_value: str,
    set_col: str = "",
):
    """写回这一行。默认写值，set_col 指定时写那一列，禁用就是写 status。"""
    table = _sql_name(table)
    value_col = _sql_name(value_col)
    name_col = _sql_name(name_col)
    target_col = _sql_name(set_col) if set_col else value_col

    def save(new_value: Any) -> None:
        sets = [f'"{target_col}" = ?']
        params: List[Any] = [new_value]
        if timestamp_col:
            sets.append(f'"{_sql_name(timestamp_col)}" = ?')
            params.append(str(int(time.time() * 1000)))
        if updated_col:
            sets.append(f'"{_sql_name(updated_col)}" = ?')
            params.append(_env_updated_text(updated_col))
        if id_col:
            sql = (
                f'UPDATE "{table}" SET {", ".join(sets)} '
                f'WHERE "{_sql_name(id_col)}" = ? AND "{name_col}" = ?'
            )
            params.extend([row_id, "JD_COOKIE"])
        else:
            sql = (
                f'UPDATE "{table}" SET {", ".join(sets)} '
                f'WHERE "{name_col}" = ? AND "{value_col}" = ?'
            )
            params.extend(["JD_COOKIE", old_value])
        conn = sqlite3.connect(path, timeout=10)
        try:
            cursor = conn.execute(sql, params)
            if cursor.rowcount == 0:
                raise OSError("没有写到对应的 JD_COOKIE")
            conn.commit()
        finally:
            conn.close()

    return save


def _json_cookie_entries(path: str) -> List[dict]:
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    rows = data
    container = None
    container_key = ""
    if isinstance(data, dict):
        for key in ("data", "envs"):
            if isinstance(data.get(key), list):
                rows = data[key]
                container = data
                container_key = key
                break
        else:
            return []
    if not isinstance(rows, list):
        return []
    picked = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or str(row.get("name") or "") != "JD_COOKIE":
            continue
        if _env_disabled(row.get("status")):
            continue
        text = str(row.get("value") or "").strip()
        if not text:
            continue
        position = row.get("position")
        row_id = row.get("id", row.get("_id"))
        picked.append(
            (
                position if isinstance(position, (int, float)) else 10**18,
                row_id if isinstance(row_id, (int, float)) else 10**18,
                index,
                text,
                row_id,
            )
        )
    picked.sort()
    entries = []
    for _position, _row_id_sort, index, text, row_id in picked:
        row_args = (path, container is not None, container_key, index, row_id, text)
        disable = _json_cookie_saver(*row_args, field="status")
        entries.append(
            {
                "value": text,
                "save": _json_cookie_saver(*row_args),
                "disable": lambda disable=disable: disable(1),
            }
        )
    return entries


def _json_cookie_saver(
    path: str,
    wrapped: bool,
    container_key: str,
    index: int,
    row_id: Any,
    old_value: str,
    field: str = "value",
):
    def save(new_value: Any) -> None:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        rows = data[container_key] if wrapped else data
        if not isinstance(rows, list) or index >= len(rows):
            raise OSError("没有写到对应的 JD_COOKIE")
        target = None
        if row_id is not None:
            for row in rows:
                if isinstance(row, dict) and row.get("id", row.get("_id")) == row_id and str(row.get("name") or "") == "JD_COOKIE":
                    target = row
                    break
        if target is None and isinstance(rows[index], dict):
            row = rows[index]
            if str(row.get("name") or "") == "JD_COOKIE" and str(row.get("value") or "").strip() == old_value:
                target = row
        if target is None:
            raise OSError("没有写到对应的 JD_COOKIE")
        target[field] = new_value
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)

    return save


def _cookie_entries() -> List[dict]:
    for path in _cookie_db_candidates():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as handle:
                magic = handle.read(16)
            if magic.startswith(b"SQLite format 3"):
                entries = _sqlite_cookie_entries(path)
            else:
                entries = _json_cookie_entries(path)
        except (OSError, ValueError, json.JSONDecodeError, sqlite3.Error):
            continue
        if entries:
            return entries
    return []


def _ql_cookie_values() -> List[str]:
    return [entry["value"] for entry in _cookie_entries()]


def _pins_in_text(text: str) -> List[str]:
    pins = []
    for raw in re.findall(r"pt_pin=([^;\s&\"']+)", text or "", flags=re.I):
        pin = unquote(raw)
        if pin and pin not in pins:
            pins.append(pin)
    return pins


def _pins_in_file(path: str) -> List[str]:
    pins = []
    previous = ""
    try:
        handle = open(path, "r", encoding="utf-8", errors="ignore")
    except OSError:
        return pins
    with handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            data = previous + chunk
            for pin in _pins_in_text(data):
                if pin not in pins:
                    pins.append(pin)
            previous = data[-200:]
    return pins


def _pins_for_value(value: str) -> List[str]:
    pins = _pins_in_text(value)
    for path in _har_paths(value.strip()):
        for pin in _pins_in_file(path):
            if pin not in pins:
                pins.append(pin)
    return pins


def _is_capture_blob(text: str) -> bool:
    sample = text.strip()
    return bool(
        _looks_like_curl(sample)
        or _looks_like_har(sample)
        or _har_paths(sample)
    )


def _shorten_cookie_value(value: str, by_pin: Dict[str, str], joined: bool = True) -> Optional[str]:
    """抓包写成只含 pt_key、pt_pin 的 Cookie。写不全的账号留在原文里。"""
    text = (value or "").strip()
    if not text or not by_pin:
        return None
    # joined 只在最外层按呆呆面板的 && 拆。拆开后的值里可以含有字面量 &&。
    if joined and _has_unescaped_separator(text, "&&"):
        changed = False
        pieces = []
        for part in _panel_cookie_values(text):
            updated = _shorten_cookie_value(part, by_pin, joined=False)
            if updated and updated != part:
                pieces.append(updated)
                changed = True
            else:
                pieces.append(part)
        if not changed:
            return None
        return "&&".join(pieces)
    if _is_capture_blob(text):
        pins = _pins_for_value(text)
        if not pins or any(pin not in by_pin for pin in pins):
            return None
        return "\n".join(by_pin[pin] for pin in pins)
    if not _has_device_fields(text):
        return None
    changed = False
    pieces = []
    for piece in _cookie_pieces(text):
        piece = piece.strip()
        if not piece:
            continue
        if _has_device_fields(piece):
            pin = unquote(_device_fields(piece).get("pt_pin", ""))
            if pin in by_pin:
                pieces.append(by_pin[pin])
                changed = True
                continue
        if not piece.endswith(";"):
            piece += ";"
        pieces.append(piece)
    if not changed:
        return None
    return "&".join(pieces)


def _shrink_stored_cookies(profiles: List[DeviceProfile]) -> None:
    """设备信息已经写入缓存的账号，把对应 JD_COOKIE 收成 pt_key 和 pt_pin。"""
    if not profiles:
        return
    by_pin = {profile.pt_pin: profile.cookie for profile in profiles if profile.pt_pin and profile.pt_key}
    if not by_pin:
        return
    entries = _cookie_entries()
    if not entries:
        current = os.environ.get("JD_COOKIE", "")
        updated = _shorten_cookie_value(current, by_pin)
        if not updated or updated == current.strip():
            return
        os.environ["JD_COOKIE"] = updated
        print("JD_COOKIE 已只保留 pt_key 和 pt_pin")
        return
    changed = False
    for entry in entries:
        updated = _shorten_cookie_value(entry["value"], by_pin)
        if not updated or updated == entry["value"].strip():
            continue
        try:
            entry["save"](updated)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            print(f"JD_COOKIE 没有改成只保留 pt_key 和 pt_pin: {exc}")
            continue
        if os.environ.get("JD_COOKIE", "").strip() == entry["value"].strip():
            os.environ["JD_COOKIE"] = updated
        changed = True
    if changed:
        print("JD_COOKIE 已只保留 pt_key 和 pt_pin")


def _ready_account_list(values: List[str], shrink: bool) -> List[DeviceProfile]:
    """每条 JD_COOKIE 单独解析。拼成一整段时，其中一条 curl 会让另外的号被丢掉。"""
    ready: List[DeviceProfile] = []
    recognized = False
    for value in values:
        try:
            ready.extend(_ready_accounts_value(value, shrink=False))
            recognized = True
        except NoAccounts as exc:
            text = str(exc)
            if text and text != "CK格式错误或无CK！...请检查":
                print(text)
            continue
    if not recognized:
        raise NoAccounts("CK格式错误或无CK！...请检查")
    ready = _merge_profiles(ready)
    if shrink:
        _shrink_stored_cookies(ready)
    return ready


def _keep_cookie_params() -> bool:
    """JD_COOKIE_KEEP_PARAMS=1 时，不把 JD_COOKIE 裁成只剩 pt_key/pt_pin。

    默认会裁：设备信息写进 cache/accounts 之后，环境变量只留票据更干净，
    面板里也好编辑。裁切只在设备信息齐全时才发生，所以「被裁」本身说明入库成功。

    但有两种情况需要留着参数：
      1. 青龙容器的 cache 没做持久化，docker 重建就丢了设备信息
      2. 抓包机和青龙是两台机器，想以 JD_COOKIE 为唯一真源
    这时把这个变量打开，JD_COOKIE 就一直保持
    pt_key=..;pt_pin=..;uuid=..;x-api-eid-token=..;tttparams=..; 的完整格式。
    """
    flag = (os.environ.get("JD_COOKIE_KEEP_PARAMS") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _ready_accounts_value(raw: str, shrink: bool) -> List[DeviceProfile]:
    """解析一条 JD_COOKIE。调用方已经按呆呆面板的 && 拆开。"""
    pieces = _cookie_pieces(raw)
    har_sources = []
    curl_commands = _curl_commands(raw)
    cookies = []
    device_profiles: List[DeviceProfile] = []
    # 整段已经是 curl 时，--data 里的 & 不能再按 Cookie 片段去认。
    if not curl_commands:
        for piece in pieces:
            curl_commands.extend(_curl_commands(_read_curl_file(piece)))
            if _looks_like_har(piece) or _har_paths(piece):
                har_sources.append(piece)
            elif _read_curl_file(piece):
                continue
            elif _has_device_fields(piece):
                profile = _profile_from_device_text(piece)
                if profile is not None:
                    device_profiles.append(profile)
            elif "pt_key=" in piece and "pt_pin=" in piece:
                for chunk in re.split(r"[&\r\n]+|(?<=;)(?=pt_key=)", piece, flags=re.I):
                    cookies.extend((item, chunk) for item in split_cookies(chunk))
            else:
                print(f"无法识别的 JD_COOKIE 片段，已跳过: {piece[:80]}")
    if har_sources or curl_commands:
        parsed: List[DeviceProfile] = []
        if har_sources:
            try:
                parsed.extend(_profiles_from_sources(har_sources))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise NoAccounts(f"HAR 解析失败: {exc}") from exc
        if curl_commands:
            parsed.extend(_profiles_from_curls(curl_commands))
        return _store_profiles(
            _merge_profiles(parsed),
            "抓包里没有带 pt_key 和 pt_pin 的请求",
            shrink=shrink,
        )
    ready: List[DeviceProfile] = []
    if device_profiles:
        ready.extend(
            _store_profiles(
                _merge_profiles(device_profiles),
                "分号配置里没有可用账号",
                shrink=shrink,
            )
        )
    if not cookies:
        if device_profiles:
            return ready
        raise NoAccounts("CK格式错误或无CK！...请检查")
    for cookie, source in cookies:
        pin = account_name(cookie)
        profile = load_profile(pin)
        cached_pin = unquote(profile.pt_pin).strip() if profile is not None else ""
        if profile is None or cached_pin != unquote(pin).strip():
            print(f"账号 {pin} 没有单独的设备信息，已跳过")
            continue
        # 这次传入的 pt_key 更新登录态，设备字段仍用该账号缓存，不借用别的号。定位、unionId 有就补上。
        fields = _device_fields(source)
        for key, value in location_from_fields(fields).items():
            setattr(profile, key, value)
        union_id = _plain(_field_text(fields.get("unionid") or fields.get("union_id") or ""), r"o[A-Za-z0-9_-]{10,40}")
        if union_id:
            profile.union_id = union_id
        matched = re.search(r"pt_key=([^;]+)", cookie, flags=re.I)
        if not matched:
            print(f"账号 {pin} 没有 pt_key，已跳过")
            continue
        profile.pt_key = matched.group(1)
        save_profile(profile)
        missing = profile.missing()
        if missing:
            print(_incomplete_message(pin, profile))
            continue
        if not _tls_ready(profile):
            continue
        ready.append(profile)
    return ready


def _selected_pins() -> Optional[set]:
    """JD_ONLY_PINS 用 & 或逗号写出这次要跑的 pt_pin。空着表示不限制。"""
    raw = os.environ.get("JD_ONLY_PINS", "").strip()
    if not raw:
        return None
    selected = set()
    for part in re.split(r"[&,\s]+", raw):
        pin = unquote(part.strip())
        if pin:
            selected.add(pin)
    return selected or None


def _apply_pin_limit(profiles: List[DeviceProfile]) -> List[DeviceProfile]:
    selected = _selected_pins()
    if selected is None:
        return profiles
    return [item for item in profiles if unquote(item.pt_pin or "") in selected]


def _panel_designated_jd_cookie() -> bool:
    """青龙、呆呆的 desi / conc 已经按序号筛过 JD_COOKIE，并写入 envParam、numParam。

    这时进程里的 JD_COOKIE 才是这次要跑的号。再读面板库会把全部启用账号拿回来。
    """
    name = (os.environ.get("envParam") or "").strip()
    spec = (os.environ.get("numParam") or "").strip()
    return name == "JD_COOKIE" and bool(spec)


def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True) -> List[DeviceProfile]:
    """解析 JD_COOKIE。HAR、curl 和分号设备配置会写入 cache/accounts。只写 Cookie 时使用该账号已有的设备信息。

    面板上每条启用的 JD_COOKIE 单独解析，不能先拼成一整段。一条还是 curl 时，
    拼在一起就只会留下 curl 里的号。呆呆面板把同名变量拼进进程时，某一条含 & 会用 && 分隔，
    先按 && 拆开，curl 里的 & 才不会被当成账号分隔符。没有 && 时仍按 & 拆。
    面板 desi、conc 指定账号时只用注入的 JD_COOKIE，不再从库里读全部启用账号。
    作者任务隔一会儿会再读一遍账号，青龙条数和 ClientHello 只在第一次打印。
    """
    global _accounts_announced
    announce = not _accounts_announced
    from_env = raw is None
    # JD_COOKIE_KEEP_PARAMS=1 时不裁（详见 _keep_cookie_params 的说明）
    shrink_from_env = from_env and not _keep_cookie_params()
    if raw is None:
        if _panel_designated_jd_cookie():
            raw = os.environ.get("JD_COOKIE", "")
            if announce:
                print("面板指定账号运行，使用注入的 JD_COOKIE")
        else:
            values = _ql_cookie_values()
            if len(values) > 1:
                if announce:
                    print(f"从青龙读取了 {len(values)} 条启用的 JD_COOKIE")
                profiles = _apply_pin_limit(_ready_account_list(values, shrink_from_env))
                if announce:
                    _accounts_announced = True
                if profiles and start_author:
                    _start_author_tasks()
                return profiles
            raw = values[0] if values else os.environ.get("JD_COOKIE", "")
    raw = (raw or "").strip()
    if not raw:
        raise NoAccounts("请配置环境变量 JD_COOKIE")
    values = _panel_cookie_values(raw)
    if len(values) == 1:
        profiles = _ready_accounts_value(values[0], shrink_from_env)
    else:
        profiles = _ready_account_list(values, shrink_from_env)
    profiles = _apply_pin_limit(profiles)
    if announce:
        _accounts_announced = True
    if profiles and start_author:
        _start_author_tasks()
    return profiles


def split_cookies(raw: str) -> list:
    """青龙多账号用 &、换行，或下一段以 ;pt_key= 接上。每段取出 pt_key 和 pt_pin。"""
    if "pt_key=" not in raw or "pt_pin=" not in raw:
        return []
    cookies = []
    for chunk in re.split(r"[&\r\n]+|(?<=;)(?=pt_key=)", raw, flags=re.I):
        key = re.search(r"pt_key=([^;\s&]+)", chunk, flags=re.I)
        pin = re.search(r"pt_pin=([^;\s&]+)", chunk, flags=re.I)
        if not key or not pin:
            continue
        cookies.append(f"pt_key={key.group(1)};pt_pin={pin.group(1)};")
    return cookies


def account_name(cookie: str) -> str:
    matched = re.findall(r"pt_pin=(.*?);", cookie)
    if not matched:
        return "unknown"
    return unquote(matched[0]) or "unknown"


def _profile_for_cookie(cookie: str) -> Optional[DeviceProfile]:
    """登录校验先看这个账号自己的设备信息，不看请求里临时写的浏览器 UA。"""
    try:
        return current_profile()
    except RuntimeError:
        pin = account_name(cookie)
        if not pin or pin == "unknown":
            return None
        return load_profile(pin)


# 接口明确回「未登录」的 retcode。只有它才禁用账号，别的非 0 码可能只是接口临时异常。
LOGIN_EXPIRED_RETCODE = "1001"
_login_retcodes: Dict[str, str] = {}


def disable_expired_account(pin: str) -> bool:
    """登录校验确认 Cookie 失效后，禁用这个账号所在的 JD_COOKIE。青龙写 status=1，呆呆写 enabled=0。"""
    pin = unquote(str(pin or "")).strip()
    if not pin or pin == "unknown":
        return False
    rows = [(entry, _pins_for_value(entry["value"])) for entry in _cookie_entries()]
    rows = [(entry, pins) for entry, pins in rows if pin in pins]
    if not rows:
        return False
    retcode = _login_retcodes.get(pin, "")
    if retcode != LOGIN_EXPIRED_RETCODE:
        print(f"账号 {pin} 登录校验返回 retcode={retcode or '空'}，不是明确的未登录，没有禁用")
        return False
    disabled = False
    for entry, pins in rows:
        if len(pins) > 1:
            print(f"账号 {pin} 所在的 JD_COOKIE 里还有其他账号，没有禁用。一个账号单独放一条才能自动禁用")
            continue
        disable = entry.get("disable")
        if disable is None:
            print(f"账号 {pin} 没有禁用：环境变量表没有 status 或 enabled 字段")
            continue
        try:
            disable()
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            print(f"账号 {pin} 没有禁用: {exc}")
            continue
        disabled = True
    if disabled:
        print(f"账号 {pin} 已禁用")
        _remember_expired(pin)
    return disabled


def note_expired_login(pin: str) -> bool:
    """活动接口明确返回未登录。先尝试 wskey 换票，换不到再禁用并推送过期通知。"""
    pin = unquote(str(pin or "")).strip()
    if not pin or pin == "unknown":
        return False
    if renew_expired_cookie(pin):
        return False
    _login_retcodes[pin] = LOGIN_EXPIRED_RETCODE
    disabled = disable_expired_account(pin)
    _remember_expired(pin)
    _push_expired_accounts()
    return disabled


# Cookie 失效时用对应 wskey 换新 pt_key。没有对应 wskey 就按原来的失效处理。
_BLANK_URL = "https://plogin.m.jd.com/jd-mlogin/static/html/appjmp_blank.html"
_APPJMP_URL = "https://un.m.jd.com/cgi-bin/app/appjmp"
_RENEW_COOLDOWN = 60
_renewed_at: Dict[str, float] = {}
_renew_fail: Dict[str, str] = {}
_renewing = False
_WSKEY_VALUE = re.compile(r"(?:^|[;&\s\"'])wskey\s*=\s*", flags=re.I)
_JSKEY_VALUE = re.compile(r"(?:^|[;&\s\"'])jskey\s*=\s*", flags=re.I)
_LITE_UA = (
    "JDMobileLite/15.4.0 (iPhone; iOS; Scale/3.00);jdmall;iphone;"
    "version/15.4.0;build/2222;network/wifi;screen/1170x2532;os/15.1.1"
)


def _renew_enabled() -> bool:
    return os.environ.get("JD_CK_RENEW", "1").strip().lower() not in ("0", "false", "off")


def _bare_pin(value: str) -> str:
    text = unquote(str(value or "")).strip()
    if not text:
        return ""
    found = re.findall(r"(?:pt_pin|pin)=([^;&\s]+)", text, flags=re.I)
    if found:
        return unquote(found[0]).strip()
    return text.strip("; ")


def _wskey_value(value: str) -> str:
    text = unquote(str(value or "")).strip()
    if not text:
        return ""
    matches = list(_WSKEY_VALUE.finditer(text))
    if matches:
        rest = text[matches[-1].end():]
        if rest[:1] in ('"', "'"):
            quote_ch = rest[0]
            end = rest.find(quote_ch, 1)
            found = rest[1:end] if end >= 0 else rest[1:]
        else:
            matched = re.match(r"[^;&\s\"']+", rest)
            found = matched.group(0) if matched else ""
        return unquote(found.strip().strip("\"'")).strip()
    if "wskey=" in text.lower():
        return ""
    js_matches = list(_JSKEY_VALUE.finditer(text))
    if js_matches:
        rest = text[js_matches[-1].end():]
        matched = re.match(r"[^;&\s\"']+", rest)
        found = matched.group(0) if matched else ""
        return unquote(found.strip().strip("\"'")).strip()
    if "jskey=" in text.lower():
        return ""
    return unquote(text.strip("; \t\r\n\"'"))


def _lite_secret(value: str) -> str:
    text = unquote(str(value or "")).strip()
    if not text:
        return ""
    js_matches = list(_JSKEY_VALUE.finditer(text))
    if js_matches:
        rest = text[js_matches[-1].end():]
        matched = re.match(r"[^;&\s\"']+", rest)
        found = matched.group(0) if matched else ""
        return unquote(found.strip().strip("\"'")).strip()
    return _wskey_value(text)


def _pins_of_wsck(text: str) -> List[str]:
    return [unquote(item) for item in re.findall(r"(?:pt_pin|pin)=([^;&\s]+)", str(text or ""), flags=re.I)]


def _panel_named_values(env_name: str) -> List[str]:
    """读面板里启用的同名环境变量。只取值，不写回。"""
    found: List[str] = []
    for path in _cookie_db_candidates():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as handle:
                magic = handle.read(16)
            if magic.startswith(b"SQLite format 3"):
                conn = _sqlite_readonly(path)
                try:
                    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    for table in tables:
                        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
                            continue
                        columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                        lower = {str(name).lower(): name for name in columns}
                        if "name" not in lower or "value" not in lower:
                            continue
                        status_sql = "0"
                        if "status" in lower:
                            status_sql = f'"{lower["status"]}"'
                        elif "enabled" in lower:
                            status_sql = f'CASE WHEN "{lower["enabled"]}" THEN 0 ELSE 1 END'
                        sql = (
                            f'SELECT "{lower["value"]}", {status_sql} FROM "{table}" '
                            f'WHERE "{lower["name"]}" = ?'
                        )
                        for value, status in conn.execute(sql, (env_name,)):
                            if _env_disabled(status):
                                continue
                            text = str(value or "").strip()
                            if text:
                                found.append(text)
                        if found:
                            return found
                finally:
                    conn.close()
            else:
                with open(path, "r", encoding="utf-8-sig") as handle:
                    data = json.load(handle)
                rows = data
                if isinstance(data, dict):
                    for key in ("data", "envs"):
                        if isinstance(data.get(key), list):
                            rows = data[key]
                            break
                    else:
                        continue
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict) or str(row.get("name") or "") != env_name:
                        continue
                    if _env_disabled(row.get("status")):
                        continue
                    text = str(row.get("value") or "").strip()
                    if text:
                        found.append(text)
                if found:
                    return found
        except (OSError, ValueError, TypeError, json.JSONDecodeError, sqlite3.Error):
            continue
    return found


def _wsck_chunks() -> List[str]:
    raw = (os.environ.get("JD_WSCK") or "").strip()
    values = [raw] if raw else []
    if not values:
        values = _panel_named_values("JD_WSCK")
    chunks: List[str] = []
    for value in values:
        for chunk in re.split(r"[&\r\n]+", value):
            text = chunk.strip()
            if text:
                chunks.append(text)
    return chunks


def find_wskey(pin: str = "") -> str:
    """找这个账号对应的 wskey。先 JD_WSCK，再账号缓存里的原生会话。"""
    pin = _bare_pin(pin)
    chunks = _wsck_chunks()
    unmatched = []
    for chunk in chunks:
        low = chunk.lower()
        if "wskey=" not in low and "jskey=" not in low and not _wskey_value(chunk):
            continue
        owners = _pins_of_wsck(chunk)
        if pin and owners and pin not in owners:
            continue
        if pin and owners and pin in owners:
            return chunk
        unmatched.append(chunk)
    if pin and len(unmatched) == 1 and len(chunks) == 1:
        return unmatched[0]
    profile = None
    try:
        profile = current_profile()
    except RuntimeError:
        profile = load_profile(pin) if pin else None
    if profile is not None:
        extra = {}
        raw = (profile.extra or "").strip()
        if raw:
            try:
                loaded = json.loads(raw)
            except ValueError:
                loaded = None
            if isinstance(loaded, dict):
                extra = loaded
        native = extra.get("native")
        if isinstance(native, dict):
            cookie = str(native.get("cookie") or "")
            if "wskey=" in cookie.lower() or "jskey=" in cookie.lower():
                return cookie
    return ""


def live_cookie(cookie: str) -> str:
    """请求发出前换成这个号当前的 pt_key。网页 thor 和原生 wskey 不改。"""
    text = str(cookie or "")
    if _renewing:
        return text
    if "pt_key=" not in text or "pt_pin=" not in text:
        return text
    pin = account_name(text)
    if not pin or pin == "unknown":
        return text
    profile = None
    try:
        current = current_profile()
        if _bare_pin(current.pt_pin) == pin:
            profile = current
    except RuntimeError:
        profile = None
    if profile is None:
        profile = load_profile(pin)
    if profile is None or not profile.pt_key:
        return text
    if f"pt_key={profile.pt_key}" in text:
        return text
    updated = re.sub(r"pt_key=[^;]*", "pt_key=%s" % profile.pt_key, text, count=1)
    return updated


def rewrite_request_headers(headers: Dict[str, Any]) -> Dict[str, Any]:
    cookie = headers.get("Cookie")
    if cookie is None:
        cookie = headers.get("cookie")
        key = "cookie"
    else:
        key = "Cookie"
    if not cookie:
        return headers
    updated = live_cookie(str(cookie))
    if updated == cookie:
        return headers
    changed = dict(headers)
    changed[key] = updated
    return changed


def payload_login_expired(data: Any) -> bool:
    """接口正文明确是未登录时才换票，避免把别的业务码当成掉线。"""
    if isinstance(data, dict):
        if data.get("login") is False:
            return True
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        if inner.get("login") is False:
            return True
        parts = [
            data.get("msg"),
            data.get("message"),
            data.get("resultMsg"),
            data.get("echo"),
            data.get("errorMessage"),
            inner.get("msg"),
            inner.get("message"),
        ]
        text = " ".join(str(item or "") for item in parts)
    else:
        text = str(data or "")
    return any(mark in text for mark in ("未登录", "尚未登录", "请先登录", "请登录", "登录状态失效"))


def login_expired_error(exc: BaseException) -> bool:
    text = str(exc or "")
    return any(
        mark in text
        for mark in ("未登录", "尚未登录", "请先登录", "Cookie 已失效", "Cookie已失效", "登录状态失效", "Cookie 可能已失效")
    )


def _cookie_value(cookies: Dict[str, str], name: str) -> str:
    for key, value in cookies.items():
        if str(key).lower() == name.lower():
            return str(value or "").strip()
    return ""


def _cookies_from_response(response) -> Dict[str, str]:
    found: Dict[str, str] = {}
    jar = response.cookies.get_dict() if getattr(response, "cookies", None) is not None else {}
    found.update(jar)
    raw = ""
    for key, value in (response.headers or {}).items():
        if str(key).lower() == "set-cookie":
            raw = str(value or "")
            break
    for line in raw.splitlines():
        first = line.split(";", 1)[0]
        name, sep, value = first.partition("=")
        if sep and name.strip():
            found[name.strip()] = value.strip()
    return found


def _ticket_ok(token_key: str) -> bool:
    text = (token_key or "").strip()
    if not text or text == "xxx" or text.startswith("@"):
        return False
    return "fake" not in text.lower()


def _native_session_of(profile: Optional[DeviceProfile]) -> Dict[str, str]:
    if profile is None:
        return {}
    raw = (profile.extra or "").strip()
    if not raw:
        return {}
    try:
        extra = json.loads(raw)
    except ValueError:
        return {}
    native = extra.get("native") if isinstance(extra, dict) else None
    if not isinstance(native, dict):
        return {}
    cookie = str(native.get("cookie") or "")
    if "wskey=" not in cookie.lower():
        return {}
    return {str(key): str(value or "") for key, value in native.items()}


def _appjmp_cookie(token_key: str, user_agent: str) -> Tuple[str, str]:
    response = pool.get(
        _APPJMP_URL,
        params={"tokenKey": token_key, "to": _BLANK_URL},
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": user_agent,
            "x-requested-with": "com.jingdong.app.mall",
        },
        allow_redirects=False,
        timeout=20,
    )
    cookies = _cookies_from_response(response)
    pt_key = _cookie_value(cookies, "pt_key")
    pt_pin = unquote(_cookie_value(cookies, "pt_pin"))
    return pt_key, pt_pin


def _convert_native(profile: DeviceProfile) -> Tuple[str, str, str]:
    """用账号缓存里的原生会话换票。返回 (pt_key, pt_pin, 失败原因)。"""
    try:
        from native_client import NativeSession, native_json
    except Exception as exc:
        return "", "", f"原生换票组件加载失败：{exc}"
    try:
        session = NativeSession(profile)
        data = native_json(
            session,
            "genToken",
            {"to": _BLANK_URL},
            "com.jingdong.app.mall.WebActivity",
        )
    except Exception as exc:
        return "", "", f"原生换票失败：{exc}"
    token_key = str(data.get("tokenKey") or "")
    if not _ticket_ok(token_key):
        return "", "", "原生换票没有拿到有效票据"
    ua = profile.user_agent or "jdapp;android"
    pt_key, pt_pin = _appjmp_cookie(token_key, ua)
    return pt_key, pt_pin, ""


def _wskey_sign_core(raw: bytes) -> bytes:
    table = [0x37, 0x92, 0x44, 0x68, 0xA5, 0x3D, 0xCC, 0x7F, 0xBB, 0xF, 0xD9, 0x88, 0xEE, 0x9A, 0xE9, 0x5A]
    key2 = b"80306f4370b39fd5630ad0529f77adb6"
    out = [0 for _ in range(len(raw))]
    for index in range(len(raw)):
        r0 = int(raw[index])
        r2 = table[index & 0xF]
        r4 = int(key2[index & 7])
        r0 = r2 ^ r0
        r0 = r0 ^ r4
        r0 = r0 + r2
        r2 = r2 ^ r0
        r1 = int(key2[index & 7])
        r2 = r2 ^ r1
        out[index] = r2 & 0xFF
    return bytes(out)


def _wskey_sign(function_id: str, body: str, uuid_str: str, client: str, client_version: str, stamp: int, sv: str) -> str:
    joined = "functionId=%s&body=%s&uuid=%s&client=%s&clientVersion=%s&st=%s&sv=%s" % (
        function_id,
        body,
        uuid_str,
        client,
        client_version,
        stamp,
        sv,
    )
    digest = _wskey_sign_core(joined.encode("utf-8"))
    return hashlib.md5(base64.b64encode(digest)).hexdigest()


def _wskey_b64(text: str) -> str:
    src = "KLMNOPQRSTABCDEFGHIJUVWXYZabcdopqrstuvwxefghijklmnyz0123456789+/"
    dst = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    return base64.b64encode(text.encode("utf-8")).decode("utf-8").translate(str.maketrans(src, dst))


def _wskey_ua() -> str:
    stamp = round(time.time() * 1000)
    aid = _wskey_b64("".join(str(uuid.uuid4()).split("-"))[16:])
    oaid = _wskey_b64("".join(str(uuid.uuid4()).split("-"))[16:])
    return (
        'jdapp;android;11.1.4;;;appBuild/98176;ef/1;ep/{"hdid":"JM9F1ywUPwflvMIpYPok0tt5k9kW4ArJEU3lfLhxBqw=",'
        '"ts":%s,"ridx":-1,"cipher":{"sv":"CJS=","ad":"%s","od":"%s","ov":"CzO=","ud":"%s"},'
        '"ciphertype":5,"version":"1.2.0","appname":"com.jingdong.app.mall"};Mozilla/5.0 (Linux; Android 12; M2102K1C '
        "Build/SKQ1.220303.001; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/97.0.4692.98 Mobile Safari/537.36"
        % (stamp, aid, oaid, aid)
    )


def _convert_wsck(pin: str, wsck: str) -> Tuple[str, str, str]:
    """只有 pin 和 wskey 时，按常见的 genToken 再 appjmp 换票。"""
    if "jskey=" in str(wsck or "").lower() and "wskey=" not in str(wsck or "").lower():
        return "", "", "这边换票需要 wskey"
    wskey = _wskey_value(wsck)
    if not wskey:
        return "", "", "wskey 为空或格式不对"
    owners = _pins_of_wsck(wsck)
    cookie_pin = owners[0] if owners else pin
    cookie = "pin=%s;wskey=%s;" % (cookie_pin, wskey)
    suid = "".join(str(uuid.uuid4()).split("-"))[16:]
    buid = _wskey_b64(suid)
    stamp = round(time.time() * 1000)
    sv = random.choice(["102", "111", "120"])
    ep = json.dumps(
        {
            "hdid": "JM9F1ywUPwflvMIpYPok0tt5k9kW4ArJEU3lfLhxBqw=",
            "ts": stamp,
            "ridx": -1,
            "cipher": {
                "area": "CV8yEJUzXzU0CNG0XzK=",
                "d_model": "JWunCVVidRTr",
                "wifiBssid": "dW5hbw93bq==",
                "osVersion": "CJS=",
                "d_brand": "WQvrb21f",
                "screen": "CJuyCMenCNq=",
                "uuid": buid,
                "aid": buid,
                "openudid": buid,
            },
            "ciphertype": 5,
            "version": "1.2.0",
            "appname": "com.jingdong.app.mall",
        },
        separators=(",", ":"),
    )
    body = '{"to":"https%3a%2f%2fplogin.m.jd.com%2fjd-mlogin%2fstatic%2fhtml%2fappjmp_blank.html"}'
    sign = _wskey_sign("genToken", body, suid, "android", "11.1.4", stamp, sv)
    params = {
        "functionId": "genToken",
        "clientVersion": "11.1.4",
        "build": "98176",
        "client": "android",
        "partner": "google",
        "oaid": suid,
        "sdkVersion": "31",
        "lang": "zh_CN",
        "harmonyOs": "0",
        "networkType": "UNKNOWN",
        "uemps": "0-2",
        "ext": '{"prstate": "0", "pvcStu": "1"}',
        "eid": "eidAcef08121fds9MoeSDdMRQ1aUTyb1TyPr2zKHk5Asiauw+K/WvS1Ben1cH6N0UnBd7lNM50XEa2kfCcA2wwThkxZc1MuCNtfU/oAMGBqadgres4BU",
        "ef": "1",
        "ep": ep,
        "st": stamp,
        "sign": sign,
        "sv": sv,
    }
    ua = _wskey_ua()
    try:
        response = pool.post(
            "https://api.m.jd.com/client.action",
            params=params,
            data="body=%7B%22to%22%3A%22https%253a%252f%252fplogin.m.jd.com%252fjd-mlogin%252fstatic%252fhtml%252fappjmp_blank.html%22%7D&",
            headers={
                "Cookie": cookie,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "User-Agent": ua,
            },
            timeout=15,
        )
        payload = response.json()
    except Exception as exc:
        return "", "", f"wskey 换票请求失败：{exc}"
    token_key = str((payload or {}).get("tokenKey") or "")
    if not _ticket_ok(token_key):
        return "", "", "wskey 无效或已过期"
    pt_key, pt_pin = _appjmp_cookie(token_key, ua)
    return pt_key, pt_pin, ""


def _cookie_field(text: str, name: str) -> str:
    matched = re.search(r"(?:^|[;&\s])%s=([^;&\s]+)" % re.escape(name), str(text or ""), flags=re.I)
    return unquote(matched.group(1)).strip() if matched else ""


def _lite_profile(profile: Optional[DeviceProfile], wsck: str) -> Tuple[str, str, str, str]:
    ua = ""
    if profile is not None:
        ua = str(profile.user_agent or "")
    if "jdmobilelite" not in ua.lower():
        ua = _LITE_UA
    android = "android" in ua.lower()
    appid = "lite-android" if android else "lite-apple"
    client = "android" if android else "ios"
    version = "15.4.0" if android else "9.4.0"
    return ua, appid, client, version


def _lite_post(function_id: str, body: str, cookie: str, ua: str, appid: str, client: str, version: str) -> Dict[str, Any]:
    suid = "".join(str(uuid.uuid4()).split("-"))[16:]
    stamp = round(time.time() * 1000)
    sv = random.choice(["102", "111", "120"])
    sign = _wskey_sign(function_id, body, suid, client, version, stamp, sv)
    form = {
        "functionId": function_id,
        "appid": appid,
        "body": body,
        "build": "2222",
        "client": client,
        "clientVersion": version,
        "uuid": suid,
        "st": str(stamp),
        "sv": sv,
        "sign": sign,
    }
    headers = {
        "Cookie": cookie,
        "User-Agent": ua,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "j-e-c": (
            "%%7B%%22hdid%%22%%3A%%22JM9F1ywUPwflvMIpYPok0tt5k9kW4ArJEU3lfLhxBqw%%3D%%22%%2C%%22ts%%22%%3A%s"
            "%%2C%%22ridx%%22%%3A-1%%2C%%22cipher%%22%%3A%%7B%%22pin%%22%%3A%%22awHpZXZ1JQrEHW9uHvvB%%22%%7D%%2C"
            "%%22ciphertype%%22%%3A5%%2C%%22version%%22%%3A%%221.2.1%%22%%2C%%22appname%%22%%3A%%22com.jd.jdlite%%22%%7D"
            % stamp
        ),
        "x-rp-client": "%s_4.0.0" % ("android" if client == "android" else "ios"),
        "x-rp-onf": "appid",
        "x-referer-package": "com.jd.jdlite",
        "charset": "UTF-8",
        "x-referer-page": "com.jd.lib.login.NewLoginActivity",
    }
    response = pool.post(
        "https://api.m.jd.com/client.action",
        data=form,
        headers=headers,
        timeout=15,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cookies = _cookies_from_response(response)
    if cookies.get("pt_key") and not payload.get("pt_key"):
        payload["pt_key"] = cookies.get("pt_key")
    if cookies.get("pt_pin") and not payload.get("pt_pin"):
        payload["pt_pin"] = cookies.get("pt_pin")
    return payload


def _convert_lite(pin: str, wsck: str, profile: Optional[DeviceProfile]) -> Tuple[str, str, str]:
    """特价版换票：wmHome、newUserInfo，再 ptLogin 换 pt_key。"""
    native_cookie = ""
    if profile is not None:
        extra_raw = (profile.extra or "").strip()
        if extra_raw:
            try:
                extra = json.loads(extra_raw)
            except ValueError:
                extra = {}
            native = extra.get("native") if isinstance(extra, dict) else None
            if isinstance(native, dict):
                native_cookie = str(native.get("cookie") or "")
    secret = _lite_secret(wsck) or _lite_secret(native_cookie)
    if not secret:
        return "", "", "特价换票没有可用的 jskey 或 wskey"
    pin_hash = _cookie_field(wsck, "pin_hash") or _cookie_field(native_cookie, "pin_hash")
    if not pin_hash and profile is not None:
        extra_raw = (profile.extra or "").strip()
        if not pin_hash and extra_raw:
            try:
                extra = json.loads(extra_raw)
            except ValueError:
                extra = {}
            if isinstance(extra, dict):
                pin_hash = str(extra.get("pin_hash") or "")
    ept_pin = ""
    old_key = ""
    if profile is not None:
        old_key = str(profile.pt_key or "")
        extra_raw = (profile.extra or "").strip()
        if extra_raw:
            try:
                extra = json.loads(extra_raw)
            except ValueError:
                extra = {}
            if isinstance(extra, dict):
                ept_pin = str(extra.get("ept_pin") or "")
    ua, appid, client, version = _lite_profile(profile, wsck)
    if ept_pin and client == "android":
        ept_pin = ept_pin.upper()
    cookie = "wskey=%s;pin=%s;" % (secret, quote(pin, safe=""))
    if pin_hash:
        cookie += "pin_hash=%s;" % pin_hash
    try:
        _lite_post(
            "wmHome",
            '{"messageIconHidden":true,"taroSDKVersion":"1.18.50","screens":"0","hideWalletData":"0","equalScaling":true,"locationArea":"0_0_0_0","userData":"","lbsArea":"16_1341_1347_44750","overseas":"","lbsLat":"23.940061","menuTimeStamp":"%s","headTaskRefresh":"0","lbsLng":"117.613088","todayFirst":"2","employFlag":"0"}'
            % int(time.time() * 1000),
            cookie,
            ua,
            appid,
            client,
            version,
        )
        _lite_post(
            "newUserInfo",
            '{"flag":"nickname","fromSource":1,"sourceLevel":"1"}',
            cookie,
            ua,
            appid,
            client,
            version,
        )
        short_body = '{"appid":1125,"sceneid":4,"bizSeq":321}'
        long_body = '{"sceneid":4,"ptlogin_key":"%s","appid":1125,"bizSeq":45,"ptlogin_pin":"%s"}' % (old_key, ept_pin)
        payload = _lite_post("ptLogin", short_body, cookie, ua, appid, client, version)
        pt_key = str(payload.get("pt_key") or "")
        if not pt_key or "fake" in pt_key.lower():
            payload = _lite_post("ptLogin", long_body, cookie, ua, appid, client, version)
            pt_key = str(payload.get("pt_key") or "")
    except Exception as exc:
        return "", "", f"特价换票请求失败：{exc}"
    got_pin = unquote(str(payload.get("pt_pin") or pin))
    if not pt_key or pt_key.startswith("fake_") or "fake" in pt_key.lower():
        return "", "", "特价换票没有换出登录态"
    new_ept = str(payload.get("ept_pin") or "")
    if new_ept and profile is not None:
        extra = {}
        extra_raw = (profile.extra or "").strip()
        if extra_raw:
            try:
                loaded = json.loads(extra_raw)
            except ValueError:
                loaded = None
            if isinstance(loaded, dict):
                extra = loaded
        extra["ept_pin"] = new_ept
        if pin_hash:
            extra["pin_hash"] = pin_hash
        profile.extra = json.dumps(extra, ensure_ascii=False, separators=(",", ":"))
    return pt_key, got_pin, ""


def _replace_stored_pt_key(pin: str, pt_key: str) -> None:
    cookie = "pt_key=%s;pt_pin=%s;" % (pt_key, pin)
    current = os.environ.get("JD_COOKIE", "")
    if current:
        parts = re.split(r"(&)", current)
        changed = False
        rebuilt = []
        for part in parts:
            if part == "&":
                rebuilt.append(part)
                continue
            owners = [unquote(item) for item in re.findall(r"pt_pin=([^;&\s]+)", part, flags=re.I)]
            if pin in owners and "pt_key=" in part:
                rebuilt.append(re.sub(r"pt_key=[^;]*", "pt_key=%s" % pt_key, part, count=1))
                changed = True
            else:
                rebuilt.append(part)
        if changed:
            os.environ["JD_COOKIE"] = "".join(rebuilt)
        elif "pt_key=" in current and pin in current:
            os.environ["JD_COOKIE"] = re.sub(r"pt_key=[^;]*", "pt_key=%s" % pt_key, current, count=1)
    for entry in _cookie_entries():
        value = str(entry.get("value") or "")
        pins = _pins_for_value(value)
        if pin not in pins or "pt_key=" not in value:
            continue
        updated = value
        chunks = re.split(r"(&)", value)
        rebuilt = []
        touched = False
        for part in chunks:
            if part == "&":
                rebuilt.append(part)
                continue
            owners = [unquote(item) for item in re.findall(r"pt_pin=([^;&\s]+)", part, flags=re.I)]
            if pin in owners and "pt_key=" in part:
                rebuilt.append(re.sub(r"pt_key=[^;]*", "pt_key=%s" % pt_key, part, count=1))
                touched = True
            else:
                rebuilt.append(part)
        if touched:
            updated = "".join(rebuilt)
        if updated == value:
            continue
        save = entry.get("save")
        if save is None:
            continue
        try:
            save(updated)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            print(f"账号 {pin} 换票成功，但 JD_COOKIE 没有写回：{exc}")
    profile = None
    try:
        current_profile_obj = current_profile()
        if _bare_pin(current_profile_obj.pt_pin) == pin:
            profile = current_profile_obj
    except RuntimeError:
        profile = None
    cached = load_profile(pin)
    target = profile or cached
    if target is None:
        return
    target.pt_key = pt_key
    target.pt_pin = pin
    target.pt_key_at = datetime.now(EARNINGS_TZ).strftime("%Y-%m-%d %H:%M:%S")
    save_profile(target)
    if cached is not None and profile is not None and cached is not profile:
        cached.pt_key = pt_key
        cached.pt_key_at = target.pt_key_at
        cached.extra = target.extra
        save_profile(cached)


def _verify_new_cookie(cookie: str, profile: Optional[DeviceProfile]) -> bool:
    headers = {
        "Cookie": cookie,
        "Accept": "*/*",
        "Connection": "close",
        "Referer": "https://plogin.m.jd.com/",
        "Host": "plogin.m.jd.com",
        "Accept-Language": "zh-cn",
    }
    if profile is not None and profile.user_agent:
        headers["User-Agent"] = profile.user_agent
    try:
        resp = pool.get(
            "https://plogin.m.jd.com/cgi-bin/ml/islogin",
            headers=headers,
            timeout=30,
        ).json()
        return str(resp.get("islogin")) == "1"
    except Exception:
        return False


def renew_expired_cookie(pin: str) -> str:
    """Cookie 失效后换一张新票。成功返回新 Cookie，没有对应 wskey 或换不到返回空。"""
    global _renewing
    pin = _bare_pin(pin)
    if not pin or pin == "unknown":
        return ""
    if not _renew_enabled():
        return ""
    if _renewing:
        return ""
    failed = _renew_fail.get(pin, "")
    if failed in ("no_wskey", "bad_wskey"):
        return ""
    last_ok = _renewed_at.get(pin, 0.0)
    if last_ok and time.monotonic() - last_ok < _RENEW_COOLDOWN:
        profile = None
        try:
            current = current_profile()
            if _bare_pin(current.pt_pin) == pin:
                profile = current
        except RuntimeError:
            profile = load_profile(pin)
        if profile is not None and profile.pt_key:
            return profile.cookie
        return ""
    wsck = find_wskey(pin)
    profile = None
    try:
        current = current_profile()
        if _bare_pin(current.pt_pin) == pin:
            profile = current
    except RuntimeError:
        profile = load_profile(pin)
    native = _native_session_of(profile)
    if not wsck and not native:
        _renew_fail[pin] = "no_wskey"
        print(f"账号 {pin} 没有对应 wskey，跳过换票")
        return ""
    print(f"账号 {pin} Cookie 失效，先用这边的 wskey 换票")
    _renewing = True
    try:
        pt_key = ""
        got_pin = ""
        reason = ""
        if native and profile is not None:
            pt_key, got_pin, reason = _convert_native(profile)
        if (not pt_key or pt_key.startswith("fake_")) and wsck:
            pt_key, got_pin, reason = _convert_wsck(pin, wsck)
        if not pt_key or pt_key.startswith("fake_") or "fake" in pt_key.lower():
            print(f"账号 {pin} 这边换票不行，改试特价换票")
            lite_src = wsck or (native.get("cookie") if native else "")
            pt_key, got_pin, lite_reason = _convert_lite(pin, lite_src, profile)
            if lite_reason:
                reason = lite_reason
        if not pt_key or pt_key.startswith("fake_") or "fake" in pt_key.lower():
            _renew_fail[pin] = "bad_wskey" if "无效" in (reason or "") else "fail"
            print(f"账号 {pin} 换票失败：{reason or '没有换出登录态'}")
            return ""
        if got_pin and got_pin != pin:
            print(f"账号 {pin} 换票失败：换出的账号不一致")
            return ""
        cookie = "pt_key=%s;pt_pin=%s;" % (pt_key, pin)
        if not _verify_new_cookie(cookie, profile):
            print(f"账号 {pin} 这边换出的票复核没过，改试特价换票")
            lite_src = wsck or (native.get("cookie") if native else "")
            pt_key, got_pin, lite_reason = _convert_lite(pin, lite_src, profile)
            cookie = "pt_key=%s;pt_pin=%s;" % (pt_key, pin) if pt_key else ""
            if not cookie or not _verify_new_cookie(cookie, profile):
                print(f"账号 {pin} 换票失败：{lite_reason or '新票没有通过登录复核'}")
                return ""
        _replace_stored_pt_key(pin, pt_key)
        _renewed_at[pin] = time.monotonic()
        _renew_fail.pop(pin, None)
        _login_retcodes[pin] = "0"
        print(f"账号 {pin} 换票成功")
        return cookie
    finally:
        _renewing = False


def query_nickname(cookie: str) -> Optional[str]:
    """登录有效返回 pt_pin。Cookie 失效返回 None。只看登录页 islogin。火爆和代理错误继续往外抛。"""
    pin = account_name(cookie)
    profile = _profile_for_cookie(cookie)
    if profile is None:
        raise ValueError(f"账号 {pin} 没有设备信息，不是完整抓包")
    missing = profile.missing()
    if missing:
        raise ValueError(_incomplete_message(pin, profile).replace("，已跳过", ""))
    cookie = live_cookie(cookie)
    resp = pool.get(
        "https://plogin.m.jd.com/cgi-bin/ml/islogin",
        headers={
            "Cookie": cookie,
            "Accept": "*/*",
            "Connection": "close",
            "Referer": "https://plogin.m.jd.com/",
            "Host": "plogin.m.jd.com",
            "User-Agent": profile.user_agent,
            "Accept-Language": "zh-cn",
        },
        timeout=60,
    ).json()
    if str(resp.get("islogin")) == "1":
        _login_retcodes[pin] = "0"
        return pin
    _login_retcodes[pin] = LOGIN_EXPIRED_RETCODE
    if not _renewing:
        renewed = renew_expired_cookie(pin)
        if renewed:
            return query_nickname(renewed)
    return None


def check_login(cookie: str, user_num: int, pin_name: str, gap: int = REQUEST_GAP_SECONDS):
    """登录有效返回 True。失效或异常返回 False。火爆返回 LOGIN_HOT，调用方不要计失败。"""
    try:
        nickname = query_nickname(cookie)
    except HotSkip as exc:
        print(exc)
        return LOGIN_HOT
    except ProxyError as exc:
        print(exc)
        return False
    except (requests.RequestException, ValueError, TypeError) as exc:
        print(f"账号{user_num}【{pin_name}】登录校验异常: {exc}")
        pause(gap)
        return False
    if nickname is None:
        print(f"账号{user_num}【{pin_name}】Cookie 已失效！请重新获取")
        disable_expired_account(account_name(cookie))
        pause(gap)
        return False
    if not in_author_task():
        print(f"账号{user_num}【{pin_name}】登录有效，昵称: {nickname or pin_name}")
    pause(gap)
    return True


def run_account(
    name: str,
    action: Callable[[], None],
    *,
    attempts: int = ACCOUNT_ATTEMPTS,
    retry_seconds: int = ACCOUNT_RETRY_SECONDS,
    retry_reason: str = "",
    errors: Tuple[Type[BaseException], ...] = (ValueError,),
) -> bool:
    """同一个账号连续失败 attempts 次，才算这个账号失败。火爆跳过该账号，返回 True，不算失败。"""
    _note_run_pin(name)
    begin_attempt_earnings()
    for attempt in range(1, attempts + 1):
        try:
            action()
            print(f"账号 {name} 处理完毕")
            return True
        except HotSkip as exc:
            print(exc)
            return True
        except ProxyError as exc:
            print(exc)
            return False
        except errors as exc:
            if "火爆" in str(exc):
                print(f"账号 {name} 活动火爆，跳过: {exc}")
                return True
            if login_expired_error(exc):
                renewed = renew_expired_cookie(name)
                if not renewed:
                    print(f"账号 {name} Cookie 已失效！请重新获取")
                    disable_expired_account(name)
                    return False
                print(f"账号 {name} 已换票，继续")
                try:
                    action()
                    print(f"账号 {name} 处理完毕")
                    return True
                except HotSkip as hot_exc:
                    print(hot_exc)
                    return True
                except ProxyError as proxy_exc:
                    print(proxy_exc)
                    return False
                except errors as retry_exc:
                    if login_expired_error(retry_exc):
                        print(f"账号 {name} Cookie 已失效！请重新获取")
                        disable_expired_account(name)
                        return False
                    exc = retry_exc
            if attempt >= attempts:
                print(f"账号 {name} 连续{attempts}次失败，跳过: {exc}")
                return False
            print(f"账号 {name} 第{attempt}次失败: {exc}")
            try:
                pool.on_retry()
            except ProxyError as proxy_exc:
                print(proxy_exc)
                return False
            pause(retry_seconds, retry_reason)
    return False


def earnings_today() -> str:
    """收益按北京时间记天。"""
    return datetime.now(EARNINGS_TZ).strftime("%Y%m%d")


def earnings_dates(today: str = "") -> List[str]:
    """含今天在内的最近三天，从早到晚。"""
    current = datetime.strptime(today or earnings_today(), "%Y%m%d").date()
    start = current - timedelta(days=EARNINGS_KEEP_DAYS - 1)
    return [(start + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(EARNINGS_KEEP_DAYS)]


def earnings_months(today: str = "") -> List[str]:
    """含本月在内的最近六个月，从早到晚。"""
    current = datetime.strptime(today or earnings_today(), "%Y%m%d").date()
    year, month = current.year, current.month
    found = []
    for _ in range(EARNINGS_KEEP_MONTHS):
        found.append(f"{year:04d}{month:02d}")
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    return list(reversed(found))


def earnings_money(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    return f"{number:.2f}".rstrip("0").rstrip(".") or "0"


def _earnings_path(pin: str) -> str:
    return os.path.join(EARNINGS_DIR, _pin_file_stem(pin) + ".json")


def _blank_earnings(pin: str) -> Dict[str, Any]:
    return {"pin": pin, "days": {}, "months": {}}


def _clean_scripts(scripts: Any) -> Dict[str, Dict[str, Any]]:
    rows: Dict[str, Dict[str, Any]] = {}
    if not isinstance(scripts, dict):
        return rows
    for name, item in scripts.items():
        if not isinstance(item, dict):
            continue
        try:
            beans = int(item.get("beans") or 0)
        except (TypeError, ValueError):
            beans = 0
        try:
            red = round(float(item.get("red") or 0), 2)
        except (TypeError, ValueError):
            red = 0.0
        try:
            water = int(item.get("water") or 0)
        except (TypeError, ValueError):
            water = 0
        try:
            harvest = int(item.get("harvest") or 0)
        except (TypeError, ValueError):
            harvest = 0
        rows[str(name)] = {
            "beans": max(beans, 0),
            "red": max(red, 0.0),
            "water": max(water, 0),
            "harvest": max(harvest, 0),
        }
    return rows


def _clean_buckets(raw: Any, pattern: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    cleaned: Dict[str, Dict[str, Dict[str, Any]]] = {}
    if not isinstance(raw, dict):
        return cleaned
    for key, scripts in raw.items():
        if not re.fullmatch(pattern, str(key)):
            continue
        cleaned[str(key)] = _clean_scripts(scripts)
    return cleaned


def _add_script_gain(bucket: Dict[str, Dict[str, Any]], name: str, item: Dict[str, Any]) -> None:
    current = bucket.setdefault(name, {"beans": 0, "red": 0.0, "water": 0, "harvest": 0})
    current["beans"] = int(current.get("beans") or 0) + int(item.get("beans") or 0)
    current["red"] = round(float(current.get("red") or 0) + float(item.get("red") or 0), 2)
    current["water"] = int(current.get("water") or 0) + int(item.get("water") or 0)
    current["harvest"] = int(current.get("harvest") or 0) + int(item.get("harvest") or 0)


def _fold_days_into_months(months: Dict[str, Any], days: Dict[str, Any]) -> None:
    """旧文件只有每日明细时，把现有天数并进月份汇总。之后只加当次数量，避免重复累计。"""
    for day, scripts in days.items():
        if not isinstance(scripts, dict):
            continue
        bucket = months.setdefault(str(day)[:6], {})
        for name, item in scripts.items():
            if isinstance(item, dict):
                _add_script_gain(bucket, str(name), item)


def _read_earnings(path: str, pin: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return _blank_earnings(pin)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"收益记录无法读取，重新记录: {exc}")
        return _blank_earnings(pin)
    if not isinstance(data, dict):
        return _blank_earnings(pin)
    days = _clean_buckets(data.get("days"), r"\d{8}")
    had_months = isinstance(data.get("months"), dict)
    months = _clean_buckets(data.get("months"), r"\d{6}")
    if not had_months:
        _fold_days_into_months(months, days)
    return {"pin": str(data.get("pin") or pin), "days": days, "months": months}


def _trim_earnings(days: Dict[str, Any], today: str) -> None:
    keep = set(earnings_dates(today))
    for day in list(days):
        if day not in keep:
            days.pop(day, None)


def _trim_months(months: Dict[str, Any], today: str) -> None:
    keep = set(earnings_months(today))
    for month in list(months):
        if month not in keep:
            months.pop(month, None)


def _write_earnings(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


@contextlib.contextmanager
def _earnings_lock(path: str) -> Iterator[None]:
    lock = path + ".lock"
    fd = None
    deadline = time.time() + 5
    while fd is None:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > 30:
                    os.remove(lock)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(lock)
            except OSError:
                pass


class _AttemptEarnings:
    """一个账号这一轮里已经领到的数量。重试新开客户端时从这里接着计。"""

    def __init__(self) -> None:
        self.beans = 0
        self.red = 0.0
        self.water = 0
        self.harvest = 0
        self.extra: Dict[str, Any] = {}


_attempt_earnings: ContextVar[Optional[_AttemptEarnings]] = ContextVar("attempt_earnings", default=None)


def begin_attempt_earnings() -> None:
    """每个账号开始时把累计清掉。同一次跑里面的重试要接着记。"""
    _attempt_earnings.set(_AttemptEarnings())


def carried_earnings() -> Tuple[int, float, int, int]:
    """前面几次失败已经领到的京豆、红包、水滴、收获值。没有账本时是 0。"""
    slot = _attempt_earnings.get()
    if slot is None:
        return 0, 0.0, 0, 0
    return slot.beans, slot.red, slot.water, slot.harvest


def carried_extra(key: str, default: Any = 0) -> Any:
    """积分、充值金这类不进收益文件的数量。"""
    slot = _attempt_earnings.get()
    if slot is None:
        return default
    return slot.extra.get(key, default)


def keep_extra(key: str, value: Any) -> None:
    slot = _attempt_earnings.get()
    if slot is not None:
        slot.extra[key] = value


def _earn_count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _earn_money(value: Any) -> float:
    try:
        return round(max(float(value or 0), 0.0), 2)
    except (TypeError, ValueError):
        return 0.0


def _attempt_delta(
    beans: Any = 0,
    red: Any = 0,
    water: Any = 0,
    harvest: Any = 0,
) -> Tuple[Tuple[int, float, int, int], Tuple[int, float, int, int]]:
    """算出这次新增和记完后的累计，先不改账本。

    客户端从上次数量接着计时，传入的是累计，新增是差额。
    没有接上、传入值比已记下的小，就当成这一轮新增。
    """
    bean_count = _earn_count(beans)
    red_amount = _earn_money(red)
    water_count = _earn_count(water)
    harvest_count = _earn_count(harvest)
    incoming = (bean_count, red_amount, water_count, harvest_count)
    slot = _attempt_earnings.get()
    if slot is None:
        return incoming, incoming
    if (
        bean_count >= slot.beans
        and red_amount + 0.001 >= slot.red
        and water_count >= slot.water
        and harvest_count >= slot.harvest
    ):
        delta = (
            bean_count - slot.beans,
            round(max(red_amount - slot.red, 0.0), 2),
            water_count - slot.water,
            harvest_count - slot.harvest,
        )
        return delta, incoming
    absolute = (
        slot.beans + bean_count,
        round(slot.red + red_amount, 2),
        slot.water + water_count,
        slot.harvest + harvest_count,
    )
    return incoming, absolute


def _store_attempt(absolute: Tuple[int, float, int, int]) -> None:
    slot = _attempt_earnings.get()
    if slot is None:
        return
    slot.beans, slot.red, slot.water, slot.harvest = absolute


def note_attempt_earnings(
    beans: Any = 0,
    red: Any = 0,
    water: Any = 0,
    harvest: Any = 0,
) -> Tuple[int, float, int, int]:
    """记下这个账号目前的累计，返回相对上次的新增。"""
    delta, absolute = _attempt_delta(beans, red, water, harvest)
    _store_attempt(absolute)
    return delta


def record_earnings(
    pin: str,
    beans: Any = 0,
    red: Any = 0,
    script: str = "",
    water: Any = 0,
    harvest: Any = 0,
) -> None:
    """把这次领到的京豆、红包、水滴和种豆收获值加进当天明细和本月汇总。每日明细只留最近三天，月份汇总留最近六个月。没有数量就不写。"""
    pin = unquote(str(pin or "")).strip()
    if not pin or pin == "unknown":
        return
    name = str(script or running_task_name() or "未知脚本").strip() or "未知脚本"
    try:
        bean_count = max(int(beans or 0), 0)
    except (TypeError, ValueError):
        bean_count = 0
    try:
        red_amount = round(max(float(red or 0), 0.0), 2)
    except (TypeError, ValueError):
        red_amount = 0.0
    try:
        water_count = max(int(water or 0), 0)
    except (TypeError, ValueError):
        water_count = 0
    try:
        harvest_count = max(int(harvest or 0), 0)
    except (TypeError, ValueError):
        harvest_count = 0
    if bean_count == 0 and red_amount == 0 and water_count == 0 and harvest_count == 0:
        return
    _add_run_earnings(pin, bean_count, red_amount, water_count, harvest_count)
    path = _earnings_path(pin)
    _adopt_unknown_file(EARNINGS_DIR, pin, path)
    os.makedirs(EARNINGS_DIR, exist_ok=True)
    with _earnings_lock(path):
        data = _read_earnings(path, pin)
        today = earnings_today()
        gained = {"beans": bean_count, "red": red_amount, "water": water_count, "harvest": harvest_count}
        _trim_earnings(data["days"], today)
        scripts = data["days"].setdefault(today, {})
        current = scripts.get(name) or {"beans": 0, "red": 0.0, "water": 0, "harvest": 0}
        _add_script_gain({name: current}, name, gained)
        scripts[name] = current
        month_scripts = data["months"].setdefault(today[:6], {})
        month_current = month_scripts.get(name) or {"beans": 0, "red": 0.0, "water": 0, "harvest": 0}
        _add_script_gain({name: month_current}, name, gained)
        month_scripts[name] = month_current
        _trim_months(data["months"], today)
        data["pin"] = pin
        _write_earnings(path, data)


def save_script_earnings(
    cookie: str,
    beans: Any = 0,
    red: Any = 0,
    script: str = "",
    pin: str = "",
    water: Any = 0,
    harvest: Any = 0,
) -> None:
    """从 Cookie 取出 pt_pin 再记收益。网页账号没有 pt_pin 时传入 pin。写失败只打印，不打断任务。

    账号重试会新开客户端。传入的是这个客户端目前的累计，文件里只加还没记过的差额。
    """
    delta, absolute = _attempt_delta(beans, red, water, harvest)
    try:
        record_earnings(pin or account_name(cookie), delta[0], delta[1], script, delta[2], delta[3])
    except OSError as exc:
        print(f"收益记录没有写入: {exc}")
        return
    _store_attempt(absolute)


def clean_earnings() -> Tuple[int, int]:
    """删除三天前的每日明细，并删掉六个月前的月份汇总。两边都空了才删文件。返回删掉的日期数和文件数。"""
    if not os.path.isdir(EARNINGS_DIR):
        return 0, 0
    keep_days = set(earnings_dates())
    keep_months = set(earnings_months())
    removed_days = 0
    removed_files = 0
    for name in sorted(os.listdir(EARNINGS_DIR)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(EARNINGS_DIR, name)
        with _earnings_lock(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
            except (OSError, ValueError) as exc:
                print(f"收益记录无法读取，跳过清理: {name} {exc}")
                continue
            if not isinstance(raw, dict):
                continue
            had_months = isinstance(raw.get("months"), dict)
            data = _read_earnings(path, name[:-5])
            days = data["days"]
            months = data["months"]
            stale_days = [day for day in list(days) if day not in keep_days]
            for day in stale_days:
                days.pop(day, None)
            removed_days += len(stale_days)
            stale_months = [month for month in list(months) if month not in keep_months]
            for month in stale_months:
                months.pop(month, None)
            if days or months:
                if stale_days or stale_months or not had_months:
                    _write_earnings(path, data)
                continue
            try:
                os.remove(path)
            except OSError as exc:
                print(f"收益记录没有删除: {name} {exc}")
                continue
            removed_files += 1
    return removed_days, removed_files


def load_all_earnings() -> List[Dict[str, Any]]:
    """读出全部账号的收益文件。每个元素含 pin、days 和 months。"""
    if not os.path.isdir(EARNINGS_DIR):
        return []
    found = []
    for name in sorted(os.listdir(EARNINGS_DIR)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(EARNINGS_DIR, name)
        data = _read_earnings(path, name[:-5])
        if data.get("days") or data.get("months"):
            found.append(data)
    found.sort(key=lambda item: str(item.get("pin") or ""))
    return found


def run_main(
    start: Callable[[str], None],
    *,
    attempts: int = ACCOUNT_ATTEMPTS,
    retry_seconds: int = ACCOUNT_RETRY_SECONDS,
    retry_reason: str = "",
    errors: Tuple[Type[BaseException], ...] = (ValueError,),
    fail_type: Type[BaseException] = RuntimeError,
    notice: str = "",
) -> None:
    notify(notice)
    accounts = ready_accounts()
    failed = 0
    total = len(accounts)
    if not accounts:
        raise NoAccounts()
    for index, profile in enumerate(accounts, 1):
        name = profile.pt_pin
        cookie = profile.cookie
        print(f"\n======== 账号{index}/{total}：{name} ========")
        try:
            pool.begin_account()
        except ProxyError as exc:
            print(exc)
            failed += 1
            continue
        with account_session(profile):
            signed_in = check_login(cookie, index, name)
            if signed_in is LOGIN_HOT:
                continue
            if not signed_in:
                failed += 1
                continue
            cookie = profile.cookie
            ok = run_account(
                name,
                lambda cookie=cookie: start(cookie),
                attempts=attempts,
                retry_seconds=retry_seconds,
                retry_reason=retry_reason,
                errors=errors,
            )
        if not ok:
            failed += 1
        if index < total:
            time.sleep(3)
    print(f"\n全部账号处理完毕，失败 {failed}/{total}")
    if failed:
        note_run("fail", f"{failed}/{total} 个账号失败", failed, total)
        raise fail_type(f"{failed}/{total} 个账号失败")
    note_run("ok", failed=failed, total=total)


if __name__ == "__main__":
    if "--accounts" in sys.argv:
        try:
            rows = [item.to_dict() for item in ready_accounts()]
        except ValueError as exc:
            print(exc)
            sys.exit(1)
        json.dump(rows, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")


pool.rewrite_headers = rewrite_request_headers
