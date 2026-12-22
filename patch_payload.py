#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拉取后钩子：解密 payload -> 把「作者助力码」替换成「从 patch_invite_codes.json 取自己的码」-> 重新加密写回。

助力码放在本脚本同目录的 patch_invite_codes.json（活动 -> {pin: 邀请码}）。
运行时规则：按 CK 顺序从最后一个账号往前找，跳过当前正在运行的账号，
取第一个有自己码的账号（最后是自己就落到倒数第二个）。绝不回退到脚本作者写死的码，
一个都没找到就返回空字符串，由原脚本的 add()/assist() 自然跳过。
json 按 mtime 实时重载，改配置不用重新打补丁。

呆呆面板「拉取后钩子」Shell 配置。脚本自带子目录，配置和基线都在脚本同目录：
    /ql/data/scripts/jd_patch/
        patch_payload.py          本脚本
        patch_invite_codes.json   自己的助力码配置（cache 扫描结果也写这里）
        patch_payload.log         运行日志
        baseline/account_common.py   account_common.py 的原始明文基线
    python3 /ql/data/scripts/jd_patch/patch_payload.py "$SUB_DIR"

本地预览（不写回）：
    python jd_patch/patch_payload.py <订阅目录> --dry-run
"""
import datetime
import json
import os
import re
import sys


def normalize_newlines(text):
    """Git 在 Windows 可能把基线检出成 CRLF；补丁块是 LF，统一后再精确匹配。"""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


# 面板按 UTF-8 读取 hook 输出；中文 Windows 下 Python 默认按 CP936 写 stdout，
# 直接 print 会在面板里变成黑菱形。这里固定成 UTF-8，日志文件本来也是 UTF-8。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CONFIG_NAME = "patch_invite_codes.json"
LOG_NAME = "patch_payload.log"
MARK = "__my_invite_helper"

# account_common.py 的基线补丁。基线文件放在脚本同目录的 baseline/ 下。
# 只有当前原文与基线完全一致才打补丁；上游改了 account_common.py 就跳过并报错。
ACCOUNT_PAYLOAD = "account_common.py.bin"
ACCOUNT_BASELINE = os.path.join("baseline", "account_common.py")
FARM_PAYLOAD = "jd_mobileFarm.py.bin"
FARM_BASELINE = os.path.join("baseline", "jd_mobileFarm.py")

# 按顺序叠加的补丁块。每块是一组 (原文, 新文)，整块里的每处都必须在基线中唯一命中。
# 新增补丁直接往列表末尾加即可：已打过前几项的旧文件会自动补齐到最终状态。
ACCOUNT_PATCHES = [
    {
        "name": "ready-accounts-env-first",
        "mark": "__daidai_ready_accounts_env_first",
        "blocks": [(
            '''    from_env = raw is None
    # JD_COOKIE_KEEP_PARAMS=1 时不裁（详见 _keep_cookie_params 的说明）
    shrink_from_env = from_env and not _keep_cookie_params()
    if raw is None:
        values = _ql_cookie_values()
        if len(values) > 1:
            print(f"从青龙读取了 {len(values)} 条启用的 JD_COOKIE")
            profiles = _apply_pin_limit(_ready_account_list(values, shrink_from_env))
            if profiles and start_author:
                _start_author_tasks()
            return profiles
        raw = values[0] if values else os.environ.get("JD_COOKIE", "")
''',
            '''    # __daidai_ready_accounts_env_first: 按账号并发时每个进程只注入自己那个账号，
    # 必须优先用环境变量；直接读库会让所有进程都从第一个账号开始跑。
    from_env = raw is None
    # JD_COOKIE_KEEP_PARAMS=1 时不裁（详见 _keep_cookie_params 的说明）
    shrink_from_env = from_env and not _keep_cookie_params()
    if raw is None:
        env_raw = (os.environ.get("JD_COOKIE") or "").strip()
        if env_raw:
            raw = env_raw
        else:
            values = _ql_cookie_values()
            if len(values) > 1:
                print(f"从青龙读取了 {len(values)} 条启用的 JD_COOKIE")
                profiles = _apply_pin_limit(_ready_account_list(values, shrink_from_env))
                if profiles and start_author:
                    _start_author_tasks()
                return profiles
            raw = values[0] if values else ""
''',
        )],
    },
    {
        "name": "wecom-robot-notify",
        "mark": "__daidai_wecom_robot_notify",
        "blocks": [
            ('NOTIFY_CHANNEL_TYPES = {"pushplus", "bark"}',
             'NOTIFY_CHANNEL_TYPES = {"pushplus", "bark", "wecom"}  # __daidai_wecom_robot_notify'),
            ('    return "Bark" if kind == "bark" else "Push++"',
             '    return "Bark" if kind == "bark" else ("企业微信" if kind == "wecom" else "Push++")'),
            ('        if _is_main_channel(item["name"]):',
             '        if _is_main_channel(item["name"]) or item["type"] == "wecom":'),
        ],
    },
    {
        "name": "conc-stagger",
        "mark": "__daidai_conc_stagger",
        "blocks": [
            ('''def _apply_pin_limit(profiles: List[DeviceProfile]) -> List[DeviceProfile]:
    selected = _selected_pins()
    if selected is None:
        return profiles
    return [item for item in profiles if unquote(item.pt_pin or "") in selected]


def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True) -> List[DeviceProfile]:
''',
             '''def _apply_pin_limit(profiles: List[DeviceProfile]) -> List[DeviceProfile]:
    selected = _selected_pins()
    if selected is None:
        return profiles
    return [item for item in profiles if unquote(item.pt_pin or "") in selected]


# __daidai_conc_stagger: conc 时按账号在本次选中列表里的位置错峰，默认 15 秒。
# 只延迟脚本真正开始干活的时间；框架拉起进程的时刻不由脚本控制。
_CONC_STAGGER_DONE = False


def _conc_selected_numbers() -> List[int]:
    """从当前任务的 command 里解析 conc <ENV> <spec> 选中的账号序号。"""
    task_id = (os.environ.get("DAIDAI_TASK_ID") or "").strip()
    if not task_id.isdigit():
        return []
    scripts_dir = (os.environ.get("DAIDAI_SCRIPTS_DIR") or "").strip()
    candidates = []
    if scripts_dir:
        candidates.append(os.path.join(os.path.dirname(scripts_dir), "daidai.db"))
    for path in _daidai_db_candidates():
        if path not in candidates:
            candidates.append(path)
    command = ""
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            conn = _sqlite_readonly(path)
            try:
                row = conn.execute("select command from tasks where id = ?", (int(task_id),)).fetchone()
            finally:
                conn.close()
        except Exception:
            continue
        if row and row[0]:
            command = str(row[0])
            break
    matched = re.search(r"(?:^|\\s)conc\\s+\\S+\\s+([^\\s]+)", command)
    if not matched:
        return []
    spec = matched.group(1)
    if "-" in spec:
        parts = spec.split("-", 1)
        if not all(part.isdigit() for part in parts):
            return []
        start, end = int(parts[0]), int(parts[1])
        if end < start:
            return []
        return list(range(start, end + 1))
    numbers = []
    for part in re.split(r"[,，]", spec):
        part = part.strip()
        if part.isdigit():
            numbers.append(int(part))
    return numbers


def _conc_stagger_delay() -> float:
    """conc 时按账号在本次选中列表里的位置错峰；每个进程只延迟一次。"""
    global _CONC_STAGGER_DONE
    if _CONC_STAGGER_DONE:
        return 0.0
    _CONC_STAGGER_DONE = True
    if (os.environ.get("TASK_EXEC_MODE") or "").strip().lower() != "conc":
        return 0.0
    raw_seconds = (os.environ.get("JD_CONC_STAGGER_SECONDS") or "15").strip()
    try:
        seconds = float(raw_seconds)
    except ValueError:
        seconds = 15.0
    if seconds <= 0:
        return 0.0
    number_raw = (os.environ.get("TASK_ACCOUNT_NUMBER") or os.environ.get("TASK_ACCOUNT_SPEC") or "").strip()
    if not number_raw.isdigit():
        return 0.0
    selected = _conc_selected_numbers()
    number = int(number_raw)
    if number not in selected:
        return 0.0
    return selected.index(number) * seconds


def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True) -> List[DeviceProfile]:
'''),
            ('''    # 必须优先用环境变量；直接读库会让所有进程都从第一个账号开始跑。
    from_env = raw is None
''',
             '''    # 必须优先用环境变量；直接读库会让所有进程都从第一个账号开始跑。
    _stagger_seconds = _conc_stagger_delay()
    if _stagger_seconds > 0:
        print(f"并发错峰：等待 {_stagger_seconds:g} 秒后开始")
        time.sleep(_stagger_seconds)
    from_env = raw is None
'''),
        ],
    },
    {
        "name": "conc-stagger-all-accounts",
        "mark": "__daidai_conc_stagger_all",
        "blocks": [
            ('''    matched = re.search(r"(?:^|\\s)conc\\s+\\S+\\s+([^\\s]+)", command)
    if not matched:
        return []
    spec = matched.group(1)
''',
             '''    # __daidai_conc_stagger_all: conc 不带序号时按全部账号处理
    matched = re.search(r"(?:^|\\s)conc\\s+(\\S+)(?:\\s+([^\\s]+))?", command)
    if not matched:
        return []
    spec = matched.group(2)
    if not spec:
        return None
'''),
            ('''    selected = _conc_selected_numbers()
    number = int(number_raw)
    if number not in selected:
        return 0.0
    return selected.index(number) * seconds
''',
             '''    selected = _conc_selected_numbers()
    number = int(number_raw)
    if selected is None:
        return max(0, number - 1) * seconds
    if number not in selected:
        return 0.0
    return selected.index(number) * seconds
'''),
        ],
    },
    {
        "name": "conc-entry-fanout",
        "mark": "__daidai_conc_entry_fanout",
        "blocks": [
            ('''    return selected.index(number) * seconds


def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True) -> List[DeviceProfile]:
''',
             '''    return selected.index(number) * seconds


# __daidai_conc_entry_fanout: JD_CONC_ALL 开启后脚本入口默认 fanout，JD_CONC_EXCLUDE 可排除短任务。
# 默认完全不启用；框架 conc 和已经 fanout 出来的子进程都会跳过，避免重复并发。
_CONC_FANOUT_CHILDREN = []


def _conc_env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _conc_script_excluded() -> bool:
    script = os.path.basename(sys.argv[0] or "")
    stem = os.path.splitext(script)[0]
    raw = os.environ.get("JD_CONC_EXCLUDE", "")
    names = [item.strip() for item in re.split(r"[,\\s]+", raw) if item.strip()]
    if not names:
        return False
    return script in names or stem in names


def _conc_kill_children() -> None:
    for proc in list(_CONC_FANOUT_CHILDREN):
        try:
            if proc.poll() is not None:
                continue
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
            else:
                proc.terminate()
        except Exception:
            pass


def _conc_signal_exit(signum, frame) -> None:
    _conc_kill_children()
    raise SystemExit(1)


def _conc_pump(prefix: str, stream) -> None:
    try:
        for line in iter(stream.readline, ""):
            end = "" if line.endswith("\\n") else "\\n"
            print(f"{prefix} {line}", end=end, flush=True)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _conc_entry_fanout() -> None:
    """入口 fanout：把当前进程拆成多个单账号子进程；不启用时立即返回。"""
    if not _conc_env_flag("JD_CONC_ALL"):
        return
    if _conc_script_excluded():
        return
    if (os.environ.get("TASK_EXEC_MODE") or "").strip().lower() == "conc":
        return
    if (os.environ.get("JD_CONC_CHILD") or "").strip() == "1":
        return
    raw = (os.environ.get("JD_COOKIE") or "").strip()
    if not raw:
        return
    cookies = _panel_cookie_values(raw)
    if len(cookies) <= 1:
        return
    try:
        interval = float((os.environ.get("JD_CONC_STAGGER_SECONDS") or "15").strip())
    except ValueError:
        interval = 15.0
    if interval < 0:
        interval = 0.0
    script = sys.argv[0]
    if not script:
        return
    print(f"[按账号并发] 脚本入口 fanout：{os.path.basename(script)} 共 {len(cookies)} 个账号，间隔 {interval:g} 秒", flush=True)
    atexit.register(_conc_kill_children)
    try:
        signal.signal(signal.SIGTERM, _conc_signal_exit)
        signal.signal(signal.SIGINT, _conc_signal_exit)
    except Exception:
        pass
    processes = []
    for index, cookie in enumerate(cookies, 1):
        child_env = os.environ.copy()
        child_env["JD_COOKIE"] = cookie
        child_env["TASK_EXEC_MODE"] = "conc"
        child_env["TASK_ENV_NAME"] = "JD_COOKIE"
        child_env["TASK_ACCOUNT_NUMBER"] = str(index)
        child_env["TASK_ACCOUNT_SPEC"] = str(index)
        child_env["JD_CONC_CHILD"] = "1"
        child_env["JD_CONC_STAGGER_SECONDS"] = "0"
        if interval > 0 and index > 1:
            time.sleep(interval)
        label = f"[JD_COOKIE#{index}]"
        print(f"{label} 开始执行", flush=True)
        proc = subprocess.Popen(
            [sys.executable, script] + list(sys.argv[1:]),
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        _CONC_FANOUT_CHILDREN.append(proc)
        processes.append((index, proc))
        threading.Thread(target=_conc_pump, args=(label, proc.stdout), daemon=True).start()
    exit_code = 0
    for _, proc in processes:
        code = proc.wait()
        if code and exit_code == 0:
            exit_code = code
    raise SystemExit(exit_code)


def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True) -> List[DeviceProfile]:
'''),
            ('''    _stagger_seconds = _conc_stagger_delay()
''',
             '''    _conc_entry_fanout()
    _stagger_seconds = _conc_stagger_delay()
'''),
        ],
    },
    {
        "name": "conc-entry-fanout-cookie-split",
        "mark": "__daidai_conc_entry_fanout_cookie_split",
        "blocks": [
            ('''    cookies = _panel_cookie_values(raw)
''',
             '''    # __daidai_conc_entry_fanout_cookie_split: 面板用单个 & 拼接账号，不能用只认 && 的拆分函数。
    cookies = _cookie_pieces(raw)
'''),
        ],
    },
]

# 订阅 cache 下的邀请码文件 -> patch_invite_codes.json 里的活动键
CACHE_TO_ACTIVITY = {
    "farm_invite.json": "farm",
    "fish_invite.json": "fish",
    "qqg_invite.json": "qqg",
    "xpjb_invite.json": "xpjb",
    "ttgjd_invite.json": "ttgjd",
    "plant_invite.json": "plant",
}

# 账号设备信息缓存：补丁更新时在原始坐标 1km 内随机抖动，避免长期上报完全相同的定位。
# 基准单独存 cache/location_base.json（account_common.py 不会碰），不写在账号 json 里，
# 因为脚本运行时 save_profile() 会用 to_dict() 重写账号 json，抹掉任何额外字段。
# 首次以账号当前坐标为基准；以后始终基于基准抖动，不累加。重新抓包后同步新基准。
ACCOUNT_CACHE_REL = os.path.join("cache", "accounts")
LOCATION_BASE_REL = os.path.join("cache", "location_base.json")
JITTER_RADIUS_KM = 1.0
KM_PER_DEGREE_LAT = 111.0
_COORD_TEXT = re.compile(r"^-?\d{1,3}\.\d+$")


def _read_location_base(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_location_base(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
        return True
    except OSError as exc:
        log("SKIP 坐标基准保存失败: %s" % exc)
        return False


def jitter_account_locations(root, dry_run):
    """每次补丁运行在基准坐标 1km 圆内随机取点，更新各账号经纬度；dry-run 只打印不写回。"""
    import math
    import random

    folder = os.path.join(root, ACCOUNT_CACHE_REL)
    if not os.path.isdir(folder):
        log("SKIP 坐标抖动: 没有 %s" % folder)
        return
    base_path = os.path.join(root, LOCATION_BASE_REL)
    base_data = _read_location_base(base_path)
    changed = 0
    base_changed = False
    for filename in sorted(os.listdir(folder)):
        if not filename.endswith(".json"):
            continue
        pin = filename[:-5]
        path = os.path.join(folder, filename)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        cur_lng = str(data.get("longitude") or "").strip()
        cur_lat = str(data.get("latitude") or "").strip()
        if not _COORD_TEXT.match(cur_lng) or not _COORD_TEXT.match(cur_lat):
            continue
        entry = base_data.get(pin)
        if not isinstance(entry, dict):
            entry = {}
        base_lng = str(entry.get("longitude") or "").strip()
        base_lat = str(entry.get("latitude") or "").strip()
        last_lng = str(entry.get("last_longitude") or "").strip()
        last_lat = str(entry.get("last_latitude") or "").strip()
        # 首次记录，或当前坐标与上次写入的不同（说明重新抓包更新过）：刷新基准为当前坐标
        if (not _COORD_TEXT.match(base_lng) or not _COORD_TEXT.match(base_lat)
                or (last_lng and (cur_lng != last_lng or cur_lat != last_lat))):
            base_lng, base_lat = cur_lng, cur_lat
            entry["longitude"], entry["latitude"] = base_lng, base_lat
            base_changed = True
        try:
            lng = float(base_lng)
            lat = float(base_lat)
        except ValueError:
            continue
        # 1km 圆内均匀取点，换算成经纬度偏移；经度按当前纬度折算
        angle = random.random() * 2 * math.pi
        radius = JITTER_RADIUS_KM * math.sqrt(random.random())
        delta_lat = radius * math.cos(angle) / KM_PER_DEGREE_LAT
        delta_lng = radius * math.sin(angle) / (KM_PER_DEGREE_LAT * max(0.01, math.cos(math.radians(lat))))
        new_lng = "%.6f" % (lng + delta_lng)
        new_lat = "%.6f" % (lat + delta_lat)
        label = "%s: %s,%s -> %s,%s" % (filename, cur_lng, cur_lat, new_lng, new_lat)
        if dry_run:
            log("DRY  坐标抖动 " + label)
            changed += 1
            continue
        data["longitude"] = new_lng
        data["latitude"] = new_lat
        try:
            temporary = path + ".tmp"
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(temporary, path)
        except OSError as exc:
            log("SKIP 坐标抖动写回失败 %s: %s" % (filename, exc))
            continue
        entry["last_longitude"], entry["last_latitude"] = new_lng, new_lat
        base_data[pin] = entry
        base_changed = True
        log("PATCH 坐标抖动 " + label)
        changed += 1
    if not dry_run and base_changed and _write_location_base(base_path, base_data):
        log("OK 坐标基准已保存: %s" % os.path.basename(base_path))
    log("OK 坐标抖动: %d 个账号%s" % (changed, " [dry-run]" if dry_run else ""))


_LOG_PATH = None


def log(message):
    """同时输出到 stdout（面板可能捕获）和同目录日志文件（必定可查）。"""
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    if _LOG_PATH:
        try:
            with open(_LOG_PATH, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


def default_invite_config():
    """新部署还没有 patch_invite_codes.json 时，生成一份可直接用的空结构。"""
    cfg = {
        "_说明": "自己的助力码。键是活动，值是 {pt_pin: 助力码}。补丁默认取 CK 顺序最后一个账号的码；某活动可加 '_target': '<pt_pin>' 强制指定。改本文件后无需重新打补丁，脚本运行时实时读取。",
        "_来源": "由 patch_payload.py 在首次部署时自动生成，之后会从订阅 cache 合并。",
        "_ck顺序": [],
    }
    activities = set(CACHE_TO_ACTIVITY.values())
    activities.update({"farm", "fish", "qqg", "xpjb", "ttgjd", "plant", "flu"})
    for activity in sorted(activities):
        cfg.setdefault(activity, {})
    return cfg


def ensure_default_config(config_path, dry_run):
    """配置缺失时创建新文件；dry-run 只报告，不落盘。"""
    log("%s 默认配置: %s" % ("DRY  " if dry_run else "CREATE", config_path))
    if dry_run:
        return
    temporary = config_path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(default_invite_config(), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, config_path)


def sync_invite_cache(root, config_path, dry_run):
    """把订阅 cache 下各 *_invite.json 的最新邀请码合并进 patch_invite_codes.json。
    只新增/更新变化的 pin，不删除已有项（手动补的码不会被覆盖掉）。"""
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            cfg = json.load(handle)
    except (OSError, ValueError) as exc:
        log("SKIP cache sync: 读取配置失败 %s" % exc)
        return

    cache_dir = os.path.join(root, "cache")
    changes = []
    for filename, activity in CACHE_TO_ACTIVITY.items():
        path = os.path.join(cache_dir, filename)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        codes = {}
        for pin, code in data.items():
            text = str(code or "").strip()
            if pin and text:
                codes[str(pin)] = text
        if not codes:
            continue
        target = cfg.setdefault(activity, {})
        for pin, code in codes.items():
            if target.get(pin) != code:
                changes.append((activity, pin, target.get(pin, ""), code))
                target[pin] = code

    if not changes:
        log("OK cache sync: 邀请码无变化")
        return
    for activity, pin, old, new in changes:
        log("%s cache sync %s/%s: %s -> %s" % (
            "DRY  " if dry_run else "UPDATE", activity, pin, old or "(空)", new))
    if dry_run:
        return
    temporary = config_path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(cfg, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, config_path)
    log("OK cache sync: 更新 %d 个邀请码 -> %s" % (len(changes), os.path.basename(config_path)))


# 目标 payload -> 活动名、作者常量赋值行正则、作者码字面值、使用点替换列表
# author_value 用于在整篇源码里清除作者码（含注释里的字面值），常量符号保留为空串避免 NameError。
PLANS = {
    "task_farm.py.bin": {
        "activity": "farm",
        "const": r'(?m)^FARM_INVITE_CODE\s*=\s*["\'][^"\']*["\']',
        "author_value": "ycXdOaS1kgrIDBRVL8ygeON8g1KRpQqsYQ",
        "uses": [
            (r'(?m)^(\s*if help_author:\s*\n\s*add\()FARM_INVITE_CODE(\))', r'\g<1>my_invite_code("farm", pin)\g<2>'),
        ],
    },
    "task_fish.py.bin": {
        "activity": "fish",
        "const": r'(?m)^FISH_INVITE_CODE\s*=\s*["\'][^"\']*["\']',
        "author_value": "Y9UY7X4B",
        "uses": [
            (r'(\bself\.assist\()FISH_INVITE_CODE(\))', r'\g<1>my_invite_code("fish", self.pin)\g<2>'),
        ],
    },
    "jd_jdtjnc.py.bin": {
        "activity": "farm",
        "const": r'(?m)^FARM_INVITE_CODE\s*=\s*["\'][^"\']*["\']',
        "author_value": "ycXdOaS1kgrIDBRVL8ygeON8g1KRpQqsYQ",
        "uses": [
            (r'codes = \[FARM_INVITE_CODE\] if help_author else \[\]',
             r'codes = [my_invite_code("farm", name)] if help_author else []'),
        ],
    },
    "jd_byzl.py.bin": {
        "activity": "fish",
        "const": r'(?m)^FISH_INVITE_CODE\s*=\s*["\'][^"\']*["\']',
        "author_value": "Y9UY7X4B",
        "uses": [
            (r'(add\("作者", )FISH_INVITE_CODE(\))', r'\g<1>my_invite_code("fish", pin)\g<2>'),
        ],
    },
    "jd_zddd.py.bin": {
        "activity": "plant",
        "const": r'(?m)^PLANT_INVITE_CODE\s*=\s*["\'][^"\']*["\']',
        "author_value": "k4nwhm7pyobk3lcwbxrdumc7pbo3ri4d2kndxty",
        "uses": [
            (r'(add\("作者", )PLANT_INVITE_CODE(\))', r'\g<1>my_invite_code("plant", pin)\g<2>'),
        ],
    },
    "jd_xpjb.py.bin": {
        "activity": "xpjb",
        "const": r'(?m)^XPJB_SHARE_UUID\s*=\s*["\'][^"\']*["\']',
        "author_value": "a5d6ba7fe72e4140b61764b8823721a7",
        "uses": [
            (r'(add\("作者", )XPJB_SHARE_UUID(\))', r'\g<1>my_invite_code("xpjb", pin)\g<2>'),
        ],
    },
    "jd_qqg.py.bin": {
        "activity": "qqg",
        "const": r'(?m)^QQG_INVITER\s*=\s*["\'][^"\']*["\']',
        "author_value": "U6CCS6_Xt7kyH70MP38d1N71xK13FESr-NYSjrh1zMk",
        "uses": [
            (r'(add\("作者", )QQG_INVITER(\))', r'\g<1>my_invite_code("qqg", pin)\g<2>'),
        ],
    },
    "jd_ttgjd.py.bin": {
        "activity": "ttgjd",
        "const": r'(?m)^TTGJD_INVITER\s*=\s*["\'][^"\']*["\']',
        "author_value": "U6CCS6_Xt7kyH70MP38d1N71xK13FESr-NYSjrh1zMk",
        "uses": [
            (r'("inviter": )TTGJD_INVITER(,)', r'\g<1>my_invite_code("ttgjd", getattr(self, "pin", ""))\g<2>'),
        ],
    },
}

# 新上游把作者码改成服务器下发，脚本里不再有硬编码常量可清。
# 统一关掉 author_open()，所有走 author_code() 的脚本就都不会助力作者。
FARM_NOTICE_HELPER = r'''# __daidai_farm_done_helper: 种植完成通知 + 记录优惠券，供 OkPatch/earnings_notify.py 读取
def _farm_coupon_notice(cookie, value):
    import datetime as _dt
    import json as _fj
    import os as _fo
    import re as _fr
    import sqlite3 as _fs
    import sys as _fsys
    import time as _ft
    import urllib.request as _fu
    from urllib.parse import unquote as _funquote

    matched_pin = _fr.search(r"pt_pin=([^;\s&]+)", str(cookie or ""), flags=_fr.I)
    pin = _funquote(matched_pin.group(1)).strip() if matched_pin else ""
    value = str(value or "").strip()
    now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8)))
    today = now.strftime("%Y-%m-%d")
    state_path = _fo.path.join(ROOT_DIR, "cache", "farm_coupon.json")
    lock_path = state_path + ".lock"

    def load_state():
        try:
            with open(state_path, "r", encoding="utf-8") as handle:
                data = _fj.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(data):
        try:
            _fo.makedirs(_fo.path.dirname(state_path), exist_ok=True)
            temporary = state_path + ".tmp"
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                _fj.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            _fo.replace(temporary, state_path)
        except OSError as exc:
            print(f"优惠券状态保存失败：{exc}")

    def db_paths():
        found = []
        raw_db = (_fo.environ.get("DB_PATH") or "").strip()
        if raw_db:
            found.append(raw_db)
        raw_dir = (_fo.environ.get("DATA_DIR") or "").strip()
        if raw_dir:
            found.append(_fo.path.join(raw_dir, "daidai.db"))
        found.append("/app/Dumb-Panel/daidai.db")
        starts = [_fo.getcwd(), ROOT_DIR]
        if _fsys.argv and _fsys.argv[0]:
            starts.append(_fo.path.dirname(_fo.path.abspath(_fsys.argv[0])))
        seen = set()
        for start in starts:
            current = _fo.path.abspath(start or ".")
            for _ in range(6):
                if current in seen:
                    break
                seen.add(current)
                found.append(_fo.path.join(current, "daidai.db"))
                parent = _fo.path.dirname(current)
                if parent == current:
                    break
                current = parent
        return found

    lock_fd = None
    deadline = _ft.time() + 5
    try:
        _fo.makedirs(_fo.path.dirname(state_path), exist_ok=True)
    except OSError:
        pass
    while lock_fd is None:
        try:
            lock_fd = _fo.open(lock_path, _fo.O_CREAT | _fo.O_EXCL | _fo.O_WRONLY)
        except FileExistsError:
            try:
                if _ft.time() - _fo.path.getmtime(lock_path) > 30:
                    _fo.remove(lock_path)
                    continue
            except OSError:
                pass
            if _ft.time() >= deadline:
                break
            _ft.sleep(0.05)
        except OSError:
            break
    try:
        state = load_state()
        current = state.get(pin) if isinstance(state.get(pin), dict) else {}
        duplicate = bool(
            value
            and str(current.get("date") or "") == today
            and str(current.get("amount") or "") == value
        )
        if value and not duplicate:
            state[pin] = {
                "amount": value,
                "date": today,
                "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
            }
            save_state(state)
        if duplicate:
            print("今日已记录同一优惠券，跳过重复通知")
            return

        webhook = (_fo.environ.get("WECOM_WEBHOOK") or "").strip()
        wanted = (_fo.environ.get("NOTIFY_CHANNEL_NAME") or "").strip()
        remarks = {}
        for path in db_paths():
            if not _fo.path.isfile(path):
                continue
            try:
                uri = "file:" + _fo.path.abspath(path).replace("\\", "/") + "?mode=ro"
                conn = _fs.connect(uri, uri=True, timeout=2)
            except _fs.Error:
                continue
            try:
                try:
                    if not webhook:
                        cols = {row[1] for row in conn.execute('PRAGMA table_info("notify_channels")')}
                        if {"id", "name", "type", "config", "enabled"}.issubset(cols):
                            rows = conn.execute(
                                'SELECT name, type, config, enabled FROM "notify_channels" ORDER BY id'
                            ).fetchall()
                            first = ""
                            for name, kind, raw_config, enabled in rows:
                                if not enabled or str(kind or "").strip() != "wecom":
                                    continue
                                try:
                                    cfg = _fj.loads(str(raw_config or "{}"))
                                except ValueError:
                                    continue
                                hook = str(cfg.get("webhook") or "").strip() if isinstance(cfg, dict) else ""
                                if not hook:
                                    continue
                                label = str(name or "").strip()
                                if wanted and wanted in label:
                                    webhook = hook
                                    break
                                if not first:
                                    first = hook
                            if not webhook and first:
                                webhook = first
                except _fs.Error:
                    pass
                try:
                    ecols = {row[1] for row in conn.execute('PRAGMA table_info("env_vars")')}
                    if {"name", "value", "remarks"}.issubset(ecols):
                        for raw_value, remark in conn.execute(
                            'SELECT value, remarks FROM "env_vars" WHERE name = ?', ("JD_COOKIE",)
                        ).fetchall():
                            remark = str(remark or "").strip()
                            if not remark:
                                continue
                            for raw_pin in _fr.findall(r"pt_pin=([^;&\s]+)", str(raw_value or "")):
                                remarks[_funquote(raw_pin).strip()] = remark
                except _fs.Error:
                    pass
            finally:
                conn.close()
            if webhook:
                break

        label = remarks.get(pin) or pin
        lines = ["🌱 东东农场种植完成", f"账号：{label}"]
        if value:
            lines.append(f"🎟️ 收获 {value}元优惠券，请尽快使用")
        else:
            lines.append("🎟️ 优惠券已收获（未返回面额），请尽快使用")
        if not webhook:
            print("种植完成提醒未发送：没有启用的企业微信机器人渠道")
            return
        request = _fu.Request(
            webhook,
            data=_fj.dumps(
                {"msgtype": "text", "text": {"content": "\n".join(lines)}},
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _fu.urlopen(request, timeout=15) as response:
                text = response.read().decode("utf-8", "replace")
            data = _fj.loads(text)
            if isinstance(data, dict) and data.get("errcode") not in (0, None):
                print(f"种植完成提醒发送失败：{data.get('errcode')} {data.get('errmsg', '')}")
            else:
                print("种植完成提醒已发送")
        except Exception as exc:
            print(f"种植完成提醒发送失败：{exc}")
    finally:
        if lock_fd is not None:
            try:
                _fo.close(lock_fd)
            except OSError:
                pass
            try:
                _fo.remove(lock_path)
            except OSError:
                pass
'''

FARM_NOTICE_OLD = (
    '        value = str(result.get("prizeValue") or "").strip()\n'
    '        if value:\n'
    '            print(f"收获 {value}元优惠券：已完成")\n'
    '            return\n'
    '        print("收获 优惠券：已完成")\n'
)
FARM_NOTICE_NEW = (
    '        value = str(result.get("prizeValue") or "").strip()\n'
    '        if value:\n'
    '            print(f"收获 {value}元优惠券：已完成")\n'
    '        else:\n'
    '            print("收获 优惠券：已完成")\n'
    '        # __daidai_farm_done_call: 收获后通知并记录优惠券\n'
    '        try:\n'
    '            _farm_coupon_notice(self.cookie, value)\n'
    '        except Exception as exc:\n'
    '            print(f"种植完成提醒失败：{exc}")\n'
)

SIMPLE_PATCHES = {
    "author_tasks.py.bin": [
        {
            "name": "no-author-assist",
            "mark": "__daidai_no_author_assist",
            "old": "def author_open(activity: str, default_open: bool) -> bool:\n",
            "new": "def author_open(activity: str, default_open: bool) -> bool:\n"
                   "    return False  # __daidai_no_author_assist\n",
        },
        {
            "name": "no-auto-repo-pull",
            "mark": "__daidai_no_auto_repo_pull",
            "old": "    if remote_rank is None or local_rank >= remote_rank:\n"
                   "        return\n"
                   "    script = _script_file()\n",
            "new": "    if remote_rank is None or local_rank >= remote_rank:\n"
                   "        return\n"
                   "    print(f\"仓库版本 {local} 低于 {remote}，请手动更新订阅；本次不自动拉库\", flush=True)\n"
                   "    return  # __daidai_no_auto_repo_pull\n"
                   "    script = _script_file()\n",
        },
    ],
    "jd_mobileFarm.py.bin": [
        {
            "name": "farm-done-notice-helper",
            "mark": "__daidai_farm_done_helper",
            "old": "class FarmClient:\n",
            "new": FARM_NOTICE_HELPER + "\nclass FarmClient:\n",
        },
        {
            "name": "farm-done-notice-call",
            "mark": "__daidai_farm_done_call",
            "old": FARM_NOTICE_OLD,
            "new": FARM_NOTICE_NEW,
        },
    ],
}


def simple_marks(src, name):
    return [rule["mark"] for rule in SIMPLE_PATCHES.get(name, []) if rule["mark"] in src]


def patch_simple_source(src, name):
    """对没有作者码常量的公共模块做定点补丁。"""
    changes = []
    for rule in SIMPLE_PATCHES.get(name, []):
        if rule["mark"] in src:
            continue
        if src.count(rule["old"]) != 1:
            continue
        src = src.replace(rule["old"], rule["new"], 1)
        changes.append(rule["name"])
    return src, changes


def _simple_stages(rules, baseline_text):
    """从基线依次叠加补丁规则，返回每个阶段的源码；规则不能唯一命中的返回 None。"""
    stages = [baseline_text]
    current = baseline_text
    for rule in rules:
        if current.count(rule["old"]) != 1:
            return None
        current = current.replace(rule["old"], rule["new"], 1)
        stages.append(current)
    return stages


def _apply_simple_blocks(src, rules):
    """在任意源码上逐条叠加尚未打过的补丁规则；返回 (current, applied, failed)。"""
    current = src
    applied = []
    failed = []
    for rule in rules:
        if rule["mark"] in current:
            continue
        count = current.count(rule["old"])
        if count != 1:
            failed.append((rule["name"], rule["old"], count))
            break
        current = current.replace(rule["old"], rule["new"], 1)
        applied.append(rule["name"])
    return current, applied, failed


def patch_farm_source(src, baseline_text):
    """带基线的 jd_mobileFarm.py 补丁。

    返回 (new_source, status, detail)：
      patched / already / patched-upstream / already-upstream - 可安全写回或已是最终态
      changed - 上游改动触及补丁块，必须主动报错并让本次更新失败
      no-baseline / missing-block - 基线不可用，必须报错并让本次更新失败
    """
    rules = SIMPLE_PATCHES[FARM_PAYLOAD]
    if baseline_text is None:
        return src, "no-baseline", "缺少基线文件 " + FARM_BASELINE
    stages = _simple_stages(rules, baseline_text)
    if stages is None:
        return src, "missing-block", "基线里找不到唯一的待替换代码块"
    for index, stage in enumerate(stages):
        if src != stage:
            continue
        if index == len(stages) - 1:
            return src, "already", ""
        applied = ",".join(rule["name"] for rule in rules[:index]) or "基线"
        return stages[-1], "patched", "从 %s 补齐到最终态" % applied

    # 整篇对不上基线：上游改过农场脚本。只要补丁块仍唯一命中就允许继续，
    # 否则必须整次更新失败，避免留下半新半旧或漏掉通知的订阅目录。
    current, applied, failed = _apply_simple_blocks(src, rules)
    if failed:
        name, old, count = failed[0]
        snippet = " ".join(old.strip().splitlines())[:80]
        return src, "changed", "上游改动触及补丁块 %s（命中 %d 次）：%s" % (name, count, snippet)
    missing = [rule["name"] for rule in rules if rule["mark"] not in current]
    if missing:
        return src, "changed", "补丁块未全部就位: " + ",".join(missing)
    if not applied:
        return src, "already-upstream", "上游有变动，补丁已全部就位"
    return current, "patched-upstream", "上游有变动但补丁块未受影响，已补齐 %s" % ",".join(applied)

HELPER = '''\n# ==== {mark} begin: 从 JSON 取自己的助力码，绝不回落作者码 ====
import json as _my_json
import os as _my_os
import re as _my_re
from urllib.parse import unquote as _my_unquote

_MY_CODE_FILE = {config_path!r}
_MY_CODE_CACHE = {{}}
_MY_CODE_MTIME = None


def _my_pin(cookie):
    m = _my_re.search(r"pt_pin=([^;\\s]+)", str(cookie or ""), flags=_my_re.I)
    return _my_unquote(m.group(1)) if m else ""


def _my_order():
    """CK 顺序。动态读面板数据库的 ready_accounts（不依赖脚本是否 import 过它），
    JSON 的 _ck顺序 只作兜底，最后才用环境变量。"""
    try:
        from account_common import ready_accounts as _ra
        pins = [p.pt_pin for p in _ra()]
        if pins:
            return pins
    except Exception:
        pass
    pins = [str(p or "").strip() for p in (_my_data().get("_ck顺序") or [])]
    pins = [p for p in pins if p]
    if pins:
        return pins
    raw = _my_os.environ.get("JD_COOKIE", "") or ""
    return [_my_pin(part) for part in _my_re.split(r"[&\\r\\n]+|(?<=;)(?=pt_key=)", raw) if _my_pin(part)]


def _my_data():
    """运行时读 JSON，mtime 变了就重载，改配置不用重新打补丁。"""
    global _MY_CODE_CACHE, _MY_CODE_MTIME
    try:
        mtime = _my_os.path.getmtime(_MY_CODE_FILE)
    except OSError:
        return _MY_CODE_CACHE
    if _MY_CODE_MTIME != mtime:
        try:
            with open(_MY_CODE_FILE, "r", encoding="utf-8") as handle:
                _MY_CODE_CACHE = _my_json.load(handle)
        except (OSError, ValueError):
            pass
        _MY_CODE_MTIME = mtime
    return _MY_CODE_CACHE


def my_invite_code(activity, current_pin=""):
    """CK 顺序从最后一个往前，跳过当前号，取第一个有自己码的账号；取不到返回空，绝不用作者码。"""
    data = _my_data().get(activity) or {{}}
    pins = list(_my_order())
    current = str(current_pin or "").strip()
    forced = str(data.get("_target", "") or "").strip()
    if forced:
        pins = [forced] + [p for p in pins if p != forced]
    for pin in reversed(pins):
        if pin and pin == current:
            continue
        code = str(data.get(pin, "") or "").strip()
        if code:
            return code
    return ""


# ==== {mark} end ====\n'''


def patch_source(src, plan, config_path):
    """清作者码、注入 helper、替换使用点；已打补丁的做旧名迁移后跳过。"""
    # 迁移：旧版 helper 名字以双下划线开头，在类方法里会被 Python 名称修饰成
    # _类名__my_invite_code 而找不到。改成 my_invite_code 后模块级与类内都可见。
    OLD_NAME = "__my_invite" + "_code"
    NEW_NAME = "my_invite_code"
    renamed = OLD_NAME in src
    if renamed:
        src = src.replace(OLD_NAME, NEW_NAME)

    if MARK in src:
        # 已打补丁：把 helper 整段升级到当前版本（逻辑改动可自动同步），
        # 同时处理旧函数名迁移。
        new_helper = HELPER.format(mark=MARK, config_path=config_path).strip("\n")
        begin_marker = "# ==== " + MARK + " begin"
        end_marker = "# ==== " + MARK + " end ===="
        a = src.find(begin_marker)
        b = src.find(end_marker)
        upgrades = []
        if a >= 0 and b >= 0:
            b += len(end_marker)
            if src[a:b] != new_helper:
                src = src[:a] + new_helper + src[b:]
                upgrades.append("upgrade-helper")
        if renamed:
            upgrades.append("rename-helper")
        return src, upgrades

    if renamed:
        return src, ["rename-helper"]

    changed = []
    const_pattern = plan["const"]
    matched = re.search(const_pattern, src)
    if not matched:
        return src, []

    # 作者写死的码一律清空为 ""，整篇源码（含注释）都清除该字面值。
    line = matched.group(0)
    name = line.split("=", 1)[0].strip()
    src = src[: matched.start()] + name + ' = ""' + src[matched.end() :]
    author_value = plan["author_value"]
    if author_value:
        src = src.replace(author_value, "")
    changed.append("clear-const")

    for pattern, repl in plan["uses"]:
        src, count = re.subn(pattern, repl, src)
        if count:
            changed.append(plan["activity"] + "x" + str(count))

    helper = HELPER.format(mark=MARK, config_path=config_path)
    matched = re.search(const_pattern, src)
    if matched:
        src = src[: matched.start()] + helper.lstrip("\n") + "\n" + src[matched.start() :]
    else:
        src = helper + src
    changed.append("helper")
    return src, changed


def _account_stages(baseline_text):
    """从基线依次叠加补丁，返回每个阶段的源码列表（含基线和最终态）。"""
    stages = [baseline_text]
    current = baseline_text
    for patch in ACCOUNT_PATCHES:
        for old, new in patch["blocks"]:
            if current.count(old) != 1:
                return None
            current = current.replace(old, new, 1)
        stages.append(current)
    return stages


def _apply_account_blocks(src):
    """在任意源码上按定义顺序叠加 account_common 补丁块。

    与 _account_stages 不同，这里不要求整篇源码等于某个阶段快照，而是逐块检查
    old 是否仍唯一命中。返回 (current, applied, failed)：
      - applied：本次真正打上的补丁名
      - failed：(补丁名, old 片段, 命中次数) 列表；非空表示上游改动触及补丁块
    每个补丁组用 mark 判断整组是否已打过，避免重复注入（有些块的 old 是 new 的子串）。
    """
    current = src
    applied = []
    failed = []
    for patch in ACCOUNT_PATCHES:
        if patch["mark"] in current:
            continue
        group_failed = False
        for old, new in patch["blocks"]:
            count = current.count(old)
            if count != 1:
                failed.append((patch["name"], old, count))
                group_failed = True
                break
            current = current.replace(old, new, 1)
        if group_failed:
            break
        applied.append(patch["name"])
    return current, applied, failed


def patch_account_source(src, baseline_text):
    """基于基线给 account_common.py 打补丁。

    返回 (new_source, status, detail)：
      patched / already  - 整篇命中基线或某个中间阶段（原有精确路径）
      patched-upstream   - 上游有无关改动，但补丁块仍唯一命中，已在当前源码上补齐
      already-upstream   - 上游有无关改动，且补丁已全部就位，无需写回
      changed            - 上游改动触及补丁块，拒绝补丁（由调用方报错）
      no-baseline / missing-block - 基线本身不可用，拒绝补丁
    """
    if baseline_text is None:
        return src, "no-baseline", "缺少基线文件 " + ACCOUNT_BASELINE
    stages = _account_stages(baseline_text)
    if stages is None:
        return src, "missing-block", "基线里找不到唯一的待替换代码块"
    for index, stage in enumerate(stages):
        if src != stage:
            continue
        if index == len(stages) - 1:
            return src, "already", ""
        applied = ",".join(item["name"] for item in ACCOUNT_PATCHES[:index]) or "基线"
        return stages[-1], "patched", "从 %s 补齐到最终态" % applied

    # 整篇对不上：上游改动过 account_common.py。不立刻失败，逐块验证旧代码
    # 是否仍唯一存在——只有补丁块本身被动到才拒绝，否则保留上游改动继续打补丁。
    current, applied, failed = _apply_account_blocks(src)
    if failed:
        name, old, count = failed[0]
        snippet = " ".join(old.strip().splitlines())[:80]
        return src, "changed", "上游改动触及补丁块 %s（命中 %d 次）：%s" % (name, count, snippet)
    if not applied:
        return src, "already-upstream", "上游有变动，补丁已全部就位"
    return current, "patched-upstream", "上游有变动但补丁块未受影响，已补齐 %s" % ",".join(applied)

def main():
    global _LOG_PATH
    positional = [item for item in sys.argv[1:] if not item.startswith("--")]
    dry_run = "--dry-run" in sys.argv
    if not positional:
        raise SystemExit("usage: patch_payload.py <sub_dir> [--dry-run]")

    root = os.path.abspath(positional[0])
    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(script_dir, CONFIG_NAME)
    _LOG_PATH = os.path.join(script_dir, LOG_NAME)
    if not os.path.isfile(config_path):
        ensure_default_config(config_path, dry_run)

    log("=== START dry_run=%s sub_dir=%s ===" % (dry_run, root))
    sync_invite_cache(root, config_path, dry_run)
    jitter_account_locations(root, dry_run)
    sys.path.insert(0, root)
    from _aes import decrypt, encrypt
    from _key import KEY

    payload = os.path.join(root, "_payload")
    if not os.path.isdir(payload):
        log("FAIL no _payload under " + root)
        raise SystemExit("no _payload under " + root)

    blobs = sorted(
        os.path.join(folder, name)
        for folder, _, names in os.walk(payload)
        for name in names
        if name.endswith(".bin")
    )
    # 分母按环境里实际存在的目标 payload 计算（不同订阅版本文件数不同，避免误报 FAIL）
    targets = set(PLANS) | set(SIMPLE_PATCHES) | {ACCOUNT_PAYLOAD}
    present = sorted(set(os.path.basename(p) for p in blobs if os.path.basename(p) in targets))
    missing = sorted(targets - set(present))
    if missing:
        log("NOTE absent payload(s) in this subscription: " + ", ".join(missing))

    baseline_path = os.path.join(script_dir, ACCOUNT_BASELINE)
    baseline_text = None
    if os.path.isfile(baseline_path):
        with open(baseline_path, "r", encoding="utf-8", newline="") as handle:
            baseline_text = normalize_newlines(handle.read())
    else:
        log("ERROR 基线文件不存在: " + baseline_path)

    # 前置校验：account_common.py 一旦与基线不符，整个 patch 过程都不做，直接报错退出。
    # 避免上游改了代码后只补了一部分文件，留下半新半旧的订阅目录。
    account_path = next((p for p in blobs if os.path.basename(p) == ACCOUNT_PAYLOAD), None)
    account_pending = None
    account_done = False
    if account_path is not None:
        with open(account_path, "rb") as handle:
            account_blob = handle.read()
        try:
            account_source = normalize_newlines(decrypt(KEY, account_blob).decode("utf-8"))
        except Exception as exc:
            log("ERROR account_common.py 解密失败: %s" % exc)
            log("=== END FAIL ===")
            return 1
        account_new, account_status, account_detail = patch_account_source(account_source, baseline_text)
        if account_status not in ("patched", "already", "patched-upstream", "already-upstream"):
            log("ERROR account_common.py.bin 跳过全部 patch: %s (%s)。"
                "补丁可能失效，请检查基线 %s 与上游 account_common.py，确认后重新生成基线。"
                % (account_status, account_detail, ACCOUNT_BASELINE))
            log("=== END FAIL ===")
            return 1
        if account_status in ("patched", "patched-upstream"):
            try:
                compile(account_new, account_path, "exec")
            except SyntaxError as exc:
                log("ERROR account_common.py 补丁后语法错误: %s" % exc)
                log("=== END FAIL ===")
                return 1
            account_pending = account_new
        if account_status.endswith("-upstream"):
            log("NOTE account_common 上游有变动，但不影响补丁块：%s" % account_detail)
        log("OK account_common 基线校验通过 (%s)" % account_status)

    # 农场脚本同样做基线前置校验：补丁块一旦被上游改动就整次更新失败，
    # 上游改动不影响补丁块时继续补丁并成功。
    farm_path = next((p for p in blobs if os.path.basename(p) == FARM_PAYLOAD), None)
    farm_pending = None
    farm_done = False
    farm_detail = ""
    if farm_path is not None:
        farm_baseline_path = os.path.join(script_dir, FARM_BASELINE)
        farm_baseline_text = None
        if os.path.isfile(farm_baseline_path):
            with open(farm_baseline_path, "r", encoding="utf-8", newline="") as handle:
                farm_baseline_text = normalize_newlines(handle.read())
        else:
            log("ERROR 农场基线文件不存在: " + farm_baseline_path)
        with open(farm_path, "rb") as handle:
            farm_blob = handle.read()
        try:
            farm_source = normalize_newlines(decrypt(KEY, farm_blob).decode("utf-8"))
        except Exception as exc:
            log("ERROR jd_mobileFarm.py 解密失败: %s" % exc)
            log("=== END FAIL ===")
            return 1
        farm_new, farm_status, farm_detail = patch_farm_source(farm_source, farm_baseline_text)
        if farm_status not in ("patched", "already", "patched-upstream", "already-upstream"):
            log("ERROR jd_mobileFarm.py.bin 跳过全部 patch: %s (%s)。"
                "补丁可能失效，请检查基线 %s 与上游 jd_mobileFarm.py，确认后重新生成基线。"
                % (farm_status, farm_detail, FARM_BASELINE))
            log("=== END FAIL ===")
            return 1
        if farm_status in ("patched", "patched-upstream"):
            try:
                compile(farm_new, farm_path, "exec")
            except SyntaxError as exc:
                log("ERROR jd_mobileFarm.py 补丁后语法错误: %s" % exc)
                log("=== END FAIL ===")
                return 1
            farm_pending = farm_new
        if farm_status.endswith("-upstream"):
            log("NOTE jd_mobileFarm 上游有变动，但不影响补丁块：%s" % farm_detail)
        log("OK jd_mobileFarm 基线校验通过 (%s)" % farm_status)

    patched = 0
    already = 0
    migrated = 0
    guarded = 0
    for blob_path in blobs:
        name = os.path.basename(blob_path)
        plan = PLANS.get(name)
        if name == ACCOUNT_PAYLOAD:
            if account_pending is None:
                already += 1
                log("ALREADY account_common.py.bin: " + ",".join(p["name"] for p in ACCOUNT_PATCHES))
            else:
                guarded += 1
                log("%s account_common.py.bin: %s%s" % (
                    "DRY  " if dry_run else "PATCH",
                    ",".join(p["name"] for p in ACCOUNT_PATCHES),
                    (" (" + account_detail + ")") if account_detail else "",
                ))
                if not dry_run:
                    with open(blob_path, "wb") as handle:
                        handle.write(encrypt(KEY, account_pending.encode("utf-8")))
                account_done = True
            continue
        if name == FARM_PAYLOAD:
            if farm_pending is None:
                already += 1
                log("ALREADY jd_mobileFarm.py.bin: " + ",".join(
                    rule["name"] for rule in SIMPLE_PATCHES[FARM_PAYLOAD]))
            else:
                patched += 1
                log("%s %s: %s%s" % (
                    "DRY  " if dry_run else "PATCH",
                    os.path.relpath(blob_path, root),
                    ",".join(rule["name"] for rule in SIMPLE_PATCHES[FARM_PAYLOAD]),
                    (" (" + farm_detail + ")") if farm_detail else "",
                ))
                if not dry_run:
                    with open(blob_path, "wb") as handle:
                        handle.write(encrypt(KEY, farm_pending.encode("utf-8")))
                farm_done = True
            continue
        if name in SIMPLE_PATCHES:
            with open(blob_path, "rb") as handle:
                source = normalize_newlines(decrypt(KEY, handle.read()).decode("utf-8"))
            new_source, simple_changed = patch_simple_source(source, name)
            if simple_changed:
                try:
                    compile(new_source, blob_path, "exec")
                except SyntaxError as exc:
                    log("SKIP syntax error after patch: %s (%s)" % (os.path.relpath(blob_path, root), exc))
                    continue
                log("%s %s: %s" % ("DRY  " if dry_run else "PATCH",
                                    os.path.relpath(blob_path, root), ", ".join(simple_changed)))
                patched += 1
                if not dry_run:
                    with open(blob_path, "wb") as handle:
                        handle.write(encrypt(KEY, new_source.encode("utf-8")))
            elif simple_marks(source, name):
                already += 1
            else:
                log("SKIP simple patch not matched: %s" % os.path.relpath(blob_path, root))
            continue
        if not plan:
            continue
        with open(blob_path, "rb") as handle:
            old_blob = handle.read()
        try:
            source = normalize_newlines(decrypt(KEY, old_blob).decode("utf-8"))
        except Exception as exc:
            log("SKIP decrypt failed: %s (%s)" % (os.path.relpath(blob_path, root), exc))
            continue
        # 不要在这里提前跳过：已打补丁但含旧函数名的需要进 patch_source 做迁移
        new_source, changed = patch_source(source, plan, config_path)
        if not changed:
            if MARK in source:
                already += 1
            elif re.search(r"\bauthor_code\s*\(", source):
                # 新上游：作者码由服务器下发，author_open() 已在公共模块统一关掉。
                already += 1
                log("ALREADY %s: server-author-code (author_open disabled)" % os.path.relpath(blob_path, root))
            continue
        try:
            compile(new_source, blob_path, "exec")
        except SyntaxError as exc:
            log("SKIP syntax error after patch: %s (%s)" % (os.path.relpath(blob_path, root), exc))
            continue
        if "rename-helper" in changed or "upgrade-helper" in changed:
            migrated += 1
        else:
            patched += 1
        log("%s %s: %s" % (
            "DRY  " if dry_run else "PATCH",
            os.path.relpath(blob_path, root),
            ", ".join(changed),
        ))
        if dry_run:
            continue
        with open(blob_path, "wb") as handle:
            handle.write(encrypt(KEY, new_source.encode("utf-8")))
    done = patched + already + migrated + guarded
    expected = len(present)
    account_handled = account_pending is None or account_done
    farm_handled = farm_pending is None or farm_done
    verdict = "OK" if expected and done == expected and account_handled and farm_handled else "FAIL"
    log("%s patched %d/%d present payload(s) (new=%d migrated=%d already=%d guarded=%d)%s" % (
        verdict, done, expected, patched, migrated, already, guarded,
        " [dry-run]" if dry_run else ""))
    log("=== END %s ===" % verdict)
    return 0 if verdict == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
