"""Shared results, risk detection, and request pacing."""

from collections.abc import Mapping
import asyncio
from dataclasses import dataclass, field, asdict
from datetime import UTC, datetime
import random
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

BROWSER_SLOT = asyncio.Semaphore(1)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class BrowseItem:
    platform: str
    title: str
    summary: str
    url: str
    author: str = ""
    stats: dict[str, int | str] = field(default_factory=dict)
    raw_excerpt: str = ""
    fetched_at: str = field(default_factory=utc_now)
    target_id: str = ""


@dataclass
class RiskAlert:
    platform: str
    reason: str
    detail: str
    needs_owner_action: bool = True


@dataclass
class SensorResult:
    platform: str
    ok: bool
    items: list[BrowseItem] = field(default_factory=list)
    risk_alert: RiskAlert | None = None
    error: str | None = None
    draft_id: int | None = None


RISK_TEXT = (
    "验证码", "安全验证", "人机验证", "请先登录", "访问受限", "风控", "账号异常",
    "登录后查看", "verify you are human", "captcha required",
)
RISK_PATH = re.compile(r"(?:^|[/_-])(?:captcha|verify|verification|challenge|login|signin)(?:[/_.-]|$)", re.I)
PLATFORM_DOMAINS = {
    "bilibili": "bilibili.com", "xiaoheihe": "xiaoheihe.cn", "tieba": "baidu.com",
}
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def platform_for_url(url: str) -> str:
    host = urlsplit(url).hostname or ""
    for platform, domain in PLATFORM_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return "web"


def detect_risk_signals(status_code: int, text: str, url: str = "") -> RiskAlert | None:
    platform = platform_for_url(url)
    if status_code in {403, 412, 429}:
        return RiskAlert(platform, f"HTTP {status_code}", "访问被拒绝或限流，请在控制台检查。")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if host.split(".")[0] in {"wappass", "passport", "accounts"} or RISK_PATH.search(parsed.path):
        return RiskAlert(platform, "verification_or_login", "网址指向验证或登录页面。")
    signal = next((word for word in RISK_TEXT if word in text.casefold()), None)
    if signal:
        return RiskAlert(platform, "verification_or_login", f"页面提示「{signal}」。")
    return None


def value(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def clean_text(text: str, limit: int = 4000) -> str:
    return " ".join(text.split())[:limit]


def valid_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def risk_result(platform: str, alert: RiskAlert) -> SensorResult:
    return SensorResult(platform, False, risk_alert=RiskAlert(platform, alert.reason, alert.detail))


def page_risk(status: int, body: str, url: str) -> RiskAlert | None:
    alert = detect_risk_signals(status, "", url)
    if alert is not None:
        return alert
    if "<" in body:
        body = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)
    return detect_risk_signals(status, body, url)


async def read_http(platform, url, *, cookie="", params=None, referer="", timeout=15):
    """Return the final response or a SensorResult for an interrupted read."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    try:
        async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=False) as client:
            destination = httpx.URL(url)
            original_origin = (destination.scheme, destination.host, destination.port)
            for _ in range(6):
                alert = detect_risk_signals(200, "", str(destination))
                if alert:
                    return risk_result(platform, alert)
                origin = (destination.scheme, destination.host, destination.port)
                request_headers = {"Cookie": cookie} if cookie and origin == original_origin else {}
                response = await client.get(destination, params=params, headers=request_headers)
                alert = detect_risk_signals(response.status_code, "", str(response.url))
                if alert:
                    return risk_result(platform, alert)
                if not response.has_redirect_location:
                    if platform != "bilibili" or "json" not in response.headers.get("content-type", ""):
                        alert = page_risk(response.status_code, response.text, str(response.url))
                        if alert:
                            return risk_result(platform, alert)
                    response.raise_for_status()
                    return response
                target = urljoin(str(response.url), response.headers["location"])
                if not valid_http_url(target):
                    return SensorResult(platform, False, error="无效的跳转网址")
                destination, params = httpx.URL(target), None
    except httpx.HTTPStatusError as exc:
        return SensorResult(platform, False, error=f"HTTP {exc.response.status_code}")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        return SensorResult(platform, False, error=type(exc).__name__)
    return SensorResult(platform, False, error="网页跳转次数过多")


class RiskControlGuard:
    STATE_KEY = "platform_circuit_breakers"

    def __init__(self, platforms=None, db=None):
        self.platforms = platforms or {}
        self.db = db
        self._tripped = {}
        self._busy = set()
        self._next_action = {}

    def _mode(self, platform):
        configured = value(self.platforms, platform, "off")
        return configured if isinstance(configured, str) else value(configured, "mode", "off")

    def _available(self, platform):
        return (platform not in self._busy and not self.is_tripped(platform)
                and time.monotonic() >= self._next_action.get(platform, 0))

    def can_browse(self, platform) -> bool:
        return self._mode(platform) in {"read_only", "draft_only", "auto"} and self._available(platform)

    def start_browse(self, platform) -> bool:
        if not self.can_browse(platform):
            return False
        interval = max(0.0, float(value(value(self.platforms, platform), "min_action_interval_sec", 0)))
        self._next_action[platform] = time.monotonic() + interval * random.uniform(0.75, 1.25)
        self._busy.add(platform)
        return True

    def finish_browse(self, platform) -> None:
        self._busy.discard(platform)

    def can_write(self, platform) -> str:
        if not self._available(platform):
            return "deny"
        return {"auto": "allow", "draft_only": "draft"}.get(self._mode(platform), "deny")

    def trip(self, platform, reason: str | RiskAlert, detail: str = "") -> None:
        alert = reason if isinstance(reason, RiskAlert) else RiskAlert(platform, reason, detail)
        state = self.get_state()
        state[platform] = asdict(alert)
        self._save(state)

    def clear(self, platform) -> None:
        state = self.get_state()
        state.pop(platform, None)
        self._save(state)

    def is_tripped(self, platform) -> bool:
        return platform in self.get_state()

    def get_state(self, platform=None) -> dict:
        state = self.db.get_state(self.STATE_KEY, {}) if hasattr(self.db, "get_state") else self._tripped
        if platform is not None:
            return dict(state.get(platform, {}))
        return {key: dict(alert) for key, alert in state.items()}

    def _save(self, state):
        self._tripped = state
        if hasattr(self.db, "set_state"):
            self.db.set_state(self.STATE_KEY, state)
