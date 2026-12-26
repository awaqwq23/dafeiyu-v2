import asyncio
import json
from random import Random
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from core.db import Database
from sensors.base import BrowseItem, SensorResult
from sensors.manager import SensorManager
from sensors.publisher import DraftPublisher, extract_bilibili_oid, extract_cookie_value
from extensions.github_search import GitHubSearchExtension
from tools.import_wsl_keys import mask_secret, write_secrets


@pytest.fixture
def mock_http(monkeypatch):
    client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))

    return install


@pytest.mark.parametrize("code", [0, -352])
def test_bilibili_publish(mock_http, code):
    def respond(request):
        assert request.url.path == "/x/v2/reply/add"
        assert parse_qs(request.content.decode()) == {
            "type": ["1"], "oid": ["42"], "message": ["Nice!"], "csrf": ["token"],
        }
        return httpx.Response(200, json={"code": code})

    mock_http(respond)
    publisher = DraftPublisher()
    assert extract_cookie_value("other=x; bili_jct=token", "bili_jct") == "token"
    assert extract_bilibili_oid("https://www.bilibili.com/video/av42") == "42"

    async def check():
        result = await publisher.publish_draft("bilibili", "comment", "42", "Nice!", "bili_jct=token")
        assert result["ok"] == (code == 0)
        if code:
            assert publisher.guard.is_tripped("bilibili")
            assert (await publisher.publish_draft("bilibili", "comment", "42", "Nice!"))["risk_alert"]

    asyncio.run(check())


@pytest.mark.parametrize("platform,cookie", [("xiaoheihe", "session=ok"), ("tieba", "BDUSS=ok")])
def test_platform_missing_cookie_and_captcha(mock_http, platform, cookie):
    mock_http(lambda request: httpx.Response(200, json={"message": "captcha required"}))
    publisher = DraftPublisher()

    async def check():
        assert not (await publisher.publish_draft(platform, "comment", "42", "Nice!"))["ok"]
        result = await publisher.publish_draft(platform, "comment", "42", "Nice!", cookie)
        assert not result["ok"] and result["risk_alert"]
        assert publisher.guard.is_tripped(platform)

    asyncio.run(check())


def test_qzone_outbox():
    result = asyncio.run(DraftPublisher().publish_draft("qzone", "post", "", "hello"))
    assert result == {"ok": True, "queued_via": "outbox",
                      "payload": {"action": "qzone_post", "content": "hello"}}


def test_manager_draft_and_approval(mock_http, tmp_path):
    def respond(request):
        if request.url.path == "/x/web-interface/view":
            assert request.url.params["bvid"] == "BV1Test42"
            return httpx.Response(200, json={"code": 0, "data": {"aid": 42}})
        assert request.url.path == "/x/v2/reply/add"
        assert parse_qs(request.content.decode())["oid"] == ["42"]
        return httpx.Response(200, json={"code": 0})

    mock_http(respond)

    async def complete(*args, **kwargs):
        return "Based on this post."

    async def browse(*args, **kwargs):
        return SensorResult("bilibili", True, [
            BrowseItem("bilibili", "Game", "Review", "https://www.bilibili.com/video/BV1Test42"),
        ])

    with Database(tmp_path / "media.sqlite3") as db:
        manager = SensorManager(db, SimpleNamespace(complete=complete),
                                SimpleNamespace(get_cookie_header=lambda _: "bili_jct=token"),
                                {"platforms": {"bilibili": {"mode": "draft_only"}}})
        manager.sensors["bilibili"].browse = browse

        async def check():
            result = await manager.run_browse_session("bilibili")
            assert result.ok and result.draft_id
            assert db.get_draft(result.draft_id)["status"] == "pending"
            assert (await manager.publish_draft_by_id(result.draft_id))["ok"]
            assert db.get_draft(result.draft_id)["status"] == "published"
            assert not (await manager.publish_draft_by_id(result.draft_id))["ok"]

        asyncio.run(check())


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.now += delay


def test_publisher_paces_across_platforms(mock_http):
    from sensors.publisher import GlobalOutboundPacer

    clock = FakeClock()
    attempts = []

    def respond(request):
        attempts.append(clock())
        if request.url.host == "api.xiaoheihe.cn":
            assert parse_qs(request.content.decode()) == {
                "link_id": ["42"], "text": ["hello"], "is_cy": ["0"], "reply_id": ["-1"], "root_id": ["-1"],
            }
            return httpx.Response(200, json={"status": "ok", "result": {"comment": {"commentid": "123"}}})
        return httpx.Response(200, json={"code": 0})

    mock_http(respond)
    publisher = DraftPublisher(pacer=GlobalOutboundPacer(clock=clock, sleep=clock.sleep))

    async def check():
        results = await asyncio.gather(
            publisher.publish_draft("bilibili", "comment", "42", "hello", "bili_jct=token"),
            publisher.publish_draft("xiaoheihe", "comment", "42", "hello", "session=ok"),
        )
        assert all(result["ok"] for result in results)

    asyncio.run(check())
    assert 10 <= attempts[1] - attempts[0] <= 14


def test_astrbot_global_pacer():
    from bridges.astrbot_plugin.main import GlobalOutboundPacer

    clock = FakeClock()
    pacer = GlobalOutboundPacer(clock=clock, sleep=clock.sleep)
    attempts = []

    async def send():
        attempts.append(clock())

    async def check():
        await asyncio.gather(*(pacer.send(send) for _ in range(5)))

    asyncio.run(check())
    assert attempts[0] == 0
    assert all(10 <= later - earlier <= 14.000001 for earlier, later in zip(attempts, attempts[1:]))


def test_reply_bubble_gaps():
    from core.config import Config
    from core.persona import sanitize_reply_bubbles

    chat = Config().settings.chat
    bubbles, delays = sanitize_reply_bubbles("one\ntwo\nthree", chat, rng=Random(1))
    assert len(bubbles) == min(3, chat.max_bubbles_normal)
    assert chat.typing_delay_min_ms <= delays[0] <= chat.typing_delay_max_ms
    assert all(chat.min_bubble_gap_ms <= delay <= chat.max_bubble_gap_ms for delay in delays[1:])


def test_incoming_payload_media():
    from bridges.astrbot_plugin.main import build_incoming_payload, extract_media_from_event

    image = "https://example.test/photo.png"
    sticker = "data:image/png;base64,YQ=="
    video = {"url": "https://example.test/video.mp4", "cover_url": image, "path": "", "name": "clip.mp4"}
    event = SimpleNamespace(get_messages=lambda: [
        {"type": "image", "data": {"url": image}},
        {"type": "mface", "data": {"url": sticker}},
        {"type": "video", "data": video},
    ])
    payload = build_incoming_payload(
        session_id="1", sender_id="2", sender_name="friend", session_type="group",
        parts=[extract_media_from_event(event), {"text": "hello", "voices": 1}],
    )
    assert payload["content"] == "hello"
    assert payload["images"] == [image]
    assert payload["sticker_images"] == [sticker]
    assert payload["videos"] == [video]
    assert "[voice]" in payload["media_descriptions"]


def test_github_search(mock_http):
    def respond(request):
        assert request.url.path == "/search/repositories"
        assert request.url.params["q"] == "fish"
        return httpx.Response(200, json={"items": [{"full_name": "org/fish",
            "stargazers_count": 12, "description": "Example", "html_url": "https://github.com/org/fish"}]})

    mock_http(respond)
    assert asyncio.run(GitHubSearchExtension().search("fish")) == [
        {"name": "org/fish", "stars": 12, "description": "Example", "url": "https://github.com/org/fish"},
    ]


def test_secret_mask_and_atomic_write(tmp_path):
    key = "example-secret-kcts"
    assert mask_secret(key) == "...kcts"
    assert "tiny" not in mask_secret("tiny")
    path = write_secrets(tmp_path, {"opendesign": key}, dry_run=True)
    assert not path.exists()
    path = write_secrets(tmp_path, {"opendesign": key})
    write_secrets(tmp_path, {"opencode_go": "second-key"})
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "opendesign": {"api_key": key}, "opencode_go": {"api_key": "second-key"},
    }

