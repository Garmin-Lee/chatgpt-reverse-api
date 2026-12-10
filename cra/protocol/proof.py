"""sentinel 要的“浏览器环境快照”和工作量证明。

网页版发消息前要先拿一个 chat-requirements 令牌。拿的时候交一份浏览器环境快照（p），
上游可能再要求做一次工作量证明：找一个计数 n，使
    sha3_512(seed + base64(快照，其中第 3 项是 n、第 9 项是 n >> 1))
的前几个字节不大于 difficulty。

快照是一个 25 项的数组，各项的位置由网页版的脚本决定：
    0 屏幕宽+高  1 本地时间字符串  2 JS 堆上限  3 计数  4 UA  5 脚本地址  6 构建号  7 语言  8 语言列表
    9 计数>>1  10 navigator 上的一个属性  11 document 上的一个键  12 window 上的一个键  13 performance.now()
    14 一个 uuid  15 空串  16 CPU 核数  17 timeOrigin  18–23 六个 0  24 浏览器类型（0 是 Chromium）
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

DEFAULT_SCRIPT = "https://chatgpt.com/backend-api/sentinel/sdk.js"
REQUIREMENTS_PREFIX = "gAAAAAC"
PROOF_PREFIX = "gAAAAAB"
MAX_ATTEMPTS = 500_000
_COUNTER, _HALF = "@@cra-counter@@", "@@cra-half@@"

# navigator 上的属性，写法照浏览器里 `${key}−${String(value)}`（中间是 U+2212 减号）
_NAVIGATOR = [
    "hardwareConcurrency−16", "cookieEnabled−true", "onLine−true", "webdriver−false",
    "pdfViewerEnabled−true", "vendor−Google Inc.", "product−Gecko", "appCodeName−Mozilla",
    "language−en-US", "maxTouchPoints−0", "doNotTrack",
    "storage−[object StorageManager]", "locks−[object LockManager]", "gpu−[object GPU]",
    "mediaDevices−[object MediaDevices]", "permissions−[object Permissions]",
    "clipboard−[object Clipboard]", "serviceWorker−[object ServiceWorkerContainer]",
    "userAgentData−[object NavigatorUAData]", "scheduling−[object Scheduling]",
    "sendBeacon−function sendBeacon() { [native code] }",
    "getGamepads−function getGamepads() { [native code] }",
    "javaEnabled−function javaEnabled() { [native code] }",
]
_DOCUMENT = ["location", "_reactListeningk2x5gcq4n1", "__reactContainer$v1o5d9ct0u"]
_WINDOW = [
    "window", "self", "document", "location", "history", "navigator", "screen", "performance",
    "crypto", "localStorage", "sessionStorage", "indexedDB", "caches", "chrome", "visualViewport",
    "innerWidth", "innerHeight", "outerWidth", "devicePixelRatio", "fetch", "atob", "btoa",
    "requestAnimationFrame", "queueMicrotask", "structuredClone", "__NEXT_DATA__", "__reactRouterContext",
]
_SCREENS = [(1920, 1080), (2560, 1440), (1536, 864), (1440, 900), (1680, 1050)]
_CORES = [8, 12, 16, 20]

# 本地时间字符串用的时区：名字 → (相对 UTC 的分钟, JS Date#toString 里的写法)
TIMEZONES = {
    "Asia/Shanghai": (480, "China Standard Time"),
    "Asia/Taipei": (480, "Taipei Standard Time"),
    "Asia/Hong_Kong": (480, "Hong Kong Standard Time"),
    "Asia/Tokyo": (540, "Japan Standard Time"),
    "Asia/Singapore": (480, "Singapore Standard Time"),
    "Europe/London": (0, "Greenwich Mean Time"),
    "Europe/Berlin": (60, "Central European Standard Time"),
    "America/New_York": (-300, "Eastern Standard Time"),
    "America/Chicago": (-360, "Central Standard Time"),
    "America/Los_Angeles": (-480, "Pacific Standard Time"),
    "UTC": (0, "Coordinated Universal Time"),
}


def timezone_info(name: str) -> tuple[int, str]:
    return TIMEZONES.get(name, TIMEZONES["Asia/Shanghai"])


def js_date_string(tz_name: str, now: float | None = None) -> str:
    offset, label = timezone_info(tz_name)
    moment = datetime.fromtimestamp(time.time() if now is None else now, timezone(timedelta(minutes=offset)))
    sign = "+" if offset >= 0 else "-"
    return moment.strftime("%a %b %d %Y %H:%M:%S") + " GMT%s%02d%02d (%s)" % (sign, abs(offset) // 60, abs(offset) % 60, label)


@dataclass
class BrowserEnv:
    """一个浏览器页面的样子。同一个账号的请求用同一份，像是同一个标签页。"""

    user_agent: str
    timezone_name: str = "Asia/Shanghai"
    scripts: list[str] = field(default_factory=lambda: [DEFAULT_SCRIPT])
    build: str = ""
    language: str = "en-US"
    languages: str = "en-US,en"
    screen: tuple[int, int] = field(default_factory=lambda: random.choice(_SCREENS))
    cores: int = field(default_factory=lambda: random.choice(_CORES))
    started: float = field(default_factory=lambda: time.time() - random.uniform(5, 90))

    def snapshot(self, counter: object = 0, half: object = 0) -> list[object]:
        elapsed_ms = (time.time() - self.started) * 1000
        return [
            self.screen[0] + self.screen[1],
            js_date_string(self.timezone_name),
            4294705152,
            counter,
            self.user_agent,
            random.choice(self.scripts) if self.scripts else DEFAULT_SCRIPT,
            self.build,
            self.language,
            self.languages,
            half,
            random.choice(_NAVIGATOR),
            random.choice(_DOCUMENT),
            random.choice(_WINDOW),
            round(elapsed_ms + random.random(), 3),
            str(uuid.uuid4()),
            "",
            self.cores,
            round(self.started * 1000, 1),
            0, 0, 0, 0, 0, 0,
            0,
        ]


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def requirements_token(env: BrowserEnv) -> str:
    """prepare 时交的 p：不用算，快照本身 base64。"""
    return REQUIREMENTS_PREFIX + base64.b64encode(_compact(env.snapshot()).encode()).decode()


def _template(env: BrowserEnv) -> tuple[bytes, bytes, bytes]:
    """快照序列化一次，切成 计数前 / 两个计数之间 / 计数后 三段，循环里只拼数字。"""
    text = _compact(env.snapshot(_COUNTER, _HALF))
    head, rest = text.split('"' + _COUNTER + '"', 1)
    middle, tail = rest.split('"' + _HALF + '"', 1)
    return head.encode(), middle.encode(), tail.encode()


def solve(seed: str, difficulty: str, env: BrowserEnv, limit: int = MAX_ATTEMPTS) -> str | None:
    """找到答案返回 base64 后的快照，找不到返回 None。"""
    try:
        target = bytes.fromhex(difficulty)
    except ValueError:
        return None
    width = len(target)
    seed_bytes = seed.encode()
    head, middle, tail = _template(env)
    sha3 = hashlib.sha3_512
    b64 = base64.b64encode
    for n in range(limit):
        encoded = b64(head + str(n).encode() + middle + str(n >> 1).encode() + tail)
        if sha3(seed_bytes + encoded).digest()[:width] <= target:
            return encoded.decode()
    return None


def proof_token(seed: str, difficulty: str, env: BrowserEnv, limit: int = MAX_ATTEMPTS) -> str:
    answer = solve(seed, difficulty, env, limit)
    if answer is None:
        raise ValueError("工作量证明没算出来（difficulty=%s）" % difficulty)
    return PROOF_PREFIX + answer
