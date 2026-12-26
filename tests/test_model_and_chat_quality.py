import asyncio
import json
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient

from bridges.astrbot_plugin.main import BurstBuffer, interactive_bubble_delay
from core.app import create_app
from core.brain import Brain, IncomingMessage
from core.llm import BudgetGovernor, OpenDesignClient
from core.model_catalog import build_chat_model_catalog, format_model_menu, select_chat_model
from core.persona import is_distressed, sanitize_reply_bubbles
from test_core import config, db


def _write_test_secrets(config):
    acc_dir = config.data_dir / "accounts"
    acc_dir.mkdir(parents=True, exist_ok=True)
    (acc_dir / "secrets.json").write_text(json.dumps({
        "DEEPSEEK_API_KEY": "sk-ds-test",
        "INTERN_AI_DISCOVERY_API_KEY": "sk-intern-test",
        "WHU_DI_API_KEY": "sk-whu-test",
        "opendesign": {"api_key": "sk-od-test"},
    }), encoding="utf-8")
    config.reload()


def test_model_catalog_and_slash_command_switch(config, db):
    _write_test_secrets(config)
    config.save_config({"owner": {"qq_id": "820288706"}, "agent_bridge": {"enabled": True}})

    catalog = build_chat_model_catalog(config)
    ids = [m.id for m in catalog]
    assert "deepseek:deepseek-flash" in ids
    assert "deepseek:deepseek-v4-pro" in ids
    assert "intern_ai:deepseek-v4.1-flash-1214" in ids
    assert "codex:gpt-6-luna" in ids
    assert "codex:gpt-6.2-sol" in ids

    menu = format_model_menu(config, db, {"deepseek": "余额 ¥15.93", "codex": "5h剩100% / 7d剩5%"})
    assert "现在用的：" in menu
    assert "余额 ¥15.93" in menu
    assert "5h剩100% / 7d剩5%" in menu
    assert "发 /model 序号 换" in menu

    # Owner /model switching in Brain (index, name, default)
    fake_bridge = AsyncMock()
    fake_bridge.enabled = True
    fake_bridge._request = AsyncMock(return_value={
        "ok": True,
        "quotas": {
            "codex/u": {"quota": {"windows": [{"name": "5 hours", "used": 10}, {"name": "7 days", "used": 80}]}},
        },
    })
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db), agent_bridge=fake_bridge)

    res_list = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "820288706", "820288706", "/model"),
    ))
    assert res_list["should_reply"] and res_list["delay_ms"] == [0]
    assert "gpt-6-luna" in res_list["bubbles"][0]
    llm.complete.assert_not_awaited()

    res_gpt = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "820288706", "820288706", "/model gpt-6-luna"),
    ))
    assert "gpt-6-luna" in res_gpt["bubbles"][0]
    assert db.get_state("chat_model_override")["id"] == "codex:gpt-6-luna"

    res_reset = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "820288706", "820288706", "/model 默认"),
    ))
    assert "默认自动路由" in res_reset["bubbles"][0]
    assert db.get_state("chat_model_override") is None

    # Non-owner cannot hijack /model
    llm.complete.return_value = "正常回复"
    res_other = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "999999", "999999", "/model 1"),
    ))
    assert db.get_state("chat_model_override") is None
    assert res_other["bubbles"] == ["正常回复"]


def test_llm_honors_pinned_http_and_codex_models(config, db):
    _write_test_secrets(config)
    config.save_config({"agent_bridge": {"enabled": True}})
    budget = BudgetGovernor(config, db)

    # 1. Pinned HTTP model routes directly to pinned endpoint first
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append((request.url.host, body["model"]))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "收到啦"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })

    ok, _, _ = select_chat_model(config, db, "deepseek:deepseek-flash")
    assert ok
    client = OpenDesignClient(config, budget, transport=httpx.MockTransport(handler))
    out = asyncio.run(client.complete([{"role": "user", "content": "hi"}], "t2_chat", task_type="chat"))
    asyncio.run(client.aclose())
    assert out == "收到啦"
    assert seen == [("api.deepseek.com", "deepseek-flash")]

    # 2. Pinned Codex GPT model delegates to host agent /v1/chat
    ok, _, _ = select_chat_model(config, db, "codex:gpt-6-luna")
    assert ok
    fake_bridge = AsyncMock()
    fake_bridge.enabled = True
    fake_bridge._request = AsyncMock(return_value={"ok": True, "model": "gpt-6-luna", "content": "GPT直出回复"})
    client2 = OpenDesignClient(config, budget, transport=httpx.MockTransport(handler), agent_bridge=fake_bridge)
    out2 = asyncio.run(client2.complete([{"role": "user", "content": "hi"}], "t2_chat", task_type="chat"))
    asyncio.run(client2.aclose())
    assert out2 == "GPT直出回复"
    fake_bridge._request.assert_awaited_once()
    assert fake_bridge._request.await_args.args[:2] == ("POST", "/v1/chat")


def test_console_models_api(tmp_path):
    app = create_app(data_dir=tmp_path / "data", start_loop=False)
    with TestClient(app) as client:
        res = client.get("/api/v1/console/models")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert isinstance(body["models"], list)
        sel = client.post("/api/v1/console/models/select", json={"selector": "默认"})
        assert sel.status_code == 200
        assert sel.json()["ok"] is True


def test_burst_buffer_and_human_typing_delays():
    buf = BurstBuffer(private_window=5.5, group_window=6.5, max_wait=15.0, fast_window=0.5, mention_window=3.0)
    # Private bursts coalesce across 3-second gaps
    assert buf.add(("private", "u1", "u1"), {"text": "第一句", "message_id": "m1"}, now=0.0)
    assert buf.pop_ready(now=3.0) == {}
    assert buf.add(("private", "u1", "u1"), {"text": "第二句", "message_id": "m2"}, now=3.5)
    assert buf.pop_ready(now=8.0) == {}
    ready = buf.pop_ready(now=9.1)
    assert len(ready[("private", "u1", "u1")]) == 2

    # Group @mention waits mention_window (3.0s), while slash commands use fast_window (0.5s)
    assert buf.add(("group", "g1", "u1"), {"text": "问个事", "message_id": "g1"}, now=10.0, group=True, mentioned=True)
    assert buf.pop_ready(now=11.0) == {}
    assert len(buf.pop_ready(now=13.1)[("group", "g1", "u1")]) == 1

    assert buf.add(("private", "u1", "u1"), {"text": "/model", "message_id": "c1"}, now=20.0, fast=True)
    assert len(buf.pop_ready(now=20.6)[("private", "u1", "u1")]) == 1

    # Zero-delay commands stay instant; normal bubbles get human-like pauses
    assert interactive_bubble_delay(0, "/model output", 0) == 0.0
    first_pause = interactive_bubble_delay(0, "你好呀", 1200)
    second_pause = interactive_bubble_delay(1, "顺便问一下你吃饭没", 11000)
    assert 0.95 <= first_pause <= 3.2
    assert 1.5 <= second_pause <= 4.0


def test_sanitizer_strips_leaked_media_tags_and_distress_catches_nightmares(config, db):
    raw = (
        "别逗了\n"
        "[我发送的表情包：猫猫头顶问号（猫猫、问号、疑惑、Q版）]\n"
        "真的假的 [表情包内容：发呆小猫]"
    )
    bubbles, _ = sanitize_reply_bubbles(raw, config.settings.chat)
    assert bubbles == ["别逗了", "真的假的"]

    # Nightmare / self-loathing / insomnia trigger distress
    for text in ("做噩梦", "噩梦很吓人", "我好讨厌我自己", "我控制不了", "半夜睡不着"):
        assert is_distressed(text), f"expected distress for {text}"

    # Multi-turn nightmare sequence stays in comfort mode without firing goofy stickers
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "我还在呢，慢慢缓一下"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    r1 = asyncio.run(brain.handle_incoming_message(IncomingMessage("qq", "ay1", "ay1", "做噩梦", message_id="n1")))
    assert r1["facet"] == "genuine_comfort"
    r2 = asyncio.run(brain.handle_incoming_message(IncomingMessage("qq", "ay1", "ay1", "里面有很多疯疯的人", message_id="n2")))
    assert r2["facet"] == "genuine_comfort"
    assert r2["sticker_path"] is None


def test_recent_opener_hint_and_sensitive_sticker_filter(config, db):
    history = [
        {"role": "assistant", "content": "对，确实太甜了😂"},
        {"role": "user", "content": "而且容易化"},
        {"role": "assistant", "content": "对，拿到手就开始化😂"},
    ]
    hint = Brain._recent_opener_hint(history)
    assert "对" in hint and "表情符号" in hint

    root = config.data_dir / "stickers"
    root.mkdir(exist_ok=True)
    bad = root / "bad.png"
    good = root / "good.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    good.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    db.insert("stickers", name="这是坏男娘", file_path=str(bad), emotion="吐槽", tags=["吐槽", "委屈"], enabled=1)
    db.insert("stickers", name="小猫点头", file_path=str(good), emotion="吐槽", tags=["吐槽", "可爱"], enabled=1)
    brain = Brain(config, db, AsyncMock(spec=OpenDesignClient), BudgetGovernor(config, db))
    picked = brain._matching_sticker("好无语吐槽一下", "private")
    assert picked is not None and picked["name"] == "小猫点头"
