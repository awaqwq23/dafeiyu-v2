import json
import threading
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from core.accounts import AccountManager
from core.llm import OpenDesignClient

API = "/api/v1"
CONSOLE = API + "/console"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from core.app import create_app

    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.yaml").write_text('owner: {qq_id: "12345"}', encoding="utf-8")
    with TestClient(create_app(tmp_path, start_loop=False)) as client:
        yield client


def test_health_overview_and_token(client, tmp_path):
    (tmp_path / "supervisor_state.json").write_text('{"services":{"core":{}}}')
    health = client.get("/health").json()
    assert health.keys() == {
        "ok", "status", "qq_state", "life_state", "rss_mb", "budget_mode", "today_credits", "week_credits",
    }
    assert health["ok"] is True and health["budget_mode"] == "normal"
    route = CONSOLE + "/overview"
    overview = client.get(route).json()
    assert set(overview["routing"]) == {"sticker_vision", "chat", "vision", "background"}
    assert overview["routing"]["chat"]["id"] == "deepseek-v4.1-flash"
    assert overview["outbound_pacing"] == {"min_global_interval_sec": 10, "jitter_max_sec": 4}
    assert overview["memory_limit_mb"] == 2048
    assert overview["login_memory_override"] is False
    assert overview["supervisor"] == {"services": {"core": {}}}
    client.app.state.config.save_config({"server": {"auth_token": "test-token"}})
    assert client.get("/health").status_code == 200
    assert client.get(route).status_code == 401
    assert client.get(route, headers={"X-Dafeiyu-Token": "TEST-TOKEN"}).status_code == 401
    assert client.get(route, headers={"X-Dafeiyu-Token": "test-token"}).status_code == 200


def test_due_backup_finishes_before_bridge_requests(tmp_path, monkeypatch):
    from core.app import create_app
    from core.life_loop import LifeLoop

    monkeypatch.setattr(LifeLoop, "run", AsyncMock())
    monkeypatch.setattr(AccountManager, "check_all", AsyncMock())
    (tmp_path / "config.yaml").write_text("life_loop: {enabled: true}", encoding="utf-8")
    with TestClient(create_app(tmp_path)) as client:
        assert client.app.state.db.get_state("last_backup_at")
        assert client.get(API + "/outbox/pending", params={"platform": "qq"}).status_code == 200


def test_account_monitor_probes_without_a_console_request(tmp_path, monkeypatch):
    from core import app as app_module
    from core.life_loop import LifeLoop

    seen = threading.Event()
    passes = []

    async def check_all(self):
        passes.append(True)
        if len(passes) == 2:
            seen.set()

    monkeypatch.setattr(AccountManager, "check_all", check_all)
    monkeypatch.setattr(LifeLoop, "run", AsyncMock())
    monkeypatch.setattr(app_module, "ACCOUNT_CHECK_INTERVAL_SEC", 0.02, raising=False)
    with TestClient(app_module.create_app(tmp_path)):
        assert seen.wait(1)


def test_chat_and_heartbeat(client, monkeypatch):
    monkeypatch.setattr(OpenDesignClient, "complete", AsyncMock(return_value="Hello there"))
    response = client.post(API + "/chat/incoming", json={
        "platform": "qq", "session_id": "12345", "sender_id": "12345", "session_type": "private",
        "content": "Hello", "is_mentioned": True, "media_desc": ["image"],
    })
    assert response.status_code == 200
    reply = response.json()
    assert reply.keys() == {"should_reply", "bubbles", "delay_ms", "facet", "mode", "sticker_path", "reply_to_message_id"}
    assert reply["should_reply"] and reply["bubbles"] == ["Hello there"]
    hb = client.post(API + "/bridge/heartbeat", json={"online": True}).json()
    assert hb["ok"] is True and hb["catchup_triggered"] is True
    assert client.get(CONSOLE + "/accounts").json()["qq"]["online"] is True


def test_game_completion_notification_is_queued(client):
    response = client.post(API + "/console/notify", json={"content": "MAA 任务已完成"})
    assert response.status_code == 200
    item = client.app.state.db.get("outbox", response.json()["outbox_id"])
    assert item["platform"] == "qq"
    assert item["target_id"] == "12345"
    assert item["reason"] == "game_task_complete"


@pytest.mark.parametrize("ok, status", [(True, "sent"), (False, "failed")])
def test_outbox(client, ok, status):
    db = client.app.state.db
    item = db.insert("outbox", platform="qq", target_id="12345", bubbles_json=["hello"])
    db.insert("outbox", platform="other", bubbles_json=["other"])
    pending, = client.get(API + "/outbox/pending", params={"limit": 1}).json()["items"]
    assert pending["id"] == item and pending["bubbles"] == ["hello"]
    assert client.post(f"{API}/outbox/{item}/ack", json={"ok": ok}).status_code == 200
    assert db.get("outbox", item)["status"] == status
    assert client.get(API + "/outbox/pending").json() == {"items": []}


@pytest.mark.parametrize("sync_friends", [True, False])
def test_qq_dm_eligibility(client, sync_friends):
    from datetime import UTC, datetime

    db = client.app.state.db
    life = client.app.state.life_loop
    life.llm = AsyncMock(spec=OpenDesignClient)
    life.llm.chat.return_value = "早呀，今天面试顺利"
    client.app.state.config.save_config({"life_loop": {"greetings": {"enabled": True}}})
    now = datetime(2026, 12, 4, 2, tzinfo=UTC)
    db.set_state("greeting_schedule", {
        "date": "2026-12-04", "morning": "2026-12-04T01:00:00+00:00",
        "night": "2026-12-04T14:00:00+00:00",
    })
    for entity, role, affinity in (("12345", "owner", 1), ("111", "close_friend", 0.8),
                                   ("222", "close_friend", 0.99)):
        db.insert("relations", entity_id=entity, platform="qq", role=role,
                  affinity=affinity, profile_json={"note": "keep"})
    db.insert("messages", platform="qq", direction="in", sender_id="222", session_id="222",
              created_at=now)
    if sync_friends:
        response = client.post(API + "/bridge/friends", json={
            "platform": "qq", "bot_qq": "999", "friend_ids": [" 333 ", "111", "111", "invalid"],
        })
        assert response.json() == {"ok": True, "count": 2}
        state = db.get_state("qq_friend_ids")
        assert state["friend_ids"] == ["111", "333"]
        assert state["bot_qq"] == "999" and state["updated_at"]
        assert json.loads(db.get("relations", "12345")["profile_json"])["can_dm"] is True
    else:
        item = db.insert("outbox", platform="qq", target_id="222", session_type="private",
                         bubbles_json=["hello"])
        error = "NERONET_SEND_REJECTED: result=16 发送失败，请先添加对方为好友"
        assert client.post(f"{API}/outbox/{item}/ack", json={"ok": False, "error": error}).status_code == 200
        assert db.get("outbox", item)["status"] == "failed"
        assert db.list_rows("activity_feed", event_type="outbox_error")[0]["detail"] == error

    assert json.loads(db.get("relations", "222")["profile_json"]) == {"note": "keep", "can_dm": False}
    assert client.portal.call(life.run_daily_greetings, now) == 2
    assert {row["target_id"] for row in db.list_rows("outbox", reason="greeting_morning")} == {"111", "12345"}
    assert client.portal.call(life.proactive_friend_chat, now) is True
    assert [row["target_id"] for row in db.list_rows("outbox", reason="proactive_friend")] == ["111"]


def test_accounts_credentials_and_qr(client, monkeypatch):
    def respond(request):
        if request.url.path.endswith("/generate"):
            return httpx.Response(200, json={"code": 0, "data": {
                "url": "https://www.bilibili.com/qr", "qrcode_key": "qr-test",
            }})
        if request.url.path.endswith("/poll") and request.url.params["qrcode_key"] == "qr-test":
            return httpx.Response(200, json={"code": 0, "data": {"code": 86101}})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        raise AssertionError(request.url)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(AccountManager, "_client", lambda *args, **kwargs: httpx.AsyncClient(transport=transport))
    base = CONSOLE + "/accounts"
    assert set(client.get(base).json()) == {"qq", "bilibili", "xiaoheihe", "tieba", "opendesign"}
    secret = "private-test-api-key"
    saved = client.post(base + "/opendesign/credentials", json={"api_key": secret})
    assert saved.json()["configured"] is True and secret not in saved.text
    assert client.post(base + "/bilibili/qr/start").json()["qrcode_key"] == "qr-test"
    poll = client.get(base + "/bilibili/qr/poll", params={"qrcode_key": "qr-test"})
    assert poll.json()["ok"] is True and poll.json()["status"] != "confirmed"


def test_evolution_review(client):
    item = client.app.state.db.insert("evolution_pool", kind="interest", content="Music")
    base = CONSOLE + "/evolution"
    assert client.get(base).json()["items"][0]["id"] == item
    assert client.post(f"{base}/{item}/review", json={"status": "approved"}).status_code == 200
    assert client.get(base).json() == {"items": []}
    assert client.get(base, params={"status": "approved"}).json()["items"][0]["id"] == item


def test_reminder_crud(client):
    base = CONSOLE + "/reminders"
    response = client.post(base, json={
        "target_entity_id": "12345", "content": "Water the plants", "next_run_at": "2030-01-02T08:00:00Z",
    })
    assert response.status_code == 200
    reminder, = client.get(base).json()["items"]
    assert reminder["content"] == "Water the plants"
    assert client.delete(f"{base}/{reminder['id']}").status_code == 200
    assert client.get(base).json() == {"items": []}


def test_platform_and_supervisor(client, tmp_path):
    db = client.app.state.db
    db.set_state("platform_circuit_breakers", {"bilibili": {"tripped": True}})
    response = client.post(CONSOLE + "/platform/bilibili", json={
        "mode": "off", "clear_circuit_breaker": True,
    })
    assert response.status_code == 200 and db.get_state("platform_circuit_breakers") == {}
    assert client.app.state.config.reload().settings.platforms["bilibili"].mode == "off"
    response = client.post(CONSOLE + "/supervisor/restart/neronet")
    assert response.json() == {"ok": True, "queued": True}
    command = json.loads((tmp_path / "supervisor_cmd.json").read_text(encoding="utf-8"))
    assert command["action"] == "restart_service" and command["service"] == "neronet"
    assert command["requested_at"]


def test_docker_ignores_native_supervisor_snapshot(client, tmp_path, monkeypatch):
    monkeypatch.setenv("DAFEIYU_DOCKER_COMPOSE", "1")
    (tmp_path / "supervisor_state.json").write_text(
        '{"root_pid":123,"services":{"core":{"status":"running"}}}', encoding="utf-8"
    )
    overview = client.get(CONSOLE + "/overview").json()
    assert overview["supervisor"] == {"managed_by": "docker_compose"}
    assert overview["login_memory_override_supported"] is False
    accounts = client.get(CONSOLE + "/accounts").json()
    assert not any(info["desktop_login_supported"] for info in accounts.values())
    assert accounts["qq"]["login_url"] == "http://127.0.0.1:16080/vnc.html?autoconnect=1&resize=scale"
    assert accounts["qq"]["astrbot_url"] == "http://127.0.0.1:16185/"
    response = client.post(CONSOLE + "/supervisor/restart/neronet")
    assert response.status_code == 409
    assert not (tmp_path / "supervisor_cmd.json").exists()


def test_sent_history_uses_outbox_delivery_time(client):
    db = client.app.state.db
    for peer, delivered_at in (("100", "2026-12-04T15:04:10+00:00"), ("200", "2026-12-04T15:04:22+00:00")):
        db.insert("outbox", platform="qq", target_id=peer, session_type="private", bubbles_json=["晚安"],
                  reason="greeting_night", status="sent", created_at="2026-12-04T15:04:00+00:00",
                  sent_at=delivered_at)
    history = client.get(CONSOLE + "/sent").json()["items"]
    assert [row["target"] for row in history] == ["200", "100"]
    assert [row["sent_at"] for row in history] == ["2026-12-04T15:04:22+00:00", "2026-12-04T15:04:10+00:00"]
    assert len({row["created_at"] for row in history}) == 1



def test_diaries_and_sent(client, monkeypatch):
    db = client.app.state.db
    async def reflect(now):
        diary_id = db.insert("episodes", source="diary", title="Today", summary="Full diary", created_at=now)
        return db.get("episodes", diary_id)

    monkeypatch.setattr(client.app.state.life_loop, "_reflect", reflect)
    assert client.get(CONSOLE + "/diaries").json() == {"items": []}
    diary = client.post(CONSOLE + "/diaries/write").json()["diary"]
    assert diary["summary"] == "Full diary"
    assert client.get(CONSOLE + "/diaries?limit=1").json() == {"items": [diary]}
    db.insert("outbox", platform="qq", target_id="12345", session_type="private",
              bubbles_json=["Hello", "World"], status="sent")
    assert client.get(CONSOLE + "/sent?limit=1").json()["items"][0]["content"] == "Hello\nWorld"


def test_draft_approval_and_rejection(client, monkeypatch):
    from sensors.manager import SensorManager

    publish = AsyncMock(return_value={"ok": True, "receipt": "accepted"})
    monkeypatch.setattr(SensorManager, "publish_draft_by_id", publish)
    db = client.app.state.db
    first = db.add_draft("bilibili", "Original")
    second = db.add_draft("tieba", "Reject this")
    path = CONSOLE + "/drafts"
    assert [item["id"] for item in client.get(path + "?status=pending&platform=bilibili").json()["items"]] == [first]
    assert client.post(f"{path}/{first}/publish", json={"content": "Edited"}).json()["receipt"] == "accepted"
    publish.assert_awaited_once_with(first)
    assert db.get_draft(first)["content"] == "Edited"
    assert client.post(f"{path}/{second}/reject").json()["ok"]
    assert db.get_draft(second)["status"] == "rejected"
    assert client.post(f"{path}/{second}/publish").status_code == 409


def test_manual_browse_builds_a_single_draft_without_publishing(client, monkeypatch):
    from sensors.base import BrowseItem, SensorResult
    from sensors.bilibili import BilibiliSensor
    from sensors.publisher import DraftPublisher

    url = "https://www.bilibili.com/video/BV1Test42"
    item = BrowseItem("bilibili", "游戏开发日志", "记录做游戏的过程", url)
    monkeypatch.setattr(BilibiliSensor, "browse", AsyncMock(return_value=SensorResult("bilibili", True, [item])))
    monkeypatch.setattr(OpenDesignClient, "complete", AsyncMock(return_value="这个开发过程讲得很清楚。"))
    publish = AsyncMock()
    monkeypatch.setattr(DraftPublisher, "publish_draft", publish)
    client.app.state.config.save_config({"platforms": {"bilibili": {"mode": "auto", "min_action_interval_sec": 0}}})

    response = client.post(CONSOLE + "/browse/bilibili")
    assert response.status_code == 200 and response.json()["draft_id"]
    draft, = client.get(CONSOLE + "/drafts?status=pending").json()["items"]
    assert (draft["target_title"], draft["target_url"], draft["target_id"]) == (item.title, url, "BV1Test42")
    client.post(CONSOLE + "/browse/bilibili")
    assert len(client.get(CONSOLE + "/drafts?status=pending").json()["items"]) == 1
    publish.assert_not_awaited()


def test_manual_xiaoheihe_browse_starts_from_the_general_feed(client, monkeypatch):
    from sensors.base import SensorResult
    from sensors.xiaoheihe import XiaoheiheSensor

    browse = AsyncMock(return_value=SensorResult("xiaoheihe", True))
    monkeypatch.setattr(XiaoheiheSensor, "browse", browse)
    client.app.state.config.save_config({"platforms": {"xiaoheihe": {"mode": "draft_only", "keywords": ["narrow"]}}})
    assert client.post(CONSOLE + "/browse/xiaoheihe").json()["ok"]
    assert browse.await_args.args == ("",)


def test_qzone_draft_and_queue(client):
    client.app.state.config.save_config({"platforms": {"qzone": {"mode": "draft_only"}}})
    path = CONSOLE + "/drafts"
    payload = {"content": "QQ Space", "publish_now": True}
    draft = client.post(path + "/qzone", json=payload).json()
    assert not draft["queued"]
    assert client.post(f"{path}/{draft['id']}/publish").json()["queued"]
    assert client.post(f"{path}/{draft['id']}/publish").status_code == 409
    client.post(CONSOLE + "/platform/qzone", json={"mode": "auto"})
    assert client.post(path + "/qzone", json=payload).json()["queued"]
    outbox = client.get(API + "/outbox/pending?platform=qzone").json()["items"]
    assert [row["bubbles"] for row in outbox] == [["QQ Space"], ["QQ Space"]]


def test_qzone_claim_requires_shared_slot_and_readback_receipt(client):
    config = client.app.state.config
    config.save_config({"life_loop": {"social_write_interval_hours": 60},
                        "platforms": {"qzone": {"mode": "auto"}}})
    path = CONSOLE + "/drafts/qzone"
    first = client.post(path, json={"content": "only me", "publish_now": True, "ugc_right": 64}).json()
    second = client.post(path, json={"content": "later", "publish_now": True, "ugc_right": 4}).json()
    first_path = API + f"/outbox/{first['outbox_id']}"
    second_path = API + f"/outbox/{second['outbox_id']}"
    claimed = client.post(first_path + "/claim").json()
    assert claimed["ok"] and claimed["ugc_right"] == 64
    assert not client.post(first_path + "/claim").json()["ok"]
    assert not client.post(second_path + "/claim").json()["ok"]
    client.post(first_path + "/ack", json={"ok": True, "receipt_id": "13579"}).raise_for_status()
    db = client.app.state.db
    assert db.get_draft(first["id"])["status"] == "published"
    assert json.loads(db.get_draft(first["id"])["result_json"])["tid"] == "13579"
    assert db.get_draft(second["id"])["status"] == "queued"


def test_daily_routines(client):
    path = CONSOLE + "/routines"
    payload = {"name": "Daily task", "kind": "custom", "schedule_time": "08:30",
               "prompt": "Read", "target_platform": "qq"}
    assert client.post(path, json={**payload, "schedule_time": "25:00"}).status_code == 422
    item_id = client.post(path, json=payload).json()["id"]
    assert client.get(path).json()["items"][0]["name"] == payload["name"]
    assert client.post(f"{path}/{item_id}/toggle").json()["enabled"] is False
    assert client.post(f"{path}/{item_id}/toggle").json()["enabled"] is True
    assert client.delete(f"{path}/{item_id}").status_code == 200
    assert client.get(path).json() == {"items": []}
    assert client.delete(f"{path}/{item_id}").status_code == 404


def test_greetings_config_and_preview(client, tmp_path, monkeypatch):
    from core import app as app_module
    from core.greetings import BEIJING
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 23, tzinfo=BEIJING).astimezone(tz)
    monkeypatch.setattr(app_module, "datetime", Clock)
    path = CONSOLE + "/greetings"
    payload = {"enabled": False, "morning_window": ["08:15", "09:30"],
               "night_window": ["22:00", "23:00"], "sample_friend_count": 2}
    assert client.post(path + "/config", json=payload).status_code == 200
    assert client.get(CONSOLE + "/overview").json()["greetings"] == payload
    assert "08:15" in (tmp_path / "config.yaml").read_text(encoding="utf-8")
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = "今天那场比赛辛苦啦，晚安"
    client.app.state.life_loop.llm = llm
    assert client.post(path + "/test", json={"kind": "night"}).json()["queued"]
    assert client.get(API + "/outbox/pending").json()["items"][0]["bubbles"] == ["今天那场比赛辛苦啦，晚安"]
    assert llm.chat.await_args.kwargs["task_type"] == "greeting_night"
    assert client.get(API + "/outbox/pending").json()["items"][0]["reason"] == "greeting_test_night"


def test_qq_login_triggers_daily_catchup_once(client):
    client.post(CONSOLE + "/routines", json={
        "name": "每日热梗巡检", "kind": "custom", "schedule_time": "23:59",
        "prompt": "汇总今天最火的两个梗", "target_platform": "qq",
    })
    first = client.post(API + "/bridge/heartbeat", json={"online": True, "bot_qq": "849697616"})
    assert first.status_code == 200
    body = first.json()
    assert body["bot_qq"] == "849697616"
    assert body["catchup_triggered"] is True
    assert body["catchup"]["routines_ran"] == 1
    assert "849697616" in client.get(CONSOLE + "/accounts").json()["qq"]["account_label"]

    # Second heartbeat while still online must NOT re-trigger or double-run
    second = client.post(API + "/bridge/heartbeat", json={"online": True, "bot_qq": "849697616"}).json()
    assert second["catchup_triggered"] is False

    # Manual catchup on the same day must see last_run_date == today and run 0 duplicates
    manual = client.post(CONSOLE + "/routines/catchup").json()
    assert manual["routines_ran"] == 0


@pytest.mark.parametrize("response", ["", "[SKIP]"])
def test_greeting_preview_skips_empty_or_declined_generation(client, response, monkeypatch):
    from core import app as app_module
    from core.greetings import BEIJING
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 10, tzinfo=BEIJING).astimezone(tz)
    monkeypatch.setattr(app_module, "datetime", Clock)
    llm = AsyncMock(spec=OpenDesignClient)
    llm.chat.return_value = response
    client.app.state.life_loop.llm = llm
    result = client.post(CONSOLE + "/greetings/test", json={"kind": "morning"}).json()
    assert not result["queued"]
    assert not client.get(API + "/outbox/pending").json()["items"]
    llm.chat.assert_awaited_once()


def test_pending_expires_old_greetings_but_preserves_unrelated_messages(client, monkeypatch):
    from core import app as app_module
    from core.greetings import BEIJING
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 6, 10, tzinfo=BEIJING).astimezone(tz)
    monkeypatch.setattr(app_module, 'datetime', Clock)
    db = client.app.state.db
    stale = db.insert('outbox', platform='qq', target_id='12345', session_type='private',
                      bubbles_json=['old'], reason='greeting_morning',
                      created_at=datetime(2026, 12, 5, 10, tzinfo=BEIJING))
    fresh = db.insert('outbox', platform='qq', target_id='12345', session_type='private',
                      bubbles_json=['fresh'], reason='greeting_reminder_morning',
                      created_at=datetime(2026, 12, 6, 10, tzinfo=BEIJING))
    ordinary = db.insert('outbox', platform='qq', target_id='12345', session_type='private',
                         bubbles_json=['task'], reason='reminder',
                         created_at=datetime(2026, 12, 5, 10, tzinfo=BEIJING))
    items = client.get(API + '/outbox/pending').json()['items']
    assert [item['id'] for item in items] == [fresh, ordinary]
    assert datetime.fromisoformat(items[0]['expires_at']) == datetime(2026, 12, 6, 12, tzinfo=BEIJING)
    assert 'expires_at' not in items[1]
    assert db.get('outbox', stale)['status'] == 'expired'


@pytest.mark.parametrize('kind', ['morning', 'night'])
def test_manual_greeting_outside_window_does_not_generate_or_queue(client, monkeypatch, kind):
    from core import app as app_module
    from core.greetings import BEIJING
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 6, 15, tzinfo=BEIJING).astimezone(tz)
    monkeypatch.setattr(app_module, 'datetime', Clock)
    llm = AsyncMock(spec=OpenDesignClient)
    client.app.state.life_loop.llm = llm
    result = client.post(CONSOLE + '/greetings/test', json={'kind': kind}).json()
    assert result == {'ok': True, 'queued': False, 'preview': [], 'skipped': 'outside_greeting_window'}
    llm.chat.assert_not_awaited()
    assert not client.app.state.db.list_rows('outbox')
