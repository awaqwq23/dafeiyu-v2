import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from core.brain import Brain, IncomingMessage
from core.db import timestamp
from core.life_loop import LifeLoop
from core.llm import BudgetGovernor, OpenDesignClient
from core.private_memory import apply_changes
from test_core import config, db


def private_archive(db):
    return db.insert("episodes", source="legacy_private", title="hidden astronomy",
                     summary="hidden astronomy 私密", importance=100,
                     tags=["entity:qq:alice", "secret_interest"], created_at=timestamp())


@pytest.mark.parametrize("query", ["astronomy", "私密"])
def test_recall_excludes_archive_before_limit_but_console_search_keeps_it(db, query):
    archive = private_archive(db)
    safe = db.insert("episodes", source="manual", title=query, summary=query, importance=1,
                     tags=["entity:qq:alice"])
    assert archive in {r["id"] for r in db.search_episodes(query, limit=20)}
    assert db.search_episodes(query, source="legacy_private", limit=1)[0]["id"] == archive
    assert [r["id"] for r in db.recall_episodes(query, tags=["entity:qq:alice"], limit=1)] == [safe]
    assert [r["id"] for r in db.recall_episodes(tags=["entity:qq:alice"])] == [safe]


@pytest.mark.parametrize("sender,session_type", [("alice", "private"), ("bob", "private"), ("bob", "group")])
def test_context_defense_excludes_archive_even_if_retriever_returns_it(config, db, monkeypatch, sender, session_type):
    archive = private_archive(db)
    brain = Brain(config, db, AsyncMock(), BudgetGovernor(config, db))
    monkeypatch.setattr(db, "recall_episodes", lambda *args, **kwargs: [db.get("episodes", archive)])
    message = IncomingMessage(platform="qq", sender_id=sender, session_id=sender if session_type == "private" else "group",
                              session_type=session_type, sender_name=sender, content="astronomy")
    assert brain._context(message, 0, "casual", 5)[1] == []


def test_archive_excluded_from_social_topics_interests_and_reflection(config, db):
    private_archive(db)
    now = datetime.now(UTC)
    db.insert("episodes", source="tieba", title="无关的旧帖子", created_at=now-timedelta(days=3),
              inner_thought="浏览时看到的一条内容。")
    db.insert("episodes", source="tieba", title="只给另一个人的内容", tags=["entity:qq:bob"],
              inner_thought="浏览时看到的一条内容。", created_at=now)
    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    db.insert("relations", entity_id="friend", platform="qq", affinity=.9, role="friend")
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "最近怎么样"
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    loop._refresh_interests()
    assert "secret_interest" not in db.get_state("interest_slots")
    asyncio.run(loop._reflect(now))
    assert "hidden astronomy" not in str(llm.complete.await_args)
    diary, = db.list_rows("episodes", source="diary")
    assert "hidden astronomy" not in diary["summary"]
    assert db.list_rows("evolution_pool") == []
    apply_changes(db, "qq", "friend", {"facts": [
        {"key": "兴趣", "value": "内容"}, {"key": "偏好", "value": "帖子"},
    ]}, now)
    assert asyncio.run(loop.proactive_friend_chat(now))
    assert "hidden astronomy" not in str(llm.chat.await_args)
    assert "只给另一个人的内容" not in str(llm.chat.await_args)
    assert "无关的旧帖子" not in str(llm.chat.await_args)
