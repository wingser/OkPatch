#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
patch_payload.py 端到端测试。

模拟服务器目录结构：
  <tmp>/scripts/  放 jd_patch 子目录（patch_payload.py、配置、baseline/）
  <tmp>/sub/      订阅目录，含 _payload/、_aes.py、_key.py       （对应 "$SUB_DIR"）

覆盖：
  1. dry-run 不写回
  2. 真实 patch 写回且加密可解密
  3. patch 后源码可编译
  4. 作者码彻底清除（常量值为空、全文无作者码）
  5. 使用点被替换为 my_invite_code(...)
  6. 误替换检查：assist_labels 里的 FARM_INVITE_CODE 不能变成带 pin 的调用
  7. helper 运行时取码：CK 最后账号优先 / 自己则往前找 / 无码返回空 / 绝不回落作者码
  8. JSON 热重载（改配置不用重打补丁）
  9. 幂等性（重复 patch 不重复注入）

用法：
  python test_patch.py             # 全部测试，沙箱用完即删
  python test_patch.py --keep      # 保留沙箱目录，打印路径便于人工检查
"""
import ast
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Dict, List, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))          # jd_patch 子目录
PROJECT = os.path.dirname(HERE)                            # 仓库根，含 _payload / _aes / _key
PY = sys.executable
KEEP = "--keep" in sys.argv

# 作者写死的码 -> 活动名，用于"彻底清除"检查
AUTHOR_CODES = {
    "ycXdOaS1kgrIDBRVL8ygeON8g1KRpQqsYQ": "farm",
    "Y9UY7X4B": "fish",
    "k4nwhm7pyobk3lcwbxrdumc7pbo3ri4d2kndxty": "plant",
    "a5d6ba7fe72e4140b61764b8823721a7": "xpjb",
    "U6CCS6_Xt7kyH70MP38d1N71xK13FESr-NYSjrh1zMk": "ttgjd",
}

# 日志里确认的 CK 顺序
CK_PINS = [
    "jd_6e5d04f223c3e",
    "ningnzhang",
    "jd_tZZZCqCMhfgJ",
    "jd_79de7a6bd505f",
    "jd_TzfGFNlIlNqr",
    "jd_7654f7396f6c4",  # 最后一个
]
LAST = CK_PINS[-1]
SECOND = CK_PINS[-2]

PLANS = {
    "task_farm": "farm", "task_fish": "fish", "jd_byzl": "fish",
    "jd_zddd": "plant", "jd_jdtjnc": "farm", "jd_ttgjd": "ttgjd",
    "jd_qqg": "qqg",
}

PASS = 0
FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("[PASS] " + name + ((" - " + detail) if detail else ""))
    else:
        FAIL += 1
        print("[FAIL] " + name + ((" - " + detail) if detail else ""))
    return bool(ok)


def build_sandbox():
    tmp = tempfile.mkdtemp(prefix="jd_patch_test_")
    scripts = os.path.join(tmp, "scripts")
    sub = os.path.join(tmp, "sub")
    os.makedirs(scripts)
    os.makedirs(sub)
    for item in ("patch_payload.py", "patch_invite_codes.json"):
        shutil.copy2(os.path.join(HERE, item), os.path.join(scripts, item))
    shutil.copytree(os.path.join(HERE, "baseline"), os.path.join(scripts, "baseline"))
    shutil.copytree(os.path.join(PROJECT, "_payload"), os.path.join(sub, "_payload"))
    for item in ("_aes.py", "_key.py"):
        shutil.copy2(os.path.join(PROJECT, item), os.path.join(sub, item))
    return tmp, scripts, sub


def run_patch(scripts, sub, extra=()):
    return subprocess.run(
        [PY, os.path.join(scripts, "patch_payload.py"), sub] + list(extra),
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=tmp_root[0],
    )


def present_payloads(sub):
    """按 patch_payload.py 的口径统计当前沙箱里实际存在的目标 payload。"""
    names = set(PLANS) | {"account_common", "author_tasks", "jd_mobileFarm"}
    found = set()
    for folder, _, files in os.walk(os.path.join(sub, "_payload")):
        for name in files:
            if name.endswith(".py.bin") and name[:-7] in names:
                found.add(name[:-7])
    return found


def handled_count(stdout):
    """DRY/PATCH/ALREADY 都是 hook 已处理的 payload，新上游作者码走 ALREADY。"""
    return sum(1 for line in stdout.splitlines()
               if ".py.bin:" in line and ("DRY  " in line or "PATCH " in line or "ALREADY " in line))


def conc_stagger_delay(account_src, command, number, seconds=None, exec_mode="conc"):
    """在隔离命名空间里执行 conc 错峰辅助函数，返回该账号应等待的秒数。"""
    begin = account_src.find("# __daidai_conc_stagger")
    end = account_src.find("def ready_accounts", begin)
    if begin < 0 or end < 0:
        return None
    helper = account_src[begin:end]
    folder = tempfile.mkdtemp(prefix="jd_conc_test_")
    db = os.path.join(folder, "daidai.db")
    conn = sqlite3.connect(db)
    conn.execute("create table tasks (id integer primary key, command text)")
    conn.execute("insert into tasks (id, command) values (1, ?)", (command,))
    conn.commit()
    conn.close()
    snapshot = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(snapshot)
        os.environ["TASK_EXEC_MODE"] = exec_mode
        os.environ["DAIDAI_TASK_ID"] = "1"
        os.environ["DB_PATH"] = db
        os.environ["TASK_ACCOUNT_NUMBER"] = str(number)
        if seconds is None:
            os.environ.pop("JD_CONC_STAGGER_SECONDS", None)
        else:
            os.environ["JD_CONC_STAGGER_SECONDS"] = str(seconds)
        namespace = {
            "os": os,
            "re": re,
            "List": List,
            "_daidai_db_candidates": lambda: [db],
            "_sqlite_readonly": lambda path: sqlite3.connect(path),
        }
        exec(compile(helper, "<conc-stagger>", "exec"), namespace)
        return namespace["_conc_stagger_delay"]()
    finally:
        os.environ.clear()
        os.environ.update(snapshot)
        shutil.rmtree(folder, ignore_errors=True)


def entry_fanout_result(account_src, env, cookies, script="jd_jrby.py"):
    """在隔离命名空间里跑入口 fanout，用假进程验证行为，不真的启动子进程。"""
    begin = account_src.find("# __daidai_conc_entry_fanout")
    end = account_src.find("def ready_accounts", begin)
    if begin < 0 or end < 0:
        return None
    helper = account_src[begin:end]
    printed = []
    spawns = []
    sleeps = []

    def fake_print(*args, **kwargs):
        printed.append(" ".join(str(item) for item in args))

    class FakeStream:
        def __init__(self, row):
            self.rows = ["child %d output\\n" % row]
        def readline(self):
            return self.rows.pop(0) if self.rows else ""
        def close(self):
            self.rows = []

    class FakeProc:
        def __init__(self, row):
            self.pid = 1000 + row
            self.stdout = FakeStream(row)
            self.returncode = None
        def poll(self):
            return self.returncode
        def wait(self):
            self.returncode = 0
            return 0

    def fake_popen(args, **kwargs):
        row = len(spawns) + 1
        spawns.append({"args": list(args), "env": dict(kwargs.get("env") or {}), "kwargs": kwargs})
        return FakeProc(row)

    class FakeThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args
        def start(self):
            self.target(*self.args)

    class FakeSignal:
        SIGTERM = 15
        SIGINT = 2
        @staticmethod
        def signal(signum, handler):
            return None

    class FakeAtexit:
        @staticmethod
        def register(handler):
            return None

    class FakeTime:
        @staticmethod
        def sleep(seconds):
            sleeps.append(seconds)

    class FakeSubprocess:
        PIPE = "PIPE"
        STDOUT = "STDOUT"
        DEVNULL = "DEVNULL"
        Popen = staticmethod(fake_popen)
        @staticmethod
        def run(*args, **kwargs):
            return None

    snapshot = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(snapshot)
        os.environ["JD_COOKIE"] = "&".join(cookies)
        os.environ["JD_CONC_ALL"] = "1"
        os.environ["JD_CONC_EXCLUDE"] = ""
        os.environ["JD_CONC_STAGGER_SECONDS"] = "0"
        for key, value in env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        namespace = {
            "os": os,
            "re": re,
            "sys": type("S", (), {"argv": [script], "executable": "PY"}),
            "subprocess": FakeSubprocess,
            "threading": type("T", (), {"Thread": FakeThread}),
            "time": FakeTime,
            "atexit": FakeAtexit,
            "signal": FakeSignal,
            "print": fake_print,
            "_panel_cookie_values": lambda raw: [raw],
            "_cookie_pieces": lambda raw: list(cookies),
        }
        exec(compile(helper, "<conc-entry-fanout>", "exec"), namespace)
        exit_code = None
        try:
            namespace["_conc_entry_fanout"]()
        except SystemExit as exc:
            exit_code = exc.code
        return {
            "spawns": spawns,
            "sleeps": sleeps,
            "printed": printed,
            "exit_code": exit_code,
        }
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


def decrypt_blob(sub, name):
    sys.path.insert(0, sub)
    for mod in ("_aes", "_key"):
        sys.modules.pop(mod, None)
    from _aes import decrypt
    from _key import KEY
    path = os.path.join(sub, "_payload", name + ".py.bin")
    if not os.path.isfile(path):
        path = os.path.join(sub, "_payload", "outdate", name + ".py.bin")
    with open(path, "rb") as handle:
        return decrypt(KEY, handle.read()).decode("utf-8")


def write_blob(sub, name, src):
    """把明文源码加密写回订阅 payload，模拟上游发布新版本。"""
    sys.path.insert(0, sub)
    for mod in ("_aes", "_key"):
        sys.modules.pop(mod, None)
    from _aes import encrypt
    from _key import KEY
    path = os.path.join(sub, "_payload", name + ".py.bin")
    if not os.path.isfile(path):
        path = os.path.join(sub, "_payload", "outdate", name + ".py.bin")
    with open(path, "wb") as handle:
        handle.write(encrypt(KEY, src.encode("utf-8")))


def extract_helper(src):
    a = src.find("# ==== __my_invite_helper begin")
    b = src.find("# ==== __my_invite_helper end ====")
    if a < 0 or b < 0:
        return None
    return src[a:b + len("# ==== __my_invite_helper end ====")]


def make_helper_ns(helper, pins):
    os.environ["JD_COOKIE"] = "&".join(
        "pt_key=k%d;pt_pin=%s;" % (i, p) for i, p in enumerate(pins)
    )
    ns = {"__name__": "test_helper"}
    exec(compile(helper, "<helper>", "exec"), ns)
    return ns


def main():
    global tmp_root
    tmp, scripts, sub = build_sandbox()
    tmp_root = [tmp]
    cfg_path = os.path.join(scripts, "patch_invite_codes.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))

    print("沙箱: " + tmp)
    print("=" * 60)

    # --- 1. dry-run ---
    r = run_patch(scripts, sub, ("--dry-run",))
    check("1a dry-run 退出码 0", r.returncode == 0, r.stderr.strip()[:120])
    expected = len(present_payloads(sub))
    check("1b dry-run 命中全部 payload（含 account_common）",
          handled_count(r.stdout) == expected,
          "实际 %d / 期望 %d" % (handled_count(r.stdout), expected))
    # dry-run 不能写回：公共模块的作者助力开关仍应打开着
    src0 = decrypt_blob(sub, "author_tasks")
    check("1c dry-run 未写回（author_open 仍是原样）", "__daidai_no_author_assist" not in src0)
    print()

    # --- 2. 真实 patch ---
    r = run_patch(scripts, sub)
    check("2a patch 退出码 0", r.returncode == 0, r.stderr.strip()[:120])
    # 命中计数：DRY/PATCH 是本次改到的，ALREADY 是新上游服务器下发作者码的脚本
    check("2b patch 命中全部 payload（含 account_common）",
          handled_count(r.stdout) == expected,
          "实际 %d / 期望 %d" % (handled_count(r.stdout), expected))
    check("2c 作者码来源已处理（服务器下发已关闭）",
          r.stdout.count("server-author-code") >= 1)
    ok_line = "OK patched %d/%d present payload(s)" % (expected, expected)
    check("2d stdout 有 OK 结论",
          ok_line in r.stdout and "=== END OK ===" in r.stdout,
          r.stdout.strip()[-120:])
    log_path = os.path.join(scripts, "patch_payload.log")
    log_text = open(log_path, encoding="utf-8").read() if os.path.exists(log_path) else ""
    check("2e 日志文件生成且含 OK 结论",
          ok_line in log_text and "=== START" in log_text and "=== END OK ===" in log_text)

    # --- 2f. account_common 基线补丁 ---
    account_src = decrypt_blob(sub, "account_common")
    check("2f account_common 语法可编译", bool(compile(account_src, "account_common", "exec") or True))
    check("2g account_common 已注入并发修复", "__daidai_ready_accounts_env_first" in account_src
          and 'env_raw = (os.environ.get("JD_COOKIE") or "").strip()' in account_src)
    check("2h account_common 不再优先读库", "values = _ql_cookie_values()" in account_src
          and account_src.count("values = _ql_cookie_values()") == 1)
    check("2i 上游原生企微渠道已启用", '"pushplus", "bark", "wecom", "wecom_app"' in account_src)
    check("2j 未再注入 wecom 补丁（渠道改名为 admin@wecom）",
          "__daidai_wecom_robot_notify" not in account_src)
    check("2k 面板指定账号判定保留（conc 支持）", "_panel_designated_jd_cookie" in account_src)
    check("2l 保留 JD_ONLY_PINS 筛选",
          "def _selected_pins()" in account_src
          and "profiles = _apply_pin_limit(profiles)" in account_src)
    check("2m 保留 start_author 参数",
          "def ready_accounts(raw: Optional[str] = None, *, start_author: bool = True)" in account_src
          and "if profiles and start_author:" in account_src)
    check("2n conc 错峰补丁已注入", "__daidai_conc_stagger" in account_src
          and "JD_CONC_STAGGER_SECONDS" in account_src)
    conc_command = r"task addasx233_JDOOOK\jd_jrdl.py conc JD_COOKIE 4-5"
    check("2o conc 4-5 #4 默认 0 秒", conc_stagger_delay(account_src, conc_command, 4) == 0.0)
    check("2p conc 4-5 #5 默认 15 秒", conc_stagger_delay(account_src, conc_command, 5) == 15.0)
    check("2q conc 间隔可配置", conc_stagger_delay(account_src, conc_command, 5, seconds=30) == 30.0)
    check("2r conc 0 秒关闭", conc_stagger_delay(account_src, conc_command, 5, seconds=0) == 0.0)
    list_command = r"task addasx233_JDOOOK\jd_jrby.py conc JD_COOKIE 1,2,4,5"
    check("2s conc 显式列表按顺序错峰", conc_stagger_delay(account_src, list_command, 5) == 45.0)
    check("2t 非法间隔回退 15 秒",
          conc_stagger_delay(account_src, conc_command, 5, seconds="bad") == 15.0)
    check("2u 非 conc 任务不延迟",
          conc_stagger_delay(account_src, conc_command, 5, exec_mode="normal") == 0.0)
    all_command = r"task addasx233_JDOOOK\jd_jrby.py conc JD_COOKIE"
    check("2v conc 无序号 #1 默认 0 秒", conc_stagger_delay(account_src, all_command, 1) == 0.0)
    check("2w conc 无序号 #5 默认 60 秒", conc_stagger_delay(account_src, all_command, 5) == 60.0)
    check("2x conc 无序号可配置间隔",
          conc_stagger_delay(account_src, all_command, 3, seconds=10) == 20.0)
    check("2y fanout 补丁已注入", "__daidai_conc_entry_fanout" in account_src
          and "_conc_entry_fanout()" in account_src)
    fanout_begin = account_src.find("# __daidai_conc_entry_fanout")
    fanout_helper = account_src[fanout_begin:account_src.find("def ready_accounts", fanout_begin)]
    check("2y2 fanout 按面板单 & 拼接拆分账号",
          "_cookie_pieces(raw)" in fanout_helper and "_panel_cookie_values(raw)" not in fanout_helper)
    author_src = decrypt_blob(sub, "author_tasks")
    check("2y3 author_tasks 作者助力已关闭",
          "__daidai_no_author_assist" in author_src
          and "return False  # __daidai_no_author_assist" in author_src)
    ensure_begin = author_src.find("def ensure_repo(")
    ensure_end = author_src.find("def start_in_thread(", ensure_begin)
    ensure_body = author_src[ensure_begin:ensure_end]
    check("2y4 自动拉库改为仅提示",
          "__daidai_no_auto_repo_pull" in ensure_body
          and "请手动更新订阅；本次不自动拉库" in ensure_body
          and "_run_panel_pull(script)" not in ensure_body.split("__daidai_no_auto_repo_pull")[0])
    check("2y5 作者服务器地址已置空（关闭全部上报）",
          'AUTHOR_TASK_URL = ""  # __daidai_no_author_report' in author_src
          and "http://121.40.210.90:8787/api/task" not in author_src
          and "__daidai_no_author_report" in author_src)
    fan_cookies = ["pt_key=k1;pt_pin=p1;", "pt_key=k2;pt_pin=p2;", "pt_key=k3;pt_pin=p3;"]
    fan = entry_fanout_result(account_src, {}, fan_cookies)
    check("2z fanout 默认启动全部账号",
          fan is not None and len(fan["spawns"]) == 3 and fan["exit_code"] == 0)
    check("2aa fanout 子进程环境变量正确",
          fan is not None and all(
              fan["spawns"][i]["env"]["TASK_ACCOUNT_NUMBER"] == str(i + 1)
              and fan["spawns"][i]["env"]["TASK_ENV_NAME"] == "JD_COOKIE"
              and fan["spawns"][i]["env"]["JD_CONC_CHILD"] == "1"
              and fan["spawns"][i]["env"]["JD_CONC_STAGGER_SECONDS"] == "0"
              and fan["spawns"][i]["kwargs"]["stderr"] == "STDOUT"
              for i in range(3)))
    check("2bb fanout 日志带账号前缀",
          any("[JD_COOKIE#1] 开始执行" in line for line in fan["printed"]))
    check("2cc JD_CONC_ALL=0 不 fanout",
          entry_fanout_result(account_src, {"JD_CONC_ALL": "0"}, fan_cookies)["spawns"] == [])
    check("2dd JD_CONC_EXCLUDE 命中不 fanout",
          entry_fanout_result(account_src, {"JD_CONC_EXCLUDE": "jd_jrby"}, fan_cookies)["spawns"] == [])
    check("2dd2 JD_CONC_EXCLUDE 未命中仍 fanout",
          len(entry_fanout_result(account_src, {"JD_CONC_EXCLUDE": "jd_jrdl"}, fan_cookies)["spawns"]) == 3)
    check("2ee 框架 conc 不重复 fanout",
          entry_fanout_result(account_src, {"TASK_EXEC_MODE": "conc"}, fan_cookies)["spawns"] == [])
    check("2ff 子进程标记不递归",
          entry_fanout_result(account_src, {"JD_CONC_CHILD": "1"}, fan_cookies)["spawns"] == [])
    check("2gg 单账号不 fanout",
          entry_fanout_result(account_src, {}, fan_cookies[:1])["spawns"] == [])
    check("2hh fanout 间隔按配置等待",
          entry_fanout_result(account_src, {"JD_CONC_STAGGER_SECONDS": "15"}, fan_cookies)["sleeps"] == [15.0, 15.0])

    # --- 3~6. 逐个 payload 检查 ---
    decrypted = {}
    for name, activity in PLANS.items():
        src = decrypt_blob(sub, name)
        decrypted[name] = src
        try:
            compile(src, name, "exec")
            compiled = True
        except SyntaxError:
            compiled = False
        authors_left = [code for code in AUTHOR_CODES if code in src]
        helper = extract_helper(src)
        server_mode = bool(re.search(r"\bauthor_code\s*\(", src))
        check("3 %s 语法可编译" % name, compiled)
        check("4 %s 作者码清零" % name, not authors_left, str(authors_left))
        check("5 %s 已处理作者码（helper 或服务器下发已关闭）" % name,
              (helper is not None and "my_invite_code(" in src) or server_mode)

    # 6. 误替换检查：assist_labels 里的 FARM_INVITE_CODE 不能变成带 pin 的调用
    farm = decrypted["task_farm"]
    bad = 'my_invite_code("farm", pin)\n            labels[code]' in farm or \
          'if code == my_invite_code("farm", pin)' in farm
    check("6 assist_labels 未被误替换（否则 NameError）", not bad)

    # --- 7. helper 运行时逻辑 ---
    # 直接用通用 helper 模板验证取码规则，不依赖任何具体脚本（outdate 已不再打补丁）。
    sys.path.insert(0, HERE)
    import patch_payload as pp_helper
    helper = pp_helper.HELPER.format(mark=pp_helper.MARK, config_path=cfg_path).strip("\n")
    ns = make_helper_ns(helper, CK_PINS)
    f = ns["my_invite_code"]

    def code_of(activity, pin):
        return f(activity, pin)

    # CK 最后账号不是当前运行账号 -> 取最后账号的码
    expect = cfg["farm"][LAST]
    got = code_of("farm", SECOND)
    check("7a farm: 非最后账号运行 -> 取最后账号码", got == expect, "%s == %s" % (got, expect))

    # CK 最后账号自己运行 -> 往前找到倒数第二个
    expect = cfg["farm"][SECOND]
    got = code_of("farm", LAST)
    check("7b farm: 最后账号自己运行 -> 倒数第二个码", got == expect, "%s == %s" % (got, expect))

    # 倒数第二个自己运行 -> 取最后账号（因为最后不是自己）
    expect = cfg["farm"][LAST]
    got = code_of("farm", SECOND)
    check("7c farm: 倒数第二自己运行 -> 最后账号码", got == expect)

    # 最后账号无码的活动（jdg 桶仅用于验证 helper 规则，脚本已废弃不再打补丁）
    got_back = code_of("jdg", LAST)
    back_has = any(got_back == v for k, v in cfg["jdg"].items() if k != LAST)
    check("7d 最后账号无码时往前找有码的（模板规则）", bool(got_back) and back_has, got_back)

    # 种豆得豆无码 -> 空
    check("7e plant: 无码 -> 空字符串", code_of("plant", SECOND) == "")

    # 绝不回落作者码：遍历所有活动 x 所有账号
    violated = []
    for activity in ("farm", "fish", "jdg", "xpjb", "plant", "flu", "ttgjd"):
        for pin in CK_PINS + ["", "unknown"]:
            v = code_of(activity, pin)
            for author in AUTHOR_CODES:
                if author and v == author:
                    violated.append((activity, pin))
    check("7f 任何情况都不返回作者码", not violated, str(violated[:5]))

    # --- 8. JSON 热重载 ---
    data = json.load(open(cfg_path, encoding="utf-8"))
    fake = "TESTCODE_after_edit_123"
    data["farm"][SECOND] = fake
    with open(cfg_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    mtime = os.path.getmtime(cfg_path) + 5
    os.utime(cfg_path, (mtime, mtime))
    got = code_of("farm", LAST)  # 最后账号自己 -> 倒数第二 -> 应读到新值
    check("8 JSON 热重载（改配置不用重打补丁）", got == fake, "%s == %s" % (got, fake))
    # 还原配置，避免影响后续（虽然沙箱会删）
    shutil.copy2(os.path.join(HERE, "patch_invite_codes.json"), cfg_path)

    # --- 9. 幂等性 ---
    r2 = run_patch(scripts, sub)
    check("9a 重复 patch 退出码 0", r2.returncode == 0)
    check("9b 重复 patch 不再注入（new=0 migrated=0）",
          "OK patched %d/%d present payload(s)" % (expected, expected) in r2.stdout
          and "new=0 migrated=0" in r2.stdout,
          r2.stdout.strip()[-120:])

    # --- 10. 旧版 helper 名迁移（类方法里的 __xxx 会被名称修饰导致 NameError）---
    sys.path.insert(0, HERE)
    import patch_payload as pp
    old_src = 'class FishClient:\n    def help(self):\n        return __my_invite_code("fish", "pin")\n'
    migrated, ch = pp.patch_source(old_src, pp.PLANS["task_fish.py.bin"], cfg_path)
    check("10a 旧名 __my_invite_code 被迁移", "rename-helper" in ch and "__my_invite_code" not in migrated)
    check("10b 迁移后为 my_invite_code", "my_invite_code(" in migrated)
    try:
        compile(migrated, "m", "exec")
        compiled = True
    except SyntaxError:
        compiled = False
    check("10c 迁移后语法可编译", compiled)

    # --- 11. CK 顺序动态读取：helper 自己 import ready_accounts ---
    import types
    fake_ac = types.ModuleType("account_common")
    dynamic_pins = ["pinA", "pinB", "pinC"] + CK_PINS[-1:]
    fake_ac.ready_accounts = lambda: [types.SimpleNamespace(pt_pin=p) for p in dynamic_pins]
    old_ac = sys.modules.get("account_common")
    sys.modules["account_common"] = fake_ac
    try:
        ns2 = make_helper_ns(helper, CK_PINS)
        order = ns2["_my_order"]()
        check("11a 动态读 ready_accounts 的 CK 顺序",
              order == dynamic_pins, "%s == %s" % (order, dynamic_pins))
        # 当前账号是第一个 -> 应取动态顺序最后一个的码
        code = ns2["my_invite_code"]("farm", dynamic_pins[0])
        check("11b 动态顺序下账号1取最后账号码",
              code == cfg["farm"][dynamic_pins[-1]], code)
    finally:
        if old_ac is None:
            sys.modules.pop("account_common", None)
        else:
            sys.modules["account_common"] = old_ac

    # --- 12. cache 自动同步邀请码 ---
    cache_dir = os.path.join(sub, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    new_code = "NEW_FARM_CODE_123"
    manual_key = "manual_added_pin"
    manual_code = "MANUAL_CODE_999"
    json.dump({LAST: new_code, "new_pin_x": "CODEX"},
              open(os.path.join(cache_dir, "farm_invite.json"), "w", encoding="utf-8"))
    # 手动加一项，验证不被删除
    cfg_now = json.load(open(cfg_path, encoding="utf-8"))
    cfg_now["farm"][manual_key] = manual_code
    json.dump(cfg_now, open(cfg_path, "w", encoding="utf-8"), ensure_ascii=False)

    r3 = run_patch(scripts, sub, ("--dry-run",))
    cfg_after_dry = json.load(open(cfg_path, encoding="utf-8"))
    check("12a dry-run 不写 JSON", cfg_after_dry["farm"].get(LAST) != new_code)
    check("12b dry-run 报告 cache 变更", "DRY   cache sync farm/" in r3.stdout, r3.stdout[-120:])

    r4 = run_patch(scripts, sub)
    cfg_after = json.load(open(cfg_path, encoding="utf-8"))
    check("12c 变化的码已更新", cfg_after["farm"].get(LAST) == new_code)
    check("12d 新增的 pin 已加入", cfg_after["farm"].get("new_pin_x") == "CODEX")
    check("12e 手动加的码未被删除", cfg_after["farm"].get(manual_key) == manual_code)
    check("12f 日志记录 cache sync", "cache sync" in r4.stdout)

    # --- 13. 上游改动触及补丁块 -> 拒绝补丁并报错 ---
    tmp2, scripts2, sub2 = build_sandbox()
    tmp_root[0] = tmp2
    # 改动 ready-accounts-env-first 依赖的 old 行，让补丁块不再唯一命中
    acct13 = decrypt_blob(sub2, "account_common")
    acct13 = acct13.replace("        if _panel_designated_jd_cookie():\n",
                            "        if False and _panel_designated_jd_cookie():\n", 1)
    write_blob(sub2, "account_common", acct13)
    r5 = run_patch(scripts2, sub2)
    check("13a 补丁块被改动后退出码非 0", r5.returncode != 0, "实际 %d" % r5.returncode)
    check("13b 补丁块被改动后明确报错并跳过全部 patch",
          "account_common.py.bin 跳过全部 patch" in r5.stdout
          and "changed" in r5.stdout
          and "补丁块" in r5.stdout, r5.stdout[-300:])
    check("13c 补丁块被改动后未写回 account_common",
          "__daidai_ready_accounts_env_first" not in decrypt_blob(sub2, "account_common"))
    shutil.rmtree(tmp2, ignore_errors=True)

    # --- 14. 基线缺失 -> 拒绝补丁并报错 ---
    tmp3, scripts3, sub3 = build_sandbox()
    tmp_root[0] = tmp3
    os.remove(os.path.join(scripts3, "baseline", "account_common.py"))
    r6 = run_patch(scripts3, sub3)
    check("14a 基线缺失退出码非 0", r6.returncode != 0, "实际 %d" % r6.returncode)
    check("14b 基线缺失明确报错并跳过全部 patch",
          "no-baseline" in r6.stdout and "跳过全部 patch" in r6.stdout,
          r6.stdout[-300:])
    shutil.rmtree(tmp3, ignore_errors=True)

    # --- 15. 旧版只有 env-first 的文件 -> 自动补齐其余 conc 补丁 ---
    tmp4, scripts4, sub4 = build_sandbox()
    tmp_root[0] = tmp4
    sys.path.insert(0, scripts4)
    import patch_payload as pp2
    if "patch_payload" in sys.modules:
        del sys.modules["patch_payload"]
    with open(os.path.join(scripts4, "baseline", "account_common.py"), encoding="utf-8", newline="") as fh:
        base4 = fh.read()
    first_stage = pp2._account_stages(base4)[1]
    sys.path.insert(0, sub4)
    from _aes import encrypt as enc4
    from _key import KEY as KEY4
    with open(os.path.join(sub4, "_payload", "account_common.py.bin"), "wb") as fh:
        fh.write(enc4(KEY4, first_stage.encode("utf-8")))
    r7 = run_patch(scripts4, sub4)
    check("15a 旧补丁文件补齐退出码 0", r7.returncode == 0, r7.stderr.strip()[:120])
    upgraded = decrypt_blob(sub4, "account_common")
    check("15b 补齐含 conc 错峰与入口 fanout",
          "__daidai_conc_stagger" in upgraded and "__daidai_conc_entry_fanout" in upgraded)
    check("15c 补齐后幂等", "__daidai_conc_entry_fanout_cookie_split" in upgraded
          and "__daidai_ready_accounts_env_first" in upgraded)
    shutil.rmtree(tmp4, ignore_errors=True)
    tmp_root[0] = tmp

    # --- 16. 新部署缺少 patch_invite_codes.json -> 自动生成默认配置 ---
    tmp5, scripts5, sub5 = build_sandbox()
    tmp_root[0] = tmp5
    cfg5 = os.path.join(scripts5, "patch_invite_codes.json")
    if os.path.isfile(cfg5):
        os.remove(cfg5)
    r8 = run_patch(scripts5, sub5)
    check("16a 缺失配置时 patch 成功", r8.returncode == 0, r8.stderr.strip()[:120])
    check("16b 自动创建默认配置", os.path.isfile(cfg5) and "CREATE 默认配置" in r8.stdout)
    try:
        default_cfg = json.load(open(cfg5, encoding="utf-8"))
    except (OSError, ValueError):
        default_cfg = {}
    check("16c 默认配置含各活动空桶",
          isinstance(default_cfg, dict)
          and all(isinstance(default_cfg.get(key), dict)
                  for key in ("farm", "fish", "qqg", "xpjb", "ttgjd", "plant", "flu")))
    shutil.rmtree(tmp5, ignore_errors=True)
    tmp_root[0] = tmp

    # --- 17. Windows 检出 CRLF 基线时仍能正常打补丁 ---
    tmp6, scripts6, sub6 = build_sandbox()
    tmp_root[0] = tmp6
    baseline6 = os.path.join(scripts6, "baseline", "account_common.py")
    with open(baseline6, "rb") as fh:
        raw6 = fh.read()
    with open(baseline6, "wb") as fh:
        fh.write(raw6.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    r9 = run_patch(scripts6, sub6)
    check("17a CRLF 基线时 patch 成功", r9.returncode == 0, r9.stderr.strip()[:120])
    check("17b CRLF 基线仍能注入并发修复",
          "__daidai_ready_accounts_env_first" in decrypt_blob(sub6, "account_common"))
    shutil.rmtree(tmp6, ignore_errors=True)
    tmp_root[0] = tmp

    # --- 18. 上游无关改动 -> 仅提示并继续打补丁，保留上游改动 ---
    tmp7, scripts7, sub7 = build_sandbox()
    tmp_root[0] = tmp7
    acct18 = decrypt_blob(sub7, "account_common")
    # 模拟一个不在补丁块内的上游改动（注释），基线里本来没有这行
    acct18 = acct18.replace("# build / clientVersion 在 UA 里都有", "# upstream harmless comment\n# build / clientVersion 在 UA 里都有", 1)
    write_blob(sub7, "account_common", acct18)
    r10 = run_patch(scripts7, sub7)
    out18 = decrypt_blob(sub7, "account_common")
    check("18a 无关改动时退出码 0", r10.returncode == 0, r10.stderr.strip()[:120])
    check("18b 保留上游无关改动", "# upstream harmless comment" in out18)
    check("18c 仍打上全部补丁",
          "__daidai_ready_accounts_env_first" in out18
          and "__daidai_conc_stagger" in out18
          and "__daidai_conc_entry_fanout_cookie_split" in out18)
    check("18d 日志仅提示不影响补丁",
          "NOTE account_common 上游有变动，但不影响补丁块" in r10.stdout,
          r10.stdout[-300:])
    # 幂等：再跑一次应识别为 already-upstream
    r11 = run_patch(scripts7, sub7)
    check("18e 再次运行幂等（already-upstream）", r11.returncode == 0
          and "already-upstream" in r11.stdout, r11.stdout[-200:])
    shutil.rmtree(tmp7, ignore_errors=True)
    tmp_root[0] = tmp

    # --- 19. 一键脚本：本地 cache 最近3天收益排序、SKIP_NAMES、conc 参数保留 ---
    onekey = open(os.path.join(HERE, "jd_yjwc.py"), encoding="utf-8").read()
    tree19 = ast.parse(onekey)
    literals19 = {}
    funcs19 = {}
    for node in tree19.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "SKIP_NAMES" for t in node.targets):
            literals19[node.targets[0].id] = ast.literal_eval(node.value)
        elif isinstance(node, ast.FunctionDef) and node.name in ("sort_runnable", "task_bean_totals"):
            funcs19[node.name] = node
    skip19 = literals19.get("SKIP_NAMES", ())
    check("19a 一键脚本不再用作者固定任务表，改为本地 cache 近3天京豆统计排序",
          "TASK_ORDER" not in onekey
          and "def task_bean_totals(" in onekey and "def sort_runnable(" in onekey
          and "earnings_dates()" in onekey and "load_all_earnings()" in onekey)
    check("19b 作者 SKIP_NAMES 已同步",
          len(skip19) == 9 and "小说赚钱" in skip19 and "刷视频" in skip19 and "wskey转换" in skip19)
    ns19 = {
        "Dict": Dict, "List": List, "Sequence": Sequence, "Tuple": Tuple,
        "_as_int": lambda v: int(v or 0),
        "earnings_dates": lambda: ["20261229", "20261230", "20261231"],
        "load_all_earnings": lambda: [
            {"pin": "a", "days": {
                "20261228": {"旧任务": {"beans": 99}},
                "20261229": {"高豆": {"beans": 10}, "零豆": {"beans": 0}},
                "20261230": {"高豆": {"beans": 5}, "低豆": {"beans": 3}},
            }},
            {"pin": "b", "days": {
                "20261231": {"高豆": {"beans": 2}, "低豆": {"beans": 4}},
            }},
        ],
    }
    exec(compile(ast.Module(body=[funcs19["task_bean_totals"], funcs19["sort_runnable"]], type_ignores=[]),
                 "<jd_yjwc>", "exec"), ns19)
    totals19 = ns19["task_bean_totals"]()
    check("19c task_bean_totals 汇总全部账号最近三天京豆并忽略非最近日期",
          totals19 == {"高豆": 17, "零豆": 0, "低豆": 7})
    ordered19 = ns19["sort_runnable"]([
        ("a.py", "未知任务"), ("b.py", "零豆"), ("c.py", "低豆"), ("d.py", "高豆"),
    ], totals19)
    check("19d 按最近三天京豆总额排序：多的在前，0/少的在后，cache 未出现的排最后",
          [n for _, n in ordered19] == ["高豆", "低豆", "零豆", "未知任务"])
    check("19e 已移除旧有豆标签排序", "panel_has_beans" not in onekey and "panel_order" not in onekey)
    check("19f conc 参数全部保留",
          all(k in onekey for k in ("JD_CONC_STAGGER_SECONDS", "JD_CONC_EXCLUDE", "JD_CONC_ALL", "JD_RUN_DISABLED"))
          and "def _conc_enabled()" in onekey and "def _conc_excluded(" in onekey)
    check("19g 版本号同步 20261230", "版本：20261230" in onekey)
    check("19h 补齐上游排行榜投票完成、今日收入、子脚本提示过滤逻辑",
          all(k in onekey for k in (
              "def rank_vote_done(", "def today_income(",
              "def _show_child_line(", "RANK_VOTE_DONE", "CHILD_SETUP",
              "today_income(pins)")))
    check("19i 保留每个任务前重读 CK，不引入失效后不再执行的逻辑",
          "_fresh_cookie_for(pin)" in onekey
          and "每次给账号拉起子进程前" in onekey
          and all(k not in onekey for k in (
              "expired_pins", "pin_logged_in", "cookie_expired_in",
              "disable_expired_account", "后面的任务不再跑")))
    check("19j 任务启动日志带第几个/共几个任务进度",
          "total_tasks = len(runnable)" in onekey
          and "enumerate(runnable, 1)" in onekey
          and "第 {task_index}/{total_tasks} 个" in onekey
          and "[{task_index}/{total_tasks}] {name}：开始执行" in onekey)

    print("=" * 60)
    print("结果: PASS=%d FAIL=%d" % (PASS, FAIL))
    if KEEP:
        print("沙箱保留: " + tmp)
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        print("沙箱已清理")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
