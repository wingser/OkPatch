#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'''
new Env('京豆收益通知');
30 18 * * * earnings_notify.py
版本：20261231
'''
"""JDOOOK 京豆通知：按账号查询京东服务端接口，推送今日获得京豆、当前余额和即将过期京豆。

并附带农场收获后 7 天内（含当天）的未使用优惠券提示，数据来自 cache/farm_coupon.json。
不再读取 JDOOOK 的 cache/earnings/*.json。每个账号用 EdgeBridge 动态签 h5st 后只请求
bff_rightsCenter_bean（scene=beanTransactions）一个接口：
    今日获得         type=0 流水里只累计当天正数
    当前余额         rs.beanTransactions.beanTotal
    即将过期         rs.beanTransactions.expireTransactions 最近 3 条（日期 数量）

用法：
    python earnings_notify.py                    # 发送通知
    python earnings_notify.py --dry-run          # 只打印通知内容，不发送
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
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

EARNINGS_TZ = _dt.timezone(_dt.timedelta(hours=8))
BEAN_PAGE = "https://pro.m.jd.com/mall/active/4E1fFrgX1eGtWTc5KBNFzXMrh6xn/index.html?babelChannel=ttt1"
BEAN_API = "https://api.m.jd.com/api"
H5ST_APP_ID = "35fa0"
PLUS_APPID = "plus_business"
FARM_COUPON_STATE = os.path.join("cache", "farm_coupon.json")
FARM_COUPON_DAYS = 7


def log(message: str) -> None:
    print(message, flush=True)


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
        os.path.join(parent, "JDOOOK"),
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
        if os.path.isfile(os.path.join(path, "_boot.py")):
            return path
    raise RuntimeError("找不到 JDOOOK 脚本目录；请用 --sub-dir 或 JDOOK_DIR 指定")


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


def parse_cookies(raw: Any) -> List[Tuple[str, str]]:
    """从面板 JD_COOKIE 的值里取出 (pt_key, 原始 pt_pin)。"""
    text = str(raw or "")
    if "pt_key=" not in text or "pt_pin=" not in text:
        return []
    pairs: List[Tuple[str, str]] = []
    chunks = re.split(r"[&\r\n]+|(?<=;)(?=pt_key=)", text, flags=re.I)
    for chunk in chunks:
        key = re.search(r"pt_key=([^;\s&]+)", chunk, flags=re.I)
        pin = re.search(r"pt_pin=([^;\s&]+)", chunk, flags=re.I)
        if key and pin:
            pairs.append((key.group(1), pin.group(1)))
    return pairs


def load_accounts(db_path: str) -> List[Dict[str, str]]:
    """读取面板里启用的 JD_COOKIE。备注名没有时用 pin。"""
    uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        columns = {row[1] for row in conn.execute('PRAGMA table_info("env_vars")')}
        if "enabled" in columns:
            sql = 'SELECT value, remarks FROM env_vars WHERE name = ? AND enabled = 1 ORDER BY id'
        else:
            sql = 'SELECT value, remarks FROM env_vars WHERE name = ? ORDER BY id'
        rows = conn.execute(sql, ("JD_COOKIE",)).fetchall()
    finally:
        conn.close()

    accounts: List[Dict[str, str]] = []
    seen = set()
    for value, remark in rows:
        for key, raw_pin in parse_cookies(value):
            pin = safe_unquote(raw_pin).strip()
            if not pin or pin in seen:
                continue
            seen.add(pin)
            accounts.append({
                "pin": pin,
                "name": str(remark or "").strip() or pin,
                "cookie": f"pt_key={key};pt_pin={raw_pin};",
            })
    accounts.sort(key=lambda item: (item["name"] or item["pin"]).lower())
    return accounts


def load_farm_coupons(jdook_dir: str) -> Dict[str, Dict[str, str]]:
    """读取农场补丁写入的优惠券收获记录：{pt_pin: {amount, date}}。"""
    path = os.path.join(jdook_dir, FARM_COUPON_STATE)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    coupons: Dict[str, Dict[str, str]] = {}
    for pin, item in data.items():
        if not isinstance(item, dict):
            continue
        amount = str(item.get("amount") or "").strip()
        day = str(item.get("date") or "").strip()
        if not pin or not amount or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        coupons[str(pin)] = {"amount": amount, "date": day}
    return coupons


def active_coupon(
    coupons: Dict[str, Dict[str, str]], pin: str, today: _dt.date
) -> Optional[Dict[str, str]]:
    """收获日期起 7 天内（含当天）仍提示未使用，不判断是否真的未使用。"""
    item = coupons.get(str(pin or ""))
    if not item:
        return None
    try:
        harvest = _dt.datetime.strptime(item["date"], "%Y-%m-%d").date()
    except ValueError:
        return None
    age = (today - harvest).days
    if age < 0 or age >= FARM_COUPON_DAYS:
        return None
    return item


def load_jdook_modules(jdook_dir: str):
    """引导 JDOOOK 密文加载器，取出动态签名和请求要用的模块。"""
    if jdook_dir not in sys.path:
        sys.path.insert(0, jdook_dir)
    import _boot  # noqa: F401  装上密文加载器
    from account_common import account_session, load_profile, query_nickname, save_profile
    from edge_bridge import EdgeBridge, H5stError, page_send
    from task_common import compact
    return (
        account_session, load_profile, query_nickname, save_profile,
        EdgeBridge, H5stError, page_send, compact,
    )


def describe_error(data: Dict[str, Any]) -> str:
    code = str(data.get("code") or "").strip()
    msg = str(data.get("msg") or data.get("message") or data.get("echo") or "").strip()
    text = f"{code} {msg}".strip()
    if any(word in text for word in (
        "未登录", "未登陆", "请先登录", "请先登陆", "登录失效", "登陆失效",
        "登录已失效", "登录状态失效", "not login", "notLogin", "no login",
    )):
        return "Cookie 已失效"
    if not msg and not code:
        return "接口返回异常"
    reason = f"code={code} {msg}".strip() if code and msg else (msg or f"code={code}")
    return reason[:40]


def parse_expiring(block: Dict[str, Any]) -> Optional[List[Tuple[str, int]]]:
    """即将过期明细：expireTransactions 按过期日期合并、从近到远排序。"""
    raw = block.get("expireTransactions")
    if not isinstance(raw, list):
        return None
    merged: Dict[str, int] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        day = str(item.get("transactionTime") or "").strip().split(" ")[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        try:
            amount = int(item.get("num") or 0)
        except (TypeError, ValueError):
            continue
        if amount > 0:
            merged[day] = merged.get(day, 0) + amount
    return sorted(merged.items())


def query_bean(bridge, cookie: str, profile, compact, page_send, today_text: str):
    """bff_rightsCenter_bean 一次拿全：今日获得（type=0 只累计当天正数）、余额、即将过期明细。"""
    total = 0
    balance: Optional[int] = None
    expiring: Optional[List[Tuple[str, int]]] = None
    page = 1
    while True:
        body = compact({"scene": "beanTransactions", "type": "0", "pageNo": str(page), "pageSize": "20"})
        stamp = str(int(time.time() * 1000))
        h5st = bridge.sign("bff_rightsCenter_bean", body, H5ST_APP_ID, PLUS_APPID, t=stamp)
        form = {
            "appid": PLUS_APPID,
            "functionId": "bff_rightsCenter_bean",
            "body": body,
            "loginType": "2",
            "t": stamp,
            "h5st": h5st,
            "x-api-eid-token": profile.eid_token,
            "xAPIClientLanguage": "zh_CN",
            "xAPIRegion": "CN",
            "xAPICurrency": "CNY",
        }
        status, text, _wl = page_send(bridge, BEAN_API, form, cookie)
        if status != 200:
            return None, None, None, f"HTTP {status}"
        try:
            data = json.loads(text)
        except ValueError:
            return None, None, None, "返回不是JSON"
        if not isinstance(data, dict):
            return None, None, None, "返回格式异常"
        if str(data.get("code")) != "1711000":
            return None, None, None, describe_error(data)

        rs = data.get("rs") or {}
        bean = rs.get("beanTransactions") or {}
        if page == 1:
            raw_total = bean.get("beanTotal")
            try:
                balance = int(raw_total) if raw_total not in (None, "") else None
            except (TypeError, ValueError):
                return None, None, None, "余额字段异常"
            expiring = parse_expiring(bean)
        block = bean.get("beanTransactionsDetail") or {}
        rows = block.get("transactions") or []
        for item in rows:
            if not isinstance(item, dict):
                continue
            day = str(item.get("transactionTime") or "").strip().split(" ")[0]
            if day != today_text:
                continue
            try:
                num = int(item.get("num") or 0)
            except (TypeError, ValueError):
                continue
            if num > 0:
                total += num
        if not rows:
            break
        last_day = str(rows[-1].get("transactionTime") or "").strip().split(" ")[0]
        if last_day and last_day != today_text:
            break
        has_next = block.get("hasNextPage")
        if has_next in (False, None, 0, "false", "False", "0"):
            break
        page += 1
        if page > 50:
            break
        time.sleep(1)
    if balance is None:
        return None, None, None, "缺少余额字段"
    return total, balance, expiring, None


def _failure(reason: str) -> Dict[str, Any]:
    text = " ".join(str(reason or "未知错误").split())
    return {"failed": True, "error": text[:60] or "未知错误"}


def query_account(account: Dict[str, str], mods, today_text: str) -> Dict[str, Any]:
    (
        account_session, load_profile, query_nickname, save_profile,
        EdgeBridge, H5stError, page_send, compact,
    ) = mods
    try:
        profile = load_profile(account["pin"])
    except Exception:
        profile = None
    if profile is None or not str(getattr(profile, "user_agent", "") or "").strip():
        return _failure("缺少设备信息")

    cookie = str(account.get("cookie") or "")
    matched = re.search(r"pt_key=([^;\s]+)", cookie)
    if not matched:
        return _failure("缺少 pt_key")
    # 面板里更新 JD_COOKIE 后，缓存里的旧 pt_key 不能反过来盖掉新 Cookie。
    if str(getattr(profile, "pt_key", "") or "") != matched.group(1):
        profile.pt_key = matched.group(1)
        try:
            save_profile(profile)
        except Exception:
            pass

    bridge = None
    try:
        with account_session(profile):
            # 和项目脚本一样先做登录校验；失效时由它触发换票/更新缓存。
            nickname = query_nickname(profile.cookie)
            if not nickname:
                return _failure("Cookie 已失效")
            bridge = EdgeBridge(
                profile.user_agent,
                BEAN_PAGE,
                cookie=profile.cookie,
                headless="接口会被判定为 403",
            )
            income, balance, expiring, error = query_bean(
                bridge, profile.cookie, profile, compact, page_send, today_text
            )
        if error:
            return _failure(error)
        return {
            "failed": False,
            "income": income or 0,
            "balance": balance or 0,
            "expiring": expiring,
        }
    except Exception as exc:
        message = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
        return _failure(message)
    finally:
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass


def query_with_retry(account: Dict[str, str], mods, today_text: str, attempts: int = 2) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        result = query_account(account, mods, today_text)
        if not result.get("failed"):
            return result
        reason = str(result.get("error") or "")
        if attempt >= attempts or "Cookie 已失效" in reason or "缺少设备信息" in reason:
            return result
        log(f"  {account['name']} 查询失败（{reason}），重试一次")
        time.sleep(2)
    return result


def fmt_num(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def format_message(
    rows: List[Tuple[Dict[str, str], Dict[str, Any]]],
    now: _dt.datetime,
    coupons: Optional[Dict[str, Dict[str, str]]] = None,
) -> str:
    lines = [f"🧾 京豆日报 · {now.strftime('%m/%d %H:%M')}"]
    today = now.date()
    coupons = coupons or {}
    for account, result in rows:
        lines.append("")
        lines.append(f"👤 {account['name']}")
        if result.get("failed"):
            lines.append(f"今日获得：查询失败（{result.get('error') or '未知错误'}）")
            lines.append("当前余额：—")
            lines.append("即将过期：—")
        else:
            lines.append(f"今日获得：+{fmt_num(result.get('income'))} 京豆")
            lines.append(f"当前余额：{fmt_num(result.get('balance'))} 京豆")
            expiring = result.get("expiring")
            if expiring is None:
                lines.append("即将过期：—")
            elif not expiring:
                lines.append("即将过期：暂无")
            else:
                parts = [f"{day} {fmt_num(amount)}" for day, amount in expiring[:3]]
                lines.append("即将过期：" + " ｜ ".join(parts))
        coupon = active_coupon(coupons, account.get("pin", ""), today)
        if coupon:
            lines.append(f"当前有优惠券未使用：{coupon['amount']}元")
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
    parser = argparse.ArgumentParser(description="JDOOOK 京豆查询通知")
    parser.add_argument("--sub-dir", default="", help="JDOOOK 脚本目录（默认自动寻找）")
    parser.add_argument("--db", default="", help="面板数据库 daidai.db（默认自动寻找）")
    parser.add_argument("--channel", default=os.environ.get("NOTIFY_CHANNEL_NAME", ""), help="通知渠道名称")
    parser.add_argument("--dry-run", action="store_true", help="只打印通知内容，不发送")
    args = parser.parse_args()

    jdook_dir = find_jdook(args.sub_dir)
    db_path = find_db(args.db)
    accounts = load_accounts(db_path)
    if not accounts:
        raise RuntimeError("面板数据库里没有启用的 JD_COOKIE")
    mods = load_jdook_modules(jdook_dir)
    coupons = load_farm_coupons(jdook_dir)

    now = _dt.datetime.now(EARNINGS_TZ)
    today_text = now.strftime("%Y-%m-%d")
    rows: List[Tuple[Dict[str, str], Dict[str, Any]]] = []
    for account in accounts:
        log(f"查询 {account['name']}…")
        result = query_with_retry(account, mods, today_text)
        rows.append((account, result))
        if result.get("failed"):
            log(f"  {account['name']} 查询失败：{result.get('error')}")
        else:
            log(f"  {account['name']} 今日 +{result.get('income')} 余额 {result.get('balance')}")

    content = format_message(rows, now, coupons)
    log("")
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
