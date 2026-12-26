import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.db import Database
from core.greetings import greeting_bubbles

NOW = datetime(2026, 12, 5, 9, tzinfo=UTC)
CHAT = SimpleNamespace(max_bubbles_normal=3, typing_delay_min_ms=0,
                       typing_delay_max_ms=1000, typing_delay_ms_per_char=10,
                       min_bubble_gap_ms=10000, max_bubble_gap_ms=14000)


def model(reply):
    return SimpleNamespace(chat=AsyncMock(return_value=reply))


def message(db, content, *, target="owner", sender="owner", direction="in",
            platform="qq", session_type="private", age=0):
    db.insert("messages", session_id=target, platform=platform, sender_id=sender,
              direction=direction, content=content, meta_json={"session_type": session_type},
              created_at=NOW - timedelta(days=age))


@pytest.mark.parametrize(("kind", "text"), [("morning", "早呀，阳光好舒服"), ("night", "困啦，晚安～")])
def test_generates_both_kinds_with_background_route_and_cleanup(tmp_path, kind, text):
    llm = model("[大肥鱼]：" + text + "\n" + text)
    with Database(tmp_path / "greetings.sqlite3") as db:
        assert asyncio.run(greeting_bubbles(db, kind, "owner", NOW, llm=llm, chat_settings=CHAT)) == [text]
    args, kwargs = llm.chat.call_args
    assert kwargs["route"] == "background"
    assert kwargs["fallback"] == ""
    assert kwargs["task_type"] == "greeting_" + kind
    assert ("早安" if kind == "morning" else "晚安") in args[0][0]["content"]


def test_context_is_bounded_private_target_dialogue_with_both_roles(tmp_path):
    llm = model("早呀")
    with Database(tmp_path / "context.sqlite3") as db:
        message(db, "想去看海")
        message(db, "海风不错", direction="out", sender="dafeiyu")
        message(db, "别人的私聊", target="other", sender="other")
        message(db, "混入别人", sender="other")
        message(db, "混入别人出站", sender="other", direction="out")
        message(db, "群聊秘密", session_type="group")
        message(db, "其他平台", platform="other")
        message(db, "很久以前", age=8)
        message(db, "未来记录", age=-1)
        asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=llm, chat_settings=CHAT))
    context = json.loads(llm.chat.call_args.args[0][1]["content"])
    assert [(r["role"], r["content"]) for r in context["recent_private_messages"]] == [
        ("user", "想去看海"), ("assistant", "海风不错")]


def test_history_includes_unanswered_sent_greetings_and_topic_discretion(tmp_path):
    llm = model("早安～")
    with Database(tmp_path / "history.sqlite3") as db:
        message(db, "拼图还没拼完", age=2)
        for status, text in [("sent", "拼图拼好了吗"), ("failed", "失败记录")]:
            db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                      bubbles_json=[text], reason="greeting_night", status=status,
                      created_at=NOW - timedelta(days=1))
        assert asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=llm, chat_settings=CHAT)) == ["早安～"]
    messages = llm.chat.call_args.args[0]
    context = json.loads(messages[1]["content"])
    assert context["sent_greetings"][0]["unanswered"] is True
    assert context["sent_greetings"][0]["bubbles"] == ["拼图拼好了吗"]
    assert "失败记录" not in messages[1]["content"]
    prompt = messages[0]["content"]
    for rule in ("不强行", "敏感", "问题", "旧话题", "SKIP", "没有新鲜"):
        assert rule in prompt


def test_rejects_replayed_topic_even_with_new_greeting(tmp_path):
    llm = model("早安，新的一天\n拼图拼好了吗？")
    with Database(tmp_path / "duplicate.sqlite3") as db:
        db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                  bubbles_json=["晚安", "拼图拼好了吗"], reason="greeting_night", status="sent", created_at=NOW)
        assert asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=llm, chat_settings=CHAT)) == []


@pytest.mark.parametrize("reply", ["", "SKIP", "[SKIP]", "skip", None])
def test_empty_or_skip_has_no_template_fallback(tmp_path, reply):
    with Database(tmp_path / "empty.sqlite3") as db:
        assert asyncio.run(greeting_bubbles(db, "night", "owner", NOW, llm=model(reply), chat_settings=CHAT)) == []


def test_model_absent_or_failed_skips(tmp_path):
    llm = model("")
    llm.chat.side_effect = RuntimeError("offline")
    with Database(tmp_path / "failure.sqlite3") as db:
        for client in (None, llm):
            assert asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=client, chat_settings=CHAT)) == []


def test_context_limits_and_persona_brief(tmp_path):
    llm = model("早上好")
    llm.config = SimpleNamespace(soul=SimpleNamespace(
        identity=SimpleNamespace(name="肥鱼测试", archetype="爱吐槽的小鱼"),
        personality={"core_traits": ["活泼", "温柔"]},
        speech_rules=SimpleNamespace(do=["简短自然"], dont=["避免舞台动作"])))
    with Database(tmp_path / "limits.sqlite3") as db:
        for i in range(60):
            message(db, f"第{i}条" + "长" * 500)
        for i in range(20):
            db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                      bubbles_json=[f"以前问候{i}"], reason="greeting_morning", status="sent", created_at=NOW)
        db.insert("outbox", platform="qq", target_id="other", session_type="private",
                  bubbles_json=["其他人问候"], reason="greeting_morning", status="sent", created_at=NOW)
        assert asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=llm, chat_settings=CHAT)) == ["早上好"]
    messages = llm.chat.call_args.args[0]
    context = json.loads(messages[1]["content"])
    assert "肥鱼测试" in messages[0]["content"]
    assert "避免舞台动作" in messages[0]["content"]
    assert len(context["recent_private_messages"]) == 48
    assert all(len(row["content"]) <= 240 for row in context["recent_private_messages"])
    assert len(context["sent_greetings"]) == 14
    assert "其他人问候" not in messages[1]["content"]


def test_reply_after_greeting_marks_it_answered(tmp_path):
    llm = model("晚安呀")
    with Database(tmp_path / "answered.sqlite3") as db:
        db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                  bubbles_json=["早安"], reason="greeting_morning", status="sent",
                  created_at=NOW - timedelta(days=1))
        message(db, "下午去散步了")
        asyncio.run(greeting_bubbles(db, "night", "owner", NOW, llm=llm, chat_settings=CHAT))
    context = json.loads(llm.chat.call_args.args[0][1]["content"])
    assert context["sent_greetings"][0]["unanswered"] is False


@pytest.mark.parametrize("incoming", [None, "/love", "/love 帮助", "[sticker]", "[表情包]", "[CQ:face,id=1]", "戳一戳", "😀"])
def test_only_simple_greeting_when_no_meaningful_new_incoming(tmp_path, incoming):
    llm = model("晚安呀")
    with Database(tmp_path / "no_fresh.sqlite3") as db:
        message(db, "昨天想买一盒拼图", age=2)
        db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                  bubbles_json=["早呀，拼图好玩"], reason="greeting_morning", status="sent",
                  created_at=NOW - timedelta(days=1))
        if incoming is not None:
            message(db, incoming)
        asyncio.run(greeting_bubbles(db, "night", "owner", NOW, llm=llm, chat_settings=CHAT))
    messages = llm.chat.call_args.args[0]
    assert json.loads(messages[1]["content"])["has_fresh_context"] is False
    assert "只许简短问候或SKIP" in messages[0]["content"]
    assert "不问问题，不翻旧话题" in messages[0]["content"]


def test_new_substantive_incoming_allows_discretionary_topic(tmp_path):
    llm = model("早呀")
    with Database(tmp_path / "fresh.sqlite3") as db:
        db.insert("outbox", platform="qq", target_id="owner", session_type="private",
                  bubbles_json=["晚安"], reason="greeting_night", status="sent",
                  created_at=NOW - timedelta(days=1))
        message(db, "拼图拼好了，拍照特别好看")
        asyncio.run(greeting_bubbles(db, "morning", "owner", NOW, llm=llm, chat_settings=CHAT))
    messages = llm.chat.call_args.args[0]
    assert json.loads(messages[1]["content"])["has_fresh_context"] is True
    assert "只许简短问候或SKIP" not in messages[0]["content"]
    assert "不强行续话题" in messages[0]["content"]

@pytest.mark.parametrize(('kind', 'hour', 'expected'), [
    ('morning', 5, None), ('morning', 6, '2026-12-05'),
    ('morning', 11, '2026-12-05'), ('morning', 12, None),
    ('night', 19, None), ('night', 20, '2026-12-05'),
    ('night', 0, '2026-12-04'), ('night', 1, '2026-12-04'), ('night', 2, None),
])
def test_beijing_greeting_slot_boundaries(kind, hour, expected):
    from core.greetings import greeting_day, BEIJING
    now = datetime(2026, 12, 5, hour, tzinfo=BEIJING)
    assert greeting_day(kind, now.astimezone(UTC)) == expected


def test_greeting_expiry_cannot_roll_forward_to_next_day():
    from core.greetings import greeting_expires_at, BEIJING
    created = datetime(2026, 12, 5, 23, tzinfo=BEIJING)
    assert greeting_expires_at('greeting_night', created) == datetime(2026, 12, 6, 2, tzinfo=BEIJING)
    assert greeting_expires_at('greeting_test_morning', created) == created


def test_pacer_checks_greeting_deadline_after_waiting(monkeypatch):
    from bridges.astrbot_plugin import main as bridge
    at = datetime(2026, 12, 5, 3, 59, 59, tzinfo=UTC)
    ticks = [0.0]
    wall = [at]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall[0].astimezone(tz)
    async def sleep(seconds):
        ticks[0] += seconds
        wall[0] += timedelta(seconds=seconds)
    monkeypatch.setattr(bridge, 'datetime', Clock)
    action = AsyncMock()
    async def scenario():
        pacer = bridge.GlobalOutboundPacer(10, 0, clock=lambda: ticks[0], sleep=sleep)
        await pacer.send(action)
        with pytest.raises(bridge.GreetingExpired):
            await pacer.send(bridge.send_before_expiry, action,
                             expires_at=datetime(2026, 12, 5, 4, tzinfo=UTC).isoformat())
    asyncio.run(scenario())
    assert action.await_count == 1


def test_candidates_skip_afternoon_and_share_evening_slot_across_midnight(tmp_path, monkeypatch):
    from core.config import Config
    from core.life_loop import LifeLoop
    from core.llm import BudgetGovernor
    from core.greetings import BEIJING
    import shutil
    from pathlib import Path
    data = tmp_path / 'data'
    data.mkdir()
    for name in ('config.yaml', 'soul.yaml'):
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'data' / name, data / name)
    monkeypatch.delenv('DAFEIYU_DATA_DIR', raising=False)
    monkeypatch.delenv('DAFEIYU_OWNER_QQ', raising=False)
    config = Config(tmp_path)
    config.save_config({'owner': {'qq_id': 'owner'}, 'life_loop': {
        'timezone': 'UTC', 'greetings': {'enabled': True}}})
    with Database(data / 'test.sqlite3') as db:
        loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=model('晚安'))
        assert loop._greeting_candidates(datetime(2026, 12, 5, 15, tzinfo=BEIJING)) is None
        now = datetime(2026, 12, 5, 23, 59, tzinfo=BEIJING)
        assert asyncio.run(loop.run_daily_greetings(now)) == 1
        assert asyncio.run(loop.run_daily_greetings(now + timedelta(minutes=2))) == 0
        assert '2026-12-05:night' in db.get_state('greeting_sent_log')
        assert loop._greeting_candidates(datetime(2026, 12, 6, 2, tzinfo=BEIJING)) is None
        config.save_config({'life_loop': {'greetings': {'night_window': ['00:15', '00:16']}}})
        db.set_state('greeting_schedule', {})
        evening = datetime(2026, 12, 6, 23, 59, tzinfo=BEIJING)
        assert loop._greeting_candidates(evening) is None
        after_midnight = datetime(2026, 12, 7, 0, 30, tzinfo=BEIJING)
        assert loop._greeting_candidates(after_midnight)[0] == 'night'
        assert db.get_state('greeting_schedule')['date'] == '2026-12-06'

