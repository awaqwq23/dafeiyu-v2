"""Recipient-specific pauses and spacing for unsolicited QQ messages."""

import re
from datetime import datetime, timedelta

from .config import resolve_timezone
from .db import timestamp

AUTOMATIC = "('proactive_friend','sensor_share','greeting_morning','greeting_night','followup')"
BUSY = re.compile(
    r"(?:^|[，。！？,\s])(?:我(?:现在|今天|这会儿|这会|还|正|正在|先)?"
    r"(?:在忙|很忙|忙着|忙一下|忙会儿|忙一会|有点忙|没空|要开会|在开会|在上课|要上课|得去忙|去忙|要忙)"
    r"|我先忙|(?:现在|这会儿)(?:有点忙|在忙|没空)|先忙(?:会儿|一下|了)|晚点(?:再)?聊|回头聊|明天聊|改天聊"
    r"|先不聊|先别打扰我|今天别找我)(?!吗|不忙|的时候|的话)")


def outreach_paused(db, target, now):
    pause = db.get_state(f"outreach_pause:qq:{target}") or {}
    return bool(pause.get("indefinite") or
                (pause.get("until") and now < datetime.fromisoformat(pause["until"])))


def record_outreach_preference(db, target, content, now):
    parts = re.findall(r"[^，,。！？!?]+[！？!?]?", content)
    text = "，".join(p.strip() for p in parts if not p.strip().endswith(("?", "？", "吗")))
    if not text:
        return
    key = f"outreach_pause:qq:{target}"
    if re.search(r"(?:别再|不要再|别|不要)主动(?:给我发|找我|联系我|私聊我)|以后(?:都)?(?:别|不要)(?:再)?(?:找我|给我发消息|联系我)", text):
        pause = {"indefinite": True}
    elif re.search(r"(?:可以|允许|欢迎|恢复)主动(?:聊天|消息|给我发|找我|联系我|私聊我)", text):
        db.set_state(key, {})
        return
    elif BUSY.search(text):
        if (db.get_state(key) or {}).get("indefinite"):
            return
        until = now + timedelta(hours=3)
        if any(word in text for word in ("今天别找我", "改天聊", "明天聊")):
            until = (now.astimezone(resolve_timezone("Asia/Shanghai")) + timedelta(days=1)).replace(
                hour=8, minute=0, second=0, microsecond=0)
        pause = {"until": timestamp(until)}
    elif re.search(r"(?:^|[，,。\s])(?:我)?(?:现在有空了|有空了|忙完了|回来啦|忙完啦|可以继续聊了)(?:$|[，,。！!\s])", text):
        if (db.get_state(key) or {}).get("until"):
            db.set_state(key, {})
        return
    else:
        return
    with db.transaction():
        db.set_state(key, pause)
        items = db.query(f"""SELECT id FROM outbox WHERE platform='qq' AND target_id=? AND
            session_type='private' AND status='pending' AND reason IN {AUTOMATIC}""", (target,))
        for item in items:
            db.query("""UPDATE followups SET status='pending', completed_at=NULL,outbox_id=NULL
                        WHERE outbox_id=? AND status='completed'""", (item["id"],))
            db.update("outbox", item["id"], status="cancelled")


def can_reach_out(db, target, now):
    if outreach_paused(db, target, now):
        return False
    # Allow room for a reply after two unsolicited messages within two days.
    result = db.query(f"""SELECT count(*) AS n FROM outbox WHERE platform='qq'
        AND session_type='private' AND target_id=? AND reason IN {AUTOMATIC} AND status='sent'
        AND julianday(coalesce(sent_at,created_at)) BETWEEN julianday(?) AND julianday(?)
        AND julianday(coalesce(sent_at,created_at)) > coalesce((
            SELECT max(julianday(created_at)) FROM messages WHERE platform='qq' AND sender_id=?
            AND session_id=? AND direction='in' AND julianday(created_at)<=julianday(?)
            AND coalesce(json_extract(CASE WHEN json_valid(meta_json) THEN meta_json END,
                                      '$.session_type'),'private')='private'),0)""",
        (target, timestamp(now - timedelta(days=2)), timestamp(now), target, target, timestamp(now)))
    return result[0]["n"] < 2
