import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bridges.astrbot_plugin.main import BurstBuffer, GlobalOutboundPacer, poke_notice_id, send_poke
from core.brain import Brain, IncomingMessage
from core.llm import BudgetGovernor, OpenDesignClient
from core.persona import sanitize_reply_bubbles
from test_core import config, db


def test_nickname_and_duplicate_sentences_leave_urls_intact(config):
    text = "【大肥鱼】：[大肥鱼]: 我看到了。我看到了！等会儿去。\n［大肥鱼］：等会儿去！\nhttps://a.test/A?x=1"
    bubbles, _ = sanitize_reply_bubbles(text, config.settings.chat)
    assert bubbles == ["我看到了。等会儿去。", "https://a.test/A?x=1"]


def test_burst_replay_before_and_after_flush():
    buffer = BurstBuffer()
    assert buffer.add("room", {"text": "first", "message_id": "1"}, now=0)
    assert not buffer.add("room", {"text": "first", "message_id": "1"}, now=1)
    assert len(buffer.pop_ready(now=3)["room"]) == 1
    assert not buffer.add("room", {"message_id": "1"}, now=4)
    assert buffer.add("other", {"message_id": "1"}, now=4)


def test_current_beijing_time_question_uses_clock_even_if_user_says_search(config, db, monkeypatch):
    from datetime import UTC, datetime
    from core import brain as brain_module

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 6, 16, 3, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(brain_module, "datetime", Clock)
    search = AsyncMock(return_value="")
    monkeypatch.setattr(brain_module.ChatSearchExtension, "search", search)
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    msg = IncomingMessage("qq", "42", "42", "帮我查一下现在北京时间几点了？")
    reply = asyncio.run(brain.handle_incoming_message(msg))
    assert "00:03" in reply["bubbles"][0] and "12月7日" in reply["bubbles"][0]
    llm.complete.assert_not_awaited()
    search.assert_not_awaited()


def test_native_redelivery_and_recent_generated_bubbles(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "【大肥鱼】：我刚查完这个问题的资料啦。"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    async def run():
        msg = IncomingMessage("qq", "42", "42", "到哪里了", message_id="101")
        responses = await asyncio.gather(brain.handle_incoming_message(msg), brain.handle_incoming_message(msg))
        assert sum(r["should_reply"] for r in responses) == 1
        assert llm.complete.await_count == 1
        msg.message_id, msg.content = "102", "然后呢"
        llm.complete.return_value += "\n还有一个新结果。"
        assert (await brain.handle_incoming_message(msg))["bubbles"] == ["还有一个新结果。"]
        msg.message_id, msg.content = "103", "再说一遍"
        assert len((await brain.handle_incoming_message(msg))["bubbles"]) == 2
    asyncio.run(run())


def test_group_frequency_uses_actual_events_in_each_sender_burst(config, db):
    brain = Brain(config, db, AsyncMock(), BudgetGovernor(config, db))
    active = IncomingMessage("qq", "g", "active", "好", session_type="group", message_count=12)
    quiet = IncomingMessage("qq", "g", "quiet", "好", session_type="group")
    for msg in (active, quiet):
        brain._log_incoming(msg, False)
    assert brain._unmentioned_rate(active, .10) == pytest.approx(.05)
    assert brain._unmentioned_rate(quiet, .10) == pytest.approx(.10)


def test_group_needs_a_reason_even_when_probability_is_one(config, db):
    from random import Random
    config.save_config({"chat": {"group_require_at": False, "group_base_reply_rate": 1, "group_unmentioned_cooldown_sec": 0}})
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db), rng=Random(1))

    async def send(text, **kwargs):
        return await brain.handle_incoming_message(IncomingMessage("qq", "g", "u", text, session_type="group", **kwargs))

    async def scenario():
        for text in ("OhYeah", "强强", "？", "今晚吃了一条肥鱼", "同学明天准备出门了"):
            assert not (await send(text))["should_reply"]
        assert not (await send("大家觉得这个游戏怎么样？", addressed_elsewhere=True))["should_reply"]
        llm.complete.assert_not_awaited()
        llm.complete.return_value = "我投火锅一票"
        assert (await send("今晚吃什么好啊？"))["should_reply"]
        llm.complete.return_value = "[沉默]"
        assert not (await send("这个更新也太离谱了"))["should_reply"]
        llm.complete.return_value = "？谁在叫我"
        assert not (await send("谁知道显卡怎么选？"))["should_reply"]
        llm.complete.return_value = "显卡要看你打算玩什么游戏"
        assert (await send("大肥鱼，你觉得这块显卡怎么样？"))["should_reply"]
        assert brain._group_has_reason(IncomingMessage("qq", "g", "u", "这块显卡玩起来怎么样", session_type="group"))
        assert not brain._group_has_reason(IncomingMessage("qq", "g", "other", "这块显卡玩起来怎么样", session_type="group"))
    asyncio.run(scenario())


def test_direct_messages_still_get_a_response_during_model_outage(config, db):
    config.save_config({"chat": {"group_require_at": False, "group_base_reply_rate": 1}})
    budget = BudgetGovernor(config, db)
    brain = Brain(config, db, OpenDesignClient(config, budget), budget)
    greeting = IncomingMessage("qq", "room", "u", "大家中午好", session_type="group")
    assert asyncio.run(brain.handle_incoming_message(greeting))["bubbles"] == ["中午好呀"]
    for message in (
        IncomingMessage("qq", "g", "u", "", session_type="group", mentioned=True),
        IncomingMessage("qq", "g", "u", "大肥鱼看看这个", session_type="group"),
        IncomingMessage("qq", "u", "u", "在吗", sticker_images=["[sticker]"]),
    ):
        assert asyncio.run(brain.handle_incoming_message(message))["bubbles"]


def test_targeted_public_search_uses_chat_model_and_love_stays_local(config, db, monkeypatch):
    from core.brain import ChatSearchExtension
    from bridges.astrbot_plugin.main import parse_core_reply
    config.save_config({"chat": {"group_require_at": False}})
    search = AsyncMock(return_value="Python 官方教程\nhttps://docs.python.org/zh-cn/3/tutorial/")
    monkeypatch.setattr(ChatSearchExtension, "search", search)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "Python 的官方教程在这里。"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    db.insert("relations", entity_id="42", platform="qq", profile_json={"legacy_score": -45.5})
    for text, expected in [("/love", "-45.5"), ("大肥鱼，查一下 Python 官方教程", "https://docs.python.org/")]:
        msg = IncomingMessage("qq", "room", "42", text, message_id=text, session_type="group")
        reply = asyncio.run(brain.handle_incoming_message(msg))
        outgoing, _ = parse_core_reply(reply)
        assert expected in outgoing[0][0] and reply["reply_to_message_id"] == text
    llm.complete.assert_awaited_once()
    search.assert_awaited_once_with("Python 官方教程")


@pytest.mark.parametrize("group,action", [("19", "group_poke"), ("", "send_poke")])
def test_native_poke_validation_routing_and_cooldown(config, db, group, action):
    raw = dict(post_type="notice", notice_type="notify", sub_type="poke", user_id=42,
               self_id=11, target_id=11, group_id=group, time=90)
    identity = poke_notice_id(raw, "42", "11", group, 100)
    assert identity
    assert poke_notice_id({**raw, "sender_id": 42}, "42", "11", group, 75) == identity
    assert not poke_notice_id(raw, "42", "11", group, 59)
    assert not poke_notice_id({**raw, "sender_id": 11}, "42", "11", group, 100)
    assert not poke_notice_id({**raw, "target_id": 55}, "42", "11", group, 100)
    assert not poke_notice_id(raw, "42", "11", group, 300)
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    msg = IncomingMessage("qq", group or "42", "42", "", message_id=identity, poke_notice=True,
                          session_type="group" if group else "private")
    action_call = AsyncMock()
    event = SimpleNamespace(get_sender_id=lambda: "42", get_group_id=lambda: group,
                            bot=SimpleNamespace(call_action=action_call))

    async def run():
        assert (await brain.handle_incoming_message(msg))["poke"]
        await send_poke(event, GlobalOutboundPacer())
        assert not (await brain.handle_incoming_message(msg))["should_reply"]
        msg.message_id = "another"
        assert not (await brain.handle_incoming_message(msg))["should_reply"]
        llm.complete.assert_not_awaited()
    asyncio.run(run())
    action_call.assert_awaited_once_with(action, user_id=42, **({"group_id": 19} if group else {}))

@pytest.fixture
def bridge_worker(monkeypatch):
    import logging
    import runpy
    import sys
    from pathlib import Path

    def decorator(*args, **kwargs):
        return lambda value: value

    class Star:
        def __init__(self, context):
            self.context = context

    class Component:
        pass

    modules = {
        "astrbot": SimpleNamespace(),
        "astrbot.api": SimpleNamespace(logger=logging.getLogger(__name__)),
        "astrbot.api.event": SimpleNamespace(
            AstrMessageEvent=object, MessageChain=list,
            filter=SimpleNamespace(event_message_type=decorator, EventMessageType=SimpleNamespace(ALL=0)),
        ),
        "astrbot.api.message_components": SimpleNamespace(At=Component, Image=Component, Record=Component),
        "astrbot.api.star": SimpleNamespace(Star=Star, register=decorator),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    loaded = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bridges/astrbot_plugin/main.py"))
    bridge = loaded["DafeiyuBridge"](SimpleNamespace(), {})

    async def send(operation, *args, **kwargs):
        await asyncio.sleep(0)
        return await operation(*args, **kwargs)

    bridge.pacer = SimpleNamespace(send=send)
    bridge.request = AsyncMock(side_effect=lambda *args, **kwargs: {
        "should_reply": True, "bubbles": [kwargs["json"]["sender_id"] + "1", kwargs["json"]["sender_id"] + "2"],
    })
    return bridge


@pytest.mark.parametrize("cancel", [None, "owner", "waiter"])
def test_bridge_batches_serialize_per_room_and_release_after_cancellation(bridge_worker, cancel):
    bridge = bridge_worker

    async def scenario():
        first_started, release_first, other_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        delivered = []

        async def send(text):
            delivered.append(text)
            if text == "a1":
                first_started.set()
                await release_first.wait()
            if text == "c2":
                other_sent.set()

        def start(room, sender):
            key = ("group", room, sender)
            bridge.buffer.add(key, {"text": sender}, now=-100)
            event = SimpleNamespace(get_sender_name=lambda: sender, plain_result=lambda text: text, send=send)
            task = asyncio.create_task(bridge.flush(key, event))
            bridge.workers[key] = task
            return task

        first = start("room", "a")
        await asyncio.wait_for(first_started.wait(), 1)
        second, other = start("room", "b"), start("other", "c")
        await asyncio.wait_for(other_sent.wait(), 1)
        assert "b1" not in delivered
        if cancel == "owner":
            first.cancel()
        elif cancel == "waiter":
            second.cancel()
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second, other, return_exceptions=True), 1)
        room_output = [text for text in delivered if not text.startswith("c")]
        expected = {None: ["a1", "a2", "b1", "b2"], "owner": ["a1", "b1", "b2"], "waiter": ["a1", "a2"]}
        assert room_output == expected[cancel]
        assert not bridge.workers
        assert not bridge.conversation_locks

    asyncio.run(scenario())


def test_bridge_quote_without_sender_does_not_claim_another_addressee(bridge_worker):
    bridge = bridge_worker

    class Reply:
        id = "quoted"
        text = "earlier message"

    event = SimpleNamespace(
        get_platform_id=lambda: "aiocqhttp", get_sender_id=lambda: "user", get_self_id=lambda: "bot",
        get_group_id=lambda: "room", get_messages=lambda: [Reply()], message_str="follow-up",
        message_obj=SimpleNamespace(raw_message={}, message_id="incoming"), stop_event=lambda: None,
    )

    async def scenario():
        # Keep the queued burst available for inspection without starting a flush worker.
        key = ("group", "room", "user")
        bridge.workers[key] = object()
        await bridge.receive(event)
        part = bridge.buffer._bursts[key][2][0]
        assert not part["addressed_elsewhere"]
        assert part["reply_to_id"] == "quoted"

    asyncio.run(scenario())


def test_bridge_keeps_explicit_self_sent_message_for_history(bridge_worker):
    bridge = bridge_worker
    event = SimpleNamespace(
        get_platform_id=lambda: "aiocqhttp", get_sender_id=lambda: "bot", get_self_id=lambda: "bot",
        get_group_id=lambda: "", get_messages=lambda: [], message_str="我在手机发的",
        get_sender_name=lambda: "大肥鱼",
        message_obj=SimpleNamespace(raw_message={"post_type": "message_sent", "target_id": "owner",
                                                 "message": [{"type": "text", "data": {"text": "我在手机发的"}}]},
                                    message_id="self-1"),
        stop_event=lambda: None,
    )

    async def scenario():
        key = ("private", "owner", "bot")
        bridge.workers[key] = object()
        await bridge.receive(event)
        part = bridge.buffer._bursts[key][2][0]
        assert part["self_authored"] and part["recipient_id"] == "owner"

    asyncio.run(scenario())
