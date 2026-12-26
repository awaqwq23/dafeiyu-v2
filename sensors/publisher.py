"""Publish one explicit draft and stop immediately on verification signals."""

import asyncio
import json
import math
import random
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from .base import RiskControlGuard, USER_AGENT, detect_risk_signals, value


class GlobalOutboundPacer:
    def __init__(self, min_interval_sec=10.0, jitter_max_sec=4.0, *,
                 clock=time.monotonic, sleep=asyncio.sleep):
        if not math.isfinite(min_interval_sec) or min_interval_sec < 10:
            raise ValueError("outbound interval must be finite and at least 10 seconds")
        if not math.isfinite(jitter_max_sec) or jitter_max_sec < 0:
            raise ValueError("outbound jitter must be finite and nonnegative")
        self.min_interval_sec = min_interval_sec
        self.jitter_max_sec = jitter_max_sec
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_send = None

    async def send(self, operation, *args, **kwargs):
        async with self._lock:
            if self._next_send is not None:
                while (remaining := self._next_send - self._clock()) > 0:
                    await self._sleep(remaining)
            try:
                return await operation(*args, **kwargs)
            finally:
                self._next_send = self._clock() + self.min_interval_sec + random.uniform(0, self.jitter_max_sec)


def extract_cookie_value(cookie_header, key):
    for part in cookie_header.split(";"):
        name, _, token = part.strip().partition("=")
        if name.strip() == key:
            return token.strip().strip('"')
    return ""


def extract_bilibili_oid(url_or_id):
    raw = str(url_or_id or "").strip()
    match = re.fullmatch(r"(?:av)?([1-9][0-9]*)", raw, re.I)
    if match:
        return match[1]
    try:
        url = urlsplit(raw)
        if url.hostname in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
            match = re.fullmatch(r"/video/av([1-9][0-9]*)/?", url.path, re.I)
            if match:
                return match[1]
    except ValueError:
        pass
    return ""


_outbound_pacer = GlobalOutboundPacer()


class DraftPublisher:
    def __init__(self, *, pacer=None):
        self.pacer = pacer if pacer is not None else _outbound_pacer
        self.guard = RiskControlGuard()
        self._next_attempt = {}
        self._busy = set()

    async def publish_draft(self, platform, action_type, target_id, content, cookie="", target_url="", guard=None):
        guard = guard or self.guard
        if guard.is_tripped(platform):
            return {"ok": False, "risk_alert": guard.get_state(platform), "error": "Risk circuit is open"}
        if not isinstance(content, str) or not content.strip():
            return {"ok": False, "error": "Draft content is empty"}
        if platform == "qzone" and action_type in {"post", "qzone_post"}:
            return {"ok": True, "queued_via": "outbox", "payload": {"action": "qzone_post", "content": content}}
        if platform not in {"bilibili", "tieba", "xiaoheihe"} or action_type not in {"comment", "reply"}:
            return {"ok": False, "error": "Unsupported publishing action"}
        cookie = cookie or ""
        required = {"bilibili": "bili_jct", "tieba": "BDUSS"}.get(platform)
        token = extract_cookie_value(cookie, required) if required else ""
        if (not cookie.isascii() or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)
                or (required and not token)
                or not any(name.strip() and sep and item.strip()
                           for name, sep, item in (part.partition("=") for part in cookie.split(";")))):
            return {"ok": False, "error": "Missing or invalid session cookie"}
        if platform in self._busy or time.monotonic() < self._next_attempt.get(platform, 0):
            return {"ok": False, "error": "Publishing cooldown active"}
        options = value(guard.platforms, platform)
        interval = max(1, float(value(options, "min_action_interval_sec", 45)))
        self._busy.add(platform)
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=False, headers={
                "User-Agent": USER_AGENT, "Accept": "application/json",
                "Accept-Language": "zh-CN,zh;q=0.9", "Cookie": cookie,
            }) as client:
                if platform == "bilibili":
                    return await self._bilibili(client, guard, target_id, target_url, content, token)
                if platform == "tieba":
                    return await self._tieba(client, guard, target_id, content)
                if not re.fullmatch(r"[0-9]+", str(target_id)):
                    return {"ok": False, "error": "Invalid Xiaoheihe post ID"}
                response = await self.pacer.send(client.post, "https://api.xiaoheihe.cn/bbs/app/comment/create",
                    headers={"Origin": "https://www.xiaoheihe.cn", "Referer": "https://www.xiaoheihe.cn/"},
                    data={"link_id": target_id, "text": content, "is_cy": 0, "reply_id": "-1", "root_id": "-1"})
                result = self._result(response, guard, platform)
                if result["ok"]:
                    payload = response.json().get("result")
                    comment = payload.get("comment") if isinstance(payload, dict) else None
                    if isinstance(comment, dict) and comment.get("commentid"):
                        result["receipt_id"] = str(comment["commentid"])
                return result
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "error": "Publishing response unavailable or invalid"}
        finally:
            self._next_attempt[platform] = time.monotonic() + interval
            self._busy.discard(platform)

    async def _bilibili(self, client, guard, target_id, target_url, content, token):
        oid = extract_bilibili_oid(target_id) or extract_bilibili_oid(target_url)
        if not oid:
            bvid = next((candidate for candidate in (str(target_id), urlsplit(target_url).path.rstrip("/").split("/")[-1])
                         if re.fullmatch(r"BV[A-Za-z0-9]+", candidate)), "")
            if not bvid:
                return {"ok": False, "error": "Invalid Bilibili video ID"}
            response = await client.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid})
            checked = self._result(response, guard, "bilibili")
            if not checked["ok"]:
                return checked
            data = response.json().get("data")
            oid = extract_bilibili_oid(data.get("aid")) if isinstance(data, dict) else ""
            if not oid:
                return {"ok": False, "error": "Bilibili video has no aid"}
        response = await self.pacer.send(client.post, "https://api.bilibili.com/x/v2/reply/add",
            headers={"Origin": "https://www.bilibili.com", "Referer": f"https://www.bilibili.com/video/av{oid}"},
            data={"type": 1, "oid": oid, "message": content, "csrf": token})
        return self._result(response, guard, "bilibili")

    async def _tieba(self, client, guard, target_id, content):
        if not re.fullmatch(r"[0-9]+", str(target_id)):
            return {"ok": False, "error": "Invalid Tieba thread ID"}
        origin = "https://tieba.baidu.com"
        thread = f"{origin}/p/{target_id}"
        page = await client.get(thread)
        risk = self._risk(page, guard, "tieba", inspect_body=False)
        if risk:
            return risk
        if "json" in page.headers.get("content-type", ""):
            result = self._result(page, guard, "tieba")
            return result if not result["ok"] else {"ok": False, "error": "Tieba thread metadata unavailable"}
        page.raise_for_status()
        forum = re.search(r'PageData\.forum\s*=\s*(\{[^;]*\})', page.text)
        tbs = re.search(r'PageData\.tbs\s*=\s*["\']([A-Za-z0-9]+)', page.text)
        if not forum or not tbs:
            return {"ok": False, "error": "这个贴吧原帖当前没有提供程序回帖所需的信息，可复制草稿到原帖发表。"}
        metadata = json.loads(forum[1])
        if not isinstance(metadata, dict) or not metadata.get("id") or not metadata.get("name"):
            return {"ok": False, "error": "Tieba forum metadata unavailable"}
        response = await self.pacer.send(client.post, f"{origin}/f/commit/post/add",
            headers={"Origin": origin, "Referer": thread, "X-Requested-With": "XMLHttpRequest"},
            data={"tid": target_id, "fid": metadata["id"], "kw": metadata["name"],
                  "tbs": tbs[1], "content": content, "ie": "utf-8"})
        return self._result(response, guard, "tieba")

    def _risk(self, response, guard, platform, *, inspect_body=True):
        url = urljoin(str(response.url), response.headers.get("location", ""))
        body = response.text if inspect_body else ""
        alert = detect_risk_signals(response.status_code, body, url)
        if alert or "captcha" in body.casefold() or "risk control" in body.casefold():
            guard.trip(platform, alert.reason if alert else "verification_required",
                       alert.detail if alert else "Platform requested verification")
            return {"ok": False, "risk_alert": guard.get_state(platform), "error": "Platform requested verification"}
        return None

    def _result(self, response, guard, platform):
        risk = self._risk(response, guard, platform, inspect_body=False)
        if risk:
            return risk
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return self._risk(response, guard, platform) or {"ok": False, "error": "Invalid publishing response"}
        code = str(payload.get("code", payload.get("no", "")))
        status = str(payload.get("status", "")).casefold()
        if code in {"-352", "-412", "403", "412", "429"}:
            guard.trip(platform, f"API {code}", "Platform blocked publishing")
            return {"ok": False, "risk_alert": guard.get_state(platform), "error": "Platform blocked publishing"}
        message = " ".join(str(payload.get(key) or "") for key in ("message", "msg", "error", "errmsg")) + " " + status
        alert = detect_risk_signals(response.status_code, message, str(response.url))
        if (alert or re.search(r"captcha|\brisk\b|verification", message, re.I)
                or any(payload.get(key) for key in ("captcha", "need_captcha", "need_vcode", "vcode_md5"))):
            guard.trip(platform, "verification_required", "Platform requested verification")
            return {"ok": False, "risk_alert": guard.get_state(platform), "error": "Platform requested verification"}
        if response.is_success and (code == "0" or (platform == "xiaoheihe" and status == "ok")):
            return {"ok": True}
        return {"ok": False, "error": "Platform rejected publishing"}

