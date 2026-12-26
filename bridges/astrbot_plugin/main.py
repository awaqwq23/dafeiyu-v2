"""Dafeiyu Core bridge for AstrBot's QQ adapter."""

import asyncio
import base64
import hashlib
import json
import math
import mimetypes
import random
import re
import time
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from contextlib import asynccontextmanager
from urllib.parse import unquote, urlsplit


def is_mute_send_error(exc):
    text = str(exc or "").lower()
    return any(tok in text for tok in (
        "禁言", "shut_up", "shutup", "muted", "you are banned", "whole_ban",
        "retcode=120", "retcode=100", "status='failed', retcode=120",
        "发言频率", "群内已被禁言", "全员禁言",
    ))


class QzoneOutcomeUnknown(RuntimeError):
    pass


class GreetingExpired(RuntimeError):
    pass


class OutboxWithdrawn(RuntimeError):
    pass


async def send_before_expiry(operation, *args, expires_at=None, deliverable=None, **kwargs):
    # Called inside the pacer, after waiting for the global send interval.
    if expires_at and datetime.now(UTC) >= datetime.fromisoformat(expires_at):
        raise GreetingExpired("greeting delivery window expired")
    if deliverable is not None and not await deliverable():
        raise OutboxWithdrawn("automatic message withdrawn or postponed")
    return await operation(*args, **kwargs)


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


@asynccontextmanager
async def conversation_batch(locks, key):
    entry = locks.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            locks.pop(key, None)


class InteractiveSendGuard:
    """Fast-lane sender for interactive replies & agent results: light pacing + anti-duplicate guard."""

    def __init__(self, min_gap_sec=0.35, dedup_ttl_sec=15.0, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.min_gap_sec = max(0.0, float(min_gap_sec))
        self.dedup_ttl_sec = max(0.0, float(dedup_ttl_sec))
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_send = 0.0
        self._recent = OrderedDict()

    def _prune(self, now):
        while self._recent and now - next(iter(self._recent.values())) > self.dedup_ttl_sec:
            self._recent.popitem(last=False)

    async def send(self, operation, *args, dedup_key=None, **kwargs):
        async with self._lock:
            now = self._clock()
            if dedup_key and self.dedup_ttl_sec > 0:
                self._prune(now)
                if dedup_key in self._recent:
                    return None
            if self._next_send > now:
                await self._sleep(self._next_send - now)
            result = await operation(*args, **kwargs)
            done = self._clock()
            self._next_send = done + self.min_gap_sec
            if dedup_key and self.dedup_ttl_sec > 0:
                self._recent[dedup_key] = done
                if len(self._recent) > 512:
                    self._recent.popitem(last=False)
            return result


def _send_dedup_key(session_type, target, content):
    digest = hashlib.sha1(str(content).encode("utf-8", errors="replace")).hexdigest()[:16]
    return (str(session_type), str(target), digest)


def qq_avatar_url(qq_id):
    uid = str(qq_id or "").strip()
    if uid.isdigit() and 5 <= len(uid) <= 16:
        return f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640"
    return ""


def _parse_onebot_segments(segments):
    texts = []
    images = []
    reply_id = ""
    mentions = []
    if isinstance(segments, str):
        return segments.strip(), [], "", []
    if not isinstance(segments, list):
        return "", [], "", []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        kind = str(seg.get("type") or "").lower()
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if kind == "text":
            t = str(data.get("text") or "")
            if t:
                texts.append(t)
        elif kind == "at":
            qq = str(data.get("qq") or "").strip()
            name = str(data.get("name") or "").strip()
            if qq:
                mentions.append(name or qq)
                texts.append(f"@{name or qq} ")
        elif kind == "reply":
            if not reply_id:
                reply_id = str(data.get("id") or "").strip()
        elif kind == "image":
            url = _media_url(data.get("url"), data.get("file"), data.get("path"))
            if url:
                images.append(url)
            texts.append("[图片]")
        elif kind in {"mface", "face", "market_face", "custom_emoji"}:
            url = _media_url(data.get("url"), data.get("file"))
            if url:
                images.append(url)
            summary = str(data.get("summary") or "").strip()
            texts.append(summary or "[表情]")
        elif kind == "forward":
            texts.append("[合并转发]")
        elif kind == "file":
            texts.append(f"[文件:{data.get('name') or data.get('file') or ''}]")
    return "".join(texts).strip(), images, reply_id, mentions


def extract_onebot_msg_summary(raw_msg, *, now_ts=None):
    if not isinstance(raw_msg, dict):
        return None
    msg_id = str(raw_msg.get("message_id") or "").strip()
    sender = raw_msg.get("sender") if isinstance(raw_msg.get("sender"), dict) else {}
    sender_id = str(raw_msg.get("user_id") or sender.get("user_id") or "").strip()
    sender_name = str(sender.get("card") or sender.get("nickname") or sender_id).strip()
    raw_content = raw_msg.get("message")
    if raw_content is None:
        raw_content = raw_msg.get("raw_message") or ""
    text, images, reply_id, _ = _parse_onebot_segments(raw_content)
    ts = raw_msg.get("time")
    time_ago_sec = None
    if isinstance(ts, (int, float)) and ts > 0:
        ref = time.time() if now_ts is None else now_ts
        time_ago_sec = max(0, int(ref - ts))
    return {
        "message_id": msg_id,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "text": text[:400],
        "images": images[:3],
        "reply_to_id": reply_id,
        "time_ago_sec": time_ago_sec,
    }


async def fetch_group_context(call_action, *, group_id, bot_qq="", current_msg_id="", reply_to_id="", now_ts=None):
    """On-demand pup-style context builder: recent 16 group messages + reply chain + recent/quoted images."""
    if not callable(call_action) or not str(group_id).isdigit():
        return [], []
    common = {"self_id": bot_qq} if str(bot_qq).isdigit() else {}
    raw_messages = []
    try:
        async with asyncio.timeout(3.0):
            res = await call_action("get_group_msg_history", group_id=int(group_id), count=18, **common)
        data = res.get("data", res) if isinstance(res, dict) else res
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            raw_messages = data["messages"]
        elif isinstance(data, list):
            raw_messages = data
    except Exception:
        raw_messages = []

    by_id = {}
    ordered = []
    for item in raw_messages:
        summary = extract_onebot_msg_summary(item, now_ts=now_ts)
        if not summary:
            continue
        if summary["message_id"] and summary["message_id"] == str(current_msg_id):
            continue
        ordered.append(summary)
        if summary["message_id"]:
            by_id[summary["message_id"]] = summary

    # Follow reply chain (up to 2 hops) if quoted message wasn't in the latest 18 messages.
    chain_msgs = []
    cur_rid = str(reply_to_id or "").strip()
    for _ in range(2):
        if not cur_rid:
            break
        found = by_id.get(cur_rid)
        if found is None and cur_rid.lstrip("-").isdigit():
            try:
                async with asyncio.timeout(2.0):
                    r_res = await call_action("get_msg", message_id=int(cur_rid), **common)
                r_data = r_res.get("data", r_res) if isinstance(r_res, dict) else r_res
                found = extract_onebot_msg_summary(r_data, now_ts=now_ts)
            except Exception:
                found = None
        if not found:
            break
        chain_msgs.append(found)
        if found["message_id"] and found["message_id"] not in by_id:
            by_id[found["message_id"]] = found
        cur_rid = found.get("reply_to_id") or ""

    # Annotate reply_to_sender from known messages
    for item in [*ordered, *chain_msgs]:
        rid = item.get("reply_to_id") or ""
        if rid and rid in by_id:
            item["reply_to_sender"] = by_id[rid].get("sender_name") or ""
            item["reply_to_excerpt"] = (by_id[rid].get("text") or "")[:80]

    # Build final chronological context: reply-chain ancestors not in recent 16 + recent 16
    recent_tail = ordered[-16:]
    recent_ids = {m["message_id"] for m in recent_tail if m.get("message_id")}
    extra_chain = [m for m in reversed(chain_msgs) if not m.get("message_id") or m["message_id"] not in recent_ids]
    combined = [*extra_chain, *recent_tail]

    # Collect up to 3 most relevant context images: quoted message first, then newest images within 10 min
    context_images = []
    seen_urls = set()
    for m in chain_msgs:
        for url in m.get("images") or []:
            if url not in seen_urls and len(context_images) < 3:
                seen_urls.add(url)
                context_images.append({
                    "url": url,
                    "sender_id": m.get("sender_id", ""),
                    "sender_name": m.get("sender_name", ""),
                    "from_reply": True,
                    "time_ago_sec": m.get("time_ago_sec"),
                })
    for m in reversed(recent_tail[-8:]):
        age = m.get("time_ago_sec")
        if age is not None and age > 600:
            continue
        for url in m.get("images") or []:
            if url not in seen_urls and len(context_images) < 3:
                seen_urls.add(url)
                context_images.append({
                    "url": url,
                    "sender_id": m.get("sender_id", ""),
                    "sender_name": m.get("sender_name", ""),
                    "from_reply": False,
                    "time_ago_sec": age,
                })

    compact_ctx = [
        {
            "sender_id": m.get("sender_id", ""),
            "sender_name": m.get("sender_name", ""),
            "text": m.get("text", ""),
            "image_count": len(m.get("images") or []),
            "time_ago_sec": m.get("time_ago_sec"),
            "reply_to_sender": m.get("reply_to_sender", ""),
            "reply_to_excerpt": m.get("reply_to_excerpt", ""),
        }
        for m in combined
        if m.get("text") or m.get("images")
    ]
    return compact_ctx, context_images


class BurstBuffer:
    def __init__(self, private_window=2.5, group_window=6, max_wait=7, fast_window=0.5, mention_window=3.0):
        self.private_window = private_window
        self.group_window = group_window
        self.max_wait = max_wait
        self.fast_window = fast_window
        self.mention_window = mention_window
        self._bursts = {}
        self._seen = OrderedDict()

    def add(self, key, part, *, now=None, group=False, fast=False, mentioned=False):
        now = time.monotonic() if now is None else now
        message_id = part.get("message_id") if isinstance(part, dict) else None
        if message_id:
            while self._seen and now - next(iter(self._seen.values())) > 180:
                self._seen.popitem(last=False)
            if (key, message_id) in self._seen:
                return False
            self._seen[key, message_id] = now
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
        first, _, parts = self._bursts.get(key, (now, now, []))
        if fast:
            window = self.fast_window
        elif group:
            window = self.mention_window if mentioned else self.group_window
        else:
            window = self.private_window
        parts.append(part)
        self._bursts[key] = first, min(now + window, first + self.max_wait), parts
        return True

    def deadline(self, key):
        return self._bursts[key][1]

    def pop_ready(self, now=None, *, key=None):
        now = time.monotonic() if now is None else now
        keys = tuple(self._bursts) if key is None else (key,)
        return {
            session: self._bursts.pop(session)[2]
            for session in keys if self.deadline(session) <= now
        }


def interactive_bubble_delay(index, text, delay_ms):
    """Return human-like typing pause in seconds for interactive replies (0s for instant commands)."""
    if not delay_ms or delay_ms <= 0:
        return 0.0
    if index == 0:
        return min(8.5, max(1.8, delay_ms / 1000.0))
    # Subsequent bubbles scale gently with text length so multi-bubble replies never fire like a machine gun.
    length_sec = 1.65 + len(str(text or "")) * 0.06
    return min(4.8, max(1.8, length_sec))


def _local_media_source(source):
    if not isinstance(source, str) or not source.strip():
        return ""
    source = source.strip()
    if source.startswith("file://"):
        parsed = urlsplit(source)
        source = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", source):
            source = source[1:]
    try:
        path = Path(source)
        if not path.is_file():
            return ""
        mime, _ = mimetypes.guess_type(path.name)
        if not mime or not mime.startswith("image/"):
            return str(path)
        content = path.read_bytes()
    except (OSError, ValueError):
        return ""
    if not content or len(content) > 4_000_000:
        return ""
    return f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"


def _media_url(*sources):
    for source in sources:
        if isinstance(source, str):
            if source.startswith(("https://", "http://", "data:image/")):
                return source
            if source.startswith("base64://") and len(source) > len("base64://"):
                return "data:image/png;base64," + source.removeprefix("base64://")
            if (local := _local_media_source(source)):
                return local
    return ""


def extract_media_from_event(event):
    media = {"images": [], "sticker_images": [], "videos": []}
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    segments = raw.get("message") if isinstance(raw, dict) else None
    if not isinstance(segments, list):
        segments = event.get_messages()
    for segment in segments:
        if isinstance(segment, dict):
            kind = segment.get("type", "")
            data = segment.get("data", segment)
            if not isinstance(data, dict):
                continue
            get = data.get
        else:
            kind = type(segment).__name__
            get = lambda key, default=None: getattr(segment, key, default)
        kind = str(getattr(kind, "value", kind)).lower()
        file = get("file")
        url = _media_url(get("url"), get("image_url"), file, get("path"), get("file_path"))
        if kind in {"mface", "market_face", "marketface", "custom_emoji", "sticker", "meme", "face"} or (
            kind == "image" and (str(get("sub_type", get("subType", 0))) in {"1", "emoji", "sticker"}
                                 or get("emoji_id") or get("emojiId")
                                 or get("emoji_package_id") or get("emojiPackageId"))
        ):
            media["sticker_images"].append(url or "[sticker]")
        elif kind == "image" and url:
            media["images"].append(url)
        elif kind in {"video", "shortvideo", "short_video"}:
            path = get("path") or get("file_path") or (file if not url else None)
            media["videos"].append({
                "url": url,
                "cover_url": _media_url(get("cover_url"), get("cover"), get("thumb_url")),
                "path": path if isinstance(path, str) else "",
                "name": str(get("name") or get("file_name") or ""),
            })
    return media


def build_incoming_payload(*, session_id, sender_id, sender_name, session_type, parts,
                           recent_context=None, context_images=None, sender_avatar_url=""):
    media = {
        field: [item for part in parts if isinstance(part.get(field), list) for item in part[field]]
        for field in ("images", "sticker_images", "videos")
    }
    # Reply to the quoted part of a burst, or its latest message when there is no quote.
    latest = next((part for part in reversed(parts) if part.get("message_id")), {})
    quoted = next((part for part in reversed(parts)
                   if part.get("reply_to_id") or part.get("reply_to_text")), {})
    payload = {
        "platform": "qq",
        "message_count": len(parts),
        "message_id": str(quoted.get("message_id") or latest.get("message_id") or ""),
        "reply_to_id": str(quoted.get("reply_to_id") or ""),
        "reply_to_text": quoted.get("reply_to_text") or "",
        "reply_to_sender": quoted.get("reply_to_sender") or "",
        **media,
        "session_id": str(session_id),
        "sender_id": str(sender_id),
        "sender_name": sender_name,
        "session_type": session_type,
        "self_authored": any(part.get("self_authored") for part in parts),
        "recipient_id": next((part.get("recipient_id") for part in reversed(parts)
                               if part.get("recipient_id")), ""),
        "content": "\n".join(part["text"] for part in parts if part.get("text")),
        "is_mentioned": any(part.get("is_mentioned") for part in parts),
        "addressed_elsewhere": any(part.get("addressed_elsewhere") for part in parts),
        "media_descriptions": [
            label for part in parts
            for field, label in (("images", "[image]"),
                                 ("videos", "[video]"), ("voices", "[voice]"))
            for _ in range(len(part[field]) if isinstance(part.get(field), list) else part.get(field, 0))
        ],
    }
    if recent_context:
        payload["recent_context"] = recent_context
    if context_images:
        payload["context_images"] = context_images
    if sender_avatar_url:
        payload["sender_avatar_url"] = sender_avatar_url
    return payload


def parse_core_reply(reply):
    if not reply.get("should_reply"):
        return [], None
    delays = reply.get("delay_ms") or []
    bubbles = []
    for index, text in enumerate(reply.get("bubbles") or []):
        if isinstance(text, str) and text.strip():
            delay = delays[index] if index < len(delays) else 0
            bubbles.append((text, max(0, delay) if type(delay) is int else 0))
    sticker = reply.get("sticker_path")
    return bubbles, (PureWindowsPath(sticker).name or None) if isinstance(sticker, str) else None


def parse_core_reply_meta(reply):
    message_id = reply.get("reply_to_message_id") if reply.get("should_reply") else None
    return str(message_id) if message_id else None


def poke_notice_id(raw, sender, own, group, now):
    if not isinstance(raw, dict) or (raw.get("post_type"), raw.get("notice_type"), raw.get("sub_type")) != (
        "notice", "notify", "poke",
    ):
        return None
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", i) for i in [sender, own, *([group] if group else [])]):
        return None
    if str(raw.get("sender_id", sender)) != sender:
        return None
    if sender == own or (str(raw.get("user_id")), str(raw.get("target_id")), str(raw.get("self_id")),
                         str(raw.get("group_id") or "")) != (sender, own, own, group):
        return None
    try:
        stamp = int(raw["time"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    # QQ stamps the notice using its server clock, measured ~15s ahead of Docker.
    return f"poke:{own}:{sender}:{stamp}" if -30 <= now - stamp <= 120 else None


async def send_poke(event, pacer):
    # Only the authenticated event supplies the recipient.
    sender, group = event.get_sender_id(), event.get_group_id()
    params = {"user_id": int(sender)}
    if group:
        params["group_id"] = int(group)
    await pacer.send(event.bot.call_action, "group_poke" if group else "send_poke", **params)


def _resolve_adapter_state(adapter, configured_bot_qq) -> tuple[bool, str]:
    bot = getattr(adapter, "bot", None)
    api_clients = getattr(bot, "_wsr_api_clients", None)
    event_clients = getattr(bot, "_wsr_event_clients", None)
    if hasattr(bot, "_wsr_api_clients") or hasattr(bot, "_wsr_event_clients"):
        connected = bool(api_clients or event_clients)
    else:
        connected = adapter is not None

    if isinstance(api_clients, dict):
        for key in api_clients:
            uin = str(key)
            if uin.isdigit() and len(uin) != 32:
                return connected, uin

    self_id = str(getattr(adapter, "client_self_id", ""))
    if self_id.isdigit() and len(self_id) != 32:
        return connected, self_id
    bot_qq = str(configured_bot_qq or "").strip()
    return connected, "" if re.fullmatch(r"[0-9a-fA-F]{32}", bot_qq) else bot_qq


try:
    import astrbot
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot = None


if astrbot is not None:
    import httpx
    from astrbot.api import logger
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.message_components import At, Image, Record
    from astrbot.api.star import Star, register

    try:
        from astrbot.api.message_components import Plain, Reply
    except ImportError:
        Reply = None

    @register("astrbot_plugin_dafeiyu", "Dafeiyu", "Dafeiyu QQ bridge", "0.1.0")
    class DafeiyuBridge(Star):
        def __init__(self, context, config):
            super().__init__(context)
            self.config = config
            self.platform_id = config.get("platform_id", "aiocqhttp")
            self.buffer = BurstBuffer(
                float(config.get("private_window", 5.5)),
                float(config.get("group_window", 6.5)),
                float(config.get("max_wait", 15.0)),
                fast_window=float(config.get("fast_window", 0.5)),
                mention_window=float(config.get("mention_window", 3.0)),
            )
            self.sticker_dir = Path(config.get("sticker_dir") or "/app/data/stickers").resolve()
            self.interval = float(config.get("poll_interval", 5.0))
            if not math.isfinite(self.interval) or self.interval <= 0:
                raise ValueError("poll_interval must be positive and finite")
            self.pacer = GlobalOutboundPacer(
                float(config.get("min_global_interval_sec", 10.0)),
                float(config.get("jitter_max_sec", 4.0)),
            )
            self.interactive_guard = InteractiveSendGuard(min_gap_sec=0.35, dedup_ttl_sec=15.0)
            self.workers = {}
            self.conversation_locks = {}
            self.outbox_results = {}
            self.poll_errors = set()
            self.friend_sync_bot = None
            self.next_friend_sync = 0.0
            self.muted_groups = {}
            self.next_mute_sync = 0.0
            self.temp_dir = Path(config.get("temp_dir") or "/AstrBot/data/temp").resolve()
            self.next_temp_cleanup = 0.0

        def is_group_muted(self, group_id):
            gid = str(group_id or "").strip()
            if not gid:
                return False
            until = self.muted_groups.get(gid)
            if until is None:
                return False
            if time.time() >= until:
                self.muted_groups.pop(gid, None)
                return False
            return True

        def _drop_group_buffers(self, group_id):
            gid = str(group_id or "").strip()
            for k in list(self.buffer._bursts.keys()):
                if len(k) >= 2 and k[0] == "group" and str(k[1]) == gid:
                    self.buffer._bursts.pop(k, None)
            for k in list(self.workers.keys()):
                if len(k) >= 2 and k[0] == "group" and str(k[1]) == gid:
                    task = self.workers.pop(k, None)
                    if task is not None and not task.done():
                        task.cancel()

        async def _set_group_muted(self, group_id, *, muted, duration_sec=3600.0, reason="group_ban"):
            gid = str(group_id or "").strip()
            if not gid:
                return
            until = time.time() + max(60.0, float(duration_sec or 3600.0)) if muted else 0.0
            if muted:
                was = self.is_group_muted(gid)
                self.muted_groups[gid] = until
                self._drop_group_buffers(gid)
                if not was:
                    logger.warning("Dafeiyu muted in group %s until %.0f (%s); ignoring messages", gid, until, reason)
            else:
                was = gid in self.muted_groups
                self.muted_groups.pop(gid, None)
                if was:
                    logger.info("Dafeiyu unmuted in group %s (%s)", gid, reason)
            try:
                await self.request("POST", "bridge/group_mute", json={
                    "platform": "qq", "group_id": gid, "muted": bool(muted),
                    "until": until, "reason": str(reason)[:120],
                })
            except Exception:
                pass

        async def sync_muted_groups(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            connected, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            if not connected or not bot_qq.isdigit():
                return False
            call_action, _ = self._get_call_action()
            if not callable(call_action):
                return False
            res = await call_action("get_group_list", self_id=bot_qq)
            groups = res.get("data") if isinstance(res, dict) else res
            if not isinstance(groups, list):
                return False
            now_ts = time.time()
            for g in groups:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("group_id") or "").strip()
                if not gid.isdigit():
                    continue
                try:
                    info = await call_action(
                        "get_group_member_info", group_id=int(gid), user_id=int(bot_qq),
                        no_cache=True, self_id=bot_qq,
                    )
                    data = info.get("data") if isinstance(info, dict) else info
                    shut_until = float((data or {}).get("shut_up_timestamp") or 0)
                    role = str((data or {}).get("role") or "").lower()
                    # Also check group-wide mute when bot is a regular member
                    whole_muted = False
                    if role not in {"owner", "admin"} and shut_until <= now_ts:
                        try:
                            ginfo = await call_action("get_group_info", group_id=int(gid), no_cache=True, self_id=bot_qq)
                            gdata = ginfo.get("data") if isinstance(ginfo, dict) else ginfo
                            whole_muted = bool((gdata or {}).get("all_shut"))
                        except Exception:
                            pass
                    if shut_until > now_ts:
                        await self._set_group_muted(gid, muted=True, duration_sec=shut_until - now_ts, reason="shut_up_timestamp")
                    elif whole_muted:
                        await self._set_group_muted(gid, muted=True, duration_sec=1800.0, reason="whole_group_ban")
                    elif gid in self.muted_groups:
                        await self._set_group_muted(gid, muted=False, reason="sync_unmuted")
                except Exception:
                    continue
            return True

        def cleanup_temp_media(self, max_age_sec=300.0):
            if not self.temp_dir.is_dir():
                return 0
            now_ts = time.time()
            removed = 0
            for item in list(self.temp_dir.iterdir()):
                if not item.is_file() or not item.name.startswith("media_image_"):
                    continue
                try:
                    if now_ts - item.stat().st_mtime > max_age_sec:
                        item.unlink()
                        removed += 1
                except OSError:
                    continue
            return removed

        async def initialize(self):
            token = self.config.get("auth_token") or self.config.get("core_token")
            self.client = httpx.AsyncClient(
                base_url=self.config.get("core_url", "http://127.0.0.1:8765"),
                headers={"X-Dafeiyu-Token": token} if token else {},
                timeout=90, trust_env=False,
            )
            self.heartbeat_task = asyncio.create_task(self.poll(self.heartbeat_and_sync))
            self.outbox_task = asyncio.create_task(self.poll(self.deliver_outbox))

        async def terminate(self):
            tasks = [self.heartbeat_task, self.outbox_task, *self.workers.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.client.aclose()

        async def request(self, method, route, **kwargs):
            response = await self.client.request(method, "/api/v1/" + route, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else None

        @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
        async def receive(self, event: AstrMessageEvent):
            if event.get_platform_id() != self.platform_id:
                return
            sender = str(event.get_sender_id())
            raw_event = getattr(event.message_obj, "raw_message", None)
            raw_post_type = str(raw_event.get("post_type", "")).lower() if isinstance(raw_event, dict) else ""
            self_authored = bool(sender and sender == str(event.get_self_id())
                                 and raw_post_type in {"message_sent", "self_message"})
            if not sender or (sender == str(event.get_self_id()) and not self_authored):
                return
            group = event.get_group_id()
            recipient = ""
            if self_authored and isinstance(raw_event, dict):
                if group:
                    recipient = str(group)
                else:
                    recipient = next((str(raw_event.get(key)) for key in ("target_id", "to_id", "peer_id")
                                      if raw_event.get(key) not in (None, "")
                                      and str(raw_event.get(key)) != sender), "")
            session = str(group or recipient or sender)
            session_type = "group" if group else "private"
            if isinstance(raw_event, dict) and raw_event.get("post_type") == "notice":
                notice_type = str(raw_event.get("notice_type") or "").lower()
                if notice_type == "group_ban" and group:
                    target_uid = str(raw_event.get("user_id") or "")
                    self_id = str(event.get_self_id())
                    sub = str(raw_event.get("sub_type") or "").lower()
                    if target_uid in {self_id, "0"}:
                        event.stop_event()
                        dur = float(raw_event.get("duration") or 3600)
                        if sub == "ban":
                            await self._set_group_muted(str(group), muted=True, duration_sec=dur, reason="group_ban_notice")
                        elif sub == "lift_ban":
                            await self._set_group_muted(str(group), muted=False, reason="group_lift_ban_notice")
                    return
                if raw_event.get("sub_type") != "poke":
                    return
                if group and self.is_group_muted(str(group)):
                    event.stop_event()
                    return
                event.stop_event()
                poke_id = poke_notice_id(raw_event, sender, str(event.get_self_id()), str(group or ""), time.time())
                if poke_id:
                    reply = await self.request("POST", "chat/incoming", json={
                        "platform": "qq", "session_type": session_type, "session_id": session,
                        "sender_id": sender, "poke_notice": True, "message_id": poke_id,
                    })
                    if reply.get("poke"):
                        await asyncio.sleep(10)
                        await send_poke(event, self.pacer)
                return
            if group and self.is_group_muted(str(group)):
                event.stop_event()
                return
            components = event.get_messages()
            part = {
                "text": event.message_str,
                "images": sum(isinstance(item, Image) for item in components),
                "voices": sum(isinstance(item, Record) for item in components),
                "is_mentioned": any(
                    isinstance(item, At) and str(item.qq) == str(event.get_self_id())
                    for item in components
                ),
                "addressed_elsewhere": any(
                    isinstance(item, At) and str(item.qq) not in {str(event.get_self_id()), "all"}
                    for item in components
                ),
                "self_authored": self_authored,
                "recipient_id": recipient,
            }
            media = extract_media_from_event(event)
            part.update(media)
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if isinstance(raw, dict) and isinstance(raw.get("message"), list):
                part["text"] = "".join(str(segment.get("data", {}).get("text", ""))
                                       for segment in raw["message"]
                                       if isinstance(segment, dict) and segment.get("type") == "text")
            event.stop_event()
            if not any(part.values()):
                return
            part["message_id"] = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
            quoted = next((item for item in components
                           if type(item).__name__ == "Reply" or (Reply is not None and isinstance(item, Reply))),
                          None)
            if quoted is not None:
                if str(getattr(quoted, "sender_id", "")) == str(event.get_self_id()):
                    part["is_mentioned"] = True
                elif getattr(quoted, "sender_id", None):
                    part["addressed_elsewhere"] = True
                part.update(
                    reply_to_id=str(getattr(quoted, "id", "") or ""),
                    reply_to_text=str(getattr(quoted, "message_str", "") or getattr(quoted, "text", "") or ""),
                    reply_to_sender=str(getattr(quoted, "sender_nickname", "")
                                        or getattr(quoted, "sender_str", "") or ""),
                )
            key = (session_type, session, sender)
            stripped = str(part.get("text") or "").strip()
            is_command = bool(stripped.startswith(("/", "／", "!", "！")))
            is_mention = bool(part.get("is_mentioned"))
            if not self.buffer.add(key, part, group=bool(group), fast=is_command, mentioned=is_mention):
                return
            if key not in self.workers:
                self.workers[key] = asyncio.create_task(self.flush(key, event))

        def _get_call_action(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            action = getattr(getattr(adapter, "bot", None), "call_action", None)
            if not callable(action):
                get_client = getattr(adapter, "get_client", None)
                client = get_client() if callable(get_client) else None
                action = getattr(client, "call_action", None) or getattr(getattr(client, "api", None), "call_action", None)
            _, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            return action if callable(action) else None, bot_qq

        async def flush(self, key, event):
            session_type, session, sender = key
            try:
                while key in self.buffer._bursts:
                    await asyncio.sleep(max(0, self.buffer.deadline(key) - time.monotonic()))
                    ready = self.buffer.pop_ready(key=key)
                    if not ready:
                        continue
                    parts = ready[key]
                    recent_context, context_images = [], []
                    if session_type == "group" and any(p.get("is_mentioned") for p in parts):
                        call_action, bot_qq = self._get_call_action()
                        latest_id = next((p.get("message_id") for p in reversed(parts) if p.get("message_id")), "")
                        reply_id = next((p.get("reply_to_id") for p in reversed(parts) if p.get("reply_to_id")), "")
                        recent_context, context_images = await fetch_group_context(
                            call_action, group_id=session, bot_qq=bot_qq,
                            current_msg_id=latest_id, reply_to_id=reply_id,
                        )
                    payload = build_incoming_payload(
                        session_id=session, sender_id=sender, session_type=session_type,
                        sender_name=event.get_sender_name(), parts=parts,
                        recent_context=recent_context, context_images=context_images,
                        sender_avatar_url=qq_avatar_url(sender),
                    )
                    try:
                        reply = await self.request("POST", "chat/incoming", json=payload)
                        # Keep a response together while unrelated rooms can continue.
                        async with conversation_batch(self.conversation_locks, (session_type, session)):
                            if reply.get("poke"):
                                await send_poke(event, self.pacer)
                            bubbles, sticker = parse_core_reply(reply)
                            reply_to = parse_core_reply_meta(reply)
                            sender_guard = self.interactive_guard if (
                                session_type == "private" or payload.get("is_mentioned")
                            ) else self.pacer
                            for index, (text, delay) in enumerate(bubbles):
                                if sender_guard is self.pacer:
                                    if delay:
                                        await asyncio.sleep(delay / 1000)
                                else:
                                    pause = interactive_bubble_delay(index, text, delay)
                                    if pause > 0:
                                        await asyncio.sleep(pause)
                                if index == 0 and reply_to and Reply is not None:
                                    outgoing = MessageChain([Reply(id=reply_to), Plain(text)])
                                else:
                                    outgoing = event.plain_result(text)
                                if sender_guard is self.interactive_guard:
                                    await self.interactive_guard.send(
                                        event.send, outgoing,
                                        dedup_key=_send_dedup_key(session_type, session, text),
                                    )
                                else:
                                    await self.pacer.send(event.send, outgoing)
                            if sticker and self.sticker_dir:
                                # Resolve Core's stored path within the shared image directory.
                                path = (self.sticker_dir / Path(sticker).name).resolve()
                                if path.is_relative_to(self.sticker_dir) and path.is_file():
                                    if sender_guard is self.interactive_guard:
                                        await asyncio.sleep(random.uniform(2.0, 4.5) if not bubbles else random.uniform(1.2, 2.5))
                                    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                                    await sender_guard.send(event.send, MessageChain([Image.fromBase64(encoded)]))
                    except Exception as exc:
                        if session_type == "group" and is_mute_send_error(exc):
                            await self._set_group_muted(session, muted=True, duration_sec=3600.0, reason=f"send_error:{str(exc)[:80]}")
                            return
                        logger.exception("Dafeiyu chat relay failed")
            finally:
                self.workers.pop(key, None)

        async def heartbeat(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            connected, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            await self.request("POST", "bridge/heartbeat", json={
                "platform": "qq", "online": connected, "bot_qq": bot_qq,
            })

        async def heartbeat_and_sync(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            connected, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            if not connected:
                self.friend_sync_bot = None
                self.next_mute_sync = 0.0
            elif bot_qq != self.friend_sync_bot or time.monotonic() >= self.next_friend_sync:
                # Core can enqueue catch-up greetings as soon as it receives the online heartbeat.
                try:
                    synced = await self.sync_friends()
                except Exception:
                    if self.sync_friends not in self.poll_errors:
                        logger.exception("Dafeiyu friend list sync failed")
                        self.poll_errors.add(self.sync_friends)
                else:
                    self.poll_errors.discard(self.sync_friends)
                    if synced:
                        self.friend_sync_bot = bot_qq
                        self.next_friend_sync = time.monotonic() + 900
            if connected and time.monotonic() >= self.next_mute_sync:
                self.next_mute_sync = time.monotonic() + 600
                try:
                    await self.sync_muted_groups()
                except Exception:
                    pass
            if time.monotonic() >= self.next_temp_cleanup:
                self.next_temp_cleanup = time.monotonic() + 180
                try:
                    self.cleanup_temp_media(max_age_sec=300.0)
                except Exception:
                    pass
            await self.heartbeat()

        async def sync_friends(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            connected, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            if not connected:
                return False
            action = getattr(getattr(adapter, "bot", None), "call_action", None)
            if not callable(action):
                get_client = getattr(adapter, "get_client", None)
                client = get_client() if callable(get_client) else None
                action = getattr(client, "call_action", None)
                if not callable(action):
                    action = getattr(getattr(client, "api", None), "call_action", None)
            if not callable(action):
                return False
            result = await action("get_friend_list", **({"self_id": bot_qq} if bot_qq.isdigit() else {}))
            rows = result.get("data") if isinstance(result, dict) else result
            if not isinstance(rows, list):
                return False
            friend_ids = []
            for row in rows:
                if isinstance(row, dict):
                    user_id = str(row.get("user_id", "")).strip()
                    if user_id.isascii() and user_id.isdigit():
                        friend_ids.append(user_id)
            await self.request("POST", "bridge/friends", json={
                "platform": "qq", "bot_qq": bot_qq, "friend_ids": friend_ids,
            })
            return True

        async def publish_qzone(self, content, ugc_right, expected_qq):
            adapter = self.context.get_platform_inst(self.platform_id)
            get_client = getattr(adapter, "get_client", None)
            action = getattr(getattr(adapter, "bot", None), "call_action", None)
            if not callable(action):
                client = get_client() if callable(get_client) else None
                action = getattr(client, "call_action", None) or getattr(getattr(client, "api", None), "call_action", None)
            if not callable(action):
                raise RuntimeError("QQ adapter does not expose a OneBot API")
            connected, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            if not connected or not bot_qq.isascii() or not bot_qq.isdigit() or ugc_right not in {4, 64}:
                raise RuntimeError("QQ 空间发送需要已确认的机器人账号和查看权限")
            if expected_qq and bot_qq != expected_qq:
                raise RuntimeError("当前登录 QQ 与入队时的账号不同")
            try:
                result = await self.pacer.send(action, self.config.get("qzone_publish_action", "send_qzone_msg"),
                                               content=content, ugc_right=ugc_right, self_id=bot_qq)
            except Exception as exc:
                raise QzoneOutcomeUnknown("QQ 空间没有返回明确回执，请在自己的空间核对。") from exc
            body = result.get("data", result) if isinstance(result, dict) else None
            tid = str(body.get("tid") or "") if isinstance(body, dict) else ""
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tid):
                raise QzoneOutcomeUnknown("QQ 空间回执缺少说说 ID，请在自己的空间核对。")
            for attempt in range(2):
                try:
                    detail = await action("get_qzone_msg_detail", tid=tid, target_uin=bot_qq,
                                          pos=0, num=1, self_id=bot_qq)
                    data = detail.get("data", detail) if isinstance(detail, dict) else None
                    if (isinstance(data, dict) and str(data.get("tid")) == tid
                            and str(data.get("uin")) == bot_qq
                            and str(data.get("ugc_right")) == str(ugc_right)
                            and " ".join(str(data.get("content", "")).split()) == " ".join(content.split())):
                        return tid
                except Exception:
                    pass
                if attempt == 0:
                    await asyncio.sleep(3)
            raise QzoneOutcomeUnknown("QQ 空间返回了说说 ID，但回读未确认，请到自己的空间核对。")

        async def deliver_outbox(self):
            adapter = self.context.get_platform_inst(self.platform_id)
            connected, _ = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
            if not connected:
                return
            for item_id, result in list(self.outbox_results.items()):
                await self.request("POST", f"outbox/{item_id}/ack", json=result)
                del self.outbox_results[item_id]

            for platform in ("qq", "qzone"):
                pending = await self.request("GET", "outbox/pending", params={"platform": platform})
                items = pending.get("items", []) if isinstance(pending, dict) else pending
                for item in items:
                    item_id = int(item["id"])
                    if item_id not in self.outbox_results:
                        if platform == "qzone":
                            claim = await self.request("POST", f"outbox/{item_id}/claim")
                            if not claim.get("ok"):
                                continue
                            item["ugc_right"] = claim["ugc_right"]
                            item["qq"] = claim["qq"]
                        try:
                            receipt = await self.send_outbox_item(item.get("platform", platform), item)
                            self.outbox_results[item_id] = {"ok": True}
                            if receipt:
                                self.outbox_results[item_id]["receipt_id"] = receipt
                        except OutboxWithdrawn:
                            continue
                        except GreetingExpired as exc:
                            self.outbox_results[item_id] = {"ok": False, "error": str(exc)}
                        except QzoneOutcomeUnknown as exc:
                            logger.warning("Dafeiyu QZone delivery needs verification for item %s", item_id)
                            self.outbox_results[item_id] = {"ok": False, "uncertain": True, "error": str(exc)}
                        except Exception as exc:
                            if item.get("session_type") == "group" and is_mute_send_error(exc):
                                await self._set_group_muted(
                                    str(item.get("target_id") or ""), muted=True,
                                    duration_sec=3600.0, reason=f"outbox_send_error:{str(exc)[:80]}",
                                )
                            logger.exception("Dafeiyu outbox send failed for item %s", item_id)
                            self.outbox_results[item_id] = {"ok": False, "error": str(exc)[:500]}
                    await self.request("POST", f"outbox/{item_id}/ack", json=self.outbox_results[item_id])
                    del self.outbox_results[item_id]

        async def send_outbox_item(self, platform, item):
            bubbles = item.get("bubbles")
            if bubbles is None:
                bubbles = json.loads(item["bubbles_json"])
            if not isinstance(bubbles, list) or any(
                    not isinstance(bubble, str) or not bubble.strip() for bubble in bubbles):
                raise ValueError("empty or invalid outbox message")
            attachments = item.get("attachments")
            if attachments is None:
                raw_att = item.get("attachments_json")
                try:
                    attachments = json.loads(raw_att) if isinstance(raw_att, str) and raw_att.strip() else []
                except ValueError:
                    attachments = []
            if not isinstance(attachments, list):
                attachments = []
            image_media_ids = [
                str(att.get("media_id") or "").strip()
                for att in attachments
                if isinstance(att, dict) and att.get("kind") == "image"
                and re.fullmatch(r"[A-Za-z0-9_-]{4,64}\.(?:png|jpg|jpeg|webp|gif|bmp)", str(att.get("media_id") or "").strip(), re.I)
            ]
            file_attachments = [
                att for att in attachments
                if isinstance(att, dict) and att.get("kind") == "file"
                and re.fullmatch(r"[A-Za-z0-9_.-]{4,80}", str(att.get("media_id") or "").strip())
                and ".." not in str(att.get("media_id") or "")
            ]
            forward_bundles = [
                att for att in attachments
                if isinstance(att, dict) and att.get("kind") == "forward"
                and isinstance(att.get("nodes"), list) and att.get("nodes")
            ]
            if not bubbles and not image_media_ids and not file_attachments and not forward_bundles:
                raise ValueError("empty or invalid outbox message")
            if platform == "qzone":
                return await self.publish_qzone("\n".join(bubbles), item["ugc_right"], item["qq"])

            sent_bubbles = 0

            async def deliverable():
                result = await self.request("GET", f"outbox/{item['id']}/deliverable")
                allowed = result.get("deliverable") is True
                if not allowed and sent_bubbles:
                    raise RuntimeError("automatic message partially delivered; remaining bubbles withdrawn")
                return allowed

            guard = deliverable if platform == "qq" and item.get("reason") in {
                "proactive_friend", "sensor_share", "greeting_morning", "greeting_night", "followup"} else None
            use_fast = (
                platform == "qq"
                and item.get("reason") in {"agent_result", "console_notify"}
                and hasattr(self, "interactive_guard")
            )
            sender_pacer = self.interactive_guard if use_fast else self.pacer
            message_type = {"private": "FriendMessage", "group": "GroupMessage"}[item["session_type"]]
            target = str(item["target_id"])
            if platform == "qq" and item["session_type"] == "group" and self.is_group_muted(target):
                raise RuntimeError("bot is currently muted in this group")
            if not target or ":" in target:
                raise ValueError("invalid QQ outbox target")
            adapter = self.context.get_platform_inst(self.platform_id)
            call_action = getattr(getattr(adapter, "bot", None), "call_action", None)
            if platform == "qq" and callable(call_action):
                _, bot_qq = _resolve_adapter_state(adapter, self.config.get("bot_qq", ""))
                action, target_field = {
                    "private": ("send_private_msg", "user_id"),
                    "group": ("send_group_msg", "group_id"),
                }[item["session_type"]]
                fwd_action = "send_private_forward_msg" if item["session_type"] == "private" else "send_group_forward_msg"
                params = {target_field: int(target)}
                if bot_qq.isdigit():
                    params["self_id"] = bot_qq
                for bubble in bubbles:
                    await sender_pacer.send(send_before_expiry, call_action, action, message=bubble,
                                            expires_at=item.get("expires_at"), deliverable=guard, **params)
                    sent_bubbles += 1
                for media_id in image_media_ids:
                    resp = await self.client.get(f"/api/v1/agent/media/{media_id}")
                    resp.raise_for_status()
                    encoded = base64.b64encode(resp.content).decode("ascii")
                    segments = [{"type": "image", "data": {"file": f"base64://{encoded}"}}]
                    await sender_pacer.send(send_before_expiry, call_action, action, message=segments,
                                            expires_at=item.get("expires_at"), deliverable=guard, **params)
                    sent_bubbles += 1
                for fatt in file_attachments:
                    media_id = str(fatt.get("media_id") or "").strip()
                    display_name = Path(str(fatt.get("filename") or media_id)).name[:120]
                    resp = await self.client.get(f"/api/v1/agent/media/{media_id}")
                    resp.raise_for_status()
                    temp_dir = Path("/AstrBot/data/temp")
                    temp_dir.mkdir(parents=True, exist_ok=True)
                    tmp_file = temp_dir / f"sendfile_{media_id}"
                    tmp_file.write_bytes(resp.content)
                    try:
                        upload_act = "upload_private_file" if item["session_type"] == "private" else "upload_group_file"
                        await sender_pacer.send(
                            send_before_expiry, call_action, upload_act,
                            file=str(tmp_file), name=display_name,
                            expires_at=item.get("expires_at"), deliverable=guard, **params,
                        )
                        sent_bubbles += 1
                    finally:
                        with suppress(OSError):
                            tmp_file.unlink()
                for bundle in forward_bundles:
                    uin = bot_qq if bot_qq.isdigit() else "849697616"
                    nodes = []
                    for node in bundle.get("nodes") or []:
                        if not isinstance(node, dict):
                            continue
                        content = str(node.get("content") or "").strip()
                        if not content:
                            continue
                        nodes.append({
                            "type": "node",
                            "data": {
                                "name": str(node.get("name") or "大肥鱼")[:40],
                                "uin": str(node.get("uin") or uin),
                                "content": content[:3500],
                            },
                        })
                    if not nodes:
                        continue
                    try:
                        await sender_pacer.send(send_before_expiry, call_action, fwd_action, messages=nodes,
                                                expires_at=item.get("expires_at"), deliverable=guard, **params)
                        sent_bubbles += 1
                    except Exception:
                        # Fallback cleanly if adapter doesn't support forward messages
                        fallback_text = "\n\n".join(n["data"]["content"] for n in nodes)[:1200]
                        await sender_pacer.send(send_before_expiry, call_action, action, message=fallback_text,
                                                expires_at=item.get("expires_at"), deliverable=guard, **params)
                        sent_bubbles += 1
                return

            origin = f"{self.platform_id}:{message_type}:{target}"
            for bubble in bubbles:
                if not await sender_pacer.send(send_before_expiry, self.context.send_message, origin,
                                               MessageChain().message(bubble), expires_at=item.get("expires_at"), deliverable=guard):
                    raise RuntimeError("AstrBot adapter did not accept the message")
                sent_bubbles += 1
            for media_id in image_media_ids:
                resp = await self.client.get(f"/api/v1/agent/media/{media_id}")
                resp.raise_for_status()
                encoded = base64.b64encode(resp.content).decode("ascii")
                if not await sender_pacer.send(send_before_expiry, self.context.send_message, origin,
                                               MessageChain([Image.fromBase64(encoded)]),
                                               expires_at=item.get("expires_at"), deliverable=guard):
                    raise RuntimeError("AstrBot adapter did not accept the image message")
                sent_bubbles += 1
            for bundle in forward_bundles:
                fallback_text = "\n\n".join(
                    str(n.get("content") or "").strip() for n in (bundle.get("nodes") or []) if isinstance(n, dict)
                ).strip()[:1200]
                if fallback_text:
                    if not await sender_pacer.send(send_before_expiry, self.context.send_message, origin,
                                                   MessageChain().message(fallback_text),
                                                   expires_at=item.get("expires_at"), deliverable=guard):
                        raise RuntimeError("AstrBot adapter did not accept the forward fallback message")
                    sent_bubbles += 1

        async def poll(self, *operations):
            operations = operations or (self.heartbeat, self.deliver_outbox)
            while True:
                for operation in operations:
                    try:
                        await operation()
                    except Exception:
                        if operation not in self.poll_errors:
                            logger.exception("Dafeiyu %s failed", operation.__name__)
                            self.poll_errors.add(operation)
                    else:
                        self.poll_errors.discard(operation)
                await asyncio.sleep(self.interval)
