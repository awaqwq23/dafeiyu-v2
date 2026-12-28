import asyncio
import base64
import json
import time
from datetime import UTC, datetime, timedelta
from random import Random
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient

from bridges.astrbot_plugin.main import is_mute_send_error
from core.agent_bridge import AgentBridge
from core.app import create_app
from core.brain import Brain, IncomingMessage
from core.llm import BudgetGovernor, OpenDesignClient, _HOST_COOLDOWNS, _HTTP_402_COOLDOWNS
from core.model_catalog import build_chat_model_catalog, format_model_menu, is_quota_query
from core.sticker_guard import classify_sticker_text, infer_reply_categories, screen_text_for_sticker
from test_core import config, db


def test_owner_quota_uses_interface_before_chat_or_agent_models(config, db, monkeypatch):
    config.save_config({"owner": {"qq_id": "owner"}, "agent_bridge": {"enabled": True}})
    monkeypatch.setattr("core.model_catalog._fetch_deepseek_balance", AsyncMock(return_value="余额 ¥1.23"))
    bridge = AgentBridge(config, db)
    bridge._request = AsyncMock(return_value={"ok": True, "quotas": {
        "codex/private@example.org": {"quota": {"windows": [
            {"name": "5 hours", "used": 100}, {"name": "7 days", "used": 13},
        ]}},
        "antigravity": {"usage": [
            {"group": "Gemini Models", "window": "Weekly Limit Remaining", "remaining": "92%"},
            {"group": "Claude and GPT models", "window": "Five Hour Limit Remaining", "remaining": "50%"},
        ]},
    }})
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db), agent_bridge=bridge)
    monkeypatch.setattr(brain, "_recent_user_in_distress", lambda *_: True)
    ask = IncomingMessage("qq", "owner", "owner", "我现在电脑ai额度剩余多少")
    reply = asyncio.run(brain.handle_incoming_message(ask))["bubbles"][0]
    assert "5h剩0%" in reply and "7d剩87%" in reply and "private@" not in reply
    assert "Gemini" in reply and "92%" in reply and "Claude" in reply and "50%" in reply
    assert "¥1.23" in reply
    assert is_quota_query("反重力还剩多少？") and not is_quota_query("用 Codex 查硬盘还剩多少")
    assert bridge._request.await_args.args == ("GET", "/v1/quotas")
    assert bridge._request.await_args.kwargs["params"]["fresh"]
    llm.complete.assert_not_awaited()
    assert asyncio.run(bridge.maybe_handle_owner_message(IncomingMessage("qq", "u", "u", "/quota"))) is None
    assert asyncio.run(bridge.maybe_handle_owner_message(IncomingMessage("qq", "owner", "owner", "信用卡额度还剩多少"))) is None
    assert bridge._request.await_count == 1
    bridge._request.side_effect = httpx.ConnectError("offline")
    group = IncomingMessage("qq", "group1", "owner", "/额度", session_type="group", mentioned=True)
    ack = asyncio.run(bridge.maybe_handle_owner_message(group))["bubbles"][0]
    assert "私聊" in ack and "¥" not in ack
    dm = db.query("SELECT target_id, bubbles_json FROM outbox WHERE reason='agent_result'")[0]
    assert dm["target_id"] == "owner" and "未连上" in dm["bubbles_json"] and "1.23" in dm["bubbles_json"]


def test_google_cli_and_gpt63_priority_order(config, db):
    acc = config.data_dir / "accounts"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / "secrets.json").write_text(json.dumps({
        "DEEPSEEK_API_KEY": "sk-ds-test",
        "WHU_DI_API_KEY": "sk-whu-test",
        "opendesign": {"api_key": "sk-od-test"},
    }), encoding="utf-8")
    config.save_config({
        "agent_bridge": {
            "enabled": True,
            "google_cli_first": True,
            "google_cli_model": "Gemini Hydrogen (Low)",
            "codex_fallback_model": "gpt-6.3-astra",
            "codex_fallback_effort": "low",
        },
        "opendesign": {
            "route_providers": {
                "chat": [
                    {"enabled": True, "base_url": "https://di.whu.edu.cn/api/v3", "api_key_env": "WHU_DI_API_KEY", "model": "kimi-k3.1-pro-highspeed"},
                    {"enabled": True, "base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY", "model": "deepseek-flash"},
                ],
            },
        },
    })
    catalog = build_chat_model_catalog(config)
    ids = [m.id for m in catalog]
    assert ids.index("agy:Gemini Hydrogen (Low)") < ids.index("deepseek:deepseek-flash")
    assert ids.index("deepseek:deepseek-flash") < ids.index("codex:gpt-6.3-astra-low")
    menu = format_model_menu(config, db, {"agy": "周剩84%", "deepseek": "余额 ¥10", "codex": "5h剩90%"})
    assert "gpt-6.3-astra（轻度）" in menu
    assert "周剩84%" in menu

    # 1. Google CLI succeeds -> called first, HTTP skipped, usage tokens recorded
    _HOST_COOLDOWNS.clear()
    _HTTP_402_COOLDOWNS.clear()
    calls = []
    bridge = AsyncMock()
    bridge.enabled = True
    bridge._request = AsyncMock(return_value={
        "ok": True,
        "provider": "agy",
        "content": "谷歌回复",
        "usage": {"input_tokens": 1234, "output_tokens": 56},
    })

    def ok_http(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "DS回复"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

    client = OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(ok_http), agent_bridge=bridge)
    assert asyncio.run(client.complete([{"role": "user", "content": "hi"}], "t2_chat", task_type="chat")) == "谷歌回复"
    assert calls == []
    assert bridge._request.await_args.kwargs["json"]["provider"] == "agy"
    ledger = db.query("SELECT model, prompt_tokens, completion_tokens FROM budget_ledger ORDER BY id DESC LIMIT 1")
    assert ledger[0]["model"].startswith("agy/")
    assert ledger[0]["prompt_tokens"] == 1234 and ledger[0]["completion_tokens"] == 56
    asyncio.run(client.aclose())

    # 2. Google CLI fails -> DeepSeek tried BEFORE kimi/opendesign
    _HOST_COOLDOWNS.clear()
    calls.clear()
    bridge._request = AsyncMock(return_value={"ok": False, "error": "quota"})
    client2 = OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(ok_http), agent_bridge=bridge)
    assert asyncio.run(client2.complete([{"role": "user", "content": "hi"}], "t2_chat", task_type="chat")) == "DS回复"
    assert calls == ["api.deepseek.com"]
    asyncio.run(client2.aclose())

    # 3. Google CLI and DeepSeek both fail -> gpt-6.3-astra (low) tried BEFORE non-deepseek kimi!
    _HOST_COOLDOWNS.clear()
    calls.clear()
    seen_codex = {}

    async def mock_req(method, path, **kwargs):
        body = kwargs.get("json") or {}
        if body.get("provider") == "agy":
            return {"ok": False, "error": "down"}
        seen_codex.update(body)
        return {"ok": True, "provider": "codex", "content": "6.3轻度回复"}

    seen_models = []

    def fail_ds(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(req.url.host)
        seen_models.append(body.get("model", ""))
        return httpx.Response(500, json={"error": "boom"})

    bridge._request = AsyncMock(side_effect=mock_req)
    client3 = OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(fail_ds), agent_bridge=bridge)
    assert asyncio.run(client3.complete([{"role": "user", "content": "hi"}], "t2_chat", task_type="chat")) == "6.3轻度回复"
    assert seen_codex.get("model") == "gpt-6.3-astra"
    assert seen_codex.get("effort") == "low"
    assert "api.deepseek.com" in calls
    assert all("deepseek" in m.lower() for m in seen_models)
    assert not any("kimi" in m.lower() for m in seen_models)
    asyncio.run(client3.aclose())


def test_muted_group_is_ignored_and_not_logged(config, db):
    db.set_state("muted_groups", {"123456": {"until": time.time() + 600, "reason": "group_ban"}})
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    res = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "123456", "820288706", "在吗", session_type="group", mentioned=True),
    ))
    assert not res["should_reply"]
    assert res["facet"] == "muted"
    assert db.query("SELECT * FROM messages WHERE session_id='123456'") == []
    llm.complete.assert_not_awaited()
    assert is_mute_send_error(RuntimeError("ActionFailed retcode=120: 你已被禁言"))
    assert not is_mute_send_error(RuntimeError("network timeout"))


def test_muted_group_api_and_outbox_filtering(tmp_path):
    app = create_app(data_dir=tmp_path / "data", start_loop=False)
    with TestClient(app) as client:
        r = client.post("/api/v1/bridge/group_mute", json={
            "platform": "qq", "group_id": "555666", "muted": True, "until": time.time() + 600, "reason": "group_ban",
        })
        assert r.status_code == 200 and r.json()["ok"] is True
        g = client.get("/api/v1/bridge/muted_groups")
        assert "555666" in g.json()["muted_groups"]
        r2 = client.post("/api/v1/bridge/group_mute", json={
            "platform": "qq", "group_id": "555666", "muted": False,
        })
        assert r2.status_code == 200 and "555666" not in r2.json()["muted_groups"]


def test_http_402_triggers_cooldown(config, db):
    acc = config.data_dir / "accounts"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / "secrets.json").write_text(json.dumps({"WHU_DI_API_KEY": "sk-whu-test"}), encoding="utf-8")
    config.save_config({
        "agent_bridge": {"enabled": False},
        "opendesign": {
            "route_providers": {
                "vision": [
                    {"enabled": True, "base_url": "https://di.whu.edu.cn/api/v3", "api_key_env": "WHU_DI_API_KEY", "model": "deepseek-v4.1-flash-1017"},
                ],
            },
        },
    })
    _HTTP_402_COOLDOWNS.clear()
    hits = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(req.url.host)
        return httpx.Response(402, json={"error": {"message": "insufficient credits"}})

    client = OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(handler))
    asyncio.run(client.complete([{"role": "user", "content": "hi"}], "t3_vision", images=["data:image/png;base64,AA=="]))
    assert hits == ["di.whu.edu.cn"]
    asyncio.run(client.complete([{"role": "user", "content": "hi"}], "t3_vision", images=["data:image/png;base64,AA=="]))
    assert hits == ["di.whu.edu.cn"]  # skipped second time due to 6h 402 cooldown
    _HTTP_402_COOLDOWNS.clear()
    asyncio.run(client.aclose())


def test_sticker_screening_classification_and_import_gate(tmp_path):
    ok, reasons = screen_text_for_sticker("计算机学院2027届本科毕业论文通知 联系电话13812345678")
    assert not ok and any(r.startswith("privacy:") for r in reasons)

    ok_heavy, reasons_heavy = screen_text_for_sticker("很长的一段文字" * 12)
    assert not ok_heavy and "text_heavy" in reasons_heavy

    ok_clean, _ = screen_text_for_sticker("开心好耶")
    assert ok_clean
    assert classify_sticker_text("好耶 笑死") == "happy"
    assert infer_reply_categories("抱抱你别难过", facet="genuine_comfort") == ()
    assert "happy" in infer_reply_categories("好耶今天太开心了", facet="lazy_daily")

    # Import endpoint rejects privacy/text-heavy sticker and accepts clean classified sticker
    fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
    app = create_app(data_dir=tmp_path / "data", start_loop=False)
    with TestClient(app) as client:
        rej = client.post("/api/v1/console/stickers/import", json={
            "name": "隐私截图", "image_base64": fake_png,
            "ocr_text": "身份证号 110101200001011234 手机号 13800138000",
        })
        assert rej.status_code == 200 and rej.json()["rejected"] is True
        acc = client.post("/api/v1/console/stickers/import", json={
            "name": "开心猫", "image_base64": fake_png, "ocr_text": "好耶开心",
        })
        assert acc.status_code == 200 and acc.json()["ok"] is True
        assert acc.json()["category"] == "happy"


def test_repeat_spam_throttling_and_leaked_tags(config, db):
    from core.persona import sanitize_reply_bubbles

    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "行吧\n别刷了"
    brain = Brain(config, db, llm, BudgetGovernor(config, db), rng=Random(1))
    results = []
    for idx in range(1, 8):
        r = asyncio.run(brain.handle_incoming_message(
            IncomingMessage("qq", "u_spam", "u_spam", "考试复习呜呜呜", message_id=f"sp{idx}")
        ))
        results.append(r)

    chat_calls = [c for c in llm.complete.await_args_list if c.kwargs.get("task_type") == "chat"]
    assert len(chat_calls) == 3  # 1, 2 normal + 3 concise nudge
    assert len(results[2]["bubbles"]) == 1  # 3rd forced to 1 short bubble
    assert results[3]["facet"] == "repeat_throttled" and results[3]["should_reply"] is True
    assert results[4]["facet"] == "repeat_throttled" and results[4]["should_reply"] is False
    assert results[5]["facet"] == "repeat_throttled" and results[5]["should_reply"] is False
    assert results[6]["facet"] == "repeat_throttled" and results[6]["should_reply"] is True

    cleaned, _ = sanitize_reply_bubbles(
        "嗯嗯 （我发送的表情包：猫猫呆滞）\n[表情包]\n[表情包画面细节：一只猫] 好耶",
        config.settings.chat,
    )
    assert cleaned == ["嗯嗯", "好耶"]


def test_proactive_friend_respects_night_goodnight_and_dedup(config, db):
    from core.life_loop import LifeLoop

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "Asia/Shanghai"}})
    llm = AsyncMock(spec=OpenDesignClient)
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    db.insert("relations", entity_id="f1", platform="qq", role="friend", affinity=0.85)
    db.insert("relations", entity_id="f2", platform="qq", role="friend", affinity=0.80)

    # 00:02 CST must NOT send proactive messages
    midnight_cst = datetime(2026, 12, 26, 16, 2, tzinfo=UTC)
    assert asyncio.run(loop.proactive_friend_chat(midnight_cst)) is False
    assert llm.chat.await_count == 0

    # Daytime 14:00 CST skips f1 who already got greeting_night within 12h
    daytime_cst = datetime(2026, 12, 27, 6, 0, tzinfo=UTC)
    db.insert("outbox", platform="qq", target_id="f1", session_type="private",
              bubbles_json=["晚安喵"], reason="greeting_night", status="sent",
              created_at=daytime_cst - timedelta(hours=2), sent_at=daytime_cst - timedelta(hours=2))
    # Reject repetitive "刚刷到XX视频 + 你睡了没" template
    llm.chat.return_value = "刚刷到一个深夜美食视频，突然好想吃烤冷面\n你睡了没"
    assert asyncio.run(loop.proactive_friend_chat(daytime_cst)) is False

    # Accept fresh opener for f2 (and prompt includes recent openers)
    db.insert("outbox", platform="qq", target_id="f3", session_type="private",
              bubbles_json=["刚刷到个做饺子的视频，好香"], reason="proactive_friend", status="sent",
              created_at=daytime_cst - timedelta(days=1), sent_at=daytime_cst - timedelta(days=1))
    llm.chat.return_value = "话说最近天气一下降温了，你那边还好不（）"
    assert asyncio.run(loop.proactive_friend_chat(daytime_cst)) is True
    sent = db.query("SELECT target_id, bubbles_json FROM outbox WHERE reason='proactive_friend' AND status='pending'")
    assert sent[0]["target_id"] == "f2"
    assert "刚刷到个做饺子的视频" in str(llm.chat.await_args)


def test_group_has_reason_skips_addressed_elsewhere_and_at_other(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    m_else = IncomingMessage("qq", "g1", "u1", "大家晚上吃什么？", session_type="group", addressed_elsewhere=True)
    m_at = IncomingMessage("qq", "g1", "u1", "@某群友 晚上吃什么？", session_type="group")
    assert brain._group_has_reason(m_else) is False
    assert brain._group_has_reason(m_at) is False


def test_agent_commands_confirmation_expiry_and_typo(config, db):
    config.save_config({"owner": {"qq_id": "owner"}, "agent_bridge": {"enabled": True, "base_url": "http://host.test"}})
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/shell":
            return httpx.Response(200, json={"ok": True, "returncode": 0, "stdout": "done", "stderr": ""})
        if request.url.path == "/v1/jobs":
            return httpx.Response(200, json={"ok": True, "jobs": []})
        return httpx.Response(200, json={"ok": True})

    bridge = AgentBridge(config, db, transport=httpx.MockTransport(handler))

    # Stale workbench session (>6h) auto-expires when no job is running
    db.set_state("agent_workbench", {
        "active_backend": "antigravity",
        "active_session_id": "old-sess-123",
        "active_session_title": "旧课件",
        "running_jobs": {},
        "updated_at": (datetime.now(UTC) - timedelta(hours=10)).isoformat(),
    })
    wb = bridge.get_workbench()
    assert wb["active_session_id"] == ""
    assert "自动解绑" in wb.get("expired_session_notice", "")

    # /help, /today, /alerts, /jobs, /mobel typo hint
    for cmd_text, needle in (
        ("/help", "大肥鱼常用指令"),
        ("/today", "近 24 小时日报"),
        ("/alerts", "异常"),
        ("/jobs", "最近后台任务"),
        ("/mobel", "/model"),
    ):
        res = asyncio.run(bridge.maybe_handle_owner_message(
            IncomingMessage("qq", "owner", "owner", cmd_text, session_type="private")
        ))
        assert res and needle in "\n".join(res["bubbles"]), f"{cmd_text} -> {res}"

    # High-risk /sh requires /ok <id> confirmation before calling /v1/shell
    r_warn = asyncio.run(bridge.maybe_handle_owner_message(
        IncomingMessage("qq", "owner", "owner", "/sh Remove-Item foo.txt", session_type="private")
    ))
    text_warn = "\n".join(r_warn["bubbles"])
    assert "待确认 #" in text_warn
    assert not any(p == "/v1/shell" for _, p in seen)
    import re as _re
    cid = _re.search(r"#([a-f0-9]{6})", text_warn).group(1)
    r_ok = asyncio.run(bridge.maybe_handle_owner_message(
        IncomingMessage("qq", "owner", "owner", f"/ok {cid}", session_type="private")
    ))
    assert "已确认执行" in "\n".join(r_ok["bubbles"])
    assert any(p == "/v1/shell" for _, p in seen)


def test_owner_alerts_and_new_console_panels(tmp_path):
    from core.life_loop import LifeLoop

    app = create_app(data_dir=tmp_path / "data", start_loop=False)
    with TestClient(app) as client:
        db = app.state.db
        config = app.state.config
        config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "Asia/Shanghai"}})
        item_id = db.insert("outbox", platform="qq", target_id="123", session_type="private",
                            bubbles_json=["hi"], reason="greeting_morning", status="failed")
        db.insert("drafts", platform="bilibili", action_type="original_post", target_title="test", content="test body", status="uncertain")
        db.set_state("muted_groups", {"999": {"until": time.time() + 3600, "reason": "ban"}})
        db.insert("messages", session_id="s1", platform="qq", sender_id="u1", direction="in", content="你好")
        db.insert("budget_ledger", model="deepseek-flash", tier="t2_chat", task_type="chat",
                  prompt_tokens=100, completion_tokens=20, credits_used=0.5)

        loop = LifeLoop(config, db, BudgetGovernor(config, db))
        assert loop.check_and_alert_owner() is True
        assert loop.check_and_alert_owner() is False  # deduped

        assert client.get("/api/v1/console/messages?q=你好").json()["items"]
        assert client.get("/api/v1/console/budget/ledger?days=7").json()["by_model"]
        ob = client.get("/api/v1/console/outbox").json()
        assert ob["muted_groups"][0]["group_id"] == "999"
        assert client.post(f"/api/v1/console/outbox/{item_id}/retry").json()["ok"] is True
        assert db.get("outbox", item_id)["status"] == "pending"
        assert client.post("/api/v1/console/muted_groups/999/unmute").json()["ok"] is True
        assert client.post("/api/v1/console/agent/unbind").json()["ok"] is True


def test_polling_log_filter_credit_estimation_and_balance_alert(config, db, monkeypatch):
    import logging
    from core.life_loop import LifeLoop
    from core.llm import _estimate_custom_multiplier
    from core.logging_setup import QuietPollingAccessFilter

    filt = QuietPollingAccessFilter()
    rec_ok = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '127.0.0.1:1 - "GET /health HTTP/1.1" 200 OK', (), None)
    rec_hb = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '172.18.0.2:1 - "POST /api/v1/bridge/heartbeat HTTP/1.1" 200', (), None)
    rec_err = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '127.0.0.1:1 - "GET /health HTTP/1.1" 500 Internal', (), None)
    assert filt.filter(rec_ok) is False
    assert filt.filter(rec_hb) is False
    assert filt.filter(rec_err) is True

    assert _estimate_custom_multiplier("api.deepseek.com", "deepseek-v4-pro") == 1.0
    assert _estimate_custom_multiplier("api.deepseek.com", "deepseek-flash") == 0.5

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "Asia/Shanghai"}})

    async def fake_quotas(cfg, database, force=False):
        return {"deepseek": "余额 ¥3.20"}

    import core.model_catalog as mc
    monkeypatch.setattr(mc, "fetch_provider_quotas", fake_quotas)
    loop = LifeLoop(config, db, BudgetGovernor(config, db))
    assert asyncio.run(loop.check_deepseek_balance_alert()) is True
    assert asyncio.run(loop.check_deepseek_balance_alert()) is False  # deduped within 6h
    assert db.list_rows("activity_feed", event_type="balance_alert")
