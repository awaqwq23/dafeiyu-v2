import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from core.brain import Brain, IncomingMessage
from core.db import timestamp
from core.llm import BudgetGovernor, OpenDesignClient
from sensors.manager import SensorManager
from sensors.original_posts import OriginalPosts, PLATFORMS
from test_core import config, db


def test_four_independent_schedules_survive_restart_and_confirm_only_receipts(config, db, monkeypatch):
    now = datetime.now(UTC)
    llm = AsyncMock(spec=OpenDesignClient)
    manager = SensorManager(db, llm, None, config)
    posts = OriginalPosts(manager)
    asyncio.run(posts.tick(now))
    initial = {p: db.get_state("original_post:" + p) for p in PLATFORMS}
    assert all(timedelta(hours=12) <= datetime.fromisoformat(s["due"]) - now <= timedelta(hours=24)
               for s in initial.values())
    posts = OriginalPosts(manager)
    asyncio.run(posts.tick(now))
    assert initial == {p: db.get_state("original_post:" + p) for p in PLATFORMS}
    db.set_state("next_social_write_at", timestamp(now + timedelta(days=10)))
    db.set_state("qq_heartbeat", {"bot_qq": "12345"})
    llm.complete.side_effect = [json.dumps({"title": "有趣的那点小事", "content": p + "最近想到，和朋友玩游戏时，记住一次配合比记住比分更开心。"})
                                for p in PLATFORMS]
    for platform in PLATFORMS:
        db.set_state("original_post:" + platform, {"due": timestamp(now)})
    send = AsyncMock(side_effect=[{"ok": False, "status": "uncertain", "error": "missing receipt"},
                                 {"ok": False, "status": "failed", "error": "未登录"},
                                 {"ok": True, "receipt_id": "123"}])
    monkeypatch.setattr("sensors.original_publisher.publish_original", send)
    asyncio.run(posts.tick(now))
    original = {r["platform"]: r for r in db.list_drafts()}
    assert {k:v["status"] for k,v in original.items()} == {
        "qzone":"queued", "xiaoheihe":"uncertain", "tieba":"pending", "bilibili":"published"}
    details = json.loads(original["qzone"]["result_json"])
    assert details["ugc_right"] == 4 and db.get("outbox", details["outbox_id"])["status"] == "pending"
    asyncio.run(posts.tick(now + timedelta(minutes=10)))
    assert send.await_count == 3
    send.side_effect = None
    send.return_value = {"ok": True, "receipt_id": "456"}
    asyncio.run(OriginalPosts(manager).tick(now + timedelta(hours=2)))
    assert send.await_count == 4 and llm.complete.await_count == 4
    assert db.get_draft(original["tieba"]["id"])["status"] == "published"


def test_only_anonymous_topics_and_public_media_enter_posts(config, db):
    now = datetime.now(UTC)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "invalid"
    for kind in ("group", "private"):
        db.insert("messages", direction="in", platform="qq", meta_json={"session_type":kind},
                  content=f"游戏 {kind}-secret", created_at=now)
    db.insert("episodes", source="diary", summary="diary-secret", created_at=now)
    db.insert("episodes", source="bilibili", title="public-title", summary="这是一条很有意思的公开视频摘要内容，值得展开聊聊。",
              inner_thought="浏览时看到的一条内容。", created_at=now)
    db.insert("episodes", source="bilibili", title="request-secret", inner_thought="主人请我整理这条资料。", created_at=now)
    posts = OriginalPosts(SensorManager(db, llm, None, config))
    assert asyncio.run(posts._compose("qzone", "", now)) is None
    qzone_context = llm.complete.await_args.args[0][1]["content"]
    assert "public-title" in qzone_context and "很有意思的公开视频摘要" in qzone_context
    assert "游戏" not in qzone_context and "secret" not in qzone_context
    assert asyncio.run(posts._compose("bilibili", "", now)) is None
    bili_context = llm.complete.await_args.args[0][1]["content"]
    assert "游戏" in bili_context and "public-title" in bili_context and "secret" not in bili_context


def test_relationship_goal_in_owner_dm_and_remembered_boundary(config, db):
    config.save_config({"owner": {"qq_id":"12345"}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "记住了"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    def prompt(sender, body, session_type="private"):
        llm.complete.reset_mock()
        message = IncomingMessage("qq", sender if session_type == "private" else "room", sender,
                                  body, session_type=session_type, mentioned=True)
        asyncio.run(brain.handle_incoming_message(message))
        return llm.complete.await_args.args[0][0]["content"]

    assert "最终在双方愿意时谈恋爱" in prompt("12345", "你好呀")
    assert "停止追求" in prompt("12345", "我们还是只做朋友吧")
    assert "停止追求" in prompt("12345", "今天是什么好日子")
    assert "最终在双方愿意时谈恋爱" not in prompt("55555", "在吗")
    assert "最终在双方愿意时谈恋爱" in prompt("12345", "我想和你谈恋爱")
    assert "最终在双方愿意时谈恋爱" not in prompt("12345", "大家好", "group")
