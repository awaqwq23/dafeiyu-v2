# Offline sensor tests.
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from sensors.base import RiskControlGuard, detect_risk_signals
from sensors.bilibili import BilibiliSensor
from sensors.manager import SensorManager
from sensors.tieba import TiebaSensor
from sensors.web_reader import WebReader
from sensors.xiaoheihe import XiaoheiheSensor


@pytest.fixture
def mock_http(monkeypatch):
    client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))

    return install


@pytest.mark.parametrize("mode, output", [
    ("off", "deny"), ("read_only", "deny"), ("draft_only", "draft"), ("auto", "allow"),
])
def test_platform_modes(mode, output):
    guard = RiskControlGuard({"bilibili": {"mode": mode}})
    assert guard.can_write("bilibili") == output
    assert guard.can_browse("bilibili") == (mode != "off")


def test_interval_and_circuit_breaker(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("sensors.base.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("sensors.base.random.uniform", lambda low, high: high)
    guard = RiskControlGuard({"bilibili": {"mode": "auto", "min_action_interval_sec": 20}})
    assert guard.start_browse("bilibili")
    assert not guard.can_browse("bilibili")
    guard.finish_browse("bilibili")
    clock[0] += 24
    assert not guard.can_browse("bilibili")
    clock[0] += 1
    assert guard.can_browse("bilibili")
    guard.trip("bilibili", "需要主人处理")
    assert guard.is_tripped("bilibili")
    assert guard.get_state()["bilibili"]["reason"] == "需要主人处理"
    assert guard.can_write("bilibili") == "deny"
    guard.clear("bilibili")
    assert not guard.is_tripped("bilibili")


@pytest.mark.parametrize("code, body", [
    (403, ""), (412, ""), (429, ""), (200, "请输入验证码"), (200, "请先登录"),
])
def test_risk_signals(code, body):
    alert = detect_risk_signals(code, body, "https://tieba.baidu.com/f")
    assert alert.platform == "tieba" and alert.needs_owner_action
    assert detect_risk_signals(200, "正常文章") is None


def bilibili_payload():
    return {"code": 0, "data": {"list": [{
        "bvid": "BV1234", "title": "<em>独立游戏</em>随聊",
        "owner": {"name": "阿鱼"}, "rcmd_reason": {"content": "试玩心得"},
        "stat": {"view": 123, "like": 8},
    }]}}


def test_bilibili_popular(mock_http):
    def respond(request):
        assert str(request.url) == "https://api.bilibili.com/x/web-interface/popular?ps=10&pn=1"
        return httpx.Response(200, json=bilibili_payload())

    mock_http(respond)
    [item] = asyncio.run(BilibiliSensor().browse()).items
    assert (item.title, item.author, item.summary) == ("独立游戏随聊", "阿鱼", "试玩心得")
    assert item.url == "https://www.bilibili.com/video/BV1234"
    assert item.stats == {"view": 123, "like": 8}


def test_bilibili_keyword_search(mock_http):
    def respond(request):
        assert request.url.params["keyword"] == "游戏"
        return httpx.Response(200, json={"code": 0, "data": {"result": [{
            "bvid": "BV5678", "title": "游戏杂谈", "author": "UP", "play": 3,
        }]}})

    mock_http(respond)
    [item] = asyncio.run(BilibiliSensor().browse("游戏")).items
    assert (item.title, item.author, item.stats["view"]) == ("游戏杂谈", "UP", 3)


@pytest.mark.parametrize("status, code", [(412, 0), (200, -352), (200, -412)])
def test_bilibili_risk(mock_http, status, code):
    mock_http(lambda request: httpx.Response(status, json={"code": code}))
    result = asyncio.run(BilibiliSensor().browse())
    assert not result.ok and result.risk_alert.platform == "bilibili"


def test_tieba_thread(mock_http):
    def respond(request):
        assert request.url.params["kw"] == "游戏"
        return httpx.Response(200, text="""<ul><li class="j_thread_list">
          <a class="j_th_tit" href="/p/123">新帖</a>
          <div class="threadlist_abs">聊聊新游戏</div>
          <span class="tb_icon_author" title="主题作者: 阿鱼"></span>
          <span class="threadlist_rep_num">15</span></li></ul>""")

    mock_http(respond)
    [item] = asyncio.run(TiebaSensor().browse(["游戏"])).items
    assert (item.title, item.summary, item.author, item.stats["replies"]) == ("新帖", "聊聊新游戏", "阿鱼", 15)
    assert item.url == "https://tieba.baidu.com/p/123"


def test_tieba_stops_before_captcha_redirect(mock_http):
    def respond(request):
        assert request.url.path == "/f"
        return httpx.Response(302, headers={"Location": "https://wappass.baidu.com/static/captcha.html"})

    mock_http(respond)
    result = asyncio.run(TiebaSensor().browse(["游戏", "steam"]))
    assert result.risk_alert.platform == "tieba"


def test_tieba_empty_board_uses_original_threads_from_hot_topics(mock_http):
    requested = []

    def respond(request):
        requested.append(request.url.path)
        pages = {
            "/f": '<div id="app"></div>',
            "/hottopic/browse/topicList": '<a class="topic-text" href="/hottopic/browse/hottopic?topic_id=42">话题</a>',
            "/hottopic/browse/hottopic": '<li class="thread-item"><a class="title track-thread-title" href="/p/51">原帖</a></li>',
        }
        return httpx.Response(200, text=pages[request.url.path])

    mock_http(respond)
    result = asyncio.run(TiebaSensor().browse(["steam"]))
    assert result.ok and [item.url for item in result.items] == ["https://tieba.baidu.com/p/51"]
    assert requested == ["/f", "/hottopic/browse/topicList", "/hottopic/browse/hottopic"]


def test_xiaoheihe_article(mock_http):
    def respond(request):
        assert request.headers["cookie"] == "session=owner"
        return httpx.Response(200, text="""<article><h2><a href="/app/topic/link/42">
          Steam 试玩</a></h2><p>这是试玩心得</p></article>""")

    mock_http(respond)
    [item] = asyncio.run(XiaoheiheSensor().browse(cookie="session=owner")).items
    assert (item.title, item.summary) == ("Steam 试玩", "这是试玩心得")
    assert item.url == "https://www.xiaoheihe.cn/app/topic/link/42"


def test_xiaoheihe_dynamic_page_uses_first_party_feed(mock_http, monkeypatch):
    from sensors.base import BrowseItem, SensorResult

    mock_http(lambda request: httpx.Response(200, text='<div id="app"></div>'))
    sample = BrowseItem("xiaoheihe", "开发笔记", "Steam 试玩记录",
                        "https://www.xiaoheihe.cn/app/topic/link/42", target_id="42")

    async def public_feed(self, terms, limit):
        assert terms == ["steam"] and limit == 4
        return SensorResult("xiaoheihe", True, [sample])

    monkeypatch.setattr(XiaoheiheSensor, "_read_browser_feed", public_feed, raising=False)
    assert asyncio.run(XiaoheiheSensor().browse(["Steam"])).items == [sample]


def test_web_reader_extracts_main_text(mock_http):
    mock_http(lambda request: httpx.Response(200, text="""<title>文章标题</title>
      <nav>菜单</nav><main><script>不要读取</script><p>第一段</p><p>第二段</p></main>
      <footer>页脚</footer>"""))
    [item] = asyncio.run(WebReader().fetch_url("https://example.org/article")).items
    assert item.title == "文章标题"
    assert item.raw_excerpt == "第一段 第二段"


def test_web_reader_drops_cookie_on_cross_origin_redirect(mock_http):
    def respond(request):
        if request.url.host == "example.org":
            assert request.headers["cookie"] == "session=owner"
            return httpx.Response(302, headers={"Location": "https://other.example/article"})
        assert "cookie" not in request.headers
        return httpx.Response(200, text="<article>公开正文</article>")

    mock_http(respond)
    assert asyncio.run(WebReader().fetch_url("https://example.org", cookie="session=owner")).ok


class FakeDB:
    def __init__(self):
        self.state = {}
        self.rows = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value

    def insert(self, table, **values):
        self.rows.setdefault(table, []).append(values)


def test_manager_browse_share_cooldown_and_risk_trip(mock_http):
    responses = iter([
        httpx.Response(200, json=bilibili_payload()),
        httpx.Response(200, json=bilibili_payload()),
        httpx.Response(412),
    ])
    mock_http(lambda request: next(responses))
    db = FakeDB()
    config = {"platforms": {"bilibili": {"mode": "read_only"}, "qq": {"mode": "draft_only"}},
              "owner": {"qq_id": "123", "interests": ["独立游戏"]}}
    manager = SensorManager(db=db, llm=None, accounts=None, config=config)

    async def session():
        assert (await manager.run_browse_session()).ok
        assert db.rows["episodes"][0]["inner_thought"]
        assert db.rows["outbox"][0]["status"] == "draft"
        assert (await manager.run_browse_session("bilibili")).ok
        assert len(db.rows["outbox"]) == 1
        assert (await manager.run_browse_session("bilibili")).risk_alert
        assert manager.guard.is_tripped("bilibili")
        assert db.rows["activity_feed"][0]["platform"] == "bilibili"
        assert not (await manager.run_browse_session("bilibili")).ok
        restarted = SensorManager(db=db, llm=None, accounts=None, config=config)
        assert restarted.guard.is_tripped("bilibili")

    asyncio.run(session())


def test_owner_research_uses_eco_and_records_episode(mock_http):
    mock_http(lambda request: httpx.Response(200, text="<article>资料正文</article>"))
    db = FakeDB()

    async def complete(messages, **kwargs):
        assert kwargs["tier"] == "t1_eco" and kwargs["owner_private"]
        assert "资料正文" in messages[-1]["content"]
        return "整理后的资料"

    manager = SensorManager(db=db, llm=SimpleNamespace(complete=complete), accounts=None,
                            config={"platforms": {"web": {"mode": "read_only"}}})
    summary = asyncio.run(manager.research_for_owner("总结一下", url="https://example.org"))
    assert summary == "整理后的资料"
    assert db.rows["episodes"][0]["source"] == "web"


def test_scheduled_social_browsing_rotates_available_platforms():
    db = FakeDB()
    expected = ("bilibili", "xiaoheihe", "tieba")
    config = {"platforms": {name: {"mode": "read_only"} for name in expected}}
    manager = SensorManager(db, None, None, config)

    async def read(platform, *args, **kwargs):
        from sensors.base import SensorResult
        return SensorResult(platform, True)

    from functools import partial
    for name, sensor in manager.sensors.items():
        sensor.browse = partial(read, name)

    async def session():
        assert [await manager.run_browse_session() for _ in expected]
        assert [(await manager.run_browse_session()).platform for _ in expected] == list(expected)

    asyncio.run(session())
