import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from core.accounts import AccountManager
from core.config import Config
from core.db import Database, parse_tags
from core.llm import BudgetGovernor, OpenDesignClient
from supervisor import Supervisor


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("DAFEIYU_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENDESIGN_API_KEY", "offline-test")
    source = Path(__file__).resolve().parents[1] / "data"
    for name in ("config.yaml", "soul.yaml"):
        (tmp_path / name).write_bytes((source / name).read_bytes())
    config = Config(tmp_path)
    config.save_config({"budget": {"min_global_interval_sec": 0, "jitter_max_sec": 0}})
    return config


def test_media_routes_and_tags(config, tmp_path):
    from core.media import analyze_incoming_media, auto_tag_stickers, file_to_data_uri

    image = tmp_path / "sticker.png"
    image.write_bytes(b"fixture")
    cover = "https://example.com/cover.jpg"
    requests = []

    def reply(request):
        payload = json.loads(request.content)
        requests.append(payload)
        content = ('{"tags":["cat"],"emotion":"happy","description":"Cat"}'
                   if payload["model"] == "glm-5.3-flash" else "A cat runs")
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def scenario(db):
        async with OpenDesignClient(config, BudgetGovernor(config, db),
                                    transport=httpx.MockTransport(reply)) as llm:
            notes = await analyze_incoming_media(llm, [str(image)], [
                {"url": "https://example.com/video.mp4", "cover_url": cover},
                {"url": "https://example.com/other.mp4", "caption": "Offline clip"},
            ])
            assert notes["sticker_notes"][0]["description"] == "Cat"
            assert notes["video_notes"] == ["A cat runs", "other.mp4: Offline clip"]
            assert await auto_tag_stickers(db, llm) == {"tagged": 1, "skipped": 1, "errors": 0}

    with Database(tmp_path / "media.sqlite3") as db:
        sticker = db.insert("stickers", file_path=str(image), tags=["generic"])
        db.insert("stickers", file_path=str(image), tags=["dog"], emotion="calm")
        db.insert("stickers", file_path=str(image), enabled=0)
        asyncio.run(scenario(db))
        assert parse_tags(db.get("stickers", sticker)["tags"]) == ["cat"]
        assert db.get("stickers", sticker)["emotion"] == "happy"
    assert [request["model"] for request in requests] == [
        "glm-5.3-flash", "deepseek-v4.1-flash", "glm-5.3-flash",
    ]
    assert cover in json.dumps(requests[1])
    assert file_to_data_uri(image, max_bytes=1) is None


def test_autotag_finds_sticker_moved_with_data_directory(tmp_path):
    from core.media import auto_tag_stickers

    (tmp_path / "stickers").mkdir()
    (tmp_path / "stickers" / "wave.png").write_bytes(b"fixture")
    llm = SimpleNamespace(describe_sticker=AsyncMock(return_value={"tags": ["wave"]}))
    with Database(tmp_path / "media.sqlite3") as db:
        sticker = db.insert("stickers", file_path=r"D:\old\stickers\wave.png", tags=["generic"])
        assert asyncio.run(auto_tag_stickers(db, llm))["tagged"] == 1
        assert parse_tags(db.get("stickers", sticker)["tags"]) == ["wave"]


def test_xiaoheihe_distinguishes_login_from_reachability(config):
    def reply(request):
        assert request.url.host == "api.xiaoheihe.cn"
        assert request.url.path == "/account/restore_login"
        logged_in = request.headers.get("Cookie") == "account=test"
        profile = {"heybox_id": "812345", "nickname": "测试盒友"} if logged_in else {}
        return httpx.Response(200, json={"result": {"profile": profile}})

    accounts = AccountManager(config, transport=httpx.MockTransport(reply))
    for cookie in ("account=test", "account=expired"):
        accounts.save_credentials("xiaoheihe", {"cookie": cookie})
        status = asyncio.run(accounts.check_platform("xiaoheihe"))
        assert status["online"] is True
        assert status["logged_in"] == (cookie == "account=test")
        assert ("测试盒友" in status["account_label"]) == (cookie == "account=test")
    accounts.save_credentials("xiaoheihe", {"cookie": "account=test"})
    assert asyncio.run(accounts.check_platform("xiaoheihe"))["logged_in"]
    accounts._save_file(config.data_dir / "accounts" / "cookies.json", {"xiaoheihe": "account=replaced"})
    status = accounts.get_all_status()["xiaoheihe"]
    assert not status["logged_in"] and "测试盒友" not in status["account_label"]


def test_tieba_check_requires_a_logged_in_page(config):
    def reply(request):
        assert str(request.url) == "https://tieba.baidu.com/index.html"
        if request.headers.get("Cookie") == "BDUSS=filtered":
            return httpx.Response(403, text="百度安全验证")
        return httpx.Response(200, text='<div id="com_userbar"><span class="u_name">帐户</span></div>')

    accounts = AccountManager(config, transport=httpx.MockTransport(reply))
    accounts.save_credentials("tieba", {"cookie": "BDUSS=valid"})
    status = asyncio.run(accounts.check_platform("tieba"))
    assert status["logged_in"] is True and status["account_label"] == "帐户"
    accounts.save_credentials("tieba", {"cookie": "BDUSS=filtered"})
    status = asyncio.run(accounts.check_platform("tieba"))
    assert status["logged_in"] is False and status["circuit_breaker_tripped"] is True


def test_disconnect_transitions(config, tmp_path):
    with Database(tmp_path / "disconnect.sqlite3") as db:
        accounts = AccountManager(config, db)
        accounts._probe = AsyncMock(side_effect=[
            {"online": True}, {"error": "offline"}, {"error": "offline"},
            {"online": True}, {"error": "offline again"}, {"risk": "HTTP 429"},
        ])

        async def check():
            for _ in range(7):
                await accounts.check_platform("bilibili")

        asyncio.run(check())
        stats = accounts.get_disconnect_stats("bilibili")
        assert stats["count_24h"] == stats["count_7d"] == 3
        assert stats["frequent_warning"] is True
        assert stats["last_reason"] == "HTTP 429"
        assert stats["last_disconnect_at"]
        assert stats["auto_relogin_ready"] is False
        for _ in range(101):
            accounts.record_disconnect("bilibili", "offline")
        assert accounts.get_disconnect_stats("bilibili")["count_7d"] == 100


@pytest.mark.parametrize("fail", [False, True])
def test_login_window_restores_memory(config, monkeypatch, fail):
    accounts = AccountManager(config)
    supervisor = Supervisor(config.data_dir)
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.setenv("SESSIONNAME", "Console")
    expected = {
        "bilibili": "https://passport.bilibili.com/login",
        "xiaoheihe": "https://www.xiaoheihe.cn",
        "tieba": "https://passport.baidu.com/v2/?login&u=https%3A%2F%2Ftieba.baidu.com%2Findex.html",
        "qq": (config.settings.platforms["qq"].webui_url or "http://127.0.0.1:6185").split("?", 1)[0],
        "opendesign": "https://open-design.ai",
    }
    assert {key: status["login_url"] for key, status in accounts.get_all_status().items()} == expected
    accounts.save_credentials("qq", {"webui_url": "http://127.0.0.1:7000/ui"})
    assert accounts.get_all_status()["qq"]["login_url"] == "http://127.0.0.1:7000/ui"

    class BrowserError(Exception):
        pass

    def state():
        supervisor.write_state()
        return json.loads((config.data_dir / "supervisor_state.json").read_text())

    async def launch(*args, **kwargs):
        assert accounts.get_login_session_state()["active"] is True
        assert state()["memory_limit_mb"] is None
        if fail:
            raise BrowserError()
        pages = []

        async def goto(url, **kwargs):
            assert url == expected["opendesign"]
            pages.clear()

        pages.append(SimpleNamespace(goto=goto))
        return SimpleNamespace(pages=pages, close=AsyncMock())

    class Playwright:
        async def __aenter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

        async def __aexit__(self, *exc):
            pass

    playwright = ModuleType("playwright.async_api")
    playwright.Error = BrowserError
    playwright.async_playwright = Playwright
    monkeypatch.setitem(sys.modules, "playwright.async_api", playwright)
    assert asyncio.run(accounts.open_local_login_window("opendesign"))["ok"] is (not fail)
    assert accounts.get_login_session_state()["active"] is False
    assert state()["memory_limit_mb"] == 2048


def test_supervisor_memory_alert(config, monkeypatch, caplog):
    accounts = AccountManager(config)
    config.save_config({"supervisor": {"normal_memory_limit_mb": 1024}})
    supervisor = Supervisor(config.data_dir)
    monkeypatch.setattr(supervisor.services["core"], "snapshot", lambda now: {"rss_mb": 2200})

    def state():
        supervisor.write_state()
        return json.loads((config.data_dir / "supervisor_state.json").read_text())

    assert state()["memory_alert"] is True
    assert state()["memory_alert"] is True
    assert len(caplog.records) == 1
    assert accounts.begin_login_session("qq")["memory_override"] is True
    current = state()
    assert current["login_memory_override"] is True
    assert current["total_rss_mb"] == 2200
    assert current["memory_alert"] is False
    assert accounts.end_login_session()["memory_override"] is False
    current = state()
    assert current["memory_limit_mb"] == 1024
    assert current["memory_alert"] is True
    assert len(caplog.records) == 2
