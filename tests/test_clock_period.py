import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from core import llm as llm_module
from core import brain as brain_module
from core.brain import Brain, IncomingMessage
from core.config import resolve_timezone
from core.llm import BudgetGovernor, OpenDesignClient
from test_core import config, db


def test_companion_clock_uses_real_minutes_and_preserves_later_plans():
    now = datetime(2026, 12, 7, 0, 31, tzinfo=resolve_timezone('Asia/Shanghai'))
    reply = '晚安～现在是凌晨 12 点多（00:26），明天中午 12:30 见。'
    assert llm_module.correct_current_period(reply, '凌晨', now=now) == '晚安～现在是凌晨 00:31，明天中午 12:30 见。'


@pytest.mark.parametrize('completion', ['现在是中午，明天中午再聊。', '大中午的晚安喵'])
@pytest.mark.parametrize(('hour', 'minute', 'period'), [(23, 59, '晚上'), (0, 0, '凌晨'), (0, 5, '凌晨'), (12, 0, '中午')])
def test_chat_clock_period_and_current_noon_correction(config, db, monkeypatch, hour, minute, period, completion):
    now = datetime(2026, 12, 7, hour, minute, tzinfo=resolve_timezone('Asia/Shanghai'))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(llm_module, 'datetime', Clock)
    monkeypatch.setenv('OPENDESIGN_API_KEY', 'test-key')
    config.reload()
    prompts = []

    def reply(request):
        prompts.append(json.loads(request.content)['messages'][0]['content'])
        return httpx.Response(200, json={'choices': [{'message': {'content': completion}}]})

    async def run():
        async with OpenDesignClient(config, BudgetGovernor(config, db), transport=httpx.MockTransport(reply)) as client:
            return await client.complete([{'role': 'user', 'content': '还醒着吗'}], task_type='chat')

    result = asyncio.run(run())
    assert f'当前时段：{period}' in prompts[0]
    assert f'{now:%Y-%m-%d %H:%M}' in prompts[0]
    if completion.startswith('现在'):
        assert result == f'现在是{period}，明天中午再聊。'
    else:
        assert result == ('大中午的晚安喵' if period == '中午' else '晚安喵')


@pytest.mark.parametrize('text', ['明天中午再聊。', '你现在想好明天中午吃什么了吗？', '昨天中午睡过了。'])
def test_period_correction_preserves_other_dates(text):
    assert llm_module.correct_current_period(text, '凌晨') == text


def test_midnight_real_greeting_template():
    assert llm_module.correct_current_period('大中午的晚安喵', '凌晨') == '晚安喵'
    assert llm_module.correct_current_period('大中午的晚安喵', '中午') == '大中午的晚安喵'


@pytest.mark.parametrize(('text', 'context'), [
    ('明天大中午的晚安喵', ''),
    ('「大中午的晚安喵」是原话', ''),
    ('大中午的晚安喵', '英国当地现在说什么问候？'),
    ('大中午的晚安喵', '伦敦现在几点？'),
    ('大中午的晚安喵', '明天中午怎么打招呼？'),
    ('大中午的晚安喵', '解释“大中午的晚安喵”这句话'),
])
def test_greeting_correction_respects_scope(text, context):
    assert llm_module.correct_current_period(text, '凌晨', context=context) == text


@pytest.mark.parametrize(('hour', 'minute', 'question'), [
    (23, 59, '现在几点了？'), (0, 0, '现在几点了？'), (12, 0, '现在几点了？'),
    (16, 21, '你看看现在几点'), (16, 22, '你自己看看，现在都几点了啊？'),
    (17, 28, '你时间错位了？'), (16, 24, '现在是几点几分？'),
    (16, 30, '这都下午了，你在说啥？'),
])
def test_direct_time_question_keeps_numeric_clock(config, db, monkeypatch, hour, minute, question):
    now = datetime(2026, 12, 7, hour, minute, tzinfo=resolve_timezone('Asia/Shanghai'))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(brain_module, 'datetime', Clock)
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain.handle_incoming_message(IncomingMessage('qq', '42', '42', question)))
    assert reply['bubbles'] == [f'现在是北京时间 {now:%H:%M}，12月7日，星期一。']
    llm.complete.assert_not_awaited()


def test_afternoon_clock_corrects_model_claim_without_overwriting_plans():
    now = datetime(2026, 12, 11, 16, 21, tzinfo=resolve_timezone('Asia/Shanghai'))
    for text in ('现在00:06了啊', '现在才凌晨2点24啊', '现在就是凌晨两点二十四'):
        result = llm_module.correct_current_period(text, '下午', now=now)
        assert '下午 16:21' in result
    plan = '现在是下午三点开会，明天另定'
    assert llm_module.correct_current_period(plan, '下午', now=now) == plan
