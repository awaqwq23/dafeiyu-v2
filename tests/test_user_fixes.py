import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from core.brain import Brain, IncomingMessage
from core.config import resolve_timezone
from core.db import timestamp
from core.life_loop import LifeLoop
from core.llm import BudgetGovernor, OpenDesignClient
from core.persona import sanitize_reply_bubbles
from sensors.base import BrowseItem
from sensors.manager import SensorManager
from test_core import config, db


def test_sanitizer_strips_prefix_bugs_and_banned_ai_phrases(config):
    raw = (
        "（大肥鱼说：）（时间00:01：）凌晨睡不着\n"
        "（00:07 的回复）别闹了\n"
        "行吧，这话我认了（）\n"
        "只有标题和正文，没看到具体画面设置方法，能补充一下吗？\n"
        "大肥鱼说：正经回你一句"
    )
    bubbles, _ = sanitize_reply_bubbles(raw, config.settings.chat)
    assert bubbles == ["凌晨睡不着", "别闹了", "正经回你一句"]


def test_midnight_assistant_history_never_adds_reply_time_prefix(config, db, monkeypatch):
    tz = resolve_timezone("Asia/Shanghai")
    just_after_midnight = datetime(2026, 12, 9, 0, 1, tzinfo=tz)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, zone=None):
            return just_after_midnight.astimezone(zone) if zone else just_after_midnight

    monkeypatch.setattr("core.brain.datetime", FixedDatetime)
    db.insert(
        "messages", platform="qq", session_id="257385873", sender_id="dafeiyu", sender_name="大肥鱼",
        direction="out", content="（00:01 的回复）凑肥鱼这名字我不领",
        meta_json={"session_type": "private", "recipient": "257385873"},
        created_at=timestamp(just_after_midnight - timedelta(minutes=2)),
    )
    db.insert(
        "messages", platform="qq", session_id="257385873", sender_id="257385873", sender_name="朋友",
        direction="in", content="我喊你什么你就是什么",
        meta_json={"session_type": "private"},
        created_at=timestamp(just_after_midnight - timedelta(minutes=1)),
    )
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "你先管好自己"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    asyncio.run(brain.handle_incoming_message(IncomingMessage("qq", "257385873", "257385873", "还嘴硬")))
    sent_messages = llm.complete.await_args.args[0]
    assistant_turns = [m["content"] for m in sent_messages if m["role"] == "assistant"]
    assert assistant_turns == ["凑肥鱼这名字我不领"]


def test_self_sent_sticker_is_recorded_and_recognized_in_history(config, db):
    root = config.data_dir / "stickers"
    root.mkdir()
    img = root / "cat.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    db.insert(
        "stickers", name="蓝发闭眼吐舌脸红", file_path=str(img),
        emotion="得意", tags=["开心", "撒娇", "吐舌"], enabled=1,
    )
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "一只蓝发闭眼吐舌的小人表情包，看起来很得意"
    llm.complete.return_value = "我刚发了那张吐舌小人表情包呀"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    # Turn 1: private sticker battle sends our sticker and records it in messages
    battle = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "42", "42", "", sticker_images=["https://sticker"]),
    ))
    assert battle["should_reply"] and battle["sticker_path"]
    out_rows = db.list_rows("messages", direction="out")
    assert len(out_rows) == 1
    assert json.loads(out_rows[0]["meta_json"])["sticker"]["name"] == "蓝发闭眼吐舌脸红"

    # Turn 2: user asks about the sticker the bot just sent
    reply = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "42", "42", "你刚才发的表情包什么意思"),
    ))
    assert reply["should_reply"]
    prompt_messages = llm.complete.await_args.args[0]
    assistant_history = [m["content"] for m in prompt_messages if m["role"] == "assistant"]
    assert any("蓝发闭眼吐舌脸红" in content and "吐舌" in content for content in assistant_history)
    # Vision model was also invoked to inspect our sent sticker
    assert any(call.kwargs.get("route") == "vision" for call in llm.chat.await_args_list)


def test_self_authored_cross_device_message_is_saved_as_assistant_history(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    result = asyncio.run(brain.handle_incoming_message(IncomingMessage(
        "qq", "42", "849697616", "我在手机上发的这句", session_type="private",
        message_id="phone-1", self_authored=True, recipient_id="42",
    )))
    assert not result["should_reply"]
    row = db.list_rows("messages", limit=1)[0]
    assert row["direction"] == "out"
    current = IncomingMessage("qq", "42", "42", "接着说", message_id="phone-2")
    _, current_id = brain._log_incoming(current, False)
    history, _ = brain._topic_history(current, current_id, 10)
    assert any(item["role"] == "assistant" and "我在手机上发的这句" in item["content"] for item in history)
    llm.complete.assert_not_awaited()


def test_group_media_counts_as_a_chat_topic(config, db):
    brain = Brain(config, db, AsyncMock(spec=OpenDesignClient), BudgetGovernor(config, db))
    assert brain._group_has_reason(IncomingMessage(
        "qq", "room", "friend", "", session_type="group", images=["data:image/png;base64,AA=="],
    ))


def test_recent_context_image_is_analyzed_by_vision_model_on_reply(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "一张游戏报错界面截图，提示 mod 缺少贴图"
    llm.complete.return_value = "你这图里提示缺贴图了"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    # First message: image only, unmentioned in group -> logged without replying
    config.save_config({"chat": {"group_require_at": False, "group_base_reply_rate": 0}})
    first = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "room", "friend", "", sender_name="群友A", session_type="group",
                        images=["https://example.com/error.png"], media_descriptions=["[image]"]),
    ))
    assert not first["should_reply"]

    # Second message: someone mentions bot asking about the image
    second = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "room", "friend", "大肥鱼看看上面那张图", sender_name="群友A",
                        session_type="group", mentioned=True),
    ))
    assert second["should_reply"]
    assert any(call.kwargs.get("route") == "vision" for call in llm.chat.await_args_list)
    sent_messages = llm.complete.await_args.args[0]
    assert any("游戏报错界面截图" in m["content"] for m in sent_messages if m["role"] == "user")


def test_diary_and_group_strictly_identify_only_owner_qq(config, db):
    config.save_config({"owner": {"qq_id": "820288706"}})
    now = datetime(2026, 12, 8, 15, 10, tzinfo=UTC)
    db.insert("messages", platform="qq", session_id="820288706", sender_id="820288706", sender_name="awa",
              direction="in", content="晚安喵", meta_json={"session_type": "private"},
              created_at=timestamp(now - timedelta(minutes=20)))
    db.insert("messages", platform="qq", session_id="room", sender_id="820288706", sender_name="awa",
              direction="in", content="圣诞节快到了", meta_json={"session_type": "group"},
              created_at=timestamp(now - timedelta(minutes=15)))
    db.insert("messages", platform="qq", session_id="room", sender_id="3405531302", sender_name="90级萌新",
              direction="in", content="普瑞赛斯真是个尤物", meta_json={"session_type": "group"},
              created_at=timestamp(now - timedelta(minutes=10)))

    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = json.dumps({
        "owner_understanding": "主人私聊说了晚安喵，群里提到圣诞节快到了。",
        "daily_life": "群友90级萌新在群里夸普瑞赛斯。",
    }, ensure_ascii=False)
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm, clock=lambda: now)
    asyncio.run(loop._reflect(now))

    diary_system = llm.complete.await_args_list[0].args[0][0]["content"]
    diary_payload = json.loads(llm.complete.await_args_list[0].args[0][1]["content"])
    assert "820288706" in diary_system
    assert diary_payload["owner"] == ["晚安喵"]
    assert diary_payload["owner_in_groups"] == ["圣诞节快到了"]
    assert diary_payload["groups"] == ["群友「90级萌新」：普瑞赛斯真是个尤物"]

    # Also verify group chat labels only 820288706 as 主人 and blocks nickname spoofing
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    assert brain._format_group_speaker("820288706", "awa", "820288706") == "主人(awa)"
    assert brain._format_group_speaker("3405531302", "主人", "820288706") == "群友(1302)"


def test_draft_comment_skips_title_only_and_rejects_meta_complaint(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "只有标题和正文，没看到具体画面设置方法，能补充一下吗？"
    manager = SensorManager(db, llm, None, config)

    # Title-only item is skipped before calling LLM
    thin = BrowseItem("xiaoheihe", "三国群英传7画面设置", "三国群英传7画面设置",
                      "https://www.xiaoheihe.cn/app/bbs/link/198440104", target_id="198440104")
    assert asyncio.run(manager._draft_comment("xiaoheihe", thin, "draft_only")) is None
    llm.complete.assert_not_awaited()

    # Even with body text, robotic meta-complaint output is rejected
    normal = BrowseItem("xiaoheihe", "三国群英传7画面设置", "进游戏设置窗口分辨率改成1080p",
                        "https://www.xiaoheihe.cn/app/bbs/link/198440105", target_id="198440105")
    assert asyncio.run(manager._draft_comment("xiaoheihe", normal, "draft_only")) is None
    assert db.list_drafts() == []
