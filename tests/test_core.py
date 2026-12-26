import asyncio
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from core.brain import Brain, IncomingMessage
from core.config import Config
from core.db import BACKUPS, Database, timestamp
from core.llm import BudgetGovernor, OpenDesignClient
from core.persona import is_distressed, sanitize_reply_bubbles


@pytest.fixture
def config(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "data"
    data = tmp_path / "data"
    data.mkdir()
    for name in ("config.yaml", "soul.yaml"):
        shutil.copyfile(source / name, data / name)
    for name in ("DAFEIYU_DATA_DIR", "DAFEIYU_OWNER_QQ", "DAFEIYU_AUTH_TOKEN",
                 "OPENDESIGN_API_KEY", "OPENDESIGN_BYPASS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    return Config(tmp_path)


@pytest.fixture
def db(config):
    with Database(config.data_dir / "test.sqlite3") as database:
        yield database


def test_config_supervisor_and_secret_precedence(config, monkeypatch):
    accounts = config.data_dir / "accounts"
    accounts.mkdir()
    (accounts / "secrets.json").write_text(
        json.dumps({"opendesign": {"api_key": "file-key"}}), encoding="utf-8",
    )
    monkeypatch.setenv("OPENDESIGN_API_KEY", "  ")
    config.reload()
    assert config.api_key == "file-key"
    supervisor = config.settings.supervisor
    assert supervisor.services["core"].enabled
    assert supervisor.services["astrbot"].webui_url == "http://127.0.0.1:16185"
    config.save_config({"supervisor": {"services": {"neronet": {"enabled": True}}}})
    raw = yaml.safe_load((config.data_dir / "config.yaml").read_text(encoding="utf-8"))
    assert raw["supervisor"]["services"]["core"]["cmd"] == supervisor.services["core"].cmd
    assert raw["supervisor"]["services"]["neronet"]["enabled"]
    assert "file-key" not in str(raw)
    monkeypatch.setenv("OPENDESIGN_API_KEY", "env-key")
    assert config.reload().api_key.get_secret_value() == "env-key"


def test_database_crud_search_and_rolling_backup(db):
    episode = db.insert("episodes", title="学生游戏评测", source="bilibili", tags=["indie"])
    assert db.get("episodes", episode)["title"] == "学生游戏评测"
    assert [row["id"] for row in db.search_episodes("游戏评测")] == [episode]
    assert db.update("episodes", episode, title="Reading notes")
    assert db.search_episodes("游戏评测") == []
    assert db.search_episodes("Reading")[0]["id"] == episode
    assert db.delete("episodes", episode)
    assert db.search_episodes("Reading") == []
    for index in range(3):
        db.set_state("generation", index)
        latest = db.create_verified_backup()
    assert list(db.backup_dir.glob(BACKUPS)) == [latest]
    with closing(sqlite3.connect(latest)) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert snapshot.execute(
            "SELECT value_json FROM kv_state WHERE key='generation'"
        ).fetchone() == ("2",)


def test_budget_routes_and_owner_chat(config, db, monkeypatch):
    config.save_config({"owner": {"qq_id": "12345"}, "budget": {"enforce_limits": True}})
    monkeypatch.setenv("OPENDESIGN_API_KEY", "test-key")
    config.reload()
    budget = BudgetGovernor(config, db)
    assert budget.get_budget_mode() == "normal"
    assert budget.route("t2_chat", background=True) == "t2_chat"
    db.insert("budget_ledger", credits_used=config.settings.budget.daily_soft_limit_credits)
    assert budget.get_budget_mode() == "throttle"
    assert budget.route("t2_chat", background=True) == "t1_eco"
    db.insert("budget_ledger", credits_used=config.settings.budget.daily_hard_limit_credits)
    assert budget.get_budget_mode() == "power_save"
    assert not budget.allow_background
    assert budget.route("t2_chat", background=True) is None

    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "我在"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        })

    async def scenario():
        async with OpenDesignClient(config, budget, transport=httpx.MockTransport(reply)) as llm:
            assert await llm.complete([], background=True) == ""
            brain = Brain(config, db, llm, budget)
            result = await brain.handle_incoming_message(IncomingMessage("qq", "12345", "12345", "在吗"))
            assert result["should_reply"] and result["mode"] == "power_save"

    asyncio.run(scenario())
    assert len(requests) == 1
    assert requests[0]["model"] == config.settings.opendesign.models["t1_eco"].id
    assert db.list_rows("budget_ledger", limit=1)[0]["tier"] == "t1_eco"


def test_persona_distress_and_sanitizer(config):
    assert is_distressed("今天好委屈，想哭")
    assert not is_distressed("这个帖子也太离谱了")
    bubbles, delays = sanitize_reply_bubbles("（歪头）我在\n*叹气* 慢慢说", config.settings.chat, comfort=True)
    assert bubbles == ["我在", "慢慢说"]
    assert len(delays) == 2


def test_model_reads_fresh_beijing_time_across_midnight(config, db, monkeypatch):
    from core import llm as llm_module

    before = datetime(2026, 12, 6, 15, 59, tzinfo=UTC)
    after = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
    moments = iter([before, after, after, after])

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return next(moments).astimezone(tz)

    monkeypatch.setattr(llm_module, "datetime", Clock, raising=False)
    monkeypatch.setenv("OPENDESIGN_API_KEY", "test-key")
    config.reload()
    prompts = []

    def reply(request):
        prompts.append(json.loads(request.content)["messages"][0])
        return httpx.Response(200, json={"choices": [{"message": {"content": "在呀"}}]})

    messages = [{"role": "system", "content": "你是大肥鱼"}, {"role": "user", "content": "几点了"}]

    async def run():
        async with OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(reply)) as llm:
            await llm.chat(messages, route="chat")
            await llm.chat(messages, route="chat")

    asyncio.run(run())
    for prompt, local in zip(prompts, ["2026-12-06 23:59", "2026-12-07 00:00"], strict=True):
        assert prompt["role"] == "system" and "北京时间" in prompt["content"]
        assert local in prompt["content"] and "你是大肥鱼" in prompt["content"]
    assert messages[0]["content"] == "你是大肥鱼"


def test_brain_private_group_distress_and_command(config, db):
    config.save_config({"owner": {"qq_id": "12345"}, "chat": {"group_base_reply_rate": 0}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "（歪头）我在\n*叹气* 慢慢说"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    async def send(content, sender="12345", session_type="private", mentioned=False):
        return await brain.handle_incoming_message(
            IncomingMessage("qq", "room" if session_type == "group" else sender, sender,
                            content, session_type=session_type, mentioned=mentioned),
        )

    async def scenario():
        private = await send("在吗")
        assert private["should_reply"]
        assert llm.complete.await_args.args[1] == "t2_chat"
        assert not (await send("随便聊聊", "friend", "group"))["should_reply"]
        assert (await send("这个怎么样", "friend", "group", True))["facet"] == "troll_banter"
        distress = await send("今天很委屈")
        assert distress["facet"] == "genuine_comfort"
        assert distress["bubbles"] == ["我在", "慢慢说"]
        assert llm.complete.await_args.args[1] == "t2_rich"
        assert (await send("帮我查个帖子"))["facet"] == "reliable_partner"
        await send("帮我查游戏", "friend")
        assert (await send("帮我查资料，我今天好委屈"))["facet"] == "genuine_comfort"

    asyncio.run(scenario())
    assert [row["command"] for row in db.list_rows("owner_tasks")] == ["帮我查个帖子"]


def test_group_unmentioned_bubble_limit_and_trigger_bypass(config, db):
    config.save_config({"chat": {"group_require_at": False, "group_base_reply_rate": 1, "group_unmentioned_cooldown_sec": 0}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "第一条\n第二条\n第三条"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    db.insert("messages", platform="qq", session_id="room", direction="out", content="旧回复",
              created_at=datetime.now(UTC) - timedelta(minutes=31))

    async def send(content="大家觉得这个游戏怎么样？", mentioned=False):
        return await brain.handle_incoming_message(
            IncomingMessage("qq", "room", "friend", content, session_type="group", mentioned=mentioned),
        )

    async def scenario():
        replies = await asyncio.gather(*(send() for _ in range(4)))
        assert [reply["bubbles"] for reply in replies if reply["should_reply"]] == [["第一条"]] * 3
        assert not (await send())["should_reply"]
        assert (await send(mentioned=True))["should_reply"]
        assert (await send(config.soul.identity.name))["should_reply"]

    asyncio.run(scenario())


def test_group_cooldown_blocks_recent_outbound_and_allows_mention(config, db):
    config.save_config({"chat": {"group_base_reply_rate": 1}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "收到"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    db.insert("messages", platform="qq", session_id="room", direction="out", content="上一条",
              created_at=datetime.now(UTC) - timedelta(seconds=35))

    async def scenario():
        message = IncomingMessage("qq", "room", "friend", "大家觉得这个游戏怎么样？", session_type="group")
        assert not (await brain.handle_incoming_message(message))["should_reply"]
        llm.complete.assert_not_awaited()
        message.mentioned = True
        assert (await brain.handle_incoming_message(message))["should_reply"]

    asyncio.run(scenario())


def test_group_context_is_recent_and_attributed(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "收到"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    now = datetime.now(UTC)
    for content, age in [("旧话题", 65), *((f"近况{i}", 1) for i in range(9))]:
        db.insert("messages", platform="qq", session_id="room", direction="in", sender_name="小李",
                  content=content, meta_json={"session_type": "group"}, created_at=now - timedelta(minutes=age))
    db.insert("messages", platform="qq", session_id="room", direction="in", sender_name="小李",
              content="后来补录的旧话题", meta_json={"session_type": "group"},
              created_at=now - timedelta(minutes=65))

    asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "room", "friend", "现在聊什么", sender_name="小王",
                        session_type="group", mentioned=True),
    ))

    messages, tier = llm.complete.await_args.args
    assert tier == "t2_chat"
    assert "你本人就是大肥鱼" in messages[0]["content"]
    assert [row["content"] for row in messages[1:]] == [
        *(f"[小李]: 近况{i}" for i in range(9)), "[小王]: 现在聊什么",
    ]


def test_group_context_recalls_cross_day_topic_without_unrelated_chatter(config, db, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 4, 13, 10, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("core.brain.datetime", FixedDatetime)
    config.save_config({"life_loop": {"timezone": "Asia/Shanghai"}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "记得"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    now = FixedDatetime.now(UTC)
    for sender, content, age in [
        ("小羊", "渐蓝虐新", timedelta(days=3)),
        ("小李", "午饭吃面", timedelta(seconds=3)),
        ("小王", "天气转晴", timedelta(seconds=2)),
        ("小赵", "动漫更新", timedelta(seconds=1)),
    ]:
        db.insert("messages", platform="qq", session_id="room", direction="in", sender_id=sender,
                  sender_name=sender, content=content, meta_json={"session_type": "group"}, created_at=now - age)

    result = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "room", "friend", "渐蓝后来怎么样了？", sender_name="好友",
                        session_type="group", mentioned=True, message_id="qq-123"),
    ))

    assert result["reply_to_message_id"] == "qq-123"
    messages = llm.complete.await_args.args[0]
    assert [row["content"] for row in messages[1:]] == [
        "[3天前 12-01 21:10 小羊]: 渐蓝虐新", "[好友]: 渐蓝后来怎么样了？",
    ]


def test_targeted_group_reply_quotes_native_id(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "收到"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    result = asyncio.run(brain.handle_incoming_message(
        IncomingMessage("qq", "room", "friend", "在吗？", session_type="group",
                        mentioned=True, message_id="qq-42"),
    ))

    assert result["reply_to_message_id"] == "qq-42"
    incoming = db.list_rows("messages", direction="in")[0]
    assert json.loads(incoming["meta_json"])["platform_msg_id"] == "qq-42"


def test_text_failover_and_recovery(config, db, monkeypatch):
    from core import llm as llm_mod
    monkeypatch.setattr(llm_mod, "_HTTP_402_COOLDOWN_SEC", 0.0)
    llm_mod._HTTP_402_COOLDOWNS.clear()
    config.save_config({"opendesign": {"route_providers": {"chat": [], "vision": [], "sticker_vision": [], "background": []}}})
    monkeypatch.setenv("WHU_DI_API_KEY", "campus")
    monkeypatch.setenv("INTERN_AI_DISCOVERY_API_KEY", "intern")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official")
    monkeypatch.setenv("OPENDESIGN_API_KEY", "vision")
    config.reload()
    attempts = []
    failures = iter([402, 403, 404, None, 403])
    backup_status = iter([200, 403, 403, 403])

    def reply(request):
        attempts.append((request.url.host, request.headers["Authorization"]))
        if request.url.host == "di.whu.edu.cn":
            assert request.url.path == "/api/v3/chat/completions"
            assert json.loads(request.content)["model"] == "deepseek-v4.1-flash-1017"
            failure = next(failures)
            if failure == "timeout":
                raise httpx.ConnectTimeout("offline")
            if failure:
                return httpx.Response(failure)
        if request.url.host == "discovery-api.intern-ai.org.cn":
            assert json.loads(request.content)["model"] == "deepseek-v4.1-flash-1017"
            status = next(backup_status)
            if status != 200:
                return httpx.Response(status)
        if request.url.host == "api.deepseek.com" and "image_url" in request.content.decode("utf-8"):
            return httpx.Response(403)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}],
                                         "usage": {"prompt_tokens": 2, "completion_tokens": 1}})

    async def run():
        async with OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(reply)) as llm:
            for route in ("chat", "background", "t2_chat", "chat"):
                assert await llm.complete([], route) == "OK"
            assert db.list_rows("budget_ledger", limit=1)[0]["credits_used"] == 0
            await llm.chat([], route="chat", images=["https://example.org/test.png"])

    asyncio.run(run())
    primary = ("di.whu.edu.cn", "Bearer campus")
    second = ("discovery-api.intern-ai.org.cn", "Bearer intern")
    third = ("api.deepseek.com", "Bearer official")
    assert attempts == [primary, second] + [primary, second, third] * 2 + [
        primary, primary, second, third, ("amr-link.open-design.ai", "Bearer vision"),
    ]


def test_route_providers_dispatch_chat_vision_and_background(config, db, monkeypatch):
    monkeypatch.setenv("WHU_DI_API_KEY", "campus")
    monkeypatch.setenv("INTERN_AI_DISCOVERY_API_KEY", "intern")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "official")
    config.reload()
    seen = []

    def reply(request):
        body = json.loads(request.content)
        seen.append((request.url.host, body["model"], body["max_tokens"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}],
                                         "usage": {"prompt_tokens": 2, "completion_tokens": 1}})

    async def run():
        async with OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(reply)) as llm:
            assert await llm.complete([{"role": "user", "content": "hi"}], "t2_chat") == "OK"
            assert await llm.chat([{"role": "user", "content": "看图"}], route="vision", images=["data:image/png;base64,AA=="]) == "OK"
            assert await llm.complete([{"role": "user", "content": "sum"}], "t1_eco") == "OK"

    asyncio.run(run())
    assert seen[0][0] == "api.deepseek.com" and seen[0][1] == "deepseek-flash"
    assert seen[1][0] == "discovery-api.intern-ai.org.cn" and seen[1][1] == "deepseek-v4.1-flash-1214"
    assert seen[2][0] == "discovery-api.intern-ai.org.cn" and seen[2][1] == "deepseek-v4.1-flash-1214"


def test_regular_friend_private_chat_uses_primary_model(config, db, monkeypatch):
    monkeypatch.setenv("OPENDESIGN_API_KEY", "test-key")
    config.reload()
    db.insert("relations", platform="qq", entity_id="friend", role="friend")
    models = []

    def reply(request):
        models.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "收到"}}]})

    async def scenario():
        budget = BudgetGovernor(config, db)
        async with OpenDesignClient(config, budget, transport=httpx.MockTransport(reply)) as llm:
            brain = Brain(config, db, llm, budget)
            return await brain.handle_incoming_message(IncomingMessage("qq", "friend", "friend", "在吗"))

    assert asyncio.run(scenario())["should_reply"]
    assert models == ["deepseek-v4.1-flash"]


def test_private_chinese_reminders_are_idempotent(config, db, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 4, 13, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("core.brain.datetime", FixedDatetime)
    config.save_config({"owner": {"qq_id": "12345"}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "记好了"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))

    async def scenario():
        for sender, request, content in [
            ("12345", "请每天晚上8点30分提醒我喝水", "喝水"),
            ("friend", "明天下午3点：记得叫我交作业", "交作业"),
        ]:
            for _ in range(2):
                result = await brain.handle_incoming_message(IncomingMessage("qq", sender, sender, request))
                assert result["should_reply"]
                assert content in llm.complete.await_args.args[0][0]["content"]
                assert "你刚帮对方记下了定时提醒" in llm.complete.await_args.args[0][0]["content"]

    asyncio.run(scenario())
    assert [(row["target_entity_id"], row["content"], row["cron_or_once"], row["next_run_at"])
            for row in db.query("SELECT * FROM reminders ORDER BY id")] == [
        ("12345", "喝水", "30 20 * * *", "2026-12-05T12:30:00+00:00"),
        ("friend", "交作业", "once", "2026-12-05T07:00:00+00:00"),
    ]
    assert db.list_rows("owner_tasks") == []


def test_accounts_status_and_qr(config, db):
    from core.accounts import AccountManager

    codes = iter((86101, 86090, 86038, 0))
    requests = []

    def respond(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/models"):
            assert request.headers["authorization"] == "Bearer very-secret-key"
            return httpx.Response(200, json={"data": [{"id": "model"}]})
        if path.endswith("/generate"):
            return httpx.Response(200, json={"code": 0, "data": {
                "url": "https://example.com/qr", "qrcode_key": "qr-key",
            }})
        if path.endswith("/poll"):
            assert request.url.params["qrcode_key"] == "qr-key"
            code = next(codes)
            headers = [("set-cookie", "SESSDATA=qr-secret; Domain=bilibili.com; Secure"),
                       ("set-cookie", "DedeUserID=109876543; Domain=bilibili.com")] if code == 0 else []
            return httpx.Response(200, headers=headers, json={"code": 0, "data": {"code": code}})
        if path.endswith("/nav"):
            assert "SESSDATA=qr-secret" in request.headers["cookie"]
            return httpx.Response(200, json={"code": 0, "data": {
                "isLogin": True, "uname": "测试昵称", "mid": 109876543,
            }})
        if request.url.host == "tieba.baidu.com":
            return httpx.Response(403)
        if request.url.host == "api.xiaoheihe.cn" and path == "/account/restore_login":
            assert request.headers["cookie"] == "session=heybox-secret"
            return httpx.Response(200, json={"result": {}})
        raise AssertionError(request.url)

    config.save_config({"platforms": {"tieba": {"health_url": "https://tieba.baidu.com/"}, "qq": {"health_url": ""}}})
    manager = AccountManager(config, db, transport=httpx.MockTransport(respond))
    manager.save_credentials("opendesign", {"api_key": "very-secret-key"})
    manager.save_credentials("qq", {"owner_qq": "123456789", "webui_url": "http://127.0.0.1:9000"})
    manager.save_credentials("xiaoheihe", {"cookie": "session=heybox-secret"})
    manager.save_credentials("tieba", {"cookie": "BDUSS=tieba-secret"})
    assert config.api_key == "very-secret-key"
    assert config.settings.owner.qq_id == "123456789"
    assert not manager.get_all_status()["qq"]["logged_in"]
    manager.record_qq_heartbeat({"online": True, "ignored_secret": "heartbeat-secret"})

    async def scenario():
        started = await manager.start_bilibili_qr()
        assert started == {"ok": True, "url": "https://example.com/qr", "qrcode_key": "qr-key"}
        for expected in ("waiting", "scanned", "expired", "confirmed"):
            result = await manager.poll_bilibili_qr(started["qrcode_key"])
            assert result["status"] == expected
        assert result["logged_in"]
        statuses = await manager.check_all()
        assert statuses["opendesign"]["online"] and statuses["opendesign"]["model_count"] == 1
        assert statuses["qq"]["logged_in"] and statuses["qq"]["webui_url"].endswith(":9000")
        assert statuses["bilibili"]["logged_in"] and "测试昵称" in statuses["bilibili"]["account_label"]
        assert statuses["tieba"]["risk_alert"] and statuses["tieba"]["circuit_breaker_tripped"]
        assert statuses["xiaoheihe"]["configured"] and not statuses["xiaoheihe"]["logged_in"]
        count = len(requests)
        await manager.check_platform("tieba")
        assert len(requests) == count
        manager.save_credentials("tieba", {"clear_circuit_breaker": True})
        assert not manager.get_all_status()["tieba"]["circuit_breaker_tripped"]
        public = json.dumps(statuses) + json.dumps(result)
        for secret in ("very-secret-key", "123456789", "109876543", "qr-secret",
                       "heybox-secret", "tieba-secret", "heartbeat-secret"):
            assert secret not in public

    asyncio.run(scenario())
    assert "SESSDATA=qr-secret" in AccountManager(config, db).get_cookie_header("bilibili")


@pytest.mark.parametrize(("hour", "expected"), [(8, False), (10, True), (12, False)])
def test_reconnect_only_queues_current_morning_reminder(config, db, hour, expected):
    from core.config import resolve_timezone
    from core.life_loop import LifeLoop

    tz = resolve_timezone("Asia/Shanghai")
    now = datetime(2026, 12, 6, hour, tzinfo=tz)
    reminder = db.insert("reminders", platform="qq", target_entity_id="123", session_type="private",
                         content="早上好，新的一天又开始了", cron_or_once="0 9 * * *",
                         next_run_at=datetime(2026, 12, 5, 9, tzinfo=tz))
    life = LifeLoop(config, db, BudgetGovernor(config, db))
    life._queue_due(now, awake=True)
    queued = db.list_rows("outbox")
    assert [r["reason"] for r in queued] == (["greeting_reminder_morning"] if expected else [])
    saved = db.get("reminders", reminder)
    assert datetime.fromisoformat(saved["next_run_at"]) > now
    assert bool(saved["last_sent_at"]) == expected


def test_life_loop_due_items_and_sse(config, db):
    from core.life_loop import LifeLoop

    config.save_config({"life_loop": {"timezone": "UTC", "wake_window": ["08:00", "08:00"],
                                      "sleep_window": ["23:00", "23:00"],
                                      "greetings": {"enabled": False}}})
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    reminder = db.insert("reminders", platform="qq", target_entity_id="123", content="交作业",
                         next_run_at=now - timedelta(minutes=1), cron_or_once="once")
    followup = db.insert("followups", platform="qq", target_entity_id="123",
                         topic="面试", due_after=now - timedelta(hours=1))
    db.insert("followups", platform="qq", target_entity_id="123",
              topic="未来", due_after=now + timedelta(days=1))
    browse = AsyncMock()
    life = LifeLoop(config, db, BudgetGovernor(config, db), browse_callback=browse, clock=lambda: now)

    async def scenario():
        async with life.subscribe() as first, life.subscribe() as second:
            await life.tick_once()
            await life.tick_once()
            life.publish_event({"event_type": "test"})
            events = []
            for queue in (first, second):
                events.append([queue.get_nowait() for _ in range(queue.qsize())])
            assert events[0] == events[1]
            assert {event["event_type"] for event in events[0]} >= {"reminder", "followup", "test"}

    asyncio.run(scenario())
    outbox = db.list_rows("outbox")
    assert len(outbox) == 2
    assert {row["reason"] for row in outbox} == {"reminder", "followup"}
    assert any("面试" in row["bubbles_json"] for row in outbox)
    assert db.get("reminders", reminder)["enabled"] == 0
    assert db.get("followups", followup)["status"] == "completed"
    assert db.get_state("interest_slots")
    browse.assert_awaited_once()


def test_life_loop_reflects_once_without_public_candidates(config, db):
    from core.life_loop import LifeLoop

    now = datetime(2026, 1, 2, 15, 15, tzinfo=UTC)
    db.insert("episodes", source="bilibili", title="独立游戏杂谈", summary="聊了几个试玩版",
              tags=["独立游戏"], created_at=timestamp(now - timedelta(hours=1)))
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = json.dumps({
        "owner_understanding": "今天没有新的主人消息", "daily_life": "今天看了试玩版", "candidates": [{"kind": "interest", "content": "独立游戏"}],
    })
    life = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm, clock=lambda: now)

    async def scenario():
        await life._reflect(now)
        await life._reflect(now)

    asyncio.run(scenario())
    diary, = db.list_rows("episodes", source="diary")
    assert diary["summary"] == "对主人的理解：今天没有新的主人消息\n我的日常：今天看了试玩版"
    assert db.list_rows("evolution_pool") == []
    llm.complete.assert_awaited_once()



def test_v21_routes_and_images(config, db, monkeypatch):
    monkeypatch.setenv("OPENDESIGN_API_KEY", "test-key")
    config.reload()
    config.save_config({"owner": {"qq_id": "owner"}, "budget": {"enforce_limits": True},
                        "opendesign": {"models": {
                            "background": {"id": "deepseek-v4.1-flash-eco"},
                            "t1_eco": {"id": "deepseek-v4.1-flash-eco"},
                        }}})
    budget = BudgetGovernor(config, db)
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"tags":["cat"],"emotion":"happy","description":"Cat"}',
        }}]})

    image = "https://example.com/cat.png"
    messages = [{"role": "user", "content": "Look"}, {"role": "assistant", "content": "OK"}]

    async def scenario():
        async with OpenDesignClient(config, budget, transport=httpx.MockTransport(reply)) as llm:
            assert (await llm.describe_sticker(image))["tags"] == ["cat"]
            await llm.chat(messages, route="chat", images=[image])
            await llm.chat(messages, route="vision")
            await llm.chat(messages)
            await llm.chat(messages, images=[image])
            brain = Brain(config, db, llm, budget)
            assert (await brain.handle_incoming_message(
                IncomingMessage("qq", "owner", "owner", "", images=[image]),
            ))["should_reply"]
            db.insert("budget_ledger", credits_used=config.settings.budget.daily_hard_limit_credits)
            await llm.chat(messages, route="chat", is_owner_private=True)

    asyncio.run(scenario())
    assert [request["model"] for request in requests] == [
        "glm-5.3-flash", "deepseek-v4.1-flash", "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-eco", "deepseek-v4.1-flash",
        "deepseek-v4.1-flash", "deepseek-v4.1-flash", "deepseek-v4.1-flash-eco",
    ]
    assert requests[1]["messages"][0]["role"] == "system"
    assert requests[1]["messages"][1:] == [
        {"role": "user", "content": [
            {"type": "text", "text": "Look"},
            {"type": "image_url", "image_url": {"url": image}},
        ]},
        messages[1],
    ]
    assert messages[0]["content"] == "Look"
    assert requests[5]["messages"][-1]["content"][-1]["image_url"]["url"] == image
    assert requests[6]["messages"][-1]["content"][-1]["image_url"]["url"] == image


def test_v21_storage(db):
    now = datetime(2026, 1, 2, 12, tzinfo=UTC)
    draft = db.add_draft("bilibili", "draft")
    assert db.list_drafts("pending", "bilibili") == [db.get_draft(draft)]
    assert db.update_draft(draft, status="published", result={"ok": True}, published_at=now)
    assert json.loads(db.get_draft(draft)["result_json"]) == {"ok": True}
    assert not db.list_drafts(status="pending")
    routine = db.add_daily_routine("Reading", "Summarize today's notes")
    assert db.list_daily_routines(enabled_only=True)[0]["schedule_time"] == "09:00"
    assert db.update_daily_routine(routine, enabled=False)
    assert not db.list_daily_routines(enabled_only=True)
    assert db.mark_daily_routine_ran(routine, "2026-01-02")
    assert db.list_daily_routines()[0]["last_run_date"] == "2026-01-02"
    assert db.delete_daily_routine(routine)
    db.insert("episodes", source="diary", title="New", created_at=now)
    db.insert("episodes", source="chat", title="Chat", created_at=now)
    db.insert("episodes", source="diary", title="Old", created_at=now - timedelta(days=1))
    assert [row["title"] for row in db.list_diaries()] == ["New", "Old"]
    db.insert("messages", direction="out", platform="qq", session_id="a", content="reply", created_at=now)
    db.insert("messages", direction="in", platform="qq", session_id="a", created_at=now)
    db.insert("outbox", platform="qq", target_id="b", bubbles_json=["one", "two"],
              reason="greeting", created_at=now + timedelta(seconds=1))
    assert [(row["kind"], row["target"], row["content"]) for row in db.list_sent_history()] == [
        ("outbox", "b", "one\ntwo"), ("message", "a", "reply"),
    ]


def test_daily_greetings_and_routine_across_restarts(config, db):
    from core.life_loop import LifeLoop
    from core.greetings import BEIJING

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {
        "timezone": "UTC", "proactive_friend_enabled": False,
        "greetings": {"enabled": True, "sample_friend_count": 1, "min_friend_affinity": 0.5},
    }})
    now = datetime(2026, 1, 2, 10, tzinfo=BEIJING)
    for friend, affinity in (("friend-a", 0.8), ("friend-b", 0.6), ("low", 0.4)):
        db.insert("relations", entity_id=friend, role="friend", platform="qq", affinity=affinity)
    for sender, session, kind in (("active", "active", "private"), ("group-member", "room", "group")):
        db.insert("messages", direction="in", platform="qq", sender_id=sender, session_id=session,
                  meta_json={"session_type": kind}, created_at=now - timedelta(hours=1))
    routine = db.add_daily_routine("Reading", "Summarize my reading")
    llm = AsyncMock(spec=OpenDesignClient)
    async def generated_reply(*args, **kwargs):
        return {"greeting_morning": "早呀，昨晚说的面试今天加油", "greeting_night": "今天辛苦啦，晚安"}.get(
            kwargs.get("task_type"), "Finished the first chapter.")

    llm.chat.side_effect = generated_reply

    async def tick(at):
        with Database(db.path) as reopened:
            loop = LifeLoop(config, reopened, BudgetGovernor(config, reopened), llm=llm, clock=lambda: at)
            await loop.tick_once()

    async def scenario():
        await tick(now)
        await tick(now)
        await tick(now.replace(hour=23, minute=45))
        await tick(now.replace(hour=23, minute=45))
        await tick(now.replace(day=3, hour=23, minute=45))

    asyncio.run(scenario())
    greetings = db.query("SELECT * FROM outbox WHERE reason LIKE 'greeting_%' ORDER BY id")
    assert [row["reason"] for row in greetings] == ["greeting_morning"] * 3 + ["greeting_night"] * 6
    targets = {row["target_id"] for row in greetings[:3]}
    assert targets == {row["target_id"] for row in greetings[3:6]}
    assert {"owner", "active"} < targets <= {"owner", "active", "friend-a", "friend-b"}
    assert {key for key in db.get_state("greeting_sent_log") if not key.endswith(":targets")} == {
        "2026-01-02:morning", "2026-01-02:night", "2026-01-03:night",
    }
    assert db.get("daily_routines", routine)["last_run_date"] == "2026-01-03"
    assert len(db.list_rows("episodes", source="daily_routine")) == 2
    assert len(db.list_rows("activity_feed", event_type="daily_routine")) == 2
    assert len(db.list_rows("outbox", reason="daily_routine", target_id="owner")) == 2
    assert llm.chat.await_count == 11
    assert all(json.loads(row["bubbles_json"]) == [
        "早呀，昨晚说的面试今天加油" if row["reason"] == "greeting_morning" else "今天辛苦啦，晚安"
    ] for row in greetings)



def test_v21_config_round_trip(config):
    path = config.data_dir / "config.yaml"
    original = yaml.safe_load(path.read_text(encoding="utf-8"))
    settings = config.settings
    assert settings.opendesign.fallbacks["deepseek_official"].model == "deepseek-flash"
    assert settings.life_loop.greetings.morning_window[0].isoformat() == "07:30:00"
    assert settings.platforms["bilibili"].comment_cooldown_minutes == 90
    assert settings.platforms["qzone"].post_cooldown_minutes == 360
    assert settings.outbound_pacing.min_global_interval_sec == 10.0
    assert settings.extensions.github_search.api_url == "https://api.github.com"
    assert settings.supervisor.normal_memory_limit_mb == 2048
    config.save_config({"owner": {"qq_id": "owner"}})
    original["owner"]["qq_id"] = "owner"
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == original

def test_qq_heartbeat_survives_clock_skew(config, db, monkeypatch):
    from core import accounts

    now = datetime(2026, 1, 2, 10, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(accounts, "datetime", Clock)
    monkeypatch.setattr(accounts, "timestamp", lambda: timestamp(now))
    manager = accounts.AccountManager(config, db)
    assert not manager.record_qq_heartbeat({"bot_qq": "123"})["was_online"]
    now -= timedelta(seconds=5)
    assert accounts.AccountManager(config, db)._qq_recent()
    assert manager.record_qq_heartbeat({"bot_qq": "123"})["was_online"]
    now += timedelta(minutes=3)
    assert manager.record_qq_heartbeat({"bot_qq": "123"})["was_online"]
    manager.record_qq_heartbeat({"online": False})
    assert not manager._qq_recent()


def test_greetings_dedup_each_target_and_respect_custom_mornings(config, db):
    from core.life_loop import LifeLoop
    from core.greetings import BEIJING

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    now = datetime(2026, 1, 2, 11, tzinfo=BEIJING)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "早呀，今天面试顺利"
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    key = "2026-01-02:morning"
    db.set_state("greeting_sent_log", {key: timestamp(now)})
    for target, content, cron in (("word", "\u65e9\u5b89", "once"), ("cron", "check in", "0 5-10 * * *")):
        db.insert("relations", entity_id=target, platform="qq", role="close_friend", affinity=0.9)
        db.insert("reminders", target_entity_id=target, platform="qq", session_type="private",
                  content=content, cron_or_once=cron)
    db.insert("relations", entity_id="new", platform="qq", role="friend", affinity=0.8)
    assert asyncio.run(loop.run_daily_greetings(now)) == 1
    assert asyncio.run(loop.run_daily_greetings(now)) == 0
    assert db.get_state("greeting_sent_log")[key + ":targets"] == ["new", "owner"]
    assert [row["target_id"] for row in db.list_rows("outbox")] == ["new"]


def test_proactive_friend_daily_limit_spacing_and_cooldown(config, db):
    from core.life_loop import LifeLoop

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.side_effect = [
        "(\u6b6a\u5934)最近忙啥呢",
        "刚才看个帖子笑死了",
        "你那边降温没",
        "周末打算打游戏不",
    ]
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    for target, affinity in (("owner", 1), ("a", .9), ("b", .8), ("c", .7)):
        db.insert("relations", entity_id=target, platform="qq", role="friend", affinity=affinity)
    now = datetime(2026, 1, 2, 10, tzinfo=UTC)

    async def scenario():
        for delta in (timedelta(0), timedelta(minutes=119), timedelta(hours=2),
                      timedelta(hours=4), timedelta(days=1), timedelta(days=2), timedelta(days=3)):
            await loop.proactive_friend_chat(now + delta)

    asyncio.run(scenario())
    rows = db.query("SELECT * FROM outbox ORDER BY id")
    assert [row["target_id"] for row in rows] == ["a", "b", "c", "a"]
    assert [row["created_at"] for row in rows] == [
        timestamp(now + timedelta(hours=hours)) for hours in (0, 2, 24, 72)]
    assert all(row["reason"] == "proactive_friend" and "(" not in row["bubbles_json"] for row in rows)
    assert llm.chat.await_count == 4
    assert llm.chat.await_args.kwargs["route"] == "chat"


def test_proactive_chat_can_reach_recent_private_contacts_only(config, db):
    from core.life_loop import LifeLoop

    # Fixed daytime Beijing timestamp (14:00 CST = 06:00 UTC) so the test is deterministic.
    now = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "最近有啥好玩的游戏吗"
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    for target, kind in (("a", "group"), ("b", "private")):
        db.insert("relations", entity_id=target, platform="qq", role="friend", affinity=.45)
        db.insert("messages", platform="qq", sender_id=target, session_id=target, direction="in",
                  content="最近在玩新游戏", meta_json={"session_type": kind}, created_at=now - timedelta(hours=4))
    assert asyncio.run(loop.proactive_friend_chat(now))
    assert [row["target_id"] for row in db.list_rows("outbox")] == ["b"]


def test_reply_strips_speaker_prefix_and_provider_rejection(config, db, monkeypatch):
    from core.persona import sanitize_reply_bubbles

    bubbles, _ = sanitize_reply_bubbles("[大肥鱼]: [大肥鱼]: 这么硬\n[今天 09:10 大肥鱼]：行吧", config.settings.chat)
    assert bubbles == ["这么硬", "行吧"]

    monkeypatch.setenv("OPENDESIGN_API_KEY", "test-key")
    config.reload()

    def reply(request):
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "The request was rejected because it was considered high risk",
        }}]})

    async def scenario():
        async with OpenDesignClient(config, BudgetGovernor(config, db),
                                    transport=httpx.MockTransport(reply)) as llm:
            return await llm.chat([{"role": "user", "content": "hi"}], route="chat", fallback="")

    assert asyncio.run(scenario()) == ""


@pytest.mark.parametrize("response", ["", "[SKIP]"])
def test_skipped_generated_greeting_is_not_retried_in_same_slot(config, db, response):
    from core.life_loop import LifeLoop
    from core.greetings import BEIJING

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    now = datetime(2026, 1, 2, 10, tzinfo=BEIJING)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = response
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)

    async def scenario():
        assert await loop.run_daily_greetings(now) == 0
        assert await loop.run_daily_greetings(now) == 0
        restarted = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
        assert await restarted.run_daily_greetings(now) == 0

    asyncio.run(scenario())
    assert not db.list_rows("outbox")
    llm.chat.assert_awaited_once()


def test_concurrent_greeting_schedules_enqueue_once_without_inference_transaction(config, db):
    from core.life_loop import LifeLoop
    from core.greetings import BEIJING

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    now = datetime(2026, 1, 2, 10, tzinfo=BEIJING)

    async def generate(*args, **kwargs):
        assert not db._connection.in_transaction
        await asyncio.sleep(0)
        assert not db._connection.in_transaction
        return "早呀，今天面试顺利"

    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.side_effect = generate
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)

    async def scenario():
        return await asyncio.gather(*(loop.run_daily_greetings(now) for _ in range(3)))

    assert sum(asyncio.run(scenario())) == 1
    rows = db.list_rows("outbox")
    assert len(rows) == 1
    assert json.loads(rows[0]["bubbles_json"]) == ["早呀，今天面试顺利"]
    llm.chat.assert_awaited_once()


def test_daily_greeting_without_model_does_not_enqueue(config, db):
    from core.life_loop import LifeLoop

    config.save_config({"owner": {"qq_id": "owner"}, "life_loop": {"timezone": "UTC"}})
    loop = LifeLoop(config, db, BudgetGovernor(config, db))
    assert asyncio.run(loop.run_daily_greetings(datetime(2026, 1, 2, 10, tzinfo=UTC))) == 0
    assert not db.list_rows("outbox")


def test_diary_beijing_catchup_and_empty_fallback(config, db):
    from core.life_loop import LifeLoop
    now = datetime(2026, 1, 3, 2, tzinfo=UTC)  # Beijing morning
    loop = LifeLoop(config, db, BudgetGovernor(config, db), clock=lambda: now)
    asyncio.run(loop.run_reflection(now, scheduled=True))
    asyncio.run(loop.run_reflection(now, scheduled=True))
    diary, = db.list_diaries()
    assert diary["title"] == "2026-01-02 日记"
    assert "没有记录到主人" in diary["summary"]
    assert diary["summary"].index("对主人的理解") < diary["summary"].index("我的日常")
    assert db.list_rows("evolution_pool") == []


def test_diary_uses_owner_group_media_and_failure_fallback(config, db):
    from core.life_loop import LifeLoop
    config.save_config({"owner": {"qq_id": "owner"}})
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    for sender, session, content, media in [
        ("owner", "private", "明天要考试", ["笔记照片"]),
        ("friend", "group", "讨论独立游戏", []),
        ("friend", "private", "别人的秘密", []),
    ]:
        db.insert("messages", platform="qq", sender_id=sender, direction="in", content=content,
                  meta_json={"session_type": session, "media_descriptions": media},
                  created_at=now - timedelta(hours=1))
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.side_effect = RuntimeError("model down")
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    other = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    async def scenario():
        await asyncio.gather(loop._reflect(now), other._reflect(now))
    asyncio.run(scenario())
    diary, = db.list_diaries()
    assert all(text in diary["summary"] for text in ("明天要考试", "笔记照片", "讨论独立游戏"))
    assert "别人的秘密" not in diary["summary"]
    assert "别人的秘密" not in str(llm.complete.await_args)
    llm.complete.assert_awaited_once()
    assert db.list_rows("evolution_pool") == []


def test_diary_expired_claim_and_budget_fallback(config, db):
    from core.life_loop import LifeLoop
    config.save_config({"budget": {"enforce_limits": True}})
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    db.insert("budget_ledger", credits_used=config.settings.budget.daily_hard_limit_credits)
    budget = BudgetGovernor(config, db)
    assert not budget.allow_background
    llm = AsyncMock(spec=OpenDesignClient)
    loop = LifeLoop(config, db, budget, llm=llm)
    db.set_state("diary_claim:2026-01-02", {"token": "old", "at": timestamp(now - timedelta(minutes=11))})
    asyncio.run(loop._reflect(now))
    assert len(db.list_diaries()) == 1
    llm.complete.assert_not_awaited()
    assert db.get_state("diary_claim:2026-01-02") is None


def test_diary_separates_busy_groups_and_known_private_history(config, db):
    from core.life_loop import LifeLoop
    config.save_config({"owner": {"qq_id": "owner"}})
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    when = now - timedelta(hours=1)
    for session, meta, text in [
        ("owner", {}, "兼容旧私聊"),
        ("room", {}, "未知会话不要当私聊"),
        ("room", {"session_type": "group"}, "主人在群里"),
    ]:
        db.insert("messages", platform="qq", direction="in", sender_id="owner", session_id=session,
                  meta_json=meta, content=text, created_at=when)
    for index in range(320):
        db.insert("messages", platform="qq", direction="in", sender_id="friend", session_id="room",
                  meta_json={"session_type": "group"}, content=f"群话题{index}" + "长" * 1000, created_at=when)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.side_effect = RuntimeError("offline")
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    asyncio.run(loop._reflect(now))
    sent = json.loads(llm.complete.await_args.args[0][1]["content"])
    assert sent["owner"] == ["兼容旧私聊"]
    assert len(sent["groups"]) == 20
    diary, = db.list_diaries()
    assert "兼容旧私聊" in diary["summary"]
    assert "我的日常" in diary["summary"] and len(diary["summary"]) < 2500
    assert db.get_state("diary_claim:2026-01-02") is None


def test_diary_silent_tick_local_only_and_empty_skips_model(config, db):
    from core.life_loop import LifeLoop
    config.save_config({"life_loop": {"nightly_reflection_hour": 22}})
    db.set_state("silent", True)
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    llm = AsyncMock(spec=OpenDesignClient)
    browse = AsyncMock()
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm,
                    clock=lambda: now, browse_callback=browse)
    asyncio.run(loop.tick_once())
    assert {row["title"] for row in db.list_diaries()} == {"2026-01-01 日记", "2026-01-02 日记"}
    llm.complete.assert_not_awaited()
    llm.chat.assert_not_awaited()
    browse.assert_not_awaited()
    assert db.list_rows("outbox") == []


@pytest.mark.parametrize("response", [
    {"summary": "只有一段"},
    {"owner_understanding": "有观察", "daily_life": " "},
    {"owner_understanding": 123, "daily_life": "有经历"},
])
def test_diary_requires_two_model_sections(config, db, response):
    from core.life_loop import LifeLoop
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    db.insert("episodes", source="bilibili", title="实际阅读", summary="真实内容",
              created_at=now - timedelta(hours=1))
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = json.dumps(response, ensure_ascii=False)
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    asyncio.run(loop._reflect(now))
    diary, = db.list_diaries()
    assert "对主人的理解：" in diary["summary"]
    assert "我的日常：" in diary["summary"]
    assert "真实内容" in diary["summary"]


def test_reflection_learns_reviewable_situational_expressions_without_private_material(config, db):
    from core.life_loop import LifeLoop
    config.save_config({"owner": {"qq_id": "owner"}})
    now = datetime(2026, 1, 2, 15, tzinfo=UTC)
    when = now - timedelta(hours=1)
    db.insert("messages", platform="qq", direction="in", sender_id="owner", session_id="owner",
              content="主人私聊秘密", meta_json={"session_type": "private"}, created_at=when)
    quiet = db.insert("messages", platform="qq", direction="in", sender_id="friend-a", session_id="quiet",
                      content="通关以后聊庆祝", meta_json={"session_type": "group"}, created_at=when)
    for index in range(30):
        db.insert("messages", platform="qq", direction="in", session_id="busy", sender_id="friend-b",
                  content=f"游戏比喻{index}", meta_json={"session_type": "group"}, created_at=when)
    for source, tags in [("qzone", []), ("legacy_private", []), ("bilibili", ["entity:qq:friend"])]:
        db.insert("episodes", source=source, title="私密内容", summary="不可学习", tags=tags, created_at=when)
    public = db.insert("episodes", source="tieba", title="公开游戏讨论", summary="顺着游戏比喻庆祝", created_at=when)
    candidate = {"kind": "expression", "content": "顺着游戏里的比喻接一句庆祝",
                 "situation": "朋友通关后分享喜悦", "avoid_when": "认真求助或情绪低落",
                 "source_refs": [f"message:{quiet}", f"episode:{public}"]}
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.side_effect = [
        json.dumps({"owner_understanding": "私聊观察", "daily_life": "聊了游戏"}),
        json.dumps({"candidates": [candidate, {**candidate, "source_refs": ["message:999999"]},
                                   {**candidate, "content": "friend-a的专用说法"}]}),
    ]
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    asyncio.run(loop._reflect(now))
    assert llm.complete.await_count == 2
    payload = json.loads(llm.complete.await_args.args[0][1]["content"])
    assert f"message:{quiet}" in {row['ref'] for row in payload['sources']}
    assert len(payload['sources']) == 6  # four busy-group messages, quiet group, public post
    assert "主人私聊秘密" not in str(payload) and "私密内容" not in str(payload)
    learned, = db.list_rows("evolution_pool")
    assert learned["status"] == "pending" and learned["kind"] == "expression"
    assert "适用：朋友通关" in learned["content"] and "避开：认真求助" in learned["content"]
    assert learned["source_ref"] == f"message:{quiet},episode:{public}"
    assert db.list_rows("outbox") == []
    llm.complete.side_effect = None
    llm.complete.return_value = json.dumps({"candidates": [candidate]})
    asyncio.run(loop._learn_expressions(now))
    assert len(db.list_rows("evolution_pool")) == 1
