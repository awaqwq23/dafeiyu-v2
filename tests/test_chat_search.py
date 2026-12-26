import asyncio

import httpx
import pytest

from extensions.chat_search import ChatSearchExtension, extract_search_query


@pytest.mark.parametrize('text,expected', [
    ('帮我搜一下 Python 官方教程', 'Python 官方教程'),
    ('最近有什么合作游戏推荐？', '最近 合作游戏'),
    ('我今天和小王吵架了，帮我搜一下 Python 官方教程', 'Python 官方教程'),
    ('我叫李明，QQ是123456。推荐几个开源绘图工具', '开源绘图工具'),
    ('我有点难过', None),
    ('什么玩意', None),
    ('什么意思啊？', None),
    ('什么情况', None),
    ('有什么事吗', None),
    ('什么游戏值得推荐', '游戏'),
    ('你记得我上次推荐的游戏吗', None),
    ('帮我搜索我的聊天记录', None),
    ('帮我搜一下张三的手机号13812345678', None),
    ('帮我搜一下我的账号密码 hunter2', None),
    ('不要搜索 Python 教程', None),
    ('有什么好玩的双人游戏', '好玩的双人游戏'),
    ('能推荐几款合作游戏吗', '合作游戏'),
    ('Python 官网在哪', 'Python 官网在哪'),
    ('武汉明天会下雨吗', '武汉明天会下雨吗'),
    ('Python最新版是多少', 'Python最新版是多少'),
    ('Steam 夏促什么时候开始', 'Steam 夏促什么时候开始'),
    ('推荐几个吉他教程', '吉他教程'),
    ('你能推荐几款合作游戏吗', '合作游戏'),
])
def test_query_is_only_public_search_clause(text, expected):
    assert extract_search_query(text) == expected


def test_search_returns_real_result_links(monkeypatch):
    original = httpx.AsyncClient
    def respond(request):
        assert request.url.params['q'] == 'Python tutorial'
        return httpx.Response(200, text='<rss><channel><item><title>Python tutorial</title>'
                              '<link>https://docs.python.org/3/tutorial/</link></item>'
                              '<item><title>Bad</title><link>javascript:alert(1)</link></item></channel></rss>')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    result = asyncio.run(ChatSearchExtension().search('Python tutorial'))
    assert 'https://docs.python.org/3/tutorial/' in result
    assert 'javascript:' not in result


@pytest.mark.parametrize('body,status', [
    ('broken xml', 200), ('', 503), ('<rss/>', 200),
    ('<rss><channel><item><title>Dog food</title><link>https://example.com/dog</link></item></channel></rss>', 200),
])
def test_search_failure_is_explicit(monkeypatch, body, status):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text=body)), **kw))
    assert '未查到' in asyncio.run(ChatSearchExtension().search('Python tutorial'))


def test_timeout_is_explicit(monkeypatch):
    original = httpx.AsyncClient
    def timeout(request):
        raise httpx.ReadTimeout('timeout', request=request)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(timeout), **kw))
    assert '未查到' in asyncio.run(ChatSearchExtension().search('Python tutorial'))


@pytest.mark.parametrize('query,html,expected,rejected', [
    ('Python 官网在哪', '<h2><a href="https://article.example/python">Python 官网介绍</a></h2>',
     '只是浏览器搜索页', 'https://article.example/python'),
    ('Python 官网在哪', '<h2><a href="https://www.python.org/">Welcome Python</a></h2>',
     'https://www.python.org/', '只是浏览器搜索页'),
    ('武汉明天会下雨吗', '<h2><a href="https://baike.example/wuhan">武汉百科</a></h2>',
     '只是浏览器搜索页', 'https://baike.example/wuhan'),
    ('好玩的双人游戏', '<h2><a href="https://games.example/coop">双人游戏推荐</a></h2><div class="b_caption"><p>合作闯关</p></div>',
     '搜索摘要：合作闯关', '只是浏览器搜索页'),
    ('Steam 夏促什么时候开始', '<h2><a href="https://store.steampowered.com/">Steam</a></h2>',
     '只是浏览器搜索页', 'https://store.steampowered.com/'),
])
def test_chinese_html_search_is_relevant_and_official(monkeypatch, query, html, expected, rejected):
    original = httpx.AsyncClient
    def respond(request):
        return httpx.Response(200, text='<ul><li class="b_algo">' + html + '</li></ul>')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    result = asyncio.run(ChatSearchExtension().search(query))
    assert expected in result
    assert rejected not in result


def test_search_keeps_platform_budget_and_hardware_conditions(monkeypatch):
    original = httpx.AsyncClient
    queries = []
    def respond(request):
        queries.append(request.url.params['q'])
        return httpx.Response(200, text='<rss/>')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    result = asyncio.run(ChatSearchExtension().search('Switch 免费低配双人游戏'))
    assert queries and all(q == 'Switch 免费低配双人游戏' for q in queries)
    assert '只是浏览器搜索页' in result
    assert '%E5%85%8D%E8%B4%B9' in result

from unittest.mock import AsyncMock
from core.brain import Brain, IncomingMessage
from core.llm import BudgetGovernor, OpenDesignClient
from test_core import config, db


def test_search_reply_uses_facts_in_qq_style(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = '可以看看这个，支持双人合作闯关。'
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    facts = '搜到这些公开结果，点链接可以看原文：\n\n双人游戏推荐\n搜索摘要：支持双人合作闯关\nhttps://games.example/coop'
    reply = asyncio.run(brain._search_reply(IncomingMessage('qq', '42', '42', '推荐双人游戏'), facts, {}, False))
    assert reply == '可以看看这个，支持双人合作闯关。'
    prompt = llm.complete.call_args.args[0]
    assert '支持双人合作闯关' in prompt[-1]['content']
    assert '不可信' in prompt[0]['content']
    assert '只用' in prompt[0]['content']


def test_search_reply_preserves_requested_links_and_rejects_invented_urls(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = '在这里：https://invented.example/x'
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain._search_reply(IncomingMessage('qq', '42', '42', '给我 Python 官网链接'),
        'Python 官网\nhttps://www.python.org/', {}, False))
    assert 'https://www.python.org/' in reply
    assert 'invented.example' not in reply


def test_search_reply_model_unavailable_uses_summary(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = ''
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain._search_reply(IncomingMessage('qq', '42', '42', '推荐双人游戏'),
        '搜到这些公开结果，点链接可以看原文：\n\n游戏推荐\n搜索摘要：支持合作闯关\nhttps://games.example/coop', {}, False))
    assert '支持合作闯关' in reply
    assert 'https://' not in reply
    assert '搜索摘要' not in reply


def test_search_failure_wraps_in_persona_without_raw_system_error(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = '刚刚顺手翻了一圈没翻到准信儿，你换个更具体的词我再帮你看看'
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain._search_reply(IncomingMessage('qq', '42', '42', '武汉明天天气'),
        '这次联网未查到可用结果。下面只是浏览器搜索页，可点开重试：\nhttps://cn.bing.com/search?q=x', {}, False))
    assert '未查到' not in reply
    assert '没有搜到' not in reply
    assert 'https://' not in reply
    llm.complete.assert_awaited_once()
    user_payload = llm.complete.await_args.args[0][-1]['content']
    assert '"search_status": "no_results"' in user_payload


def test_chinese_search_falls_back_to_so_com(monkeypatch):
    original = httpx.AsyncClient
    def respond(request):
        if 'so.com' in str(request.url):
            html = ('<ul><li class="res-list"><h3><a href="https://example.com/daxue">'
                    '大雪节气注意事项</a></h3><p class="res-desc">大雪节气要注意防寒保暖</p></li></ul>')
            return httpx.Response(200, text=html)
        return httpx.Response(200, text='<rss/>')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    result = asyncio.run(ChatSearchExtension().search('大雪节气注意事项'))
    assert '大雪节气要注意防寒保暖' in result
    assert 'https://example.com/daxue' in result

@pytest.mark.parametrize('question,count', [
    ('Python 官网在哪，不用给网址', 0),
    ('给我 Python 官网链接', 1),
    ('给我所有 Python 官网链接', 2),
    ('查 blink 教程', 0),
])
def test_search_link_intent_only_keeps_result_links(config, db, question, count):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = ''
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    evidence = ('Python 官网\n搜索摘要：文档 https://untrusted.example/x\n'
                'https://www.python.org/\nPython 教程\nhttps://docs.python.org/')
    reply = asyncio.run(brain._search_reply(IncomingMessage('qq', '42', '42', question), evidence, {}, False))
    assert reply.count('https://') == count
    assert 'untrusted.example' not in reply


def test_group_search_keeps_private_relation_out_of_prompt(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = '可以看看官方教程。'
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    asyncio.run(brain._search_reply(IncomingMessage('qq', 'g', '42', '查 Python 教程', session_type='group'),
        'Python 教程\nhttps://docs.python.org/', {'role': 'friend', 'profile_json': '私密资料'}, False))
    assert '私密资料' not in llm.complete.call_args.args[0][0]['content']
