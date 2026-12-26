"""HTTP bridge and owner console for the Dafeiyu core."""

import asyncio
import inspect
import json
import logging
import os
import re
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import AliasChoices, AwareDatetime, BaseModel, ConfigDict, Field

import supervisor
from sensors.manager import SensorManager
from sensors.original_posts import OriginalPosts
from sensors.qzone import QzoneReplies, load_qzone_session

from .accounts import AccountManager, LOGIN_URLS, PLATFORMS
from .agent_bridge import AgentBridge
from .brain import Brain, IncomingMessage
from .config import Config, Greetings, _dotenv, _merge, _read_yaml, resolve_timezone
from .db import Database, timestamp
from .greetings import BEIJING, greeting_bubbles, greeting_day, greeting_expires_at
from .outreach import can_reach_out
from .life_loop import LifeLoop, _next_reminder
from .llm import BudgetGovernor, OpenDesignClient
from .model_catalog import (
    build_chat_model_catalog,
    default_chat_model_id,
    default_chat_model_label,
    fetch_provider_quotas,
    get_chat_model_override,
    select_chat_model,
)

ROOT = Path(__file__).resolve().parents[1]
log = logging.getLogger(__name__)
ACCOUNT_CHECK_INTERVAL_SEC = 300
Limit = Annotated[int, Query(ge=1, le=500)]
SessionType = Literal["private", "group"]
Action = Literal["pause", "resume", "browse_now", "reflect_now", "backup_now", "reload_config"]


def _qq_console_state(heartbeat, startup, active, enabled=True, now=None):
    """Only fresh authenticated heartbeats prove that QQ is connected."""
    now = now or datetime.now(UTC)

    def fresh_at(value):
        try:
            at = datetime.fromisoformat(value)
            return at if -30 <= (now - at).total_seconds() <= 90 else None
        except (TypeError, ValueError):
            return None

    if not enabled:
        return "disconnected"
    heartbeat = heartbeat if isinstance(heartbeat, dict) else {}
    startup = startup if isinstance(startup, dict) else {}
    active = active if isinstance(active, dict) else {}
    hb_at = fresh_at(heartbeat.get("at"))
    run_matches = bool(startup.get("runId") and startup.get("runId") == active.get("runId"))
    start_at = fresh_at(startup.get("utc")) if run_matches else None
    if hb_at and heartbeat.get("online") is True and (not start_at or hb_at >= start_at):
        return "connected"
    if start_at and startup.get("state") == "login-wait":
        return "waiting_login"
    if hb_at and heartbeat.get("online") is False:
        return "disconnected"
    if start_at and startup.get("state") in {"starting", "attached"}:
        return "connecting"
    return "disconnected" if heartbeat else "connecting"


class _DirectoryConfig(Config):
    """Use an explicit data directory while retaining Config's validation and overrides."""

    def __init__(self, data_dir: Path):
        self.directory = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        soul = data_dir / "soul.yaml"
        if not soul.exists():
            copyfile(ROOT / "data" / "soul.yaml", soul)
        super().__init__(ROOT)

    def reload(self):
        with self._lock:
            env = {**_dotenv(self.root / ".env"), **os.environ}
            self._snapshot = self._build(self.directory, self._raw(), env)
            return self._snapshot

    def _raw(self):
        path = self.directory / "config.yaml"
        defaults = _read_yaml(self.root / "data" / "config.yaml")
        return _merge(defaults, _read_yaml(path)) if path.is_file() else defaults

    def save_config(self, updates):
        with self._lock:
            env = {**_dotenv(self.root / ".env"), **os.environ}
            raw = _merge(self._raw(), updates)
            candidate = self._build(self.directory, raw, env)
            self._build(self.directory, raw, {})
            self.directory.mkdir(parents=True, exist_ok=True)
            supervisor.replace_file(self.directory / "config.yaml",
                                    yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
            self._snapshot = candidate
            return candidate


class ChatPayload(BaseModel):
    platform: str
    session_id: str = Field(coerce_numbers_to_str=True)
    session_type: SessionType = "private"
    sender_id: str = Field(coerce_numbers_to_str=True)
    sender_name: str = ""
    content: str = ""
    message_id: str = ""
    reply_to_id: str = ""
    reply_to_text: str = ""
    reply_to_sender: str = ""
    message_count: int = Field(default=1, ge=1)
    poke_notice: bool = False
    addressed_elsewhere: bool = False
    is_mentioned: bool = Field(False, validation_alias=AliasChoices("is_mentioned", "mentioned"))
    media_desc: str | list[str] | None = Field(
        None, validation_alias=AliasChoices("media_desc", "media_descriptions"),
    )
    images: list[str] = Field(default_factory=list)
    sticker_images: list[str] = Field(default_factory=list)
    videos: list[dict] = Field(default_factory=list)
    recent_context: list[dict] = Field(default_factory=list)
    context_images: list[dict] = Field(default_factory=list)
    sender_avatar_url: str = ""
    self_authored: bool = False
    recipient_id: str = Field(default="", coerce_numbers_to_str=True)
    meta: dict = Field(default_factory=dict)


class DraftEdit(BaseModel):
    content: str | None = Field(default=None, min_length=1)


class ModelSelectPayload(BaseModel):
    selector: str = Field(min_length=1, max_length=120)


class QzoneDraft(BaseModel):
    content: str = Field(min_length=1)
    publish_now: bool = False
    ugc_right: Literal[4, 64] = 64


class QzoneReplyDraft(BaseModel):
    tid: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    comment_id: str = Field(pattern=r"^[0-9]{1,24}$")
    content: str = Field(min_length=1, max_length=10000)


class Routine(BaseModel):
    name: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    kind: str = "custom"
    schedule_time: str = Field(default="09:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    target_platform: str = "qq"


class GreetingConfig(BaseModel):
    enabled: bool | None = None
    morning_window: tuple[str, str] | None = None
    night_window: tuple[str, str] | None = None
    sample_friend_count: int | None = Field(default=None, ge=0)


class GreetingTest(BaseModel):
    kind: Literal["morning", "night"]


class NotificationPayload(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class GroupMutePayload(BaseModel):
    platform: str = "qq"
    group_id: str = Field(min_length=1, coerce_numbers_to_str=True)
    muted: bool = True
    until: float = 0.0
    reason: str = ""


class StickerImportPayload(BaseModel):
    name: str = ""
    image_base64: str = Field(min_length=8)
    category: str = ""
    ocr_text: str = ""
    tags: list[str] = Field(default_factory=list)


class Ack(BaseModel):
    ok: bool
    error: str | None = None
    receipt_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    uncertain: bool = False


class MemoryNote(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    entity_id: str | None = None
    display_name: str | None = None
    affinity: float | None = None


class Reminder(BaseModel):
    target_entity_id: str = Field(min_length=1, coerce_numbers_to_str=True)
    platform: str = "qq"
    session_type: SessionType = "private"
    content: str = Field(min_length=1)
    cron_or_once: str = "once"
    next_run_at: AwareDatetime | None = None
    enabled: bool = True


class Review(BaseModel):
    status: Literal["approved", "rejected"]


class Command(BaseModel):
    command: str = Field(min_length=1)
    platform: str | None = None
    url: str | None = None


class PlatformChange(BaseModel):
    mode: Literal["off", "read_only", "draft_only", "auto"] | None = None
    clear_circuit_breaker: bool = False


class Control(BaseModel):
    action: Action


class AccountCheck(BaseModel):
    platform: str | None = None


class Credentials(BaseModel):
    cookie: str | None = None
    api_key: str | None = None
    owner_qq: str | int | None = None
    webui_url: str | None = None


def _rss_mb():
    process = SimpleNamespace(pid=os.getpid())
    if supervisor.WINDOWS:
        import ctypes
        from ctypes import wintypes

        current_process = supervisor.KERNEL.GetCurrentProcess
        current_process.restype = wintypes.HANDLE
        process._handle = current_process()
    try:
        return supervisor.rss_mb(process)
    except (OSError, ValueError, IndexError):
        return None


def create_app(data_dir: str | Path | None = None, start_loop: bool = True) -> FastAPI:
    config = Config() if data_dir is None else _DirectoryConfig(Path(data_dir).resolve())
    directory = config.data_dir
    sqlite_path = os.environ.get("DAFEIYU_SQLITE_PATH") if data_dir is None else None
    database_path = Path(sqlite_path) if sqlite_path else directory / "dafeiyu.sqlite3"

    @asynccontextmanager
    async def lifespan(application):
        nonlocal db, budget, accounts, llm, brain, sensors, life, originals, agent_bridge
        with Database(database_path) as db:
            budget = BudgetGovernor(config, db)
            accounts = AccountManager(config, db)
            async with OpenDesignClient(config, budget) as llm:
                agent_bridge = AgentBridge(config, db, llm)
                llm.agent_bridge = agent_bridge
                brain = Brain(config, db, llm, budget, agent_bridge=agent_bridge)
                sensors = SensorManager(db, llm, accounts, config)
                originals = OriginalPosts(sensors)
                life = LifeLoop(config, db, budget, llm=llm, browse_callback=sensors.run_browse_session,
                                post_callback=originals.tick)
                # A due SQLite snapshot can block bridge writes in DELETE journal mode.
                settings = config.settings.life_loop
                if start_loop and settings.enabled:
                    await asyncio.to_thread(life.backup_if_due, life.clock(), settings.backup_interval_hours)
                application.state.db = db
                application.state.accounts = accounts
                application.state.life_loop = life
                application.state.agent_bridge = agent_bridge
                if start_loop:
                    from .logging_setup import setup_logging
                    setup_logging()
                    agent_bridge.recover_pending_watchers()
                tasks = [asyncio.create_task(work()) for work in (life.run, monitor_accounts)] if start_loop else []
                try:
                    yield
                finally:
                    await agent_bridge.shutdown()
                    for task in tasks:
                        task.cancel()
                    for task in tasks:
                        with suppress(asyncio.CancelledError):
                            await task

    draft_lock = asyncio.Lock()
    login_tasks = set()
    db = budget = accounts = llm = brain = sensors = life = originals = agent_bridge = None
    application = FastAPI(lifespan=lifespan)
    application.state.config = config

    def require_token(token: Annotated[str, Header(alias="X-Dafeiyu-Token")] = ""):
        expected = config.settings.server.auth_token.get_secret_value()
        if expected and not compare_digest(token.encode(), expected.encode()):
            raise HTTPException(401, "Invalid API token")

    if (
        config.settings.server.host not in {"127.0.0.1", "localhost", "::1"}
        and not config.settings.server.auth_token.get_secret_value()
        and os.environ.get("DAFEIYU_DOCKER_COMPOSE") != "1"
    ):
        logging.getLogger(__name__).warning(
            "Security warning: server.host=%s is non-loopback while server.auth_token is empty! "
            "Set DAFEIYU_AUTH_TOKEN before exposing this service.",
            config.settings.server.host,
        )

    api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_token)])
    console = APIRouter(prefix="/console")

    def budget_status():
        limits = config.settings.budget
        usage = db.get_budget_usage(tz=resolve_timezone(config.settings.life_loop.timezone))
        return {"budget_mode": budget.get_budget_mode(), "today_credits": usage["today"],
                "week_credits": usage["7d"], **limits.model_dump()}

    @application.get("/", response_class=HTMLResponse)
    def root():
        index = ROOT / "console" / "index.html"
        if index.is_file():
            return FileResponse(index)
        return "<!doctype html><html><title>Dafeiyu</title><h1>Dafeiyu Core</h1></html>"

    @application.get("/health")
    def health():
        spending = budget_status()
        def nero_state(name):
            try:
                return json.loads((config.data_dir / "neronet" / name).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return {}
        qq = config.settings.platforms.get("qq")
        breaker = (db.get_state("platform_circuit_breakers") or {}).get("qq") or {}
        enabled = getattr(qq, "mode", "auto") != "off" and not (
            breaker.get("tripped", True) if isinstance(breaker, dict) and breaker else bool(breaker))
        qq_state = _qq_console_state(db.get_state("qq_heartbeat"), nero_state("startup-result.json"),
                                     nero_state("active-supervisor.json"), enabled)
        return {"ok": True, "status": "ok", "qq_state": qq_state,
                "life_state": db.get_state("phase", "starting"),
                "rss_mb": _rss_mb(), **{key: spending[key] for key in
                                       ("budget_mode", "today_credits", "week_credits")}}

    @api.post("/chat/incoming")
    async def incoming(payload: ChatPayload):
        media = payload.media_desc
        supported = inspect.signature(IncomingMessage).parameters
        attached = payload.model_dump(include={
            "images", "sticker_images", "videos",
            "recent_context", "context_images", "sender_avatar_url",
        })
        if "sticker_images" not in supported:
            attached["images"].extend(payload.sticker_images)
        if "videos" not in supported:
            for video in payload.videos:
                frames = video.get("frames", [])
                if isinstance(frames, list):
                    attached["images"].extend(frame for frame in frames if isinstance(frame, str))
        message = IncomingMessage(
            platform=payload.platform, session_id=payload.session_id, session_type=payload.session_type,
            sender_id=payload.sender_id, sender_name=payload.sender_name, content=payload.content,
            message_id=payload.message_id, reply_to_id=payload.reply_to_id,
            message_count=payload.message_count, poke_notice=payload.poke_notice,
            addressed_elsewhere=payload.addressed_elsewhere,
            reply_to_text=payload.reply_to_text, reply_to_sender=payload.reply_to_sender,
            mentioned=payload.is_mentioned, media_descriptions=[media] if isinstance(media, str) else media or [],
            self_authored=payload.self_authored, recipient_id=payload.recipient_id,
            **{key: value for key, value in attached.items() if key in supported},
        )
        for key in ("sticker_images", "videos"):
            if key not in supported and hasattr(message, "__dict__"):
                setattr(message, key, attached[key])
        return await brain.handle_incoming_message(message)

    @api.post("/bridge/heartbeat")
    async def heartbeat(payload: dict):
        info = accounts.record_qq_heartbeat(payload)
        catchup = None
        if info["now_online"] and (not info["was_online"] or info["switched_account"]):
            catchup = await life.catchup_daily_tasks_on_login(info["bot_qq"])
        return {"ok": True, "bot_qq": info["bot_qq"], "catchup_triggered": catchup is not None, "catchup": catchup}

    def set_qq_dm_permission(row: dict, allowed: bool):
        try:
            profile = json.loads(row["profile_json"] or "{}")
        except (TypeError, ValueError):
            profile = {}
        if not isinstance(profile, dict):
            profile = {}
        profile["can_dm"] = allowed
        db.update("relations", row["entity_id"], profile_json=profile)

    @api.post("/bridge/group_mute")
    def bridge_group_mute(payload: GroupMutePayload):
        import time as _time
        gid = str(payload.group_id).strip()
        raw_muted = db.get_state("muted_groups")
        muted = dict(raw_muted) if isinstance(raw_muted, dict) else {}
        now_ts = _time.time()
        # Prune already-expired entries
        muted = {
            k: v for k, v in muted.items()
            if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts
        }
        if payload.muted:
            until = float(payload.until) if payload.until and payload.until > now_ts else (now_ts + 3600.0)
            muted[gid] = {
                "until": until,
                "reason": (payload.reason or "group_ban")[:120],
                "updated_at": timestamp(),
            }
        else:
            muted.pop(gid, None)
        db.set_state("muted_groups", muted)
        db.insert(
            "activity_feed",
            event_type="group_mute",
            platform=payload.platform,
            title=f"群 {gid} 已{'禁言屏蔽' if payload.muted else '解除禁言'}",
            detail=(payload.reason or "")[:200],
            level="warning" if payload.muted else "info",
        )
        return {"ok": True, "group_id": gid, "muted": payload.muted, "muted_groups": list(muted.keys())}

    @api.get("/bridge/muted_groups")
    def bridge_muted_groups():
        import time as _time
        raw_muted = db.get_state("muted_groups")
        now_ts = _time.time()
        active = {
            k: v for k, v in (raw_muted.items() if isinstance(raw_muted, dict) else ())
            if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts
        }
        return {"ok": True, "muted_groups": active}

    @api.post("/bridge/friends")
    def bridge_friends(payload: dict):
        raw_ids = payload.get("friend_ids")
        if payload.get("platform") != "qq" or not isinstance(raw_ids, list):
            raise HTTPException(422, "Expected a QQ friend list")
        bot_qq = payload.get("bot_qq")
        if not isinstance(bot_qq, str):
            raise HTTPException(422, "Expected bot_qq to be a string")
        friend_set = set()
        for value in raw_ids:
            if isinstance(value, str):
                friend_id = value.strip()
                if friend_id.isascii() and friend_id.isdigit():
                    friend_set.add(friend_id)
        sorted_ids = sorted(friend_set)
        with db.transaction():
            db.set_state("qq_friend_ids", {
                "friend_ids": sorted_ids, "bot_qq": bot_qq.strip(), "updated_at": timestamp(),
            })
            for row in db.query("SELECT entity_id, role, profile_json FROM relations WHERE platform='qq'"):
                set_qq_dm_permission(row, row["entity_id"] in friend_set or row["role"] == "owner")
        return {"ok": True, "count": len(sorted_ids)}

    @api.get("/outbox/{item_id}/deliverable")
    def outbox_deliverable(item_id: int):
        with db.transaction():
            item = db.get("outbox", item_id)
            if not item or item["platform"] != "qq" or item["status"] != "pending":
                return {"deliverable": False}
            automatic = item["reason"] in {"proactive_friend", "sensor_share", "greeting_morning", "greeting_night", "followup"}
            if not automatic:
                return {"deliverable": True}
            now = datetime.now(UTC)
            if (db.get_state("silent", False) or config.settings.platforms["qq"].mode != "auto"
                    or not can_reach_out(db, item["target_id"], now)):
                return {"deliverable": False}
            expires = greeting_expires_at(item["reason"], item["created_at"])
            if expires is not None and now >= expires:
                return {"deliverable": False}
            if item["reason"] == "followup":
                from .private_memory import memory_updates_pending
                if memory_updates_pending(db, "qq", item["target_id"]):
                    return {"deliverable": False}
                rows = db.query("SELECT * FROM followups WHERE outbox_id=?", (item_id,))
                if any(row["status"] != "completed" or datetime.fromisoformat(row["due_after"]) > now for row in rows):
                    return {"deliverable": False}
                for row in rows:
                    try:
                        hint = json.loads(row["context_hint"] or "{}")
                    except (TypeError, ValueError):
                        hint = {}
                    if isinstance(hint, dict) and hint.get("event_at") and datetime.fromisoformat(row["due_after"]).astimezone(BEIJING).date() < now.astimezone(BEIJING).date():
                        return {"deliverable": False}
            return {"deliverable": True}

    @api.get("/outbox/pending")
    def pending(platform: str = "qq", limit: Limit = 10):
        original_only = False
        if platform == "qzone":
            due = db.get_state("next_social_write_at")
            original_only = bool(due and datetime.fromisoformat(timestamp()) < datetime.fromisoformat(due))
        now = datetime.now(UTC)
        if platform == "qq":
            with db.transaction():
                # A scheduled question may have waited offline past its intended local day.
                for followup in db.query("""SELECT f.id,f.outbox_id,f.due_after FROM followups f
                        JOIN outbox o ON f.outbox_id=o.id WHERE o.platform='qq' AND o.status='pending'
                        AND json_extract(CASE WHEN json_valid(f.context_hint) THEN f.context_hint END,
                                         '$.event_at') IS NOT NULL"""):
                    if datetime.fromisoformat(followup["due_after"]).astimezone(BEIJING).date() < now.astimezone(BEIJING).date():
                        db.update("outbox", followup["outbox_id"], status="expired")
                        db.update("followups", followup["id"], status="expired")
                for item in db.query("""SELECT id,target_id FROM outbox WHERE platform='qq' AND
                        status='pending' AND reason='sensor_share'"""):
                    if not can_reach_out(db, item["target_id"], now):
                        db.update("outbox", item["id"], status="cancelled")
                for item in db.query("SELECT id,reason,created_at FROM outbox WHERE platform='qq' AND status='pending' AND reason LIKE 'greeting_%'"):
                    expires = greeting_expires_at(item["reason"], item["created_at"])
                    if expires is not None and now >= expires:
                        db.query("UPDATE outbox SET status='expired' WHERE id=? AND status='pending'", (item["id"],))
        original_filter = """ AND EXISTS (
            SELECT 1 FROM drafts WHERE drafts.platform='qzone' AND drafts.status='queued'
            AND drafts.action_type='original_post'
            AND json_extract(CASE WHEN json_valid(drafts.result_json) THEN drafts.result_json END, '$.outbox_id')=outbox.id
            AND json_extract(CASE WHEN json_valid(drafts.result_json) THEN drafts.result_json END, '$.scheduled_original')=1
        )""" if original_only else ""
        rows = db.query("SELECT * FROM outbox WHERE platform=? AND status='pending'" + original_filter + " ORDER BY id LIMIT ?",
                        (platform, limit))
        if platform == "qq":
            import time as _time
            raw_muted = db.get_state("muted_groups")
            now_ts = _time.time()
            muted_ids = {
                str(k) for k, v in (raw_muted.items() if isinstance(raw_muted, dict) else ())
                if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts
            }
            if muted_ids:
                rows = [
                    r for r in rows
                    if not (r.get("session_type") == "group" and str(r.get("target_id")) in muted_ids)
                ]
        for row in rows:
            expires = greeting_expires_at(row["reason"], row["created_at"])
            if expires is not None:
                row["expires_at"] = timestamp(expires)
            try:
                row["bubbles"] = json.loads(row["bubbles_json"] or "[]")
            except (TypeError, ValueError):
                row["bubbles"] = []
            try:
                attachments = json.loads(row.get("attachments_json") or "[]")
            except (TypeError, ValueError):
                attachments = []
            row["attachments"] = attachments if isinstance(attachments, list) else []
        return {"items": rows}

    @api.get("/agent/media/{filename}")
    def agent_media(filename: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{4,80}", filename) or ".." in filename:
            raise HTTPException(400, "Invalid media filename")
        media_root = (directory / "agent_media").resolve()
        target = (media_root / filename).resolve()
        if not target.is_relative_to(media_root) or not target.is_file():
            raise HTTPException(404, "Agent media not found")
        return FileResponse(target)

    def qzone_outbox_draft(item_id):
        rows = db.query("""SELECT id,result_json FROM drafts WHERE platform='qzone' AND status='queued'
            AND json_extract(result_json, '$.outbox_id')=? LIMIT 1""", (item_id,))
        return rows[0] if rows else None

    @api.post("/outbox/{item_id}/claim")
    def claim_qzone(item_id: int):
        with db.transaction():
            item = db.get("outbox", item_id)
            mode = getattr(config.settings.platforms.get("qzone"), "mode", "off")
            if (not item or item["platform"] != "qzone" or item["status"] != "pending"
                    or mode not in {"draft_only", "auto"} or sensors.guard.is_tripped("qzone")):
                return {"ok": False}
            draft = qzone_outbox_draft(item_id)
            details = json.loads(draft["result_json"]) if draft else {}
            if details.get("scheduled_original"):
                if mode != "auto" or db.get_state("silent", False):
                    return {"ok": False}
            elif not db.claim_social_write(config.settings.life_loop.social_write_interval_hours):
                return {"ok": False}
            db.update("outbox", item_id, status="dispatching")
            return {"ok": True, "ugc_right": details.get("ugc_right", 64), "qq": details.get("qq", "")}

    @api.post("/outbox/{item_id}/ack")
    def acknowledge(item_id: int, payload: Ack):
        with db.transaction():
            item = db.get("outbox", item_id)
            if item is None:
                raise HTTPException(404, "Outbox item not found")
            is_qzone = item["platform"] == "qzone"
            expires = greeting_expires_at(item["reason"], item["created_at"])
            if (item["status"] == "pending" and not payload.ok
                    and payload.error == "greeting delivery window expired"
                    and expires is not None and datetime.now(UTC) >= expires):
                db.update("outbox", item_id, status="expired")
                return {"ok": True}
            if item["status"] == ("dispatching" if is_qzone else "pending"):
                if is_qzone and payload.ok and not payload.receipt_id:
                    raise HTTPException(422, "Qzone delivery requires a verified post ID")
                failure = "uncertain" if is_qzone and payload.uncertain else "failed"
                err = payload.error or ""
                if (not payload.ok and not is_qzone and failure == "failed"
                        and ("NETWORK_UNAVAILABLE" in err or "Timeout" in err or "timeout" in err.lower())):
                    retries = dict(db.get_state("outbox_retries") or {})
                    key = str(item_id)
                    if int(retries.get(key, 0)) < 1:
                        retries[key] = int(retries.get(key, 0)) + 1
                        db.set_state("outbox_retries", dict(list(retries.items())[-100:]))
                        db.update("outbox", item_id, status="pending", sent_at=None)
                        db.insert("activity_feed", event_type="outbox_retry", platform=item["platform"],
                                  title=f"Outbox #{item_id} 网络抖动，已自动重排 1 次", detail=err[:500], level="info")
                        return {"ok": True, "requeued": True}
                db.update("outbox", item_id, status="sent" if payload.ok else failure,
                          sent_at=timestamp() if payload.ok else None)
                if is_qzone and (draft := qzone_outbox_draft(item_id)):
                    details = json.loads(draft["result_json"])
                    details.update(tid=payload.receipt_id, error=payload.error)
                    db.update_draft(draft["id"], status="published" if payload.ok else failure,
                                    result=details, published_at=timestamp() if payload.ok else None)
                if not payload.ok:
                    db.insert("activity_feed", event_type="outbox_error", platform=item["platform"],
                              title="Outbox delivery failed", detail=err[:1000],
                              level="warning")
                    if (item["platform"] == "qq" and item["session_type"] == "private"
                            and ("添加对方为好友" in err or "result=16" in err or "not friend" in err.lower())):
                        relation = db.get("relations", item["target_id"])
                        if relation and relation.get("platform") == "qq":
                            set_qq_dm_permission(relation, False)
        return {"ok": True}

    @console.get("/overview")
    def overview():
        if os.getenv("DAFEIYU_DOCKER_COMPOSE") == "1":
            state = {"managed_by": "docker_compose"}
        else:
            try:
                state = json.loads((directory / "supervisor_state.json").read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                state = {}
            state = state if isinstance(state, dict) else {}
        snapshot = config.snapshot
        settings = snapshot.settings
        routing = {key: settings.opendesign.models[key].model_dump()
                   for key in ("sticker_vision", "chat", "vision", "background")}
        for route in ("sticker_vision", "chat", "vision", "background"):
            route_chain = snapshot.route_providers.get(route) or (
                snapshot.text_providers if route in {"chat", "background"} else ()
            )
            if route_chain:
                chain = [{"host": urlsplit(ep.base_url).hostname, "id": ep.model}
                         for ep, _ in route_chain]
                routing[route] = {"id": chain[0]["id"], "providers": chain}
        login = getattr(accounts, "get_login_session_state", lambda: {})() or {}
        breakers = db.get_state("platform_circuit_breakers", {})
        platforms = {name: {"mode": settings.mode, "circuit_breaker": breakers.get(name)}
                     for name, settings in config.settings.platforms.items()}
        counts = db.query("""SELECT (SELECT COUNT(*) FROM episodes) AS episodes,
                                    (SELECT COUNT(*) FROM relations) AS relations,
                                    (SELECT COUNT(*) FROM followups WHERE status='pending') AS followups,
                                    (SELECT COUNT(*) FROM evolution_pool WHERE status='pending') AS evolution,
                                    (SELECT COUNT(*) FROM outbox WHERE status='pending') AS outbox""")[0]
        return {"life": {key: db.get_state(key, default) for key, default in (
                    ("phase", "starting"), ("mood", None), ("energy", None), ("social_drive", None),
                    ("silent", False), ("sleep_schedule", {}), ("interest_slots", []),
                    ("next_browse_at", None), ("next_social_write_at", None),
                )}, "budget": budget_status(), "platforms": platforms, "rss_mb": _rss_mb(),
                "supervisor": state, "counts": counts,
                "routing": routing,
                "outbound_pacing": settings.outbound_pacing.model_dump(include={
                    "min_global_interval_sec", "jitter_max_sec"}),
                "memory_limit_mb": login.get("memory_limit_mb", state.get("memory_limit_mb",
                    getattr(settings.supervisor, "normal_memory_limit_mb", 2048))),
                "login_memory_override": bool(login.get("login_memory_override",
                    login.get("active", state.get("login_memory_override", False)))),
                "login_memory_override_supported": state.get("managed_by") != "docker_compose" and (
                    hasattr(accounts, "get_login_session_state") or "login_memory_override" in state),
                "greetings": greeting_summary(settings.life_loop.greetings)}

    @console.get("/diaries")
    def diaries(limit: Limit = 30):
        return {"items": db.list_diaries(limit)}

    @console.post("/diaries/write")
    async def write_diary():
        diary = await life.run_reflection()
        return {"ok": diary is not None, "diary": diary}

    @console.get("/sent")
    def sent(limit: Limit = 60):
        return {"items": db.list_sent_history(limit)}

    @console.get("/original-posts")
    def original_post_status():
        return originals.console_status()

    @console.get("/drafts")
    def drafts(status: str = "", platform: str = "", limit: Limit = 50):
        return {"items": db.list_drafts(status=status or None, platform=platform or None, limit=limit)}

    @console.post("/browse/{platform}")
    async def browse_for_review(platform: Literal["bilibili", "xiaoheihe", "tieba"]):
        if not claim_manual_browse():
            return {"ok": False, "error": "全平台阅读冷却中", "next_browse_at": db.get_state("next_browse_at")}
        result = await sensors.run_browse_session(platform, draft_preview=True)
        return {"ok": result.ok, "draft_id": result.draft_id,
                "items": [{"title": item.title, "summary": item.summary, "url": item.url} for item in result.items],
                "error": result.risk_alert.detail if result.risk_alert else result.error}

    def claim_manual_browse():
        settings = config.settings.life_loop
        return (not settings.social_write_interval_hours
                or life.claim_browse_round(datetime.now(UTC), settings.browse_interval_minutes))

    def pending_draft(draft_id):
        draft = db.get_draft(draft_id)
        if draft is None:
            raise HTTPException(404, "Draft not found")
        if draft["status"] != "pending":
            raise HTTPException(409, "Draft is no longer pending")
        return draft

    def queue_qzone(draft_id, content):
        return db.queue_qzone(draft_id, content, config.settings.owner.qq_id)

    @console.post("/drafts/qzone")
    def create_qzone_draft(payload: QzoneDraft):
        content = payload.content.strip()
        if not content:
            raise HTTPException(422, "Draft content is empty")
        mode = getattr(config.settings.platforms.get("qzone"), "mode", "off")
        if mode not in {"draft_only", "auto"}:
            raise HTTPException(409, "Qzone drafting is disabled")
        with db.transaction():
            draft_id = db.add_draft("qzone", content, action_type="qzone_post")
            db.update_draft(draft_id, result={"ugc_right": payload.ugc_right})
            if payload.publish_now and mode == "auto" and not sensors.guard.is_tripped("qzone"):
                return queue_qzone(draft_id, content)
            return {"ok": True, "id": draft_id, "queued": False}

    @console.post("/drafts/qzone/reply")
    def create_qzone_reply(payload: QzoneReplyDraft):
        mode = getattr(config.settings.platforms.get("qzone"), "mode", "off")
        qq = str((db.get_state("qq_heartbeat") or {}).get("bot_qq") or "")
        if mode not in {"draft_only", "auto"} or not re.fullmatch(r"[0-9]{4,16}", qq):
            raise HTTPException(409, "请先启用 QQ 空间并连接机器人账号。")
        if not (content := payload.content.strip()):
            raise HTTPException(422, "回复不能为空。")
        with db.transaction():
            draft_id = db.add_draft("qzone", content, action_type="qzone_reply", target_id=payload.tid,
                                    target_title="回复 QQ 空间评论", target_url=f"https://user.qzone.qq.com/{qq}/mood/{payload.tid}")
            db.update_draft(draft_id, result={"qq": qq, "comment_id": payload.comment_id})
        return {"ok": True, "id": draft_id}

    @console.post("/drafts/{draft_id}/publish")
    async def publish_draft(draft_id: int, payload: DraftEdit | None = None):
        async with draft_lock:
            with db.transaction():
                draft = pending_draft(draft_id)
                content = (payload.content if payload and payload.content is not None else draft["content"]).strip()
                if not content:
                    raise HTTPException(422, "Draft content is empty")
                if draft["platform"] == "qzone" and draft["action_type"] == "qzone_post":
                    mode = getattr(config.settings.platforms.get("qzone"), "mode", "off")
                    if mode not in {"draft_only", "auto"} or sensors.guard.is_tripped("qzone"):
                        raise HTTPException(409, "Qzone publishing is disabled or circuit is open")
                    db.update_draft(draft_id, content=content)
                    return queue_qzone(draft_id, content)
                if payload and payload.content is not None:
                    db.update_draft(draft_id, content=content)
            if draft["action_type"] == "original_post":
                return await originals.publish(draft_id)
            return await sensors.publish_draft_by_id(draft_id)

    @console.get("/qzone/comments/{tid}")
    async def own_qzone_comments(tid: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tid):
            raise HTTPException(422, "说说编号无效。")
        qq = str((db.get_state("qq_heartbeat") or {}).get("bot_qq") or "")
        session = load_qzone_session(directory, qq) if qq else {}
        if not session:
            return {"ok": False, "error": "请先登录机器人 QQ 的空间网页，再读取评论。"}
        return await QzoneReplies(session).comments(qq, tid)

    @console.post("/drafts/{draft_id}/reject")
    async def reject_draft(draft_id: int):
        async with draft_lock:
            with db.transaction():
                pending_draft(draft_id)
                db.update_draft(draft_id, status="rejected")
        return {"ok": True}

    @console.get("/routines")
    def routines():
        return {"items": db.list_daily_routines()}

    @console.post("/routines")
    def create_routine(payload: Routine):
        if payload.target_platform not in config.settings.platforms:
            raise HTTPException(422, "Unknown target platform")
        if not payload.name.strip() or not payload.prompt.strip():
            raise HTTPException(422, "Routine name and prompt are required")
        return {"ok": True, "id": db.add_daily_routine(**payload.model_dump())}

    @console.post("/routines/{routine_id}/toggle")
    def toggle_routine(routine_id: int):
        with db.transaction():
            routine = db.get("daily_routines", routine_id)
            if not routine:
                raise HTTPException(404, "Routine not found")
            enabled = not routine["enabled"]
            db.update_daily_routine(routine_id, enabled=enabled)
        return {"ok": True, "enabled": enabled}

    @console.delete("/routines/{routine_id}")
    def delete_routine(routine_id: int):
        if not db.delete_daily_routine(routine_id):
            raise HTTPException(404, "Routine not found")
        return {"ok": True}

    @console.post("/routines/catchup")
    async def catchup_routines():
        bot_qq = getattr(config.settings.platforms.get("qq"), "bot_qq", "")
        return await life.catchup_daily_tasks_on_login(bot_qq)

    def greeting_summary(settings):
        return {"enabled": settings.enabled, "sample_friend_count": settings.sample_friend_count,
                "morning_window": [t.strftime("%H:%M") for t in settings.morning_window],
                "night_window": [t.strftime("%H:%M") for t in settings.night_window]}

    @console.post("/greetings/config")
    async def update_greetings(payload: GreetingConfig):
        async with life._tick_lock:
            current = config.settings.life_loop.greetings
            updates = payload.model_dump(exclude_none=True)
            try:
                Greetings.model_validate({**current.model_dump(), **updates})
                settings = config.save_config({"life_loop": {"greetings": updates}})
            except ValueError as exc:
                raise HTTPException(422, "Invalid greeting settings") from exc
            if {"morning_window", "night_window"} & updates.keys():
                db.set_state("greeting_schedule", {})
        return {"ok": True, "greetings": greeting_summary(settings.settings.life_loop.greetings)}

    @console.post("/greetings/test")
    async def test_greeting(payload: GreetingTest):
        owner = config.settings.owner.qq_id
        now = datetime.now(BEIJING)
        if greeting_day(payload.kind, now) is None:
            return {"ok": True, "queued": False, "preview": [], "skipped": "outside_greeting_window"}
        preview = await greeting_bubbles(db, payload.kind, owner, now, llm=life.llm,
                                         chat_settings=config.settings.chat)
        qq = config.settings.platforms.get("qq")
        if (greeting_day(payload.kind, datetime.now(BEIJING)) != greeting_day(payload.kind, now)
                or not preview or not owner or not qq or qq.mode != "auto" or sensors.guard.is_tripped("qq")):
            return {"ok": True, "queued": False, "preview": preview}
        item_id = db.insert("outbox", platform="qq", target_id=owner, session_type="private",
                            bubbles_json=preview, reason=f"greeting_test_{payload.kind}", created_at=now)
        return {"ok": True, "queued": True, "preview": preview, "outbox_id": item_id}

    @console.post("/notify")
    def notify_owner(payload: NotificationPayload):
        owner = str(config.settings.owner.qq_id or "").strip()
        qq = config.settings.platforms.get("qq")
        if not owner or not qq or qq.mode != "auto":
            raise HTTPException(409, "QQ owner notification is not configured")
        item_id = db.insert("outbox", platform="qq", target_id=owner, session_type="private",
                            bubbles_json=[payload.content], reason="game_task_complete",
                            created_at=datetime.now(BEIJING))
        return {"ok": True, "queued": True, "outbox_id": item_id}

    @console.get("/feed")
    def feed(limit: Limit = 60):
        return {"items": db.list_rows("activity_feed", limit=limit)}

    @console.get("/events")
    async def events():
        async def stream():
            async with life.subscribe() as queue:
                yield ": ping\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": ping\n\n"
                    else:
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @console.get("/memory")
    def memory(q: str = "", source: str = "", limit: Limit = 30):
        filters = {"source": source} if source else {}
        episodes = (db.search_episodes(q, source=source or None, limit=limit) if q.strip()
                    else db.list_rows("episodes", limit=limit, **filters))
        relations = db.query(
            """SELECT * FROM relations WHERE instr(lower(entity_id || ' ' ||
               coalesce(display_name,'') || ' ' || coalesce(style_notes,'')), lower(?)) > 0 OR ? = ''
               ORDER BY updated_at DESC LIMIT ?""", (q, q, limit),
        )
        followups = db.query(
            """SELECT * FROM followups WHERE instr(lower(coalesce(topic,'') || ' ' ||
               coalesce(context_hint,'') || ' ' || coalesce(target_entity_id,'')), lower(?)) > 0 OR ? = ''
               ORDER BY id DESC LIMIT ?""", (q, q, limit),
        )
        return {"episodes": episodes, "relations": relations, "followups": followups}

    @console.post("/memory/note")
    def memory_note(payload: MemoryNote):
        if payload.entity_id:
            updates = {"style_notes": payload.summary, "updated_at": timestamp()}
            updates.update(payload.model_dump(include={"display_name", "affinity"}, exclude_none=True))
            with db.transaction():
                if not db.update("relations", payload.entity_id, **updates):
                    db.insert("relations", entity_id=payload.entity_id, **updates)
            return {"ok": True, "entity_id": payload.entity_id}
        item_id = db.insert("episodes", source="manual", title=payload.title,
                            summary=payload.summary, tags=payload.tags)
        return {"ok": True, "id": item_id}

    @console.get("/reminders")
    def reminders(limit: Limit = 60):
        return {"items": db.list_rows("reminders", limit=limit)}

    @console.post("/reminders")
    def add_reminder(payload: Reminder):
        now = datetime.now(resolve_timezone(config.settings.life_loop.timezone))
        try:
            schedule = _next_reminder(payload.cron_or_once, now)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, "Invalid reminder schedule") from exc
        next_run = payload.next_run_at or schedule
        if next_run is None:
            raise HTTPException(422, "A one-time reminder requires next_run_at")
        item_id = db.insert("reminders", **payload.model_dump(exclude={"next_run_at"}), next_run_at=next_run)
        return {"ok": True, "id": item_id}

    @console.delete("/reminders/{reminder_id}")
    def delete_reminder(reminder_id: int):
        if not db.delete("reminders", reminder_id):
            raise HTTPException(404, "Reminder not found")
        return {"ok": True}

    @console.get("/stickers")
    def stickers(limit: Limit = 100):
        return {"items": db.list_rows("stickers", limit=limit)}

    @console.post("/stickers/import")
    async def import_sticker(payload: StickerImportPayload):
        import base64
        import hashlib
        from .sticker_guard import classify_and_screen_sticker

        raw_b64 = payload.image_base64.strip()
        data_uri = raw_b64 if raw_b64.startswith("data:image/") else ""
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        elif raw_b64.startswith("base64://"):
            raw_b64 = raw_b64.removeprefix("base64://")
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=False)
        except (ValueError, OSError):
            raise HTTPException(400, "Invalid base64 image data")
        if not data_uri:
            data_uri = f"data:image/png;base64,{base64.b64encode(raw_bytes).decode('ascii')}"

        snap = config.snapshot
        has_vision = bool(
            config.api_key
            or snap.route_providers.get("sticker_vision")
            or snap.route_providers.get("vision")
            or snap.text_providers
        )
        verdict = await classify_and_screen_sticker(
            raw_bytes,
            name=payload.name.strip(),
            category_hint=payload.category.strip(),
            ocr_text=payload.ocr_text.strip(),
            llm=llm if has_vision else None,
            data_uri=data_uri if has_vision else "",
        )
        if not verdict.get("allowed"):
            return {"ok": False, "rejected": True, "reasons": verdict.get("reasons", [])}

        digest = hashlib.sha256(raw_bytes).hexdigest()
        ext = verdict.get("ext") or ".png"
        sticker_dir = (config.data_dir / "stickers").resolve()
        sticker_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{digest}{ext}"
        dest = sticker_dir / fname
        if not dest.exists():
            dest.write_bytes(raw_bytes)
        merged_tags = list(dict.fromkeys([
            *(t.strip() for t in payload.tags if isinstance(t, str) and t.strip()),
            *(verdict.get("tags") or []),
        ]))
        existing = db.query("SELECT id FROM stickers WHERE file_path LIKE ?", (f"%{fname}",))
        if existing:
            db.update(
                "stickers", existing[0]["id"],
                category=verdict["category"],
                emotion=verdict.get("emotion") or "",
                tags=merged_tags,
                ocr_text=verdict.get("ocr_text") or "",
                enabled=1,
            )
            return {"ok": True, "id": existing[0]["id"], "updated": True, "category": verdict["category"], "tags": merged_tags}
        sid = db.insert(
            "stickers",
            name=(payload.name.strip() or verdict.get("emotion") or digest[:12]),
            file_path=str(dest),
            tags=merged_tags,
            emotion=verdict.get("emotion") or "",
            category=verdict["category"],
            ocr_text=verdict.get("ocr_text") or "",
            enabled=1,
        )
        return {"ok": True, "id": sid, "category": verdict["category"], "emotion": verdict.get("emotion") or "", "tags": merged_tags}

    @console.post("/stickers/autotag")
    async def autotag_stickers():
        try:
            from .media import auto_tag_stickers
        except ImportError:
            return {"ok": False, "message": "表情包识图模块暂不可用"}
        snap = config.snapshot
        has_vision = bool(
            config.api_key
            or snap.route_providers.get("sticker_vision")
            or snap.route_providers.get("vision")
            or snap.text_providers
        )
        if not has_vision:
            return {"ok": False, "message": "请先配置可用的视觉 API Key"}
        result = auto_tag_stickers(db, llm)
        return {"ok": True, "result": await result if inspect.isawaitable(result) else result}

    @console.get("/evolution")
    def evolution(status: Literal["pending", "approved", "rejected"] = "pending", limit: Limit = 60):
        return {"items": db.list_rows("evolution_pool", status=status, limit=limit)}

    @console.post("/evolution/{item_id}/review")
    def review(item_id: int, payload: Review):
        if not db.update("evolution_pool", item_id, status=payload.status, reviewed_at=timestamp()):
            raise HTTPException(404, "Evolution item not found")
        return {"ok": True}

    async def perform_control(action: Action):
        if action in {"pause", "resume"}:
            db.set_state("silent", action == "pause")
            life.publish_event({"event_type": "control", "action": action})
        elif action == "browse_now":
            if not claim_manual_browse():
                return {"ok": False, "result": "全平台阅读冷却中。"}
            result = await sensors.run_browse_session()
            return {"ok": result.ok, "result": result.error or [item.summary for item in result.items]}
        elif action == "reflect_now":
            reflect = getattr(life, "run_reflection", None)
            if reflect is not None:
                await reflect()
            else:
                async with life._tick_lock:
                    await life._reflect(life.clock().astimezone(resolve_timezone(config.settings.life_loop.timezone)))
        elif action == "backup_now":
            backup = await asyncio.to_thread(db.create_verified_backup)
            db.set_state("last_backup_at", timestamp())
            return {"ok": True, "result": backup.name}
        elif action == "reload_config":
            await asyncio.to_thread(config.reload)
            web = config.settings.platforms.get("web")
            sensors.web_reader.enable_headless_playwright = getattr(web, "enable_headless_playwright", False)
            sensors.web_reader.playwright_timeout_sec = getattr(web, "playwright_timeout_sec", 25)
        return {"ok": True}

    @console.post("/control")
    async def control(payload: Control):
        return await perform_control(payload.action)

    @console.post("/command")
    async def command(payload: Command):
        task_id = db.insert("owner_tasks", command=payload.command, status="running")
        ok = True
        try:
            action = payload.command.strip().lower()
            owner = config.settings.owner
            agent_handled = None
            if owner.qq_id and agent_bridge is not None and not payload.url:
                agent_handled = await agent_bridge.maybe_handle_owner_message(IncomingMessage(
                    platform="qq", session_id="console:owner", sender_id=owner.qq_id,
                    sender_name=owner.name, content=payload.command,
                ))
            if agent_handled is not None:
                result = "\n".join(agent_handled.get("bubbles") or [])
                ok = bool(result)
            elif payload.url or re.search(r"搜索|搜\s*github|看帖子|查找|查资料|查一下|浏览|去逛|搜一下|\b(?:search|browse|look up|research)\b", action):
                result = await sensors.research_for_owner(payload.command, url=payload.url, platform=payload.platform)
            elif action in {"pause", "resume", "browse_now", "reflect_now", "backup_now", "reload_config"}:
                outcome = await perform_control(action)
                ok, result = outcome["ok"], outcome.get("result", action)
            else:
                if owner.qq_id:
                    reply = await brain.handle_incoming_message(IncomingMessage(
                        platform="qq", session_id="console:owner", sender_id=owner.qq_id,
                        sender_name=owner.name, content=payload.command,
                    ))
                    result = "\n".join(reply["bubbles"])
                else:
                    result = await llm.complete([{"role": "user", "content": payload.command}],
                                                task_type="owner_command", owner_private=True)
                ok = bool(result)
        except asyncio.CancelledError:
            db.update("owner_tasks", task_id, status="failed", result_summary="Command cancelled",
                      completed_at=timestamp())
            raise
        except Exception as exc:
            log.error("Owner command %s failed (%s)", task_id, type(exc).__name__)
            ok, result = False, "Command failed"
        db.update("owner_tasks", task_id, status="completed" if ok else "failed",
                  result_summary=result if isinstance(result, str) else json.dumps(result, ensure_ascii=False),
                  completed_at=timestamp())
        return {"ok": ok, "task_id": task_id, "result": result}

    @console.post("/platform/{platform}")
    def platform_change(platform: str, payload: PlatformChange):
        current = config.settings.platforms.get(platform)
        if current is None:
            raise HTTPException(404, "Platform not found")
        if payload.mode is not None:
            config.save_config({"platforms": {platform: {"mode": payload.mode}}})
        if payload.clear_circuit_breaker:
            if platform in PLATFORMS:
                accounts.save_credentials(platform, {"clear_circuit_breaker": True})
            else:
                with db.transaction():
                    sensors.guard.clear(platform)
        return {"ok": True, "mode": config.settings.platforms[platform].mode}

    def require_platform(platform: str):
        if platform not in PLATFORMS:
            raise HTTPException(404, "Account platform not found")
        return platform

    def observe_accounts():
        statuses = accounts.get_all_status()
        now = datetime.now().timestamp()
        with db.transaction():
            observations = db.get_state("console_disconnect_observations", {})
            updated = {}
            for platform, info in statuses.items():
                previous = observations.get(platform, {})
                cutoff = now - 7 * 86400
                drops = [at for at in previous.get("drops", []) if at >= cutoff]
                online = info["online"]
                if previous.get("online") and not online and info["mode"] != "off":
                    drops.append(now)
                updated[platform] = {"online": online, "drops": drops}
                info.update(login_url=info.get("login_url") or LOGIN_URLS.get(platform),
                            disconnects_24h=sum(at >= now - 86400 for at in drops),
                            disconnects_7d=len(drops), disconnect_alert=bool(drops and not online))
            if updated != observations:
                db.set_state("console_disconnect_observations", updated)
        return statuses

    async def monitor_accounts():
        while True:
            try:
                await accounts.check_all()
                observe_accounts()
                accounts.log.recovered("account_monitor")
            except Exception as exc:
                accounts.log.error_once("account_monitor", type(exc).__name__)
            await asyncio.sleep(ACCOUNT_CHECK_INTERVAL_SEC)

    @console.get("/accounts")
    def account_status():
        return observe_accounts()

    @console.post("/accounts/check")
    async def check_accounts(payload: AccountCheck):
        if payload.platform is not None:
            platform = require_platform(payload.platform)
            await accounts.check_platform(platform)
            return observe_accounts()[platform]
        await accounts.check_all()
        return observe_accounts()

    @console.post("/accounts/bilibili/qr/start")
    async def start_qr():
        return await accounts.start_bilibili_qr()

    @console.get("/accounts/bilibili/qr/poll")
    async def poll_qr(qrcode_key: str):
        return await accounts.poll_bilibili_qr(qrcode_key)

    @console.post("/accounts/{platform}/credentials")
    async def save_credentials(platform: str, payload: Credentials):
        require_platform(platform)
        try:
            await asyncio.to_thread(accounts.save_credentials, platform, payload.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return await accounts.check_platform(platform)

    @console.post("/accounts/{platform}/open-login-window")
    async def open_login(platform: str):
        platform = require_platform(platform)
        task = asyncio.create_task(accounts.open_local_login_window(platform))
        login_tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if not asyncio.current_task().cancelling():
                return {"ok": True, "message": "登录会话已结束"}
            raise
        finally:
            login_tasks.discard(task)

    @console.post("/accounts/login-session/end")
    async def end_login_session():
        end = getattr(accounts, "end_login_session", None)
        if end is not None:
            result = end()
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, dict) else {"ok": True}
        tasks = list(login_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return {"ok": True}

    @console.post("/supervisor/restart/{service}")
    def restart_service(service: str):
        if service not in {"core", "astrbot", "neronet"}:
            raise HTTPException(404, "Service not found")
        if os.getenv("DAFEIYU_DOCKER_COMPOSE") == "1":
            compose_service = "dafeiyu-core" if service == "core" else service
            raise HTTPException(409, f"请使用 docker compose restart {compose_service} 重启服务")
        supervisor.replace_file(directory / "supervisor_cmd.json", json.dumps({
            "action": "restart_service", "service": service, "requested_at": timestamp(),
        }))
        return {"ok": True, "queued": True}

    @console.get("/agent/status")
    async def console_agent_status():
        wb = agent_bridge.get_workbench()
        try:
            host = await agent_bridge.fetch_status()
            return {"ok": True, "online": True, "base_url": agent_bridge.resolve_base_url(),
                    "workbench": wb, "host": host}
        except Exception as exc:
            return {"ok": False, "online": False, "base_url": agent_bridge.resolve_base_url(),
                    "workbench": wb, "error": str(exc)[:240]}

    @console.get("/agent/sessions")
    async def console_agent_sessions(backend: Literal["all", "codex", "antigravity"] = "all", limit: int = 12):
        try:
            sessions = await agent_bridge.fetch_sessions(backend=backend, limit=limit)
            return {"ok": True, "sessions": sessions}
        except Exception as exc:
            return {"ok": False, "sessions": [], "error": str(exc)[:240]}

    @console.get("/agent/jobs")
    async def console_agent_jobs(limit: int = 20):
        try:
            jobs = await agent_bridge.fetch_jobs(limit=limit)
            return {"ok": True, "jobs": jobs}
        except Exception as exc:
            return {"ok": False, "jobs": [], "error": str(exc)[:240]}

    @console.post("/agent/jobs/{job_id}/cancel")
    async def console_agent_cancel(job_id: str):
        try:
            return await agent_bridge._request("POST", f"/v1/jobs/{job_id}/cancel", timeout=10.0)
        except Exception as exc:
            raise HTTPException(502, f"Unable to cancel host agent job: {exc}") from exc

    @console.post("/agent/unbind")
    def console_agent_unbind():
        wb = agent_bridge.get_workbench()
        wb["active_session_id"] = ""
        wb["active_session_title"] = ""
        agent_bridge.save_workbench(wb)
        return {"ok": True, "workbench": wb}

    @console.get("/messages")
    def console_messages(
        session_id: str = "",
        q: str = "",
        direction: Literal["all", "in", "out"] = "all",
        limit: Limit = 80,
    ):
        where = ["1=1"]
        params: list = []
        if session_id.strip():
            where.append("session_id=?")
            params.append(session_id.strip())
        if direction in {"in", "out"}:
            where.append("direction=?")
            params.append(direction)
        if q.strip():
            where.append("(content LIKE ? OR sender_name LIKE ? OR meta_json LIKE ?)")
            like = f"%{q.strip()}%"
            params.extend([like, like, like])
        params.append(limit)
        items = db.query(
            f"""SELECT id, session_id, platform, sender_id, sender_name, direction, content, meta_json, created_at
                FROM messages WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?""",
            tuple(params),
        )
        sessions = db.query(
            """SELECT session_id, COUNT(*) AS cnt, MAX(created_at) AS last_at
               FROM messages GROUP BY session_id ORDER BY last_at DESC LIMIT 30"""
        )
        return {"ok": True, "items": items, "sessions": sessions}

    @console.get("/budget/ledger")
    def console_budget_ledger(days: int = 14, limit: Limit = 40):
        days = max(1, min(90, int(days)))
        since = timestamp(datetime.now(UTC) - timedelta(days=days))
        by_model = db.query(
            """SELECT model, tier, task_type, COUNT(*) AS calls,
                 SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                 ROUND(SUM(credits_used), 2) AS credits_used
               FROM budget_ledger WHERE created_at >= ?
               GROUP BY model, tier, task_type ORDER BY calls DESC LIMIT 50""",
            (since,),
        )
        by_day = db.query(
            """SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS calls,
                 SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                 ROUND(SUM(credits_used), 2) AS credits_used
               FROM budget_ledger WHERE created_at >= ?
               GROUP BY day ORDER BY day DESC LIMIT 30""",
            (since,),
        )
        recent = db.query(
            """SELECT id, model, tier, task_type, prompt_tokens, completion_tokens, credits_used, created_at
               FROM budget_ledger ORDER BY id DESC LIMIT ?""",
            (limit,),
        )
        return {"ok": True, "days": days, "by_model": by_model, "by_day": by_day, "recent": recent}

    @console.get("/outbox")
    def console_outbox(status: Literal["all", "pending", "sent", "failed", "cancelled"] = "all", limit: Limit = 60):
        import time as _time
        if status == "all":
            items = db.query("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
        else:
            items = db.query("SELECT * FROM outbox WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        raw_muted = db.get_state("muted_groups") or {}
        now_ts = _time.time()
        muted_groups = [
            {"group_id": str(k), "until": float(v.get("until") or 0.0), "reason": str(v.get("reason") or "")}
            for k, v in (raw_muted.items() if isinstance(raw_muted, dict) else ())
            if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts
        ]
        return {"ok": True, "items": items, "muted_groups": muted_groups}

    @console.post("/outbox/{item_id}/retry")
    def console_outbox_retry(item_id: int):
        item = db.get("outbox", item_id)
        if not item:
            raise HTTPException(404, "Outbox item not found")
        db.update("outbox", item_id, status="pending", sent_at=None)
        return {"ok": True}

    @console.post("/outbox/{item_id}/cancel")
    def console_outbox_cancel(item_id: int):
        item = db.get("outbox", item_id)
        if not item:
            raise HTTPException(404, "Outbox item not found")
        db.update("outbox", item_id, status="cancelled")
        return {"ok": True}

    @console.post("/muted_groups/{group_id}/unmute")
    def console_unmute_group(group_id: str):
        raw_muted = dict(db.get_state("muted_groups") or {})
        raw_muted.pop(str(group_id), None)
        db.set_state("muted_groups", raw_muted)
        return {"ok": True, "group_id": str(group_id)}

    @console.get("/models")
    async def console_models(refresh: bool = False):
        catalog = build_chat_model_catalog(config)
        quotas = await fetch_provider_quotas(config, db, agent_bridge=agent_bridge, force=refresh)
        override = get_chat_model_override(db)
        override_id = str(override.get("id") or "") if override else ""
        default_id = default_chat_model_id(config)
        active_id = override_id or default_id
        active_opt = next((o for o in catalog if o.id == active_id), None)
        return {
            "ok": True,
            "active_id": active_id,
            "is_override": bool(override_id),
            "active_label": active_opt.label if active_opt else default_chat_model_label(config),
            "default_id": default_id,
            "quotas": quotas,
            "models": [
                opt.to_public_dict(active=(opt.id == active_id), quota=quotas.get(opt.provider, ""))
                for opt in catalog
            ],
        }

    @console.post("/models/select")
    async def console_models_select(payload: ModelSelectPayload):
        ok, chosen, msg = await asyncio.to_thread(select_chat_model, config, db, payload.selector)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True, "message": msg, "selected_id": chosen.id if chosen else None}

    api.include_router(console)
    application.include_router(api)
    return application


app = create_app()
