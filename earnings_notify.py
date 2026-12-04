#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'''
new Env('京豆收益通知');
30 18 * * * earnings_notify.py
版本：20261204
'''
"""JDOOOK 收益统计通知：按账号列出近三天每天的京豆收益，走面板企业微信渠道。

默认读取 JDOOOK 的 cache/earnings/*.json，不列具体模块、不显示合计，
消息按账号和日期排成短表格，适合微信/企业微信通知。

用法：
    python earnings_notify.py                    # 发送通知
    python earnings_notify.py --dry-run          # 只打印通知内容，不发送
    python earnings_notify.py --days 7           # 统计最近 7 天
    python earnings_notify.py --sub-dir <目录>   # 显式指定 JDOOOK 脚本目录

环境变量：
    JDOOK_DIR           JDOOOK 脚本目录；默认自动寻找 scripts/addasx233_JDOOOK
    DAIDAI_DB           面板数据库；默认自动寻找 Dumb-Panel/daidai.db
    NOTIFY_CHANNEL_NAME 指定通知渠道名称；默认选第一个启用的 wecom 渠道
    WECOM_WEBHOOK       直接给企业微信机器人 webhook，跳过面板渠道查询
"""

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

EARNINGS_TZ = _dt.timezone(_dt.timedelta(hours=8))
PIN_RE = re.compile(r"pt_pin=([^;\s&]+)", flags=re.I)


def log(message: str) -> None:
    print(message, flush=True)


def day_keys(days: int) -> List[str]:
    today = _dt.datetime.now(EARNINGS_TZ).date()
    return [(today - _dt.timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(days - 1, -1, -1)]


def short_day(key: str) -> str:
    return f"{key[4:6]}/{key[6:]}"


def safe_unquote(value: str) -> str:
    try:
        return urllib.parse.unquote(str(value or ""))
    except Exception:
        return str(value or "")


def find_jdook(explicit: str = "") -> str:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(script_dir)
    grand = os.path.dirname(parent)
    candidates = [
        explicit,
        os.environ.get("JDOOK_DIR", ""),
        os.path.join(parent, "addasx233_JDOOOK"),
        os.path.join(grand, "addasx233_JDOOOK"),
        os.path.join(grand, "scripts", "addasx233_JDOOOK"),
        r"D:\Program Files\daidai-panel-windows-amd64\Dumb-Panel\scripts\addasx233_JDOOOK",
        "/app/Dumb-Panel/scripts/addasx233_JDOOOK",
    ]
    seen = set()
    for path in candidates:
        if not path:
            continue
        path = os.path.abspath(path)
        if path in seen:
            continue
        seen.add(path)
        if os.path.isdir(os.path.join(path, "cache", "earnings")):
            return path
    raise RuntimeError("找不到 JDOOOK 收益缓存目录；请用 --sub-dir 或 JDOOK_DIR 指定")


def find_db(explicit: str = "") -> str:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(script_dir)
    grand = os.path.dirname(parent)
    candidates = [
        explicit,
        os.environ.get("DAIDAI_DB", ""),
        os.path.join(grand, "daidai.db"),
        os.path.join(parent, "daidai.db"),
        r"D:\Program Files\daidai-panel-windows-amd64\Dumb-Panel\daidai.db",
        "/app/Dumb-Panel/daidai.db",
    ]
    seen = set()
    for path in candidates:
        if not path:
            continue
        path = os.path.abspath(path)
        if path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path):
            return path
    raise RuntimeError("找不到面板数据库；请用 --db 或 DAIDAI_DB 指定")


def load_pin_remarks(db_path: str) -> Dict[str, str]:
    remarks: Dict[str, str] = {}
    try:
        uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            rows = conn.execute(
                "SELECT value, remarks FROM env_vars WHERE name = 'JD_COOKIE'"
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return remarks
    for value, remark in rows:
        for raw in PIN_RE.findall(str(value or "")):
            pin = safe_unquote(raw).strip()
            text = str(remark or "").strip() or pin
            if pin and pin not in remarks:
                remarks[pin] = text
    return remarks


def bean_sum(day_data: Any) -> int:
    if not isinstance(day_data, dict):
        return 0
    total = 0
    for item in day_data.values():
        if not isinstance(item, dict):
            continue
        try:
            total += max(int(item.get("beans") or 0), 0)
        except (TypeError, ValueError):
            continue
    return total


def load_earnings(jdook_dir: str, days: List[str], remarks: Dict[str, str]) -> List[Dict[str, Any]]:
    folder = os.path.join(jdook_dir, "cache", "earnings")
    rows: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            log(f"跳过 {name}：读取失败 {exc}")
            continue
        if not isinstance(data, dict):
            continue
        pin = safe_unquote(data.get("pin") or name[:-5]).strip()
        if not pin:
            continue
        by_day = data.get("days") if isinstance(data.get("days"), dict) else {}
        daily = [bean_sum(by_day.get(day)) for day in days]
        rows.append({
            "pin": pin,
            "name": remarks.get(pin) or pin,
            "daily": daily,
            "total": sum(daily),
        })
    rows.sort(key=lambda item: (item["name"] or item["pin"]).lower())
    return rows


def _display_width(text: Any) -> int:
    width = 0
    for char in str(text or ""):
        if unicodedata.east_asian_width(char) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def _pad_right(text: Any, width: int) -> str:
    value = str(text or "")
    return value + " " * max(0, width - _display_width(value))


def format_message(rows: List[Dict[str, Any]], days: List[str], daily: bool = True) -> str:
    labels = [short_day(day) for day in days]
    title = f"京豆收益｜{labels[0]}-{labels[-1]}"

    name_width = max([4] + [_display_width(row["name"] or row["pin"]) for row in rows])
    value_width = max([4] + [len(f"+{value}") for row in rows for value in row["daily"]])
    header = _pad_right("账号", name_width) + "  " + "  ".join(
        label.rjust(value_width) for label in labels
    )
    lines = [title, "", header, "─" * _display_width(header)]
    for row in rows:
        name = row["name"] or row["pin"]
        values = "  ".join(f"+{value}".rjust(value_width) for value in row["daily"])
        lines.append(_pad_right(name, name_width) + "  " + values)
    return "\n".join(lines)


def post_json(url: str, payload: Dict[str, Any], timeout: int = 15) -> Dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        return {"raw": text[:200]}
    return data if isinstance(data, dict) else {"raw": text[:200]}


def get_json(url: str, timeout: int = 15) -> Dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        text = response.read().decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        return {"raw": text[:200]}
    return data if isinstance(data, dict) else {"raw": text[:200]}


def find_channel(db_path: str, channel_name: str) -> Dict[str, Any]:
    webhook = os.environ.get("WECOM_WEBHOOK", "").strip()
    if webhook:
        return {"kind": "webhook", "name": "WECOM_WEBHOOK", "webhook": webhook}

    uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        columns = [row[1] for row in conn.execute('PRAGMA table_info("notify_channels")')]
        needed = {"id", "name", "type", "config", "enabled"}
        if not needed.issubset(set(columns)):
            raise RuntimeError("notify_channels 表字段不完整")
        rows = conn.execute(
            'SELECT id, name, type, config, enabled FROM "notify_channels"'
        ).fetchall()
    finally:
        conn.close()

    candidates = []
    for row_id, name, kind, raw_config, enabled in rows:
        if not enabled:
            continue
        if str(kind or "").strip() not in ("wecom", "wecom_app"):
            continue
        try:
            config = json.loads(str(raw_config or "{}"))
        except ValueError:
            continue
        if not isinstance(config, dict):
            continue
        candidates.append({
            "id": row_id,
            "name": str(name or "").strip(),
            "type": str(kind).strip(),
            "config": config,
        })

    selected = None
    if channel_name:
        for item in candidates:
            if channel_name in item["name"]:
                selected = item
                break
        if selected is None:
            raise RuntimeError(f"找不到通知渠道：{channel_name}")
    else:
        for item in candidates:
            if item["type"] == "wecom" and item["config"].get("webhook"):
                selected = item
                break
        if selected is None:
            for item in candidates:
                if item["type"] == "wecom_app" and item["config"].get("corp_id"):
                    selected = item
                    break
    if selected is None:
        raise RuntimeError("没有启用的企业微信通知渠道；可设置 WECOM_WEBHOOK")

    config = selected["config"]
    if selected["type"] == "wecom":
        webhook = str(config.get("webhook") or "").strip()
        if not webhook:
            raise RuntimeError(f"通知渠道 {selected['name']} 没有 webhook")
        return {"kind": "webhook", "name": selected["name"], "webhook": webhook}
    return {"kind": "app", "name": selected["name"], "config": config}


def send_notice(channel: Dict[str, Any], content: str) -> None:
    if channel["kind"] == "webhook":
        result = post_json(channel["webhook"], {
            "msgtype": "text",
            "text": {"content": content},
        })
        if result.get("errcode") not in (0, None):
            raise RuntimeError(f"企业微信机器人返回 errcode={result.get('errcode')} {result.get('errmsg', '')}")
        return

    config = channel["config"]
    corp_id = str(config.get("corp_id") or "").strip()
    secret = str(config.get("secret") or "").strip()
    agent_id = str(config.get("agent_id") or "").strip()
    to_user = str(config.get("to_user") or "@all").strip() or "@all"
    if not corp_id or not secret or not agent_id:
        raise RuntimeError(f"通知渠道 {channel['name']} 配置不完整")
    token_url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken?" + urllib.parse.urlencode({
        "corpid": corp_id,
        "corpsecret": secret,
    })
    token_data = get_json(token_url)
    access_token = str(token_data.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError(f"获取企业微信 token 失败：{token_data.get('errmsg') or token_data}")
    try:
        agent = int(agent_id)
    except ValueError:
        raise RuntimeError(f"agent_id 不是数字：{agent_id}")
    send_url = "https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token=" + urllib.parse.quote(access_token)
    result = post_json(send_url, {
        "touser": to_user,
        "msgtype": "text",
        "agentid": agent,
        "text": {"content": content},
        "safe": "0",
    })
    if result.get("errcode") not in (0, None):
        raise RuntimeError(f"企业微信应用返回 errcode={result.get('errcode')} {result.get('errmsg', '')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="JDOOOK 京豆收益通知")
    parser.add_argument("--sub-dir", default="", help="JDOOOK 脚本目录（默认自动寻找）")
    parser.add_argument("--db", default="", help="面板数据库 daidai.db（默认自动寻找）")
    parser.add_argument("--days", type=int, default=3, help="统计最近 N 天，默认 3")
    parser.add_argument("--daily", action="store_true", help="兼容旧参数；默认已显示每日明细")
    parser.add_argument("--channel", default=os.environ.get("NOTIFY_CHANNEL_NAME", ""), help="通知渠道名称")
    parser.add_argument("--dry-run", action="store_true", help="只打印通知内容，不发送")
    args = parser.parse_args()

    if args.days < 1:
        parser.error("--days 至少为 1")

    jdook_dir = find_jdook(args.sub_dir)
    days = day_keys(args.days)
    try:
        db_path = find_db(args.db)
    except RuntimeError:
        if not args.dry_run:
            raise
        db_path = ""
    remarks = load_pin_remarks(db_path) if db_path else {}
    rows = load_earnings(jdook_dir, days, remarks)
    if not rows:
        raise RuntimeError(f"{jdook_dir} 下没有收益缓存")
    content = format_message(rows, days, args.daily)
    log(content)

    if args.dry_run:
        log("[dry-run] 未发送通知")
        return 0

    channel = find_channel(db_path, args.channel)
    send_notice(channel, content)
    log(f"已发送企业微信通知：{channel['name']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
