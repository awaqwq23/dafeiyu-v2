import json
from datetime import UTC, datetime, timedelta

from core.life_loop import LifeLoop
from core.llm import BudgetGovernor
from core.outreach import can_reach_out, outreach_paused, record_outreach_preference
from core.private_memory import apply_changes
from test_api import client
from test_core import config, db


def test_friday_followup_survives_busy_correction_and_only_sends_once(config, db):
    monday = datetime(2026, 12, 7, 4, tzinfo=UTC)
    friday = datetime(2026, 12, 11, 11, tzinfo=UTC)
    loop = LifeLoop(config, db, BudgetGovernor(config, db))
    apply_changes(db, "qq", "alice", {"events": [{"key": "答辩", "when": "周五",
                  "followup_question": "今天答辩怎么样？"}]}, monday)
    loop._queue_due(friday - timedelta(minutes=1), True)
    assert db.list_rows("outbox") == []
    loop._queue_due(friday, True)
    queued, = db.list_rows("outbox")
    assert json.loads(queued["bubbles_json"]) == ["今天答辩怎么样？"]
    scheduled = db.insert("outbox", platform="qq", session_type="private", target_id="alice", reason="reminder")
    record_outreach_preference(db, "alice", "我在忙，晚点聊", friday)
    loop._queue_due(friday, True)
    assert db.get("outbox", queued["id"])["status"] == "cancelled"
    assert db.get("outbox", scheduled)["status"] == "pending"
    assert not outreach_paused(db, "bob", friday)
    record_outreach_preference(db, "alice", "我忙完了", friday)
    loop._queue_due(friday, True)
    loop._queue_due(friday + timedelta(minutes=5), True)
    pending, = db.list_rows("outbox", reason="followup", status="pending")
    assert pending["target_id"] == "alice"
    apply_changes(db, "qq", "alice", {"events": [{"key": "答辩", "action": "complete"}]}, friday)
    assert db.get("outbox", pending["id"])["status"] == "cancelled"


def test_explicit_pause_survives_chitchat_and_busy_times_out(db):
    now = datetime.now(UTC)
    for text in ("他在开会", "我昨天很忙", "你现在忙吗？"):
        record_outreach_preference(db, "alice", text, now)
        assert not outreach_paused(db, "alice", now)
    record_outreach_preference(db, "alice", "我先忙", now)
    assert outreach_paused(db, "alice", now)
    assert not outreach_paused(db, "alice", now + timedelta(hours=4))
    record_outreach_preference(db, "alice", "以后不要主动找我", now)
    for text in ("哈哈哈哈", "我忙完了", "我在忙"):
        record_outreach_preference(db, "alice", text, now)
        assert outreach_paused(db, "alice", now + timedelta(days=30))
    record_outreach_preference(db, "alice", "可以主动找我", now)
    assert can_reach_out(db, "alice", now)


def test_group_reply_does_not_reset_private_pacing(db):
    now = datetime.now(UTC)
    for reason in ("greeting_morning", "sensor_share"):
        db.insert("outbox", platform="qq", session_type="private", target_id="alice", reason=reason,
                  status="sent", sent_at=now - timedelta(hours=1))
    def incoming(kind):
        db.insert("messages", platform="qq", session_id="alice", sender_id="alice",
                  direction="in", meta_json={"session_type": kind}, created_at=now)
    incoming("group")
    assert not can_reach_out(db, "alice", now)
    incoming("private")
    assert can_reach_out(db, "alice", now)


def test_qq_reconnect_expires_old_event_question(client):
    db = client.app.state.db
    past = datetime.now(UTC) - timedelta(days=2)
    out = db.insert("outbox", platform="qq", target_id="alice", session_type="private",
                    reason="followup", bubbles_json=["今天答辩还好吗？"], created_at=past)
    follow = db.insert("followups", platform="qq", target_entity_id="alice", status="completed",
              context_hint=json.dumps({"event_at": past.isoformat()}), due_after=past, outbox_id=out)
    assert not client.get("/api/v1/outbox/pending").json()["items"]
    assert db.get("followups", follow)["status"] == "expired"
