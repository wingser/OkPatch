# -*- coding: utf-8 -*-
'''
new Env('一键完成');
1 1 1 1 1 1 jd_yjwc.py
版本：20261230
'''
"""
按任务一轮一轮跑。名单每次从目录里读，不写死。
任务顺序按作者 TASK_ORDER（京豆多的在前，按最近三天合计）；没列进来的排在后面，再按文件名。
同一个任务今天没跑完的账号一起跑。
并发由 JD_CONC_ALL 控制，和普通脚本一致：JD_CONC_ALL=1（或 true/yes/on）时 fanout 并发，
同一个任务有多个账号没跑时，每个账号一个子进程并发启动，账号之间按间隔错开：
第一个立即启动，之后每个等 JD_CONC_STAGGER_SECONDS 秒（默认 15 秒）。
JD_CONC_ALL 未开启（缺省或 0）时串行执行：每个账号等上一个子进程结束再启动下一个。
并发开启时，JD_CONC_EXCLUDE 里列出的脚本仍然要执行，但账号之间不并发，逐个顺序跑；
每个账号仍是独立子进程，日志仍带 [pin#序号]。

每个脚本跑之前，都看它自己的今天日志，也看一键完成自己的今天日志。
青龙在 data/log，目录名是「仓库_脚本_任务编号」，也认任务表里的 log_path。
呆呆在数据目录的 logs 下，目录名是「task_编号」或「task_编号_任务名」。两边都用日志开头的「任务：名称」对上脚本。
今天的每一份日志都看，不只看最新一份。早先跑完、后来又失败的，仍算完成。
今天的日志里有这个号的「账号 处理完毕」才算顺利跑完。脚本日志和一键完成日志只要有一边写了，就不再跑。
中途失效后重跑，已经顺利跑完的脚本仍会跳过。
这个号的 Cookie 失效后，后面的任务不再跑。
排行榜做任务的日志里要有「投票结束」或「没有剩余投票」才算完成，只有「处理完毕」下次还要跑。
任务名称里带「集电量」「捕鱼」「收益统计」「豆子7天统计」「小说赚钱」「刷视频」「网页签到中心」「自动评价」或「wskey转换」的跳过。
青龙任务 isDisabled 为 1，或呆呆任务 status 为 0，这条脚本不再跑。同一个脚本还有一条开着就照跑。
JD_RUN_DISABLED=1 时，面板禁用的脚本也会被执行；缺省不执行禁用脚本。
面板里没有这条，或库读不到，仍按目录里的脚本跑。自己不再调用自己。
任务顺序按作者 TASK_ORDER（京豆多的在前，按最近三天合计），没列进来的排在后面按文件名。
放在同级目录（如 OkPatch）运行时，任务脚本从同级的 JDOOK 订阅目录读取和执行，也可用 JDOOK_DIR 指定。
每次给账号拉起子进程前，都会重新从面板库读取这个账号当前启用的 CK，中途更新环境变量里的 CK 对后续任务立即生效；库里已没有该账号启用的 CK 时跳过该账号。
逐账号输出行（子进程输出和本脚本的逐账号提示）都以 [<pin>#序号] 开头，序号按本轮启动时的账号顺序 1..N，面板实时日志会据此按 #序号 过滤；各任务日志文件里仍写原始无前缀输出。

这次跑出来的输出会再写一份到该任务的日志目录，下次才能看出今天跑过。
子脚本读 Cookie 时的提示不打到一键完成的日志里，任务通知和脚本自己的运行日志照打。
全部跑完后按 cache/earnings 汇总今天的收入。
"""

import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
SELF = os.path.basename(__file__)


def _resolve_base() -> str:
    """任务脚本所在目录。放在 OkPatch 目录运行时，自动找同级的 JDOOK 订阅目录。"""
    env = os.environ.get("JDOOK_DIR", "").strip()
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    if os.path.isfile(os.path.join(HERE, "_boot.py")):
        return HERE
    parent = os.path.dirname(HERE)
    if os.path.isdir(parent):
        preferred = os.path.join(parent, "addasx233_JDOOOK")
        if os.path.isfile(os.path.join(preferred, "_boot.py")):
            return preferred
        for name in sorted(os.listdir(parent)):
            folder = os.path.join(parent, name)
            if os.path.abspath(folder) == HERE:
                continue
            if os.path.isfile(os.path.join(folder, "_boot.py")):
                return folder
    return HERE


BASE = _resolve_base()
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import _boot  # noqa: E402,F401  装上密文加载器，_payload 里的 account_common 才能导入

from account_common import (  # noqa: E402
    EARNINGS_TZ,
    NoAccounts,
    _daidai_db_candidates,
    _ql_db_candidates,
    _sqlite_readonly,
    account_session,
    disable_expired_account,
    earnings_money,
    earnings_today,
    load_all_earnings,
    note_run,
    notify,
    query_nickname,
    ready_accounts,
    run_entry,
)
from proxy_pool import HotSkip, ProxyError, pool  # noqa: E402

ENV_NAME = re.compile(r"""new Env\(\s*['"](.+?)['"]\s*\)""")
SKIP_NAMES = ("集电量", "捕鱼", "收益统计", "豆子7天统计", "小说赚钱", "刷视频", "网页签到中心", "自动评价", "wskey转换")
# 一键完成按这个顺序跑。京豆多的在前，按最近三天合计；合计相同再看最近一天。
# 没列进来的排在后面，再按脚本文件名。
TASK_ORDER = (
    "互动游戏",
    "金融赚京豆",
    "京东特价",
    "排行榜做任务",
    "看病买药",
    "手机圈",
    "砸金蛋",
    "种豆得豆",
    "手机馆",
    "京东服务",
    "国家补贴",
    "京东惊喜",
    "拍拍二手自营",
    "零散小豆",
    "京东校园",
    "领券中心",
    "金融领豆",
    "交易指数",
    "外卖抢金券",
    "家居馆",
    "权益中心领豆",
    "能源工坊",
    "圈子签到",
    "JOY游记",
    "京东秒杀",
    "AI装备",
    "服装美饰",
    "快递小哥",
    "月黑风高",
    "天天挂京豆",
    "京豆拍卖",
    "天天领惊喜",
    "守护豆田",
    "全球购",
    "天天试好运",
    "新奇盲盒",
    "超级明星",
    "京东特价农场",
    "东东农场",
    "东东农场转盘",
    "京东图书",
    "好礼许愿机",
    "家电赚金币",
    "抽奖赢好礼",
    "测评乐园",
    "滑雪季",
    "礼享派抽奖",
    "直播抽奖",
    "流感季守护",
    "减重抽豆",
    "刮京豆助力",
    "试用免费申领",
    "赚话费",
)
TASK_BANNER = re.compile(r"(?m)^(?:\[[^\[\]\s#]+#\d+\] )?任务：(.+?)\s*$")
DONE_LINE = re.compile(r"账号\s+(\S+)\s+处理完毕")
ACCOUNT_LINE = re.compile(r"账号\d+/\d+：(\S+)")
RANK_VOTE_DONE = re.compile(r"投票结束|没有剩余投票")
CHILD_SETUP = (
    re.compile(r"^从青龙读取了 \d+ 条启用的 JD_COOKIE$"),
    re.compile(r"^账号 \S+ 使用 .+ 的 ClientHello$"),
    re.compile(r"^账号 \S+ 的设备信息已写入 "),
    re.compile(r"^JD_COOKIE 已只保留 pt_key 和 pt_pin$"),
    re.compile(r"^JD_COOKIE 没有改成只保留 pt_key 和 pt_pin:"),
)
EXPIRED_LINE = re.compile(r"Cookie 已失效|Cookie已失效")
_DIR_BANNER: Dict[str, str] = {}
_BY_TASK: Dict[str, List[str]] = {}
_TASK_IDS: Dict[str, List[Tuple[str, str]]] = {}
_INDEXED = False
_LOG_ROOTS: List[str] = []
_PANEL_DISABLED: Dict[str, bool] = {}
_PIN_NUMBERS: Dict[str, int] = {}


def script_tasks() -> List[Tuple[str, str]]:
    """当前目录的 jd_ 入口。(文件名, 任务名)。没有 new Env 的不算。"""
    found = []
    for filename in sorted(os.listdir(BASE)):
        if filename == SELF or not filename.startswith("jd_") or not filename.endswith(".py"):
            continue
        path = os.path.join(BASE, filename)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                head = handle.read(4096)
        except OSError:
            continue
        matched = ENV_NAME.search(head)
        if not matched:
            continue
        name = matched.group(1).strip()
        if name:
            found.append((filename, name))
    return found


def log_roots() -> List[str]:
    """青龙日志在 data/log。呆呆日志在数据目录的 logs。"""
    if _LOG_ROOTS:
        return _LOG_ROOTS
    roots = []
    data_dir = os.environ.get("QL_DATA_DIR", "").strip()
    if data_dir:
        roots.append(os.path.join(data_dir, "log"))
    roots.extend(["/ql/data/log", "/ql/log"])
    panel = os.environ.get("DATA_DIR", "").strip()
    if panel:
        roots.append(os.path.join(panel, "logs"))
    roots.append(os.path.join("/app", "Dumb-Panel", "logs"))
    for db_path in _daidai_db_candidates():
        roots.append(os.path.join(os.path.dirname(os.path.abspath(db_path)), "logs"))
    parent = os.path.dirname(BASE)
    grand = os.path.dirname(parent)
    roots.append(os.path.join(grand, "log"))
    roots.append(os.path.join(parent, "log"))
    found = []
    seen = set()
    for root in roots:
        key = os.path.abspath(root)
        if key in seen:
            continue
        seen.add(key)
        found.append(root)
    _LOG_ROOTS.extend(found)
    return _LOG_ROOTS


def _command_matches(command: str, filename: str) -> bool:
    return re.search(
        rf"(?:^|[\s\'\"=])(?:\S*[/\\])?{re.escape(filename)}(?:\s|$)",
        command or "",
    ) is not None


def _cron_folders(filename: str) -> List[str]:
    """面板任务表里这个脚本的日志目录。读不到就当没有。"""
    folders = []
    for path in _ql_db_candidates():
        if not os.path.isfile(path):
            continue
        try:
            conn = _sqlite_readonly(path)
        except (OSError, ValueError):
            continue
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
                    continue
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                lower = {str(name).lower(): name for name in columns}
                if "command" not in lower:
                    continue
                log_path_col = lower.get("log_path", "")
                log_name_col = lower.get("log_name", "")
                if not log_path_col and not log_name_col:
                    continue
                picked = [f'"{lower["command"]}"']
                picked.append(f'"{log_path_col}"' if log_path_col else "''")
                picked.append(f'"{log_name_col}"' if log_name_col else "''")
                sql = f'SELECT {", ".join(picked)} FROM "{table}"'
                for command, log_path, log_name in conn.execute(sql):
                    if not _command_matches(str(command or ""), filename):
                        continue
                    folder = _folder_of(str(log_path or ""), str(log_name or ""))
                    if folder and folder not in folders:
                        folders.append(folder)
        except Exception:
            continue
        finally:
            conn.close()
        if folders:
            break
    return folders


def _folder_of(log_path: str, log_name: str) -> str:
    text = log_path.strip().replace("\\", "/")
    if text and text != "/dev/null" and "/" in text:
        return text.rsplit("/", 1)[0]
    name = log_name.strip().replace("\\", "/")
    if name and name != "/dev/null":
        return name.split("/")[0]
    return ""


def _dir_matches(folder_name: str, stem: str) -> bool:
    return re.search(rf"(?:^|_){re.escape(stem)}(?:_\d+)?$", folder_name) is not None


def _db_log_root(path: str) -> str:
    """库文件旁边的日志根目录。呆呆是 logs，青龙是上一级的 log。"""
    folder = os.path.dirname(os.path.abspath(path))
    if os.path.basename(path).lower() == "daidai.db":
        return os.path.join(folder, "logs")
    if os.path.basename(folder).lower() == "db":
        return os.path.join(os.path.dirname(folder), "log")
    return ""


def _cell_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _row_disabled(path: str, columns: Dict[str, str], values: Dict[str, object]) -> bool:
    """这一行在面板里是不是禁用。认不出禁用列就当没禁用。"""
    if os.path.basename(path).lower() == "daidai.db":
        # 呆呆任务 status：0 禁用，0.5 排队，1 启用，2 运行中。有 enabled 时 0 是禁用。
        if "enabled" in columns:
            return _cell_number(values.get("enabled")) == 0
        return _cell_number(values.get("status")) == 0
    for key in ("isdisabled", "is_disabled"):
        if key in columns:
            number = _cell_number(values.get(key))
            if number is None:
                continue
            return number == 1
    # 老青龙没有 isDisabled。status 里 2 才是禁用，0 是运行中。
    return _cell_number(values.get("status")) == 2


def panel_disabled(filename: str) -> bool:
    """面板里对上这个脚本的任务全部禁用。没有任务，或库读不到，不算禁用。"""
    if filename in _PANEL_DISABLED:
        return _PANEL_DISABLED[filename]
    matched = False
    enabled = False
    for path in _ql_db_candidates() + _daidai_db_candidates():
        if not os.path.isfile(path):
            continue
        try:
            conn = _sqlite_readonly(path)
        except (OSError, ValueError):
            continue
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
                    continue
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                lower = {str(name).lower(): name for name in columns}
                if "command" not in lower:
                    continue
                if not any(key in lower for key in ("isdisabled", "is_disabled", "enabled", "status")):
                    continue
                picked = ["command"]
                for key in ("isdisabled", "is_disabled", "enabled", "status"):
                    if key in lower and key not in picked:
                        picked.append(key)
                sql = "SELECT " + ", ".join(f'"{lower[key]}"' for key in picked) + f' FROM "{table}"'
                for row in conn.execute(sql):
                    values = {picked[index]: row[index] for index in range(len(picked))}
                    if not _command_matches(str(values.get("command") or ""), filename):
                        continue
                    matched = True
                    if not _row_disabled(path, lower, values):
                        enabled = True
        except Exception:
            continue
        finally:
            conn.close()
    result = matched and not enabled
    _PANEL_DISABLED[filename] = result
    return result


def _task_ids(filename: str) -> List[Tuple[str, str]]:
    """任务表里命令对上这个脚本的编号，带上这个库自己的日志根目录。"""
    cached = _TASK_IDS.get(filename)
    if cached is not None:
        return cached
    found = []
    seen = set()
    for path in _ql_db_candidates() + _daidai_db_candidates():
        if not os.path.isfile(path):
            continue
        root = _db_log_root(path)
        if not root:
            continue
        try:
            conn = _sqlite_readonly(path)
        except (OSError, ValueError):
            continue
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
                    continue
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
                lower = {str(name).lower(): name for name in columns}
                if "command" not in lower:
                    continue
                id_col = lower.get("id") or lower.get("_id") or ""
                if not id_col:
                    continue
                sql = f'SELECT "{id_col}", "{lower["command"]}" FROM "{table}"'
                for task_id, command in conn.execute(sql):
                    if not _command_matches(str(command or ""), filename):
                        continue
                    text = str(task_id or "").strip()
                    key = (root, text)
                    if text and key not in seen:
                        seen.add(key)
                        found.append(key)
        except Exception:
            continue
        finally:
            conn.close()
    _TASK_IDS[filename] = found
    return found


def _read_banner(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(8192)
    except OSError:
        return ""
    matched = TASK_BANNER.search(head)
    if not matched:
        return ""
    return matched.group(1).strip()


def _folder_banner(folder: str) -> str:
    """用今天的每一份日志认任务名，没有今天的日志再看最新一份。"""
    key = os.path.abspath(folder)
    if key in _DIR_BANNER:
        return _DIR_BANNER[key]
    paths = today_logs([folder])
    if not paths:
        latest = newest_log([folder])
        paths = [latest] if latest else []
    banner = ""
    for path in paths:
        banner = _read_banner(path)
        if banner:
            break
    _DIR_BANNER[key] = banner
    return banner


def _index_banners() -> None:
    global _INDEXED
    if _INDEXED:
        return
    _INDEXED = True
    for root in log_roots():
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            folder = os.path.join(root, name)
            if not os.path.isdir(folder):
                continue
            banner = _folder_banner(folder)
            if not banner:
                continue
            rows = _BY_TASK.setdefault(banner, [])
            if folder not in rows:
                rows.append(folder)


def task_log_dirs(filename: str, task_name: str) -> List[str]:
    stem = filename[:-3]
    found = []
    seen = set()

    def add(path: str) -> None:
        if not path or not os.path.isdir(path):
            return
        key = os.path.abspath(path)
        if key in seen:
            return
        seen.add(key)
        found.append(path)

    _index_banners()
    for folder in _BY_TASK.get(task_name, []):
        add(folder)
    for folder in _cron_folders(filename):
        if os.path.isabs(folder):
            add(folder)
            continue
        for root in log_roots():
            add(os.path.join(root, folder.replace("/", os.sep)))
    prefixes = _task_ids(filename)
    for root, task_id in prefixes:
        if not os.path.isdir(root):
            continue
        prefix = f"task_{task_id}"
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if name == prefix or name.startswith(prefix + "_"):
                folder = os.path.join(root, name)
                banner = _folder_banner(folder)
                if banner and banner != task_name:
                    continue
                add(folder)
    for root in log_roots():
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            folder = os.path.join(root, name)
            if not _dir_matches(name, stem):
                continue
            banner = _folder_banner(folder)
            if banner and banner != task_name:
                continue
            add(folder)
    return found


def _log_key(path: str, name: str) -> Tuple[int, str, float]:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    if re.match(r"\d{4}-\d{2}-\d{2}", name):
        return (1, name, mtime)
    return (0, "", mtime)


def newest_log(folders: Sequence[str]) -> str:
    best = ""
    best_key: Tuple[int, str, float] = (0, "", -1)
    for folder in folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".log"):
                continue
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            key = _log_key(path, name)
            if key > best_key:
                best_key = key
                best = path
    return best


def _log_day(path: str) -> str:
    name = os.path.basename(path)
    matched = re.match(r"(\d{4})-(\d{2})-(\d{2})", name)
    if matched:
        return f"{matched.group(1)}{matched.group(2)}{matched.group(3)}"
    try:
        moment = datetime.fromtimestamp(os.path.getmtime(path), EARNINGS_TZ)
    except OSError:
        return ""
    return moment.strftime("%Y%m%d")


def today_logs(folders: Sequence[str]) -> List[str]:
    """这些目录里文件名或修改时间落在今天的日志。"""
    today = earnings_today()
    found = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".log"):
                continue
            path = os.path.join(folder, name)
            if os.path.isfile(path) and _log_day(path) == today:
                found.append(path)
    found.sort(key=lambda path: (_log_key(path, os.path.basename(path))), reverse=True)
    return found


def finished_pins(paths: Sequence[str], pins: Sequence[str]) -> set:
    """今天的每一份日志都看。任意一份里有「账号 处理完毕」就说明这个号跑完了。"""
    patterns = {}
    for pin in pins:
        texts = [re.escape(pin)]
        encoded = quote(pin, safe="")
        if encoded != pin:
            texts.append(re.escape(encoded))
        patterns[pin] = [re.compile(rf"账号\s+{text}\s+处理完毕") for text in texts]
    found = set()
    for path in paths:
        pending = {pin: rows for pin, rows in patterns.items() if pin not in found}
        if not pending:
            break
        leftover = ""
        try:
            handle = open(path, "r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            while pending:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                data = leftover + chunk
                done = []
                for pin, rows in pending.items():
                    if any(pattern.search(data) for pattern in rows):
                        found.add(pin)
                        done.append(pin)
                for pin in done:
                    pending.pop(pin, None)
                leftover = data[-400:]
    return found


def _pin_texts(pin: str) -> set:
    texts = {pin}
    encoded = quote(pin, safe="")
    if encoded != pin:
        texts.add(encoded)
    return texts


def one_click_marks(paths: Sequence[str], pin: str) -> Dict[str, str]:
    """一键完成今天的每一份日志都看。按「任务：名称」分段。

    任意一份里出现「账号 处理完毕」就保持完成，后面失败的那份不会把它盖掉。
    """
    texts = _pin_texts(pin)
    marks: Dict[str, str] = {}
    for path in paths:
        try:
            handle = open(path, "r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        current = ""
        seen_header = False
        with handle:
            for raw in handle:
                line = raw.strip()
                banner = TASK_BANNER.search(line)
                if banner:
                    current = banner.group(1).strip()
                    seen_header = False
                    continue
                if not current or current == "一键完成":
                    continue
                account = ACCOUNT_LINE.search(line)
                if account:
                    if seen_header:
                        current = ""
                        continue
                    seen_header = True
                    if account.group(1) in texts and marks.get(current) != "done":
                        marks[current] = "ran"
                    continue
                done = DONE_LINE.search(line)
                if done and done.group(1) in texts:
                    marks[current] = "done"
    return marks


def ensure_log_dir(filename: str, folders: Sequence[str]) -> str:
    latest = newest_log(folders)
    if latest:
        return os.path.dirname(latest)
    if folders:
        return folders[0]
    for root in log_roots():
        if not os.path.isdir(root):
            continue
        folder = os.path.join(root, f"{os.path.basename(BASE)}_{filename[:-3]}")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            continue
        return folder
    return ""


def _show_child_line(line: str) -> bool:
    """子脚本读 Cookie 的提示不打到一键完成日志。任务通知和运行日志照打。"""
    text = line.strip()
    if not text:
        return True
    return not any(pattern.search(text) for pattern in CHILD_SETUP)


def cookie_expired_in(output: str, pin: str) -> bool:
    if EXPIRED_LINE.search(output):
        return True
    texts = _pin_texts(pin)
    return any(f"账号 {text} 已禁用" in output for text in texts)


def pin_finished_in(output: str, pin: str) -> bool:
    texts = _pin_texts(pin)
    return any(re.search(rf"账号\s+{re.escape(text)}\s+处理完毕", output) for text in texts)


def rank_vote_done(paths: Sequence[str], pin: str) -> bool:
    """排行榜要投完票才算完成。只有「处理完毕」、没有投票结束或没有剩余投票的，下次还要跑。"""
    texts = _pin_texts(pin)
    for path in paths:
        try:
            handle = open(path, "r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        current = ""
        in_account = False
        vote_ok = False
        with handle:
            for raw in handle:
                line = raw.strip()
                banner = TASK_BANNER.search(line)
                if banner:
                    current = banner.group(1).strip()
                    in_account = False
                    vote_ok = False
                    continue
                if current != "排行榜做任务":
                    continue
                account = ACCOUNT_LINE.search(line)
                if account:
                    in_account = account.group(1) in texts
                    vote_ok = False
                    continue
                if in_account and RANK_VOTE_DONE.search(line):
                    vote_ok = True
                done = DONE_LINE.search(line)
                if done and done.group(1) in texts and vote_ok:
                    return True
    return False


def pin_logged_in(profile, prefix: str = "") -> Optional[bool]:
    """True 仍有效，False 已失效，None 这次没查清，不当失效。"""
    pin = unquote(profile.pt_pin or "")
    try:
        pool.begin_account()
    except ProxyError as exc:
        print(f"{prefix}{exc}")
        return None
    with account_session(profile):
        try:
            nickname = query_nickname(profile.cookie)
        except HotSkip as exc:
            print(f"{prefix}{exc}")
            return None
        except ProxyError as exc:
            print(f"{prefix}{exc}")
            return None
        except Exception as exc:
            print(f"{prefix}账号 {pin} 登录校验异常: {exc}")
            return None
        if nickname is None:
            print(f"{prefix}账号 {pin} Cookie 已失效！请重新获取")
            disable_expired_account(pin)
            return False
        return True


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_red(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _gain_text(beans: int, red: float, water: int, harvest: int) -> str:
    parts = [f"京豆🥔 x{beans}"]
    if red > 0:
        parts.append(f"红包🧧 x{earnings_money(red)}")
    if water > 0:
        parts.append(f"水滴💧 x{water}")
    if harvest > 0:
        parts.append(f"收获值🟢 x{harvest}")
    return " ".join(parts)


def today_income(pins: Sequence[str]) -> None:
    """按收益缓存汇总这些账号今天的收入。"""
    today = earnings_today()
    wanted = {unquote(str(pin or "")).strip() for pin in pins if str(pin or "").strip()}
    by_pin: Dict[str, Dict[str, float]] = {
        pin: {"beans": 0, "red": 0.0, "water": 0, "harvest": 0} for pin in wanted
    }
    for row in load_all_earnings():
        pin = unquote(str(row.get("pin") or "")).strip()
        if pin not in by_pin:
            continue
        scripts = (row.get("days") or {}).get(today) or {}
        if not isinstance(scripts, dict):
            continue
        total = by_pin[pin]
        for name, item in scripts.items():
            if name in ("一键完成", "收益统计") or not isinstance(item, dict):
                continue
            total["beans"] += _as_int(item.get("beans"))
            total["red"] = round(float(total["red"]) + _as_red(item.get("red")), 2)
            total["water"] += _as_int(item.get("water"))
            total["harvest"] += _as_int(item.get("harvest"))
    print("\n======== 今日收入 ========")
    beans = 0
    red = 0.0
    water = 0
    harvest = 0
    for pin in pins:
        item = by_pin.get(pin) or {"beans": 0, "red": 0.0, "water": 0, "harvest": 0}
        pin_beans = int(item["beans"])
        pin_red = float(item["red"])
        pin_water = int(item["water"])
        pin_harvest = int(item["harvest"])
        print(f"{pin}：{_gain_text(pin_beans, pin_red, pin_water, pin_harvest)}")
        beans += pin_beans
        red = round(red + pin_red, 2)
        water += pin_water
        harvest += pin_harvest
    if len(pins) > 1:
        print(f"合计：{_gain_text(beans, red, water, harvest)}")


def _env_flag(name: str) -> bool:
    """开关变量。1/true/yes/on 算开，其余和空都算关，和普通脚本的 fanout 口径一致。"""
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _conc_enabled() -> bool:
    """是否开启 fanout 并发。由 JD_CONC_ALL 控制，和普通脚本一致；缺省关闭即串行。"""
    return _env_flag("JD_CONC_ALL")


def _run_disabled() -> bool:
    """是否连面板禁用的脚本也执行。缺省 False，JD_RUN_DISABLED=1 开启。"""
    return _env_flag("JD_RUN_DISABLED")


def _stagger_seconds() -> float:
    """同一任务多个账号并发启动时的间隔秒数，默认 15。"""
    raw = (os.environ.get("JD_CONC_STAGGER_SECONDS") or "15").strip()
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 15.0
    return max(0.0, seconds)


def _conc_excluded(filename: str) -> bool:
    """JD_CONC_EXCLUDE 里列出的脚本账号不并发。认文件名和去掉 .py 的名字。"""
    raw = os.environ.get("JD_CONC_EXCLUDE", "")
    names = [item.strip() for item in re.split(r"[,\s]+", raw) if item.strip()]
    if not names:
        return False
    script = os.path.basename(filename)
    stem = os.path.splitext(script)[0]
    return script in names or stem in names


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^\w.-]", "_", str(text or ""))
    return cleaned or "account"


def _pin_prefix(pin: str, fallback: int = 0) -> str:
    """面板实时日志的账号标签：[<pin>#序号] ，序号按本轮账号顺序。"""
    number = _PIN_NUMBERS.get(pin) or fallback
    tag = _safe_filename(pin)
    return f"[{tag}#{number}] " if number else f"[{tag}] "


def _fresh_cookie_for(pin: str) -> Optional[str]:
    """从面板/青龙库现读这个账号启用的 CK。读不到库返回 None，库里没有这个账号返回空串。"""
    try:
        from account_common import _ql_cookie_values
        values = _ql_cookie_values()
    except Exception:
        return None
    if not values:
        return None
    for value in values:
        text = str(value or "")
        pins = [unquote(item) for item in re.findall(r"pt_pin=([^;\s&\"']+)", text, flags=re.I)]
        if pin in pins:
            return text
    return ""


def _pump_output(prefix: str, stream, handle, captured: List[str]) -> None:
    try:
        for line in iter(stream.readline, ""):
            captured.append(line)
            if _show_child_line(line):
                sys.stdout.write((prefix + line) if prefix else line)
                sys.stdout.flush()
            if handle is not None:
                handle.write(line)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_task(
    filename: str,
    pins: Sequence[str],
    log_dir: str,
    interval: float = 0.0,
) -> List[Tuple[str, int, str]]:
    """一个任务按账号跑。每个账号一个子进程，日志仍带 [pin#序号]。

    JD_CONC_ALL 未开启时串行：等上一个账号子进程结束再启动下一个。
    JD_CONC_ALL 开启且不在 JD_CONC_EXCLUDE 里时并发：按 pin 顺序每隔 interval 秒启动一个。
    """
    base_env = os.environ.copy()
    base_env["PYTHONUNBUFFERED"] = "1"
    base_env["JD_CONC_CHILD"] = "1"
    sequential = not _conc_enabled() or _conc_excluded(filename)
    stamp = ""
    if log_dir:
        now = datetime.now(EARNINGS_TZ)
        stamp = now.strftime("%Y-%m-%d-%H-%M-%S-") + f"{int(now.microsecond / 1000):03d}"
    started = []
    done = set()
    results = []
    try:
        for index, pin in enumerate(pins):
            if not sequential and index > 0 and interval > 0:
                time.sleep(interval)
            prefix = _pin_prefix(pin, index + 1)
            env = base_env.copy()
            env["JD_ONLY_PINS"] = pin
            fresh = _fresh_cookie_for(pin)
            if fresh == "":
                print(f"{prefix}账号 {pin}：面板里没有启用的 CK，跳过 {filename}")
                results.append((pin, 0, ""))
                continue
            if fresh:
                env["JD_COOKIE"] = fresh
            handle = None
            if log_dir:
                try:
                    os.makedirs(log_dir, exist_ok=True)
                    log_name = stamp + "-" + _safe_filename(pin) + ".log"
                    handle = open(os.path.join(log_dir, log_name), "w", encoding="utf-8", newline="\n")
                except OSError as exc:
                    print(f"日志没有写下: {exc}")
                    handle = None
            print(f"{prefix}开始执行 {filename}", flush=True)
            proc = subprocess.Popen(
                [sys.executable, "-u", os.path.join(BASE, filename)],
                cwd=BASE,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            captured: List[str] = []
            reader = threading.Thread(
                target=_pump_output,
                args=(prefix, proc.stdout, handle, captured),
                daemon=True,
            )
            reader.start()
            started.append((pin, proc, handle, reader, captured))
            if sequential:
                code = proc.wait()
                reader.join()
                if handle is not None:
                    handle.close()
                results.append((pin, code, "".join(captured)))
                done.add(pin)
        for pin, proc, handle, reader, captured in started:
            if pin in done:
                continue
            code = proc.wait()
            reader.join()
            if handle is not None:
                handle.close()
            results.append((pin, code, "".join(captured)))
        return results
    finally:
        for pin, proc, handle, reader, captured in started:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if handle is not None and not handle.closed:
                handle.close()


def main() -> None:
    notify()
    conc = _conc_enabled()
    interval = _stagger_seconds()
    if conc:
        mode = "fanout 并发"
        mode_detail = f"JD_CONC_ALL 已开启，间隔 {interval:g} 秒错峰启动"
        if (os.environ.get("JD_CONC_EXCLUDE") or "").strip():
            mode_detail += "，JD_CONC_EXCLUDE 内脚本仍逐个顺序执行"
    else:
        mode = "串行执行"
        mode_detail = "JD_CONC_ALL 未开启，等上一个账号子进程结束再启动下一个"
    run_disabled = _run_disabled()
    print("=" * 60)
    print(f"[一键完成] 运行方式：{mode}（{mode_detail}）")
    print(f"[一键完成] 禁用脚本：{'执行' if run_disabled else '跳过'}（JD_RUN_DISABLED"
          f"{'=1，禁用脚本也会被调用' if run_disabled else ' 未开启，缺省不执行禁用脚本'}）")
    print("=" * 60)
    tasks = script_tasks()
    if not tasks:
        print("没有找到任务")
        note_run("ok", failed=0, total=0)
        return
    accounts = ready_accounts(start_author=False)
    if not accounts:
        raise NoAccounts()
    pins = [unquote(item.pt_pin) for item in accounts]
    by_pin = {unquote(item.pt_pin): item for item in accounts}
    _PIN_NUMBERS.clear()
    _PIN_NUMBERS.update({pin: index for index, pin in enumerate(pins, 1)})
    runnable = []
    for filename, name in tasks:
        if any(word in name for word in SKIP_NAMES):
            print(f"跳过 {name}")
            continue
        if panel_disabled(filename) and not run_disabled:
            print(f"跳过 {name}：面板已禁用")
            continue
        if panel_disabled(filename) and run_disabled:
            print(f"面板已禁用，但按 JD_RUN_DISABLED=1 仍执行：{name}")
        runnable.append((filename, name))
    rank = {name: index for index, name in enumerate(TASK_ORDER)}
    runnable.sort(key=lambda item: (rank.get(item[1], len(TASK_ORDER)), item[0]))
    print(f"找到 {len(runnable)} 个任务（按作者 TASK_ORDER 京豆收益从多到少），{len(pins)} 个账号")
    failed = 0
    started = 0
    interval = _stagger_seconds()
    click_logs = today_logs(task_log_dirs(SELF, "一键完成"))
    marks_by_pin = {pin: one_click_marks(click_logs, pin) for pin in pins}
    expired_pins = set()
    for filename, name in runnable:
        folders = task_log_dirs(filename, name)
        logs = today_logs(folders)
        done_pins = finished_pins(logs, pins)
        vote_task = filename == "jd_rankVote.py"
        if vote_task:
            done_pins = {pin for pin in done_pins if rank_vote_done(logs, pin)}
        pending = []
        for position, pin in enumerate(pins, 1):
            prefix = _pin_prefix(pin, position)
            marks = marks_by_pin.get(pin, {})
            click_done = marks.get(name) == "done"
            if click_done and vote_task:
                click_done = rank_vote_done(click_logs, pin)
            if pin in expired_pins:
                print(f"{prefix}{name}：账号 {pin} Cookie 已失效，跳过")
                continue
            if pin in done_pins or click_done:
                print(f"{prefix}{name}：账号 {pin} 今天已完成")
                continue
            if logs or marks.get(name) in ("ran", "done"):
                print(f"{prefix}{name}：账号 {pin} 今天没有顺利跑完")
            elif newest_log(folders):
                print(f"{prefix}{name}：账号 {pin} 最新日志不是今天")
            else:
                print(f"{prefix}{name}：账号 {pin} 没有今天的日志")
            pending.append(pin)
        if not pending:
            continue
        print(f"\n======== 任务：{name} ========")
        started += len(pending)
        detail = f"{len(pending)} 个账号：{'、'.join(pending)}"
        if len(pending) > 1:
            if not conc or _conc_excluded(filename):
                detail += "，不并发、按顺序执行"
            elif interval > 0:
                detail += f"，间隔 {interval:g} 秒并发启动"
        print(f"{name}：开始执行，{detail}")
        results = run_task(filename, pending, ensure_log_dir(filename, folders), interval)
        for pin, code, output in results:
            prefix = _pin_prefix(pin, pins.index(pin) + 1)
            if code != 0:
                failed += 1
                print(f"{prefix}{name}：账号 {pin} 退出码 {code}")
            if not output or pin in expired_pins:
                continue
            expired = cookie_expired_in(output, pin)
            if not expired and not pin_finished_in(output, pin):
                profile = by_pin.get(pin)
                if profile is not None and pin_logged_in(profile, prefix) is False:
                    expired = True
            if expired:
                expired_pins.add(pin)
                print(f"{prefix}账号 {pin} Cookie 已失效，后面的任务不再跑")
    print(f"\n全部任务处理完毕，执行 {started}，失败 {failed}")
    today_income(pins)
    if failed:
        note_run("fail", f"{failed}/{started} 个任务失败", failed, started or failed)
        sys.exit(1)
    note_run("ok", failed=0, total=started)


if __name__ == "__main__":
    run_entry(main)
