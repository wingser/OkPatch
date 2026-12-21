# -*- coding: utf-8 -*-
'''
new Env('东东农场');
46 7，11，17，22 * * * jd_mobileFarm.py
版本：20261209
'''
"""
东东农场脚本。

数据来自 Fiddler 抓包 东东农场.har（2026-10-28）。
只覆盖这次日志里实际做完的接口：

1. 农场首页   farm_home            appid=signed_wh5           h5st appId=c57f6  client=apple
2. 任务列表   apTaskList           appid=activities_platform  抓包里 h5st 固定为 null
3. 领取浏览   apStartTaskTime      appid=activity_platform_se h5st appId=acb1e
4. 完成浏览   apDoLimitTimeTask    appid=activities_platform  h5st appId=ebecc
5. 领取水滴   apTaskDrawAward      appid=activities_platform  h5st appId=f0f3f
6. 快速浇水   farm_water           appid=signed_wh5           h5st appId=28981  client=apple
7. 浇水弹窗   water_pop_window     appid=signed_farm_wh5      h5st appId=28981  client=apple
8. 助力水滴   farm_assist_init_info      appid=signed_wh5       不签 h5st     client=apple
9. 领取助力   farm_assist_receive_award  appid=signed_wh5       h5st appId=c4332  client=apple
10. 农场签到  weGameHome                 appid=wegame-hub       h5st appId=101aa  client=apple
11. 领取礼包  weGameLottery              appid=wegame-hub       h5st appId=730a6  client=apple
12. 签到页    dongDongFarmSignHome       appid=activities_platform h5st appId=deba1 client=ios
13. 签到领水  dongDongFarmSignIn         appid=activities_platform h5st appId=65f9d client=ios
14. 水滴雨入口 farm_rain_round_icon       appid=signed_wh5          h5st appId=c57f6  client=apple
15. 水滴雨页面 farm_rain_page             appid=signed_wh5          h5st appId=rdv6s  client=ios
16. 水滴雨领奖 farm_rain_reward           appid=signed_wh5          h5st appId=rdv6s  client=ios
17. 收获优惠券 farm_prize_exchange_board appid=signed_wh5 h5st appId=39a66 client=apple
18. 种子等级   farm_tree_board          appid=signed_wh5 h5st appId=1cf5c client=apple
19. 种植     farm_plant_tree          appid=signed_wh5 不签 h5st     client=apple

种植完成（浇水 finished，或首页进度 100、提示种植成功）后先打开兑换板，
打印优惠券面额，再查 farm_tree_board 的等级，只种最高一级。
body 是 version、channelParam、level、type=plantLevel。
等级种子种下后首页还没有商品，进度从 0 开始，按原来的规则继续浇水。
没有成长中的种子时同样只种最高一级，再浇水。
查询助力水滴返回「请先种树」时先种最高一级，再查一次，不因此跳过账号。

水滴雨数据来自 农场水滴雨2.har（2026-11-13）。入口有 curRoundToken 才玩。
页面给出本轮秒数，等够再交。点击数按页面 225 毫秒一滴、去掉惊喜滴后的八成，
这次 15 秒是 52，抓包里点了 54 个、领到 40g。没有入口就跳过。

自动做的是限时浏览：BROWSE_CHANNEL、EXTERNAL_BROWSE、BROWSE_RTB，
且 timeLimitSwitch 为 1 或 2。精选活动推荐按 itemType 领取，商品 id 是链接时也带。
做完一条再取任务列表里的下一条，直到 taskDoTimes 达到 taskLimitTimes。
下一条还没发下来时先等列表，不插到别的任务前面。
领取后先打开 jumpUrl 里的 taskUrl，等够秒数再回农场页交任务，下一条才会出现。
好物带 clickUrl、exposalUrl 时先请求这两条，再打开落地页。
关注频道走 apsDoTask。小组件入口带 rewardChannelFlag=zdaz 时领渠道水滴，再领小组件奖励。
下单、分享、订阅、小游戏和跳到别的 App 的任务没有完成请求，不做。
任务接口 2～5 见 utils/task_ap.py。

浇水只走抓包里的快速浇水（waterType=2）。
剩余水滴必须大于 MIN_WATER（200）。下一次会扣到 200g 及以下时停止。

签名用本机的 Chrome / Chromium / Edge 完成。Windows 直接找桌面浏览器。
青龙是 Linux 容器，没有桌面时用 headless Chromium，并以 root 方式去掉沙箱。
容器里需要已安装的 chromium，也可以用环境变量 FARM_BROWSER 指定可执行文件。
无头模式的指纹会被农场首页打成 405，所以容器里还要有虚拟显示。
Alpine / 青龙：apk add --no-cache chromium xvfb ttf-freefont font-noto
Debian：apt-get update && apt-get install -y chromium xvfb fonts-noto-cjk
不需要 chromium-chromedriver，签名走的是浏览器调试端口。
任务领取、完成、领奖、浇水都从这一个页面发出。
浇水的 h5st 用 appId=28981。iPhone 抓包里农场接口是 client=apple、openudid，并带 rfs=0000。
安卓京东里同一批接口是 client=android、uuid、partner，不带 rfs。按账号 UA 选择。
签名浏览器的平台跟这段 UA 走。安卓仍模拟成 iPhone 时，农场首页会回 405「活动太火爆」。
平台和 UA 对不上，或签名仍带桌面浏览器的 CPU 核数和插件时，浇水返回 403。
签名浏览器按 iPhone 伪装这些项。浇水请求本身再遇到 403 就停止后续浇水，不把整个账号重试。
每个账号的邀请码写在 cache/farm_invite.json，键是 pt_pin。有缓存就打印已存在缓存助力码，不再重新获取。没有再取，取到打印获取助力码，已记录。
邀请码不在开头集中获取，每个账号做任务时再取，并写入缓存。
每个账号只能助力一次，成功一次即停。原来顺序里的前 2 个账号先助力 author_invite.py 里的作者邀请码。
环境变量 FARM_ASSIST_TIMES 写每个号最多被助力的次数，不填则 35 次。到上限的号不再排进助力顺序。
环境变量 FARM_ASSIST_PRIORITY 按顺序写 pt_pin，用 & 或逗号分隔，这些号优先被助力。不填则用 JD_ASSIST_PIN。
这些号排到前面先跑，跑的时候把助力码写入缓存，后面的号再按这个名单助力。
环境变量 FARM_ASSIST_CODE 按顺序写助力码，用 & 或逗号分隔，排在优先号之后。
上面都没有，或它们都被助力满时，其余账号随机互相助力。助力顺序和邀请码缓存见 utils/task_farm.py。
环境变量 FARM_WATER_SECONDS 写成功浇水之间的间隔秒数，不填则 3 秒。
环境变量：JD_COOKIE、FARM_BROWSER、FARM_ASSIST_TIMES、FARM_ASSIST_PRIORITY、FARM_ASSIST_CODE、FARM_WATER_SECONDS、JD_PROXY_API。
JD_COOKIE 可以是 HAR 文件、HAR 目录或 HAR 原文，也可以是原来的 pt_key/pt_pin。
设备信息按账号存在 cache/accounts，缺字段或没有该账号的缓存就跳过。
JD_EID_TOKEN 不再使用，避免和浏览器签名对不上。
青龙依赖：Python 包 requests，以及容器内的 node、chromium。
"""

import os
import random
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from proxy_pool import ProxyError, pool
from account_common import (
    ROOT_DIR,
    NoAccounts,
    REQUEST_GAP_SECONDS,
    account_name,
    LOGIN_HOT,
    account_session,
    apply_device,
    carried_earnings,
    check_login,
    notify,
    pause,
    ready_accounts,
    run_account,
    run_entry,
    save_script_earnings,
)
from edge_bridge import ApiError, EdgeBridge, H5stError
from task_common import compact, float_int
import task_ap
from task_farm import (
    ASSIST_PER_ACCOUNT,
    assist_full,
    assist_labels,
    assist_limit,
    load_invite_cache,
    note_assist_full,
    note_assisted,
    assist_priority,
    note_invite_code,
    plan_assist_codes,
    warn_missing_priority,
)

API_HOST = "https://api.m.jd.com"
PAGE = "https://pro.m.jd.com/mall/active/42HV4J3Q87B2xFQMJk81PCc1mEs3/index.html"
# 自己进农场。分享助力是 babelChannel=ttt19，链接上还带 inviteCode、inviteChannel、utm_term。
FARM_HOME_PAGE = PAGE + "?hdFrom=homePage&babelChannel=ttt6&linkTag=dongdongnongchang"
SHARE_CHANNEL = "ttt19"

# 农场任务活动 id。首页 result.taskActId 有值时以首页为准。
LINK_ID = "fWWo3YmB983abNOJPR7veg"
# 农场页「领取奖励」。东东农场3.har 里在线礼包 linkId，连领直到按钮不再是领取。
GIFT_LINK_ID = "Gd4HM9Vykj4F8eebabCw7g"
# 签到页。未签到时 signInFlag=0，签到一次 20g 水滴。
SIGN_LINK_ID = "LCH-fV7hSnChB-6i5f4ayw"

# 执行结束后瓶子里至少要留的水滴。再浇一次会落到这个数及以下就停。
MIN_WATER = 200
# 京东 16.1.52 农场页正文高度。表单 screen 是 body 的宽高，16.1.50 那版才是 440*1954。
FARM_VIEW_HEIGHT = "15427"

FORM_APPID = {
    "farm_home": "signed_wh5",
    "farm_assist": "signed_wh5",
    "farm_assist_init_info": "signed_wh5",
    "farm_assist_receive_award": "signed_wh5",
    "farm_water": "signed_wh5",
    "farm_plant_tree": "signed_wh5",
    "farm_prize_exchange_board": "signed_wh5",
    "farm_tree_board": "signed_wh5",
    "water_pop_window": "signed_farm_wh5",
    "weGameHome": "wegame-hub",
    "weGameLottery": "wegame-hub",
    "farm_rain_round_icon": "signed_wh5",
    "farm_rain_page": "signed_wh5",
    "farm_rain_reward": "signed_wh5",
    "dongDongFarmSignHome": "activities_platform",
    "dongDongFarmSignIn": "activities_platform",
    "channelPrize": "activities_platform",
    **task_ap.FORM_APPID,
}
# 不在这里的接口不签 h5st：任务列表的 h5st 是字符串 null，查询助力水滴不带 h5st。
H5ST_APPID = {
    "farm_home": "c57f6",
    "farm_assist": "28981",
    "farm_assist_receive_award": "c4332",
    "farm_water": "28981",
    "farm_prize_exchange_board": "39a66",
    "farm_tree_board": "1cf5c",
    "water_pop_window": "28981",
    "weGameHome": "101aa",
    "weGameLottery": "730a6",
    "farm_rain_round_icon": "c57f6",
    "farm_rain_page": "rdv6s",
    "farm_rain_reward": "rdv6s",
    "dongDongFarmSignHome": "deba1",
    "dongDongFarmSignIn": "65f9d",
    "channelPrize": "eac84",
    **task_ap.H5ST_APPID,
}
# iPhone 上农场首页、浇水的表单 client 是 apple；安卓是 android。任务接口是 ios。签名里的 client 必须和表单一致。
FARM_FUNCTIONS = {
    "farm_home",
    "farm_assist",
    "farm_assist_init_info",
    "farm_assist_receive_award",
    "farm_water",
    "farm_plant_tree",
    "farm_prize_exchange_board",
    "farm_tree_board",
    "water_pop_window",
    "weGameHome",
    "weGameLottery",
    "farm_rain_round_icon",
    "farm_rain_page",
    "farm_rain_reward",
}
# 水滴雨页面和领奖走雨页自己的表单：client 是 ios，版本固定 1.1.10，没有 rfs。
RAIN_H5 = {"farm_rain_page", "farm_rain_reward"}
# 签到页抓包没有 loginType、loginWQBiz。
SIGN_PAGE = {"dongDongFarmSignHome", "dongDongFarmSignIn"}
# 查询助力水滴、种植种子的抓包都没有 h5st。
NO_H5ST = {"farm_assist_init_info", "farm_plant_tree"}
# 农场遗漏任务.har：从小组件回到农场时首页带这个频道，渠道奖励的 channel 同值。
WIDGET_CHANNEL = "zdaz"
WIDGET_BABEL = "ttt74"
AUTO_TASK_TYPES = {"BROWSE_CHANNEL", "EXTERNAL_BROWSE", "BROWSE_RTB"}

OK_CODES = {"0", 0}

# 只拉开成功浇水之间的间隔。浇水一旦失败就停止，不再把 403 当成限流重试。
# FARM_WATER_SECONDS 不填则用这个秒数。
WATER_GAP_SECONDS = 3
WATER_RETRY_SECONDS = 40
# 完成浏览至少等 6 秒，返回 2024 时再等 6 秒。
BROWSE_WAIT_SECONDS = 6
MAX_TASK_ROUNDS = 40
MAX_WATER_TIMES = 80
# 农场签到按钮是「浇水解锁」时，累计浇满这么多次再领。
GIFT_AFTER_WATER = 20
# 前几个账号固定助力作者。码在 author_invite.py，方便别的脚本共用。
AUTHOR_HELP_COUNT = 2

INVITE_CACHE = os.path.join(ROOT_DIR, "cache", "farm_invite.json")


def farm_share_page(
    invite_code: str,
    assist_channel: str,
    page: str = PAGE,
    invite_channel: str = "1",
) -> str:
    """分享进页的查询串。babelChannel 记进 farm_assist 的 shareChannel。

    东东农场 inviteChannel 是 1，utm_term 就是 assistChannel。
    特价农场 inviteChannel 跟 channelParam 一样，分享链接没有 utm_term。
    """
    url = (
        f"{page}?inviteCode={invite_code}&babelChannel={SHARE_CHANNEL}"
        f"&inviteChannel={invite_channel}"
    )
    if assist_channel:
        url += f"&utm_term={assist_channel}"
    return url


def water_gap_seconds() -> int:
    """成功浇水之间的间隔。FARM_WATER_SECONDS 不填或无法识别时用 3 秒。"""
    raw = os.environ.get("FARM_WATER_SECONDS", "").strip()
    if not raw:
        return WATER_GAP_SECONDS
    try:
        value = int(raw)
    except ValueError:
        print(f"FARM_WATER_SECONDS={raw} 无法识别，按 {WATER_GAP_SECONDS} 秒")
        return WATER_GAP_SECONDS
    if value < 0:
        print(f"FARM_WATER_SECONDS={value} 小于 0，按 {WATER_GAP_SECONDS} 秒")
        return WATER_GAP_SECONDS
    return value


def planned_water_times(bottle: int, cost: int, each: int) -> int:
    """按剩余水滴和单次消耗，算出这次准备浇的次数。"""
    times = 0
    left = bottle
    step = max(each, 1)
    while cost > 0 and left - cost > MIN_WATER and times < MAX_WATER_TIMES * step:
        times += step
        left -= cost
    return times

def harvest_text(result: Dict[str, Any]) -> str:
    for key in ("leftProcess", "waterTips"):
        text = str(result.get(key) or "").strip()
        if not text:
            continue
        if text[-1] not in "！!":
            text += "！"
        return text
    process = result.get("currentProcess")
    if process in (None, ""):
        return ""
    try:
        left = 100 - float(process)
    except (TypeError, ValueError):
        return ""
    shown = f"{left:.2f}".rstrip("0").rstrip(".")
    return f"再浇{shown}%收获！"


def tree_mature(result: Dict[str, Any]) -> bool:
    """浇水或首页表示这棵已经种成，可以领券再种下一棵。"""
    if result.get("finished") is True:
        return True
    tips = str(result.get("waterTips") or result.get("leftProcess") or "")
    if "种植成功" in tips:
        return True
    try:
        return float(result.get("currentProcess")) >= 100
    except (TypeError, ValueError):
        return False


def tree_growing(home: Dict[str, Any]) -> bool:
    """有在长的种子。等级种子种下后还没有商品，进度从 0 开始。"""
    if tree_mature(home):
        return False
    if home.get("hasPlantSku"):
        return True
    tips = str(home.get("waterTips") or "")
    if "再浇" in tips:
        return True
    process = home.get("currentProcess")
    return (
        float_int(home.get("treeLevel")) > 0
        and float_int(home.get("treeFullStage")) >= 1
        and process not in (None, "")
    )

def rain_clicks(duration: int, surprise: int) -> int:
    """页面每 225 毫秒生成一滴。惊喜滴和炸弹不计入普通点击，普通点击按剩余的八成交。"""
    ticks = max(1000 * max(duration, 1) // 225, 1)
    normals = max(ticks - min(max(surprise, 0), ticks), 0)
    return max(normals * 4 // 5, 1)

class FarmClient:
    def __init__(
        self,
        cookie: str,
        user_agent: str = "",
        retries: int = 3,
        assist_codes: Optional[List[str]] = None,
        channel: str = "1",
        babel: str = "ttt6",
        activity_page: str = "",
        home_page: str = "",
        link_id: str = "",
        gift_link: str = "",
        activity_name: str = "东东农场",
        invite_cache: str = "",
        assist_cap: Optional[int] = None,
    ):
        cookie = (cookie or "").strip()
        if not cookie or "pt_key=" not in cookie:
            raise ValueError("JD_COOKIE 为空，或里面没有 pt_key")
        self.cookie = cookie
        apply_device(self, user_agent)
        self.screen = self.profile.screen or "440*956"
        # 青龙是机房 IP。首页如果只在浏览器里签名、再用 Python 直连提交，
        # 网关会把指纹和 TLS 对不上判成 405「活动太火爆」。签名和请求都从这一个页面发出。
        # iPhone 窗口保持 440 宽。农场表单的 screen 跟页面正文走，不写死旧页面的 440*1954。
        # 有助力时先按分享链接打开，页面自己的 farm_home 才会带上邀请码。
        # 一上来进普通首页再调 farm_assist，会返回「请先进入首页吧～」。
        self.channel = channel
        self.babel = babel
        self.activity_page = activity_page or PAGE
        self.home_page = home_page or FARM_HOME_PAGE
        self.gift_link = gift_link or GIFT_LINK_ID
        self.activity_name = activity_name
        self.invite_cache = invite_cache or INVITE_CACHE
        self.assist_cap = assist_cap
        first = next((code for code in (assist_codes or []) if code and not assist_full(code, self.assist_cap)), "")
        self._assist_boot: Optional[Tuple[str, str]] = None
        self._on_share_page = bool(first)
        page = None
        if first:
            opened = self._new_assist_channel()
            self._assist_boot = (first, opened)
            page = farm_share_page(first, opened, self.activity_page, self.channel)
        extra_env = None
        if self._android_app() and self.screen:
            extra_env = {"FARM_SCREEN": self.screen}
        elif "android" not in self.user_agent.lower():
            extra_env = {"FARM_VIEW_HEIGHT": FARM_VIEW_HEIGHT}
        self._bridge: Optional[EdgeBridge] = EdgeBridge(
            self.user_agent,
            page,
            cookie=self.cookie,
            extra_env=extra_env,
            headless="农场首页会被判定为 405",
        )
        # 农场页的 x-api-eid-token 是当前页面 getJsToken 现取的。沿用抓包里的旧令牌，和这次签名对不上，首页回 -1001。
        try:
            self.eid_token = self._bridge.eid()
        except H5stError as exc:
            print(f"网页设备令牌未更新，沿用账号缓存：{exc}")
        self.retries = max(1, retries)
        self.link_id = link_id or LINK_ID
        self.water_cost = 50
        self.gift_after_water = False
        self.beans, _, self.gained_water, _ = carried_earnings()

    def _page_body_screen(self) -> str:
        """农场页自己的 screen：document.body 的 clientWidth*clientHeight。"""
        if self._bridge is None:
            return ""
        try:
            value = self._bridge.eval_js(
                "(() => {"
                "const body = document.body;"
                "const width = (body && body.clientWidth) || 0;"
                "const height = (body && body.clientHeight) || 0;"
                "return Math.round(width) + '*' + Math.round(height);"
                "})()"
            )
        except H5stError:
            return ""
        parts = str(value or "").split("*")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return ""
        width, height = int(parts[0]), int(parts[1])
        if width < 320 or height < 600:
            return ""
        return f"{width}*{height}"

    def _form(self, function_id: str, body: Dict[str, Any]) -> Dict[str, str]:
        t = str(int(time.time() * 1000))
        appid = FORM_APPID[function_id]
        rain_h5 = function_id in RAIN_H5
        farm_android = self._farm_android(function_id)
        if rain_h5:
            client = "android" if self._android_app() else "ios"
            client_version = "1.1.10"
        elif farm_android:
            client = "android"
            client_version = self.profile.client_version
        else:
            client = "apple" if function_id in FARM_FUNCTIONS else "ios"
            client_version = self.profile.client_version
        if function_id in H5ST_APPID:
            h5st = self._bridge.sign(
                function_id,
                compact(body),
                H5ST_APPID[function_id],
                appid,
                client,
                client_version,
                t,
            )
        else:
            h5st = "null"
        if function_id not in FARM_FUNCTIONS:
            return task_ap.ap_form(
                self, function_id, body, t, appid, h5st, self.activity_page, login=function_id not in SIGN_PAGE
            )
        # 首页按京东 App 抓包原样带。查询助力水滴的抓包没有 h5st。
        # 安卓农场页用 uuid 和 partner，不带 rfs。iPhone 用 openudid，并带 rfs=0000。
        form = {
            "appid": appid,
            "client": client,
            "clientVersion": client_version,
            "screen": self.screen,
            "wqDefault": "false",
            "build": self.profile.build,
            "osVersion": self.profile.os_version,
            "networkType": "wifi",
            "d_brand": self.profile.d_brand,
            "d_model": self.profile.d_model,
            "partner": "",
            "t": t,
            "body": compact(body),
            "functionId": function_id,
            "h5st": h5st,
            "x-api-eid-token": self.eid_token,
        }
        if farm_android:
            form["uuid"] = self.uuid or self.openudid
            partner = str(getattr(self.profile, "partner", "") or "").strip()
            if partner:
                form["partner"] = partner
            else:
                form.pop("partner", None)
        else:
            form["openudid"] = self.openudid
        if rain_h5:
            form["clientVersion"] = "1.1.10"
            form["screen"] = "440*34"
        elif not farm_android:
            form["rfs"] = "0000"
            # 农场页 getCommonParams 用 document.body 的宽高。16.1.52 特价农场是 440*15427 这一档。
            # 写死旧版正文 440*1954，或退回设备分辨率 440*956，首页都会回 code=0 bizCode=-1001。
            form["screen"] = self._page_body_screen() or f"440*{FARM_VIEW_HEIGHT}"
        if function_id in NO_H5ST:
            form.pop("h5st", None)
        return form

    def call(self, function_id: str, body: Dict[str, Any], *, watch_hot: bool = True) -> Dict[str, Any]:
        # 抓包里农场首页、浇水都是 client.action。走 /api 时青龙会直接 405。
        if function_id in FARM_FUNCTIONS:
            url = f"{API_HOST}/client.action"
        else:
            url = f"{API_HOST}/api?functionId={function_id}"
        return task_ap.page_call(
            self._bridge,
            self.cookie,
            function_id,
            url,
            lambda: self._form(function_id, body),
            self.retries,
            watch_hot=watch_hot,
        )

    def _android_app(self) -> bool:
        return "android" in self.user_agent.lower()

    def _farm_android(self, function_id: str) -> bool:
        """安卓京东里的农场接口。水滴雨页面仍走自己的表单。"""
        return function_id in FARM_FUNCTIONS and function_id not in RAIN_H5 and self._android_app()

    def get_home(self, invite_code: str = "", *, watch_hot: bool = True) -> Dict[str, Any]:
        body = {"version": 30, "channelParam": self.channel, "babelChannel": self.babel}
        if invite_code:
            # 分享链接进农场时，首页会带上邀请码和频道。真正记账在 farm_assist。
            body["inviteCode"] = invite_code
            body["babelChannel"] = SHARE_CHANNEL
        data = self.call("farm_home", body, watch_hot=watch_hot)
        result = self._raise_farm(data, "查询农场")
        task_act = result.get("taskActId")
        if task_act:
            self.link_id = str(task_act)
        cost = float_int(result.get("fastWaterCount"), 5) * 10
        if cost > 0:
            self.water_cost = cost
        return result

    def _wait_farm_page(self) -> None:
        """等到活动页标题出来，再留一档间隔给页面自己的 farm_home。"""
        if self._bridge is None:
            return
        self._bridge.page_info()
        pause(REQUEST_GAP_SECONDS)

    def _new_assist_channel(self) -> str:
        """东东农场每次打开分享页换一个 utm_term。特价农场分享链接没有这项。"""
        return uuid.uuid4().hex if self.channel == "1" else ""

    def _open_share_page(self, invite_code: str) -> str:
        """打开带邀请码的农场页。启动时已经是这个码则沿用 utm_term。"""
        boot = self._assist_boot
        if boot and boot[0] == invite_code:
            self._assist_boot = None
            self._on_share_page = True
            self._wait_farm_page()
            return boot[1]
        assist_channel = self._new_assist_channel()
        self._bridge.goto(
            farm_share_page(invite_code, assist_channel, self.activity_page, self.channel),
            invite_code,
        )
        self._on_share_page = True
        self._wait_farm_page()
        return assist_channel

    def _open_farm_home_page(self) -> None:
        """助力结束后回到自己的农场页。东东农场是 ttt6，特价农场是 ttt3。"""
        if not self._on_share_page or self._bridge is None:
            return
        self._bridge.goto(self.home_page, f"babelChannel={self.babel}")
        self._on_share_page = False
        self._assist_boot = None

    def assist(self, invite_code: str) -> Tuple[str, int]:
        # 先按分享链接打开农场页再进首页。没进过分享首页就调 farm_assist，会返回「请先进入首页吧～」。
        # 助力接口一回火爆就停，不再连试，后面的任务和浇水继续。
        self._assist_text = ""
        try:
            assist_channel = self._open_share_page(invite_code)
        except H5stError as exc:
            self._assist_text = str(exc)
            print(f"助力未成功：{exc}")
            return "next", 0
        # 农场助力2.har：大号助力小号成功。assistChannel 是当次分享链接的 utm_term，每次打开都变。
        body = {
            "version": 30,
            "channelParam": self.channel,
            "inviteCode": invite_code,
            "shareChannel": SHARE_CHANNEL,
            "assistChannel": assist_channel,
            "inviteChannel": self.channel,
        }
        for attempt in range(2):
            try:
                self.get_home(invite_code, watch_hot=False)
                data = self.call("farm_assist", body, watch_hot=False)
            except (ApiError, H5stError) as exc:
                self._assist_text = str(exc)
                print(f"助力未成功：{exc}")
                return ("stop" if "火爆" in str(exc) else "next"), 0
            status = self._assist_result(data)
            if status[0] != "need_home":
                return status
            if attempt == 0:
                pause(REQUEST_GAP_SECONDS)
                continue
            self._assist_text = "请先进入首页吧～"
            print("助力未成功：请先进入首页吧～")
            return "next", 0
        return "next", 0

    def _assist_result(self, data: Dict[str, Any]) -> Tuple[str, int]:
        code = data.get("code")
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        biz = inner.get("bizCode")
        msg = str(inner.get("bizMsg") or data.get("msg") or "").strip()
        result = inner.get("result") if isinstance(inner.get("result"), dict) else {}
        try:
            biz_num = int(biz)
        except (TypeError, ValueError):
            biz_num = None
        if code not in OK_CODES:
            self._assist_text = str(msg or code)
            print(f"助力未成功：{msg or code}")
            return "stop", 0
        if "火爆" in msg:
            self._assist_text = msg
            print(f"助力未成功：{msg}")
            return "stop", 0
        if biz_num == 0:
            amount = float_int(result.get("amount"))
            if amount:
                self.gained_water += amount
                self._assist_text = f"水滴 x{amount}"
                print(f"助力成功：水滴💧 x{amount}")
            else:
                self._assist_text = "已完成"
                print("助力成功")
            return "ok", amount
        fallback = {
            5001: "邀请链接或口令失效",
            5002: "助力未成功",
            5003: "今天已经帮过TA了",
            5004: "今天不能再助力了",
            5005: "TA已经获得足够助力了",
            5006: "助力活动已结束",
            5008: "请先完成助力任务",
            -4001: "点击太快",
            -5001: "当前助力的用户太多了，请过一会儿再试",
        }.get(biz_num if biz_num is not None else -999999, "")
        if "请先进入首页" in msg:
            return "need_home", 0
        shown = msg or fallback or biz
        if biz not in (None, ""):
            shown = f"{shown} bizCode={biz}"
        self._assist_text = str(shown)
        print(f"助力未成功：{shown}")
        # 这个目标帮不了就换下一个。号自己的次数用完，或活动结束，就停。
        if biz_num in (5004, 5006, 5008, -5001):
            return "stop", 0
        if biz_num == 5005:
            return "full", 0
        return "next", 0

    def claim_assist_water(self) -> int:
        """领取别人助力攒下的水滴。一次只结当前档，领到没有可领数量为止。

        没种树时这个接口返回请先种树。先种最高一级再查一次，种不上就跳过领取，账号继续往后做。
        """
        total = 0
        printed_count = False
        planted = False
        for _ in range(6):
            data = self.call("farm_assist_init_info", {"version": 30, "channelParam": self.channel})
            try:
                result = self._raise_farm(data, "查询助力水滴")
            except ApiError as exc:
                if is_blocked(exc):
                    raise
                if not self._need_plant(exc):
                    raise
                if planted:
                    print(f"查询助力水滴：{exc}")
                    return total
                planted = True
                print("还没有种树，先种最高一级")
                try:
                    self.plant_highest()
                except ApiError as plant_exc:
                    if is_blocked(plant_exc):
                        raise
                    print(f"种植失败: {plant_exc}")
                    return total
                continue
            if not printed_count:
                friends = result.get("assistFriendList")
                count = len(friends) if isinstance(friends, list) else 0
                print(f"当前助力人数：{count}")
                printed_count = True
            amount = float_int(result.get("amount"))
            if amount <= 0:
                if total == 0:
                    print("暂无可领助力水滴")
                break
            data = self.call(
                "farm_assist_receive_award",
                {"version": 30, "channelParam": self.channel},
            )
            received = self._raise_farm(data, "领取助力水滴")
            got = float_int(received.get("amount"), amount)
            if got <= 0:
                print("领取助力水滴：已完成")
                break
            self.gained_water += got
            total += got
            print(f"领取助力水滴：水滴💧 x{got}")
        return total

    def claim_gift_sign(self, *, hold_locked: bool = False) -> int:
        """农场页在线礼包。前几天登过没领的会堆在这里，buttonStatus=2 就领一次。

        按钮还是浇水解锁时先不领。浇满 GIFT_AFTER_WATER 次后再领。
        """
        gained = 0
        body = {
            "version": 30,
            "channelParam": self.channel,
            "openPush": False,
            "linkId": self.gift_link,
            "supportPushFlag": 0,
        }
        for _ in range(7):
            data = self.call("weGameHome", body)
            try:
                task_ap.ensure_ok(data, "查询农场签到")
            except ApiError as exc:
                if str(exc.code) == "1100001" or "礼包已失效" in str(exc):
                    if gained == 0:
                        print("农场签到：已完成")
                    return gained
                raise
            main = (data.get("data") or {}).get("signMainVo") or {}
            if float_int(main.get("buttonStatus")) != 2:
                text = str(main.get("buttonText") or "已完成")
                if hold_locked and "浇" in text:
                    self.gift_after_water = True
                    return gained
                if gained == 0 and self.beans == 0:
                    print(f"农场签到：{text}")
                return gained
            lottery = self.call(
                "weGameLottery",
                {"version": 30, "channelParam": self.channel, "linkId": self.gift_link},
            )
            task_ap.ensure_ok(lottery, "领取农场签到")
            award = (lottery.get("data") or {}).get("awardResultVO") or {}
            desc = str(award.get("prizeDesc") or award.get("codeDesc") or "")
            amount = float_int(award.get("amount"))
            if float_int(award.get("prizeType")) == 3 and "京豆" in desc:
                self.beans += amount
                print(f"签到 农场礼包：京豆🥔 x{amount}")
                continue
            if "水滴" in desc or float_int(award.get("prizeType")) == 18:
                self.gained_water += amount
                gained += amount
                print(f"签到 农场礼包：水滴💧 x{amount}")
                continue
            print(f"签到 农场礼包：{desc or '已完成'}")
        return gained

    def claim_gift_after_water(self, watered_times: int) -> None:
        """浇水解锁的农场签到，累计浇满 20 次再领。"""
        if not self.gift_after_water or watered_times < GIFT_AFTER_WATER:
            return
        self.gift_after_water = False
        self._optional(self.claim_gift_sign)

    def sign_page(self) -> int:
        """签到页。signInFlag=0 时签到，抓包里是 20g 水滴。"""
        data = self.call("dongDongFarmSignHome", {"linkId": SIGN_LINK_ID})
        task_ap.ensure_ok(data, "查询签到页")
        info = data.get("data") if isinstance(data.get("data"), dict) else {}
        if float_int(info.get("signInFlag")) != 0:
            print("签到页：已完成")
            return 0
        signed = self.call("dongDongFarmSignIn", {"linkId": SIGN_LINK_ID})
        task_ap.ensure_ok(signed, "签到页签到")
        award = signed.get("data") if isinstance(signed.get("data"), dict) else {}
        amount = float_int(award.get("amount"))
        desc = str(award.get("prizeDesc") or award.get("codeDesc") or "")
        if amount and ("水滴" in desc or float_int(award.get("prizeType")) == 18):
            self.gained_water += amount
            print(f"签到 签到页：水滴💧 x{amount}")
            return amount
        print(f"签到 签到页：{desc or '已完成'}")
        return 0

    def water_rain(self) -> int:
        """水滴雨。入口没有本轮 token 就是今天已经玩过，或这一轮还没开。"""
        icon = self.call(
            "farm_rain_round_icon",
            {"version": 30, "channelParam": self.channel},
        )
        info = self._raise_farm(icon, "水滴雨")
        token = str(info.get("curRoundToken") or "").strip()
        if not token:
            print("水滴雨：已完成")
            return 0
        page = self.call(
            "farm_rain_page",
            {"version": 1, "token": token, "channelParam": int(self.channel)},
        )
        game = self._raise_farm(page, "水滴雨")
        duration = max(float_int(game.get("roundDuration"), 15), 1)
        token = str(game.get("roundToken") or token)
        clicks = rain_clicks(duration, float_int(game.get("surprisePrizeSum")))
        wait = duration + 1 - REQUEST_GAP_SECONDS
        if wait > 0:
            print(f"水滴雨：等待 {wait} 秒")
            time.sleep(wait)
        claimed = self.call(
            "farm_rain_reward",
            {
                "version": 1,
                "token": token,
                "bcc": clicks,
                "scc": 0,
                "channelParam": int(self.channel),
            },
        )
        inner = claimed.get("data") if isinstance(claimed.get("data"), dict) else {}
        biz = str(inner.get("bizCode"))
        if biz in {"-2001", "1401"}:
            print("水滴雨：已完成")
            return 0
        result = self._raise_farm(claimed, "水滴雨")
        total = 0
        for prize in result.get("waterRainPrize") or []:
            if not isinstance(prize, dict):
                continue
            amount = float_int(prize.get("value"))
            desc = str(prize.get("prizeDesc") or "")
            if amount and ("水滴" in desc or float_int(prize.get("type")) == 3):
                total += amount
        if total:
            self.gained_water += total
            print(f"水滴雨：水滴💧 x{total}")
            return total
        print("水滴雨：已完成")
        return 0

    def _optional(self, action) -> int:
        try:
            return action()
        except ApiError as exc:
            if is_blocked(exc) or "未登录" in str(exc):
                raise
            print(exc)
            return 0

    def draw_award(self, task: Dict[str, Any]) -> List[str]:
        awards = task_ap.draw_award(self.call, self.link_id, task)
        lines: List[str] = []
        if not isinstance(awards, list):
            return [f"获得 {awards!r}"]
        for row in awards:
            if not isinstance(row, dict):
                continue
            amount = row.get("awardGivenNumber")
            name = str(row.get("awardTitle") or row.get("awardName") or "奖励")
            if row.get("awardName") == "WATER" or "水滴" in name:
                self.gained_water += float_int(amount)
                lines.append(f"获得{amount}g水滴💧")
            else:
                lines.append(f"获得{name} {amount}")
        return lines

    def harvest_coupon(self) -> None:
        """种植完成后打开兑换板。优惠券在浇水回包里已经生成，这里取出面额。"""
        data = self.call(
            "farm_prize_exchange_board",
            {"version": 30, "channelParam": self.channel},
        )
        result = self._raise_farm(data, "收获优惠券")
        value = str(result.get("prizeValue") or "").strip()
        if value:
            print(f"收获 {value}元优惠券：已完成")
            return
        print("收获 优惠券：已完成")

    def highest_seed_level(self) -> int:
        data = self.call(
            "farm_tree_board",
            {"version": 30, "channelParam": self.channel, "boardType": "level"},
        )
        result = self._raise_farm(data, "种子列表")
        levels = []
        for row in result.get("farmTreeLevels") or []:
            if not isinstance(row, dict):
                continue
            level = float_int(row.get("level"))
            if level > 0:
                levels.append(level)
        if not levels:
            raise ApiError("没有可种的种子")
        return max(levels)

    def plant_level(self, level: int) -> None:
        """种指定等级。抓包不带 h5st。"""
        data = self.call(
            "farm_plant_tree",
            {
                "version": 30,
                "channelParam": self.channel,
                "level": level,
                "type": "plantLevel",
            },
        )
        self._raise_farm(data, "种植")
        print(f"种植 {level}级种子：已完成")

    def plant_highest(self) -> None:
        self.plant_level(self.highest_seed_level())

    def harvest_and_replant(self) -> bool:
        """领走这棵的优惠券，再种最高等级。种植失败就不再浇水。"""
        try:
            self.harvest_coupon()
        except ApiError as exc:
            if is_blocked(exc):
                raise
            print(f"收获优惠券失败: {exc}")
        try:
            self.plant_highest()
        except ApiError as exc:
            if is_blocked(exc):
                raise
            print(f"种植失败，不浇水: {exc}")
            return False
        return True

    def water_once(self) -> Dict[str, Any]:
        body = {
            "version": 30,
            "channelParam": self.channel,
            "waterType": 2,
            "onlineGiftPackageFlg": True,
            "babelChannel": self.babel,
            "lbsSwitch": True,
        }
        data = self.call("farm_water", body)
        result = self._raise_farm(data, "浇水")
        spent = float_int(result.get("waterNum"), self.water_cost)
        if spent > 0:
            self.water_cost = spent
        return result

    def _touch_track(self, url: str) -> None:
        """好物的曝光和点击。不请求的话，特价农场的列表不再发下一条。"""
        url = (url or "").replace("__POS_OFFSET__", "0").strip()
        if not url.startswith("http"):
            return
        headers = {
            "Accept": "*/*",
            "Referer": self.home_page,
            "User-Agent": self.user_agent,
            "Cookie": self.cookie,
        }
        try:
            pool.get(url, headers=headers, timeout=10, plain=True)
        except (ApiError, H5stError, ProxyError, OSError):
            return

    def _visit_browse(self, url: str, seconds: int) -> None:
        """打开精选好物的落地页，等够秒数再回农场。不打开的话列表不再发下一条。"""
        if not url or self._bridge is None:
            pause(seconds)
            return
        try:
            self._bridge.goto(url, "")
        except H5stError as exc:
            print(f"打开好物页面失败: {exc}")
            pause(seconds)
            return
        pause(seconds)
        try:
            self._bridge.goto(self.home_page, "index.html")
        except H5stError as exc:
            print(f"回到农场页失败: {exc}")

    def pop_window(self) -> None:
        body = {"version": 30, "channelParam": self.channel, "requestType": 1}
        try:
            data = self.call("water_pop_window", body)
            result = self._raise_farm(data, "浇水弹窗")
        except ApiError:
            return
        for window in result.get("windowList") or []:
            if not isinstance(window, dict):
                continue
            reward = window.get("umcRewardWindow") or {}
            if not isinstance(reward, dict) or not reward.get("sendResult"):
                continue
            text = str(reward.get("prizeDesc") or reward.get("codeDesc") or "奖励")
            if "水滴" in text:
                amount = float_int(reward.get("amount"))
                self.gained_water += amount
                print(f"获得{amount}g水滴💧")
            else:
                print(f"获得{text}")

    def do_follows(self) -> bool:
        """浏览并关注。不计时，apsDoTask 完成后直接领水滴。失败则跳过该账号。"""
        try:
            tasks = task_ap.get_task_list(self.call, self.link_id)
        except (ApiError, H5stError) as exc:
            if isinstance(exc, ApiError) and is_blocked(exc):
                raise
            print(f"任务失败，跳过该账号: {exc}")
            return False
        for task in tasks:
            if str(task.get("taskType") or "") != "FOLLOW_CHANNEL":
                continue
            if task.get("taskFinished"):
                continue
            if float_int(task.get("taskDoTimes")) >= float_int(task.get("taskLimitTimes"), 1):
                continue
            items = task.get("taskItemList") or []
            item = items[0] if items and isinstance(items[0], dict) else {}
            url = str(item.get("itemId") or "")
            pipe = task.get("pipeExt") or {}
            assignment_id = pipe.get("assignmentId") or ""
            if not url.startswith("http") or not assignment_id:
                continue
            item_pipe = item.get("pipeExt") if isinstance(item.get("pipeExt"), dict) else {}
            body = {
                "taskType": "FOLLOW_CHANNEL",
                "taskId": task.get("id"),
                "channel": 4,
                "checkVersion": True,
                "linkId": self.link_id,
                "pipeExt": {
                    "taskType": "FOLLOW_CHANNEL",
                    "assignmentId": assignment_id,
                    "itemId": item_pipe.get("itemId") or "",
                },
                "taskInsert": bool(item.get("taskInsert")),
                "itemId": url,
            }
            try:
                print(f"\n开始{task_title(task)}...")
                data = self.call("apsDoTask", body)
                task_ap.ensure_ok(data, "关注")
                for line in self.draw_award(task):
                    print(line)
            except (ApiError, H5stError) as exc:
                if isinstance(exc, ApiError) and is_blocked(exc):
                    raise
                print(f"任务失败，跳过该账号: {task_title(task)} -> {exc}")
                return False
        return True

    def claim_widget_channel(self) -> None:
        """小组件回到农场。首页给出 channelRewardLinkId 才领渠道水滴，再领小组件奖励。"""
        data = self.call(
            "farm_home",
            {
                "version": 30,
                "channelParam": self.channel,
                "rewardChannelFlag": WIDGET_CHANNEL,
                "babelChannel": WIDGET_BABEL,
            },
            watch_hot=False,
        )
        result = self._raise_farm(data, "小组件入口")
        link = str(result.get("channelRewardLinkId") or "").strip()
        if not link:
            return
        prize = self.call(
            "channelPrize",
            {"envType": 1, "linkId": link, "channel": WIDGET_CHANNEL},
        )
        task_ap.ensure_ok(prize, "渠道奖励")
        row = prize.get("data") if isinstance(prize.get("data"), dict) else {}
        text = str(row.get("prizeDesc") or row.get("codeDesc") or "")
        amount = float_int(row.get("amount"))
        if row.get("sendResult") and amount and "水滴" in text:
            self.gained_water += amount
            print(f"渠道奖励：水滴💧 x{amount}")
        elif text:
            print(f"渠道奖励：{text}")
        for task in task_ap.get_task_list(self.call, self.link_id):
            if str(task.get("taskType") or "") != "ADD_WIDGET":
                continue
            if float_int(task.get("canDrawAwardNum")) <= 0 and not row.get("sendResult"):
                continue
            print(f"\n开始{task_title(task)}...")
            for line in self.draw_award(task):
                print(line)

    def do_tasks(self) -> bool:
        """做一个失败就停，调用方跳过该账号。"""
        if not self.do_follows():
            return False
        attempts: Dict[str, int] = {}
        empty_waits = 0
        for _ in range(MAX_TASK_ROUNDS):
            try:
                tasks = task_ap.get_task_list(self.call, self.link_id)
            except (ApiError, H5stError) as exc:
                if isinstance(exc, ApiError) and is_blocked(exc):
                    raise
                print(f"任务失败，跳过该账号: {exc}")
                return False
            if any(rtb_still_waiting(task, attempts) for task in tasks) and empty_waits < 4:
                # 精选好物次数还没满，下一条还没发下来。先等列表，不插到别的任务前面。
                empty_waits += 1
                pause(2)
                continue
            chosen, body = choose_browse(tasks, self.link_id, attempts)
            if chosen is None or body is None:
                return True
            if str(chosen.get("taskType") or "") == "BROWSE_RTB":
                empty_waits = 0
            key = task_key(chosen)
            attempts[key] = attempts.get(key, 0) + 1
            try:
                title = task_title(chosen)
                limit = float_int(chosen.get("taskLimitTimes"), 1)
                if limit > 1:
                    current = min(float_int(chosen.get("taskDoTimes")) + 1, limit)
                    title = f"{title}({current}/{limit})"
                print(f"\n开始{title}...")
                click_url, exposal_url = browse_tracks(chosen)
                self._touch_track(exposal_url)
                started = task_ap.start_task(self.call, body)
                wait = max(float_int(chosen.get("timeLimitPeriod"), BROWSE_WAIT_SECONDS), BROWSE_WAIT_SECONDS)
                self._touch_track(click_url)
                self._visit_browse(browse_page_url(started, str(body.get("itemId") or "")), wait)
                sku_rtb = "itemType" in body
                task_ap.finish_task(
                    self.call,
                    self.link_id,
                    0,
                    BROWSE_WAIT_SECONDS,
                    flow_code=not sku_rtb,
                    no_timing=True,
                    extra={"customExtInfo": {}} if sku_rtb else None,
                )
                for line in self.draw_award(chosen):
                    print(line)
            except (ApiError, H5stError) as exc:
                if isinstance(exc, ApiError) and is_blocked(exc):
                    raise
                print(f"任务失败，跳过该账号: {task_title(chosen)} -> {exc}")
                return False
        return True

    def claim_pending(self) -> None:
        """浇水累计类任务做完后 canDrawAwardNum > 0，这里补领。"""
        tasks = task_ap.get_task_list(self.call, self.link_id)
        for task in tasks:
            if float_int(task.get("canDrawAwardNum")) <= 0:
                continue
            try:
                print(f"\n开始{task_title(task)}...")
                for line in self.draw_award(task):
                    print(line)
            except ApiError as exc:
                if is_blocked(exc):
                    raise
                print(f"补领失败: {task_title(task)} -> {exc}")

    def water_until_reserve(self) -> int:
        """浇到再浇一次就会 <= MIN_WATER 为止。返回最后一次读到的剩余水滴。"""
        bottle = 0
        watered = False
        watered_times = 0
        replanted = False
        gap = water_gap_seconds()
        for _ in range(MAX_WATER_TIMES):
            try:
                home = self.get_home()
            except ApiError as exc:
                if not is_blocked(exc):
                    raise
                print("查询农场被网关拒绝(403)，停止后续浇水。手机上的京东仍可浇水")
                return bottle
            bottle = float_int(home.get("bottleWater"))
            if tree_mature(home) or not tree_growing(home):
                if replanted:
                    print("种植没有生效，停止浇水")
                    return bottle
                if tree_mature(home):
                    if not self.harvest_and_replant():
                        return bottle
                else:
                    try:
                        self.plant_highest()
                    except ApiError as exc:
                        if is_blocked(exc):
                            raise
                        print(f"种植失败，不浇水: {exc}")
                        return bottle
                replanted = True
                watered = False
                continue
            replanted = False
            if not home.get("canFastWater"):
                print("当前不能快速浇水，停止")
                return bottle
            if bottle - self.water_cost <= MIN_WATER:
                print(f"再浇会剩余 {bottle - self.water_cost}g，不超过 {MIN_WATER}g 的要求，停止浇水")
                return bottle
            if not watered:
                each = max(float_int(home.get("fastWaterCount"), self.water_cost // 10), 1)
                print(f"准备浇水{planned_water_times(bottle, self.water_cost, each)}次")
            else:
                time.sleep(gap)
            try:
                result = self.water_once()
            except ApiError as exc:
                if is_blocked(exc):
                    print("浇水被网关拒绝(403)，停止后续浇水。手机上的京东仍可浇水")
                else:
                    print(f"浇水失败，停止后续浇水: {exc}")
                return bottle
            watered = True
            each = max(float_int(result.get("fastWaterCount"), self.water_cost // 10), 1)
            watered_times += each
            harvest = harvest_text(result)
            print(f"完成 {each} 次浇水")
            if harvest:
                print(f"浇水成功，剩余水滴{result.get('bottleWater')}g，{harvest}")
            else:
                print(f"浇水成功，剩余水滴{result.get('bottleWater')}g")
            try:
                self.pop_window()
                self.claim_pending()
                self.claim_gift_after_water(watered_times)
            except ApiError as exc:
                if not is_blocked(exc):
                    raise
                print("浇水后的弹窗或领奖被网关拒绝(403)，跳过这一次，继续浇水")
            if tree_mature(result):
                print("果树已成熟")
                if not self.harvest_and_replant():
                    return float_int(result.get("bottleWater"), bottle)
                replanted = True
                watered = False
                continue
        print(f"已浇 {MAX_WATER_TIMES} 次，停止")
        return bottle

    def sync_invite_code(self, home: Dict[str, Any]) -> None:
        pin = account_name(self.cookie)
        share = home.get("farmHomeShare") if isinstance(home.get("farmHomeShare"), dict) else {}
        code = str((share or {}).get("inviteCode") or "").strip()
        if not load_invite_cache(self.invite_cache).get(pin, "") and not code:
            print("没有获取到邀请码")
            return
        note_invite_code(self.invite_cache, pin, code)

    def assist_many(self, assist_codes: List[str]) -> int:
        """一个号只能助力一次，成功就停。被助力满的码跳过。"""
        gained = 0
        done = 0
        labels = assist_labels(self.invite_cache, assist_codes)
        for code in assist_codes:
            if done >= ASSIST_PER_ACCOUNT:
                break
            if assist_full(code, self.assist_cap):
                continue
            label = labels.get(code, code)
            print(f"助力 {label}")
            status, amount = self.assist(code)
            if label == "作者":
                from author_tasks import note_author_assist

                note_author_assist(
                    self.activity_name,
                    account_name(self.cookie),
                    "ok" if status == "ok" else status,
                    getattr(self, "_assist_text", "") or status,
                )
            if status == "stop":
                break
            if status == "full":
                note_assist_full(code, self.assist_cap)
            if status == "ok":
                note_assisted(code)
                done += 1
                gained += amount
        if assist_codes:
            print(f"本次助力成功 {done}/{ASSIST_PER_ACCOUNT}")
        return gained

    def close(self) -> None:
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None

    def run(self, assist_codes: Optional[List[str]] = None) -> None:
        try:
            self._run(assist_codes)
        finally:
            save_script_earnings(self.cookie, self.beans, water=self.gained_water)
            self.close()

    def _run(self, assist_codes: Optional[List[str]] = None) -> None:
        gained = self.assist_many(assist_codes or [])
        try:
            self._open_farm_home_page()
        except H5stError as exc:
            print(f"农场首页打开失败: {exc}")
        home = self.get_home()
        self.sync_invite_code(home)
        gained += self.claim_assist_water()
        gained += self._optional(lambda: self.claim_gift_sign(hold_locked=True))
        gained += self._optional(self.sign_page)
        gained += self._optional(self.water_rain)
        if gained:
            home["bottleWater"] = float_int(home.get("bottleWater")) + gained
        bottle = float_int(home.get("bottleWater"))
        print(
            f"首页水滴 {bottle}g，进度 {home.get('currentProcess')}%，"
            f"商品 {home.get('skuName') or '无'}"
        )
        if not self.do_tasks():
            print(f"账号收益：京豆🥔 x{self.beans}")
            print(f"账号收益：水滴💧 x{self.gained_water}")
            return
        self._optional(self.claim_widget_channel)
        self.claim_pending()
        self.water_until_reserve()
        print(f"账号收益：京豆🥔 x{self.beans}")
        print(f"账号收益：水滴💧 x{self.gained_water}")

    @staticmethod
    def _need_plant(exc: ApiError) -> bool:
        return str(exc.code) == "5300" or "请先种树" in str(exc)

    @staticmethod
    def _raise_farm(data: Dict[str, Any], action: str) -> Dict[str, Any]:
        code = data.get("code")
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        biz = inner.get("bizCode")
        if code in OK_CODES and biz in OK_CODES and inner.get("success") is not False:
            result = inner.get("result")
            return result if isinstance(result, dict) else {}
        msg = inner.get("bizMsg") or data.get("msg") or data.get("message") or "未知错误"
        raise ApiError(
            f"{action}失败: code={code} bizCode={biz} msg={msg}",
            biz if biz not in (None, "") else code,
            data,
        )

def browse_page_url(start: Dict[str, Any], item_id: str) -> str:
    """领取接口 jumpUrl 里的 taskUrl。没有时，链接直接打开，商品号打开商详。"""
    data = start.get("data") if isinstance(start.get("data"), dict) else {}
    jump = str(data.get("jumpUrl") or "")
    matched = re.search(r'"taskUrl"\s*:\s*"(https?://[^"\\]+)', jump)
    if matched:
        return matched.group(1).replace("\\/", "/")
    if item_id.startswith("http://") or item_id.startswith("https://"):
        return item_id
    if item_id.isdigit():
        return f"https://item.m.jd.com/product/{item_id}.html"
    return ""


def rtb_still_waiting(task: Dict[str, Any], attempts: Dict[str, int]) -> bool:
    """精选好物还没做满，而且这一轮列表里还没有下一条。"""
    if not rtb_without_item(task):
        return False
    limit = float_int(task.get("taskLimitTimes"), 1)
    return attempts.get(task_key(task), 0) < limit


def choose_browse(
    tasks: List[Dict[str, Any]], link_id: str, attempts: Dict[str, int]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """先把精选好物做满，再做别的浏览。"""
    other_task: Optional[Dict[str, Any]] = None
    other_body: Optional[Dict[str, Any]] = None
    for task in tasks:
        limit = float_int(task.get("taskLimitTimes"), 1)
        if attempts.get(task_key(task), 0) >= limit:
            continue
        body = browse_body(task, link_id)
        if body is None:
            continue
        if str(task.get("taskType") or "") == "BROWSE_RTB":
            return task, body
        if other_task is None:
            other_task, other_body = task, body
    return other_task, other_body


def browse_tracks(task: Dict[str, Any]) -> Tuple[str, str]:
    """好物条目上的点击和曝光。没有就是空。"""
    if str(task.get("taskType") or "") != "BROWSE_RTB":
        return "", ""
    items = task.get("taskItemList") or []
    item = items[0] if items and isinstance(items[0], dict) else {}
    return str(item.get("clickUrl") or ""), str(item.get("exposalUrl") or "")


def rtb_without_item(task: Dict[str, Any]) -> bool:
    """精选好物次数还没满，这条列表里还没有下一条商品。"""
    if str(task.get("taskType") or "") != "BROWSE_RTB":
        return False
    if task.get("taskFinished"):
        return False
    if float_int(task.get("taskDoTimes")) >= float_int(task.get("taskLimitTimes"), 1):
        return False
    if task.get("timeLimitSwitch") not in (1, "1", 2, "2"):
        return False
    items = task.get("taskItemList") or []
    item = items[0] if items and isinstance(items[0], dict) else None
    return not str((item or {}).get("itemId") or "").strip()


def task_title(task: Dict[str, Any]) -> str:
    return str(task.get("taskShowTitle") or task.get("taskTitle") or task.get("taskType") or "任务")

def task_key(task: Dict[str, Any]) -> str:
    pipe = task.get("pipeExt") or {}
    return str(pipe.get("assignmentId") or task.get("id") or task_title(task))

def browse_body(task: Dict[str, Any], link_id: str) -> Optional[Dict[str, Any]]:
    """能按抓包发出领取请求时返回 body，否则返回 None。"""
    if task.get("taskFinished"):
        return None
    if float_int(task.get("taskDoTimes")) >= float_int(task.get("taskLimitTimes"), 1):
        return None
    task_type = str(task.get("taskType") or "")
    if task_type not in AUTO_TASK_TYPES:
        return None
    if task.get("timeLimitSwitch") not in (1, "1", 2, "2"):
        return None
    pipe = task.get("pipeExt") or {}
    assignment_id = pipe.get("assignmentId") or ""
    if not assignment_id:
        return None
    if task_type == "BROWSE_RTB":
        # 列表一次只给一条。链接和商品号都带 itemType，不按会场任务把链接编码。
        # 做完再拉列表，下一条才出现，次数看 taskLimitTimes。
        items = task.get("taskItemList") or []
        item = items[0] if items and isinstance(items[0], dict) else None
        item_id = str((item or {}).get("itemId") or "")
        if item is None or not item_id:
            return None
        item_pipe = item.get("pipeExt") if isinstance(item.get("pipeExt"), dict) else {}
        return {
            "linkId": link_id,
            "taskId": task.get("id"),
            "itemType": str(item.get("itemType") or "1"),
            "itemId": item_id,
            "channel": 4,
            "pipeExt": {
                "taskType": task_type,
                "assignmentId": assignment_id,
                "itemId": item_pipe.get("itemId") or "",
            },
        }
    if task_type == "EXTERNAL_BROWSE":
        url = str(task.get("taskSourceUrl") or "")
        if not url.startswith("http"):
            return None
        return {
            "linkId": link_id,
            "taskId": task.get("id"),
            "itemId": quote(url, safe=""),
            "channel": 4,
            "pipeExt": {"taskType": task_type, "assignmentId": assignment_id},
            "actFlowCode": "apStartTaskTime",
        }
    items = task.get("taskItemList") or []
    if not items or not isinstance(items[0], dict):
        return None
    item = items[0]
    item_url = str(item.get("itemId") or "")
    if not item_url.startswith("http"):
        return None
    item_pipe = item.get("pipeExt") or {}
    # 任务组件 startTaskTime 会先 encodeURIComponent(itemId)，再补 actFlowCode。
    return {
        "linkId": link_id,
        "taskId": task.get("id"),
        "itemId": quote(item_url, safe=""),
        "taskInsert": bool(item.get("taskInsert")),
        "pipeExt": {
            "taskType": task_type,
            "assignmentId": assignment_id,
            "itemId": item_pipe.get("itemId") or "",
        },
        "channel": 4,
        "actFlowCode": "apStartTaskTime",
    }

def is_blocked(exc: ApiError) -> bool:
    if exc.code in (403, "403"):
        return True
    return "HTTP 403" in str(exc)

def priority_first(accounts: List[Any], priority: List[str]) -> List[Any]:
    """指定被助力的 pin 排到前面，按变量里的顺序。其余号保持原顺序。"""
    placed = set()
    front: List[Any] = []
    for pin in priority:
        for index, profile in enumerate(accounts):
            if index in placed or profile.pt_pin != pin:
                continue
            front.append(profile)
            placed.add(index)
    rest = [profile for index, profile in enumerate(accounts) if index not in placed]
    return front + rest

def main() -> None:
    notify(
        "环境变量 FARM_ASSIST_TIMES：每个号最多被助力的次数。不填则 35 次。每个账号只能助力一次。",
        "环境变量 FARM_ASSIST_PRIORITY：优先被助力的 pt_pin，用 & 或逗号分隔。不填则用 JD_ASSIST_PIN。这些号先跑，跑的时候把助力码写入缓存。",
        "环境变量 FARM_ASSIST_CODE：直接指定的助力码，用 & 或逗号分隔。排在优先号之后。",
        "环境变量 FARM_WATER_SECONDS：成功浇水之间的间隔秒数。不填则 3 秒。",
    )
    accounts = ready_accounts()
    if not accounts:
        raise NoAccounts()
    author_ids = {id(profile) for profile in accounts[:AUTHOR_HELP_COUNT]}
    priority = assist_priority("FARM_ASSIST_PRIORITY")
    accounts = priority_first(accounts, priority)
    order = [profile.pt_pin for profile in accounts]
    random.shuffle(order)
    priority_pins = set(priority)
    priority_left = sum(1 for profile in accounts if profile.pt_pin in priority_pins)
    failed = 0
    total = len(accounts)
    for index, profile in enumerate(accounts, 1):
        if priority_left == 0 and priority:
            warn_missing_priority(priority, INVITE_CACHE)
            priority = []
        name = profile.pt_pin
        cookie = profile.cookie
        print(f"\n======== 账号{index}/{total}：{name} ========")
        try:
            try:
                pool.begin_account()
            except ProxyError as exc:
                print(exc)
                failed += 1
                continue
            from author_tasks import author_code, author_open

            help_author = author_open("东东农场", id(profile) in author_ids)
            codes = plan_assist_codes(INVITE_CACHE, name, help_author, order, author_code())
            labels = assist_labels(INVITE_CACHE, codes)
            shown = "、".join(labels[code] for code in codes) or "无"
            print(f"助力顺序：{shown}（成功{ASSIST_PER_ACCOUNT}次即停，每个号最多被助力{assist_limit()}次）")
            with account_session(profile):
                signed_in = check_login(cookie, index, name)
                if signed_in is LOGIN_HOT:
                    continue
                if not signed_in:
                    failed += 1
                    continue
                ok = run_account(
                    name,
                    lambda cookie=cookie, codes=codes: FarmClient(cookie=cookie, assist_codes=codes).run(codes),
                    retry_seconds=WATER_RETRY_SECONDS,
                    retry_reason="准备重试该账号",
                    errors=(ValueError, ApiError, H5stError),
                )
            if not ok:
                failed += 1
            if index < total:
                time.sleep(3)
        finally:
            if name in priority_pins and priority_left:
                priority_left -= 1
    if priority:
        warn_missing_priority(priority, INVITE_CACHE)
    print(f"\n全部账号处理完毕，失败 {failed}/{total}")
    if failed:
        raise ApiError(f"{failed}/{total} 个账号失败")

if __name__ == "__main__":
    run_entry(main, errors=(ValueError, ApiError, H5stError))
