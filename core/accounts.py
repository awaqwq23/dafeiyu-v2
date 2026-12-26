"""Owner-managed credentials and low-frequency account checks."""

import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from time import monotonic
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from sensors.base import BROWSER_SLOT, detect_risk_signals

from .config import Config, read_account_file
from .db import Database, timestamp
from .logging_setup import EventLogger

PLATFORMS = ("opendesign", "qq", "bilibili", "xiaoheihe", "tieba")
TIEBA_ACCOUNT_PAGE = "https://tieba.baidu.com/index.html"
LOGIN_URLS = {
    "bilibili": "https://passport.bilibili.com/login",
    "xiaoheihe": "https://www.xiaoheihe.cn",
    "tieba": "https://passport.baidu.com/v2/?login&u=https%3A%2F%2Ftieba.baidu.com%2Findex.html",
    "qq": "http://127.0.0.1:6185",
    "opendesign": "https://open-design.ai",
}
DOCKER_QQ_LOGIN = "http://127.0.0.1:16080/vnc.html?autoconnect=1&resize=scale"
DOCKER_ASTRBOT_PANEL = "http://127.0.0.1:16185/"
COOKIE_DOMAINS = {"bilibili": "bilibili.com", "xiaoheihe": "xiaoheihe.cn", "tieba": "baidu.com"}
BILIBILI_NAV = "https://api.bilibili.com/x/web-interface/nav"
BILIBILI_QR = "https://passport.bilibili.com/x/passport-login/web/qrcode/"
XIAOHEIHE_ACCOUNT = "https://api.xiaoheihe.cn/account/restore_login"
BILIBILI_LOGIN_COOKIES = {"SESSDATA", "DedeUserID", "DedeUserID__ckMd5", "bili_jct"}
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
RISK_HTTP = {401, 403, 412, 429}
QR_STATUS = {86101: "waiting", 86090: "scanned", 86038: "expired", 0: "confirmed"}


def desktop_login_supported() -> bool:
    return not (os.getenv("DAFEIYU_DOCKER_COMPOSE") == "1"
                or sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
                or os.name == "nt" and os.getenv("SESSIONNAME", "").lower() == "services")


def _mask(value: str) -> str:
    return "****" + (value[-4:] if len(value) > 4 else "")


def _web_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _belongs_to(host: str | None, domain: str) -> bool:
    host = (host or "").lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def _platform_name(platform: str) -> None:
    if platform not in PLATFORMS:
        raise ValueError(f"unknown account platform: {platform}")


class AccountManager:
    def __init__(self, config: Config, db: Database | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.db = db
        self.transport = transport
        self.log = EventLogger(__name__)
        self._lock = RLock()
        self._checks = {platform: {} for platform in PLATFORMS}
        self._check_locks = {platform: asyncio.Lock() for platform in PLATFORMS}
        self._versions = dict.fromkeys(PLATFORMS, 0)
        self._breakers = {}
        self._heartbeat = None
        self._qq_last_monotonic = None
        self._browser_windows = set()
        self._disconnect_events = {}

    def _path(self, name: str):
        return self.config.data_dir / "accounts" / name

    def _save_file(self, path: Path, data: dict) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = type(path)(file.name)
            try:
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
                file.close()
                temporary.replace(path)
            finally:
                file.close()
                temporary.unlink(missing_ok=True)

    def _breakers_state(self) -> dict:
        return self.db.get_state("platform_circuit_breakers", {}) if self.db else self._breakers

    def _set_breaker(self, platform: str, reason: str = "") -> None:
        with self._lock:
            if self.db:
                with self.db.transaction():
                    self._update_breaker(platform, reason, self._breakers_state())
            else:
                self._update_breaker(platform, reason, self._breakers)

    def _update_breaker(self, platform: str, reason: str, breakers: dict) -> None:
        if reason:
            breakers[platform] = {"tripped": True, "reason": reason}
        else:
            breakers.pop(platform, None)
        if self.db:
            self.db.set_state("platform_circuit_breakers", breakers)
        self.log.transition(f"{platform}_circuit_breaker", reason or "clear")

    def get_cookie_header(self, platform: str) -> str:
        _platform_name(platform)
        stored = read_account_file(self._path("cookies.json")).get(platform, "")
        cookie = stored.get("cookie", "") if isinstance(stored, dict) else stored
        return cookie if isinstance(cookie, str) else ""

    def _qq_recent(self) -> bool:
        heartbeat = self.db.get_state("qq_heartbeat") if self.db else self._heartbeat
        if heartbeat and heartbeat["online"]:
            age = datetime.now(UTC) - datetime.fromisoformat(heartbeat["at"])
            if timedelta(seconds=-30) <= age <= timedelta(seconds=90):
                return True
            last = self._qq_last_monotonic
            return last is not None and monotonic() - last <= 90
        return False

    def _qq_urls(self, field: str) -> list[str]:
        settings = self.config.settings
        return list(dict.fromkeys(url for url in [
            getattr(settings.platforms.get("qq"), field, ""),
            *(getattr(settings.supervisor.services.get(service), field, "")
              for service in ("neronet", "astrbot")),
        ] if url))

    def record_qq_heartbeat(self, meta: Mapping) -> dict:
        now_online = meta.get("online", meta.get("connected", True)) is True
        bot_qq = str(meta.get("bot_qq") or meta.get("self_id") or "").strip()
        with self._lock:
            prev = self.db.get_state("qq_heartbeat") if self.db else self._heartbeat
            was_online = self._qq_recent()
            prev_bot = str((prev or {}).get("bot_qq") or "").strip()
            if not bot_qq:
                bot_qq = prev_bot or getattr(self.config.settings.platforms.get("qq"), "bot_qq", "")
            switched = bool(bot_qq and prev_bot and bot_qq != prev_bot)
            heartbeat = {"online": now_online, "bot_qq": bot_qq, "at": timestamp()}
            if self.db:
                self.db.set_state("qq_heartbeat", heartbeat)
            else:
                self._heartbeat = heartbeat
            self._qq_last_monotonic = monotonic() if now_online else None
        return {"was_online": was_online, "now_online": now_online, "bot_qq": bot_qq, "switched_account": switched}

    def _status(self, platform: str) -> dict:
        settings = self.config.settings
        mode = getattr(settings.platforms.get(platform), "mode", "auto")
        webui = None
        if platform == "opendesign":
            credential = self.config.api_key
            label = _mask(credential) if credential else ""
        elif platform == "qq":
            credential = settings.owner.qq_id
            hb = self.db.get_state("qq_heartbeat") if self.db else self._heartbeat
            bot_qq = str((hb or {}).get("bot_qq") or getattr(settings.platforms.get("qq"), "bot_qq", "") or "").strip()
            parts = []
            if bot_qq:
                parts.append(f"登录QQ {bot_qq}")
            if credential:
                parts.append(f"主人 {_mask(credential)}")
            label = " / ".join(parts)
            qq = read_account_file(self._path("secrets.json")).get("qq", {})
            urls = [qq.get("webui_url", "") if isinstance(qq, dict) else "", *self._qq_urls("webui_url")]
            webui = next((safe for url in urls if (safe := _web_url(url))), None)
        else:
            credential = self.get_cookie_header(platform)
            label = "Cookie 已配置" if credential else ""
        breaker = self._breakers_state().get(platform) or {}
        checked = self._checks[platform]
        if "session_digest" in checked and checked["session_digest"] != sha256(credential.encode()).digest():
            checked = {}
        tripped = bool(breaker.get("tripped", True)) if isinstance(breaker, dict) and breaker else bool(breaker)
        configured = bool(credential or (platform == "qq" and (webui or self._qq_urls("health_url"))))
        bridge_online = self._qq_recent() if platform == "qq" else False
        docker_qq = platform == "qq" and os.getenv("DAFEIYU_DOCKER_COMPOSE") == "1"
        login_url = webui or LOGIN_URLS[platform]
        if docker_qq and (not webui or webui in {LOGIN_URLS["qq"], "http://127.0.0.1:6185/",
                                                "http://127.0.0.1:16080/vnc.html"}):
            login_url = DOCKER_QQ_LOGIN
        return {
            "configured": configured,
            "account_label": checked.get("account_label", label),
            "last_checked_at": checked.get("last_checked_at"),
            "last_verified_at": checked.get("last_verified_at"),
            "circuit_breaker_tripped": tripped,
            "circuit_breaker_reason": (breaker.get("reason", "") if isinstance(breaker, dict) else ""),
            "mode": mode,
            "webui_url": webui,
            "login_url": login_url,
            "desktop_login_supported": platform != "opendesign" and desktop_login_supported(),
            **({"astrbot_url": DOCKER_ASTRBOT_PANEL} if docker_qq else {}),
            **{key: checked[key] for key in ("model_count", "error", "health_reachable") if key in checked},
            "online": bool(checked.get("online", False) or bridge_online) and not tripped and mode != "off",
            "logged_in": bool(bridge_online if platform == "qq" else checked.get("logged_in", False))
                         and not tripped and mode != "off",
            "risk_alert": tripped,
        }

    def get_all_status(self) -> dict[str, dict]:
        with self._lock:
            return {platform: self._status(platform) for platform in PLATFORMS}

    def record_disconnect(self, platform: str, reason: str) -> None:
        _platform_name(platform)
        event = {"at": timestamp(), "reason": reason}
        with self._lock:
            if self.db is None:
                self._disconnect_events[platform] = (
                    self._disconnect_events.get(platform, []) + [event]
                )[-100:]
                return
            with self.db.transaction():
                events = self.db.get_state("disconnect_events", {})
                events[platform] = (events.get(platform, []) + [event])[-100:]
                self.db.set_state("disconnect_events", events)

    def get_disconnect_stats(self, platform: str) -> dict:
        _platform_name(platform)
        with self._lock:
            state = (self.db.get_state("disconnect_events", {}) if self.db is not None
                     else self._disconnect_events)
            events = state.get(platform, [])
        now = datetime.now(UTC)
        ages = [now - datetime.fromisoformat(event["at"]) for event in events]
        count_24h = sum(timedelta(0) <= age <= timedelta(days=1) for age in ages)
        last = events[-1] if events else {}
        return {
            "count_24h": count_24h,
            "count_7d": sum(timedelta(0) <= age <= timedelta(days=7) for age in ages),
            "last_disconnect_at": last.get("at"),
            "last_reason": last.get("reason", ""),
            "frequent_warning": count_24h >= 3,
            "auto_relogin_ready": False,
        }

    def get_login_session_state(self) -> dict:
        try:
            state = read_account_file(self.config.data_dir / "login_session.json")
        except (OSError, ValueError):
            state = {}
        return state or {"active": False, "platform": "", "memory_override": False}

    def begin_login_session(self, platform: str) -> dict:
        _platform_name(platform)
        state = {"active": True, "platform": platform, "started_at": timestamp(),
                 "memory_override": True}
        self._save_file(self.config.data_dir / "login_session.json", state)
        return state

    def end_login_session(self) -> dict:
        state = {"active": False, "platform": "", "memory_override": False, "ended_at": timestamp()}
        self._save_file(self.config.data_dir / "login_session.json", state)
        return state

    def save_credentials(self, platform: str, payload: Mapping) -> dict:
        _platform_name(platform)
        cookie_platform = platform in COOKIE_DOMAINS
        name = "cookies.json" if cookie_platform else "secrets.json"
        fields = ("cookie",) if cookie_platform else (
            ("api_key",) if platform == "opendesign" else ("owner_qq", "webui_url")
        )
        values = {}
        for field in fields:
            if field not in payload:
                continue
            value = payload[field]
            if isinstance(value, int) and not isinstance(value, bool) and field == "owner_qq":
                value = str(value)
            if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
                raise ValueError(f"invalid {field}")
            value = value.strip()
            if field in {"cookie", "api_key"} and not value.isascii():
                raise ValueError(f"invalid {field}")
            if field == "owner_qq" and value and not re.fullmatch(r"[0-9]+", value):
                raise ValueError("invalid owner_qq")
            if field == "webui_url" and value and not _web_url(value):
                raise ValueError("webui_url must be an HTTP(S) URL without credentials")
            values[field] = value
        with self._lock:
            if values:
                old = read_account_file(self._path(name))
                existing = old.get(platform, {})
                old[platform] = values["cookie"] if cookie_platform else {
                    **(existing if isinstance(existing, dict) else {}), **values,
                }
                if platform == "opendesign":
                    old.pop("OPENDESIGN_API_KEY", None)
                self._save_file(self._path(name), old)
                self._versions[platform] += 1
                self._checks[platform] = {}
                if not cookie_platform:
                    self.config.reload()
            if payload.get("clear_circuit_breaker") is True:
                self._set_breaker(platform)
                self._versions[platform] += 1
                self._checks[platform] = {}
            return self._status(platform)

    def _client(self, *, timeout: float = 10, trust_env: bool = False) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, trust_env=trust_env, transport=self.transport,
                                 headers={"User-Agent": USER_AGENT})

    async def _probe(self, platform: str, credential: str) -> dict:
        if platform == "opendesign":
            if not credential:
                return {"error": "OpenDesign API key is missing", "model_count": 0}
            provider = self.config.settings.opendesign
            async with self._client(timeout=provider.timeout_sec, trust_env=not provider.bypass_proxy) as client:
                response = await client.get(provider.base_url.rstrip("/") + "/models",
                                            headers={"Authorization": f"Bearer {credential}"})
                response.raise_for_status()
                models = response.json()["data"]
                if not isinstance(models, list):
                    raise ValueError("invalid models response")
                return {"online": True, "logged_in": True, "model_count": len(models)}

        async with self._client() as client:
            if platform == "qq":
                reachable = False
                urls = self._qq_urls("health_url")
                for url in urls:
                    try:
                        reachable |= (await client.get(url)).is_success
                    except (httpx.HTTPError, httpx.InvalidURL):
                        continue
                return {"online": reachable, "health_reachable": reachable,
                        "error": "QQ health probe failed" if urls and not reachable else None}
            if not credential:
                return {"error": "Cookie is missing"}
            if platform == "bilibili":
                url = BILIBILI_NAV
            else:
                url = getattr(self.config.settings.platforms.get(platform), "health_url", "")
                url = url or {"xiaoheihe": XIAOHEIHE_ACCOUNT, "tieba": TIEBA_ACCOUNT_PAGE}[platform]
                parts = urlsplit(url)
                if not _web_url(url) or parts.scheme != "https" or not _belongs_to(
                    parts.hostname, COOKIE_DOMAINS[platform],
                ):
                    return {"error": "invalid platform health URL"}
            req_headers = {"Cookie": credential}
            params = None
            if platform == "bilibili":
                req_headers["Referer"] = "https://www.bilibili.com/"
                req_headers["Origin"] = "https://www.bilibili.com"
            if url == XIAOHEIHE_ACCOUNT:
                req_headers.update(Referer="https://www.xiaoheihe.cn/", Origin="https://www.xiaoheihe.cn",
                                   Accept="application/json")
                params = {"os_type": "web", "app": "heybox", "client_type": "web"}
            response = await client.get(url, headers=req_headers, params=params)
            if response.status_code in RISK_HTTP:
                return {"risk": f"HTTP {response.status_code}"}
            if platform == "bilibili":
                response.raise_for_status()
                payload = response.json()
                if payload.get("code") in {-101, -352, -412, -799}:
                    return {"risk": "Bilibili login expired or access restricted"}
                data = payload.get("data")
                if not isinstance(data, dict) or type(data.get("isLogin")) is not bool:
                    return {"error": "invalid Bilibili login status"}
                if not data["isLogin"]:
                    return {"online": True, "risk": "Bilibili login expired"}
                mid = str(data.get("mid") or "")
                label = str(data.get("uname") or "Bilibili")[:80]
                return {"online": True, "logged_in": True,
                        "account_label": f"{label} ({_mask(mid)})" if mid else label}

            if url == XIAOHEIHE_ACCOUNT:
                response.raise_for_status()
                result = response.json().get("result") or {}
                profile = result.get("profile") or {}
                detail = result.get("account_detail") or {}
                uid = str(profile.get("heybox_id") or detail.get("userid") or result.get("heybox_id") or "")
                if not uid.isascii() or not uid.isdigit() or int(uid) == 0:
                    return {"online": True, "error": "小黑盒未返回已登录账号，请重新登录。"}
                name = str(profile.get("nickname") or detail.get("username") or "小黑盒").strip()[:80]
                return {"online": True, "logged_in": True, "account_label": f"{name} ({_mask(uid)})"}

            if url == TIEBA_ACCOUNT_PAGE and response.is_success:
                page = BeautifulSoup(response.text, "html.parser")
                user = page.select_one("#com_userbar .u_username_title, #com_userbar .u_name")
                if user and (name := user.get_text(strip=True)[:80]):
                    return {"online": True, "logged_in": True, "account_label": name}
                if page.title and "安全验证" in page.title.get_text(strip=True):
                    return {"risk": "百度安全验证"}
                return await self._tieba_profile(credential)

            location = response.headers.get("location", "").lower()
            sample = response.text[:4000].lower()
            if re.search(r"captcha|verify|login", location) or re.search(
                r"captcha|安全验证|访问受限|访问被拒绝|请先登录", sample,
            ):
                return {"risk": "Login or CAPTCHA challenge"}
            if response.is_redirect:
                return {"error": "Unexpected probe redirect"}
            response.raise_for_status()
            return {"online": True}

    async def _tieba_profile(self, credential: str) -> dict:
        unknown = {"online": True, "error": "贴吧网页未显示已登录账号，请检查会话或登录验证。"}
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            return unknown
        cookie_items = []
        for pair in credential.split(";"):
            name, sep, value = pair.strip().partition("=")
            if sep and re.fullmatch(r"[A-Za-z0-9_!#$%&'*+.^`|~-]+", name):
                cookie_items.append({"name": name, "value": value, "url": TIEBA_ACCOUNT_PAGE})
        try:
            async with BROWSER_SLOT, async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(service_workers="block")
                    await context.add_cookies(cookie_items)
                    page = await context.new_page()
                    response = await page.goto("https://tieba.baidu.com/home/main", wait_until="domcontentloaded", timeout=9000)
                    risk = detect_risk_signals(response.status if response else 200, await page.title(), page.url)
                    if risk:
                        return {"risk": risk.reason}
                    await page.locator(".user-name").first.wait_for(timeout=5500)
                    title = (await page.title()).strip()
                    if title.endswith("-百度贴吧"):
                        name = title.removesuffix("-百度贴吧").strip()[:80]
                        if name:
                            return {"online": True, "logged_in": True, "account_label": name}
                finally:
                    await browser.close()
        except (Error, OSError):
            return unknown
        return unknown

    async def check_platform(self, platform: str) -> dict:
        _platform_name(platform)
        async with self._check_locks[platform]:
            return await self._check_platform(platform)

    async def _check_platform(self, platform: str) -> dict:
        with self._lock:
            status = self._status(platform)
            if status["circuit_breaker_tripped"] or status["mode"] == "off":
                return status
            version = self._versions[platform]
            credential = self.config.api_key if platform == "opendesign" else self.get_cookie_header(platform)
        try:
            check = await self._probe(platform, credential)
        except httpx.HTTPStatusError as exc:
            check = {"error": f"HTTP {exc.response.status_code}"}
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError) as exc:
            check = {"error": type(exc).__name__}
        with self._lock:
            if version != self._versions[platform]:
                return self._status(platform)
            if platform in COOKIE_DOMAINS and credential != self.get_cookie_header(platform):
                return self._status(platform)
            previous = self._status(platform)
            if previous["circuit_breaker_tripped"]:
                return previous
            was_online = previous["online"] or self._checks[platform].get("observed_online", False)
            risk = check.pop("risk", "")
            if risk:
                self._set_breaker(platform, risk)
                check["error"] = risk
            if check.get("error"):
                self.log.error_once(f"check_{platform}", check["error"])
            else:
                self.log.recovered(f"check_{platform}")
            checked_at = timestamp()
            if platform in COOKIE_DOMAINS:
                digest = sha256(credential.encode()).digest()
                check["session_digest"] = digest
                last = self._checks[platform]
                if check.get("logged_in"):
                    check["last_verified_at"] = checked_at
                elif last.get("session_digest") == digest and last.get("last_verified_at") and last.get("account_label"):
                    check["account_label"] = last["account_label"]
                    check["last_verified_at"] = last["last_verified_at"]
            self._checks[platform] = {**check, "last_checked_at": checked_at}
            status = self._status(platform)
            self._checks[platform]["observed_online"] = status["online"]
            if risk or (was_online and not status["online"]):
                self.record_disconnect(platform, check.get("error") or "Platform went offline")
            return status

    async def check_all(self) -> dict[str, dict]:
        return dict(zip(PLATFORMS, await asyncio.gather(*(self.check_platform(p) for p in PLATFORMS))))

    async def start_bilibili_qr(self) -> dict:
        try:
            async with self._client() as client:
                response = await client.get(BILIBILI_QR + "generate")
                response.raise_for_status()
                payload = response.json()
            if payload["code"] == 0:
                data = payload["data"]
                if (_web_url(data["url"]) and isinstance(data["qrcode_key"], str)
                        and data["qrcode_key"]):
                    return {"ok": True, "url": data["url"], "qrcode_key": data["qrcode_key"]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return {"ok": False, "error": "Bilibili QR generation failed"}

    async def poll_bilibili_qr(self, qrcode_key: str) -> dict:
        if not qrcode_key:
            return {"ok": False, "status": "error", "error": "QR key is missing"}
        try:
            async with self._client() as client:
                response = await client.get(BILIBILI_QR + "poll", params={"qrcode_key": qrcode_key})
                response.raise_for_status()
                payload = response.json()
                if payload["code"] != 0:
                    raise ValueError("unexpected QR response")
                data = payload["data"]
                status = QR_STATUS[data["code"]]
                if status != "confirmed":
                    return {"ok": True, "status": status}
                cookies = {c.name: c.value for c in client.cookies.jar
                           if c.name in BILIBILI_LOGIN_COOKIES and _belongs_to(c.domain, "bilibili.com")}
                # Some confirmations deliver the same cookies through the cross-domain URL.
                callback = urlsplit(data.get("url") or "")
                if callback.scheme == "https" and callback.hostname == "passport.biligame.com":
                    values = parse_qs(callback.query)
                    for name in BILIBILI_LOGIN_COOKIES:
                        if name not in cookies and name in values:
                            cookies[name] = values[name][0]
            if not cookies.get("SESSDATA"):
                return {"ok": False, "status": status, "logged_in": False,
                        "error": "Bilibili confirmed the scan without a session cookie"}
            header = "; ".join(f"{name}={value}" for name, value in cookies.items())
            label = _mask(cookies["DedeUserID"]) if cookies.get("DedeUserID") else "Bilibili"
            with self._lock:
                self.save_credentials("bilibili", {"cookie": header, "clear_circuit_breaker": True})
                self._checks["bilibili"] = {"logged_in": True, "online": True, "account_label": label,
                                          "session_digest": sha256(header.encode()).digest(), "last_checked_at": timestamp()}
                return {"ok": True, "status": status, **self._status("bilibili")}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return {"ok": False, "status": "error", "error": "Bilibili QR check failed"}

    async def open_local_login_window(self, platform: str) -> dict:
        """Call from the authenticated owner console when the owner requests a window."""
        _platform_name(platform)
        url = self.get_all_status()[platform]["login_url"]
        if not desktop_login_supported():
            return {"ok": False, "message": "当前环境无桌面，B站可使用原生扫码，其他平台可手动导入凭据"}
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            return {"ok": False, "message": "本机未安装 Playwright，无法打开登录窗口"}

        if self._browser_windows:
            return {"ok": False, "message": "该平台的登录窗口已打开"}
        self._browser_windows.add(platform)
        profile = self.config.data_dir / "browser_profiles" / platform
        cookies = {}
        try:
            profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                self.begin_login_session(platform)
                async with async_playwright() as browser:
                    context = None
                    last_exc = None
                    for launch_kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
                        try:
                            context = await browser.chromium.launch_persistent_context(
                                str(profile), headless=False, **launch_kwargs,
                            )
                            break
                        except Error as exc:
                            last_exc = exc
                            msg = str(exc).lower()
                            if "executable doesn't exist" not in msg and "not found" not in msg:
                                raise
                    if context is None:
                        raise last_exc
                    try:
                        page = context.pages[0] if context.pages else await context.new_page()
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                        except Error as nav_exc:
                            nav_msg = str(nav_exc)
                            if "ERR_CONNECTION_REFUSED" in nav_msg or "ERR_NAME_NOT_RESOLVED" in nav_msg:
                                return {
                                    "ok": False,
                                    "message": f"浏览器已拉起，但目标地址无法访问（{url}）。如为 QQ/AstrBot 面板请先启动对应服务或在下方保存正确的面板地址。",
                                }
                            raise
                        domain = COOKIE_DOMAINS.get(platform)
                        while context.pages:
                            if domain:
                                try:
                                    raw_cookies = await context.cookies()
                                except TypeError:
                                    raw_cookies = await context.cookies([url])
                                latest = {c["name"]: c["value"] for c in raw_cookies
                                          if _belongs_to(c.get("domain", ""), domain)}
                                if latest:
                                    cookies = latest
                            await asyncio.sleep(1)
                    except Error:
                        if context.pages:
                            raise
                    finally:
                        try:
                            await context.close()
                        except Error:
                            pass
            finally:
                self.end_login_session()
            if cookies:
                header = "; ".join(f"{name}={value}" for name, value in cookies.items())
                self.save_credentials(platform, {"cookie": header, "clear_circuit_breaker": True})
            return {"ok": True, "message": "登录窗口已关闭", "cookies_saved": bool(cookies)}
        except (Error, OSError, ValueError) as exc:
            brief = str(exc).splitlines()[0][:140] if str(exc) else type(exc).__name__
            self.log.action_failure("open_local_login_window", f"{type(exc).__name__}: {brief}")
            return {"ok": False, "message": f"登录窗口启动或保存失败：{brief}"}
        finally:
            self._browser_windows.discard(platform)

