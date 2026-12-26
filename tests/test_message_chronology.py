from datetime import UTC, datetime, timedelta
import asyncio
from unittest.mock import AsyncMock

from core.brain import Brain, IncomingMessage
from core.db import timestamp
from core.llm import BudgetGovernor, OpenDesignClient
from test_core import config, db


def seed(db):
    now = datetime.now(UTC)
    # Newer MaiBot block IDs are below older life block IDs; ties still use id.
    for ident, minutes, text in [(-2, 4, 'old orchard'), (-100, 3, 'middle orchard'),
                                  (-99, 3, 'same orchard'), (-1, 2, 'later orchard'), (1, 1, 'current orchard')]:
        db.insert('messages', id=ident, platform='qq', session_id='42', sender_id='42',
                  direction='in', content=text, created_at=timestamp(now-timedelta(minutes=minutes)),
                  meta_json={'session_type':'private', 'platform_msg_id':str(ident)})
    return now


def test_chronology_across_import_blocks_and_equal_times(db):
    seed(db)
    assert [r['id'] for r in db.recent_messages('qq','42',20)] == [-2,-100,-99,-1,1]
    assert [r['id'] for r in db.list_rows('messages',limit=3)] == [1,-1,-99]
    assert [r['id'] for r in db.get_message_neighbors('qq','42',-100,window=1)] == [-2,-100,-99]
    assert db.get_message_neighbors('qq','42',999,window=1) == []
    assert {r['id'] for r in db.search_session_messages('qq','42','orchard',before_id=-99)} == {-100,-2}
    assert [r['id'] for r in db.search_session_messages('qq','42','or',before_id=-99)] == [-100,-2]


def test_quoted_history_uses_time_and_neighbors(config, db):
    seed(db)
    brain = Brain(config,db,AsyncMock(spec=OpenDesignClient),BudgetGovernor(config,db))
    message = IncomingMessage('qq','42','42','orchard',message_id='1',reply_to_id='-100')
    history, _ = brain._topic_history(message,1,14)
    text = '\n'.join(r['content'] for r in history)
    assert all(word in text for word in ('old orchard','middle orchard','same orchard','later orchard'))
    assert text.index('old orchard') < text.index('middle orchard') < text.index('same orchard') < text.index('later orchard')
    assert 'current orchard' not in text


def test_history_does_not_consume_live_group_quota_or_poke(config,db):
    now = datetime.now(UTC)
    for ident, source in [(-2,'legacy_life'),(-100,'maibot')]:
        db.insert('messages',id=ident,platform='qq',session_id='room',sender_id='dafeiyu',direction='out',
                  content='historical bubble',created_at=timestamp(now),meta_json={
                      'source':source,'session_type':'group','recipient':'42','poke_to':'42'})
    brain = Brain(config,db,AsyncMock(spec=OpenDesignClient),BudgetGovernor(config,db))
    message = IncomingMessage('qq','room','42','hello',session_type='group')
    assert brain._group_bubble_limit(message) > 0
    assert brain._claim_poke(message)
    assert not brain._claim_poke(message)


def test_short_reaction_uses_this_exchange_and_leaves_old_keyword_alone(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "你准备了那么久，落选确实很难受"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    now = datetime.now(UTC)
    for kind in ("private", "group"):
        session = "room" if kind == "group" else "alice"
        for age, text in [(timedelta(days=3), "海选落选时我去吃了火锅"),
                          (timedelta(minutes=1), "准备一个月还是落选了，真的好委屈")]:
            db.insert("messages", platform="qq", session_id=session, sender_id="alice", sender_name="阿梨",
                      direction="in", content=text, meta_json={"session_type": kind}, created_at=now-age)
        db.insert("evolution_pool", status="approved", kind="expression", content="落选时开个玩笑")
        incoming = IncomingMessage("qq", session, "alice", "唉……", sender_name="阿梨",
                                   session_type=kind, mentioned=True)
        reply = asyncio.run(brain.handle_incoming_message(incoming))
        prompt = str(llm.complete.await_args.args[0])
        assert reply["facet"] == "genuine_comfort"
        assert "准备一个月" in prompt and "火锅" not in prompt and "落选时开个玩笑" not in prompt
        incoming.content = "换话题，这次海选地点在哪？"
        _, row_id = brain._log_incoming(incoming, False)
        history, recalled = brain._topic_history(incoming, row_id, 12)
        assert not recalled and "火锅" not in str(history)


def test_old_posts_require_recall_and_examples_match_the_current_situation(config, db):
    brain = Brain(config, db, AsyncMock(spec=OpenDesignClient), BudgetGovernor(config, db))
    db.insert("episodes", source="tieba", title="通关庆祝", summary="上个月的攻略",
              created_at=datetime.now(UTC)-timedelta(days=30))
    for status, content in [
        ("approved", "适用：通关庆祝；表达：拿片尾字幕打个比方；避开：求助"),
        ("pending", "通关庆祝时使用候选语料"), ("approved", "周末野餐"),
        ("approved", "适用：决赛失利；表达：陪伴；避开：通关庆祝"),
    ]:
        db.insert("evolution_pool", kind="expression", content=content, status=status)
    message = IncomingMessage("qq", "alice", "alice", "通关庆祝")
    ctx = brain._context(message, 0, "lazy_daily", 10)
    assert ctx[1] == [] and len(ctx[3]) == 1 and "片尾字幕" in ctx[3][0]["content"]
    message.content = "还记得通关庆祝的攻略吗"
    db.insert("episodes", source="tieba", title="通关庆祝的攻略", inner_thought="主人请我整理这条资料。")
    assert len(brain._context(message, 0, "lazy_daily", 10)[1]) == 1
    assert brain._context(message, 0, "lazy_daily", 10)[1][0]["summary"] == "上个月的攻略"


def test_private_reply_follows_delivered_message_and_excludes_unrelated_sources(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = '说的是刚才那个游戏'
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    now = datetime.now(UTC)
    for sender, age, text in [('alice', 480, '上午说的退场'), ('bob', 9, '别人的私聊')]:
        db.insert('messages', platform='qq', session_id='alice', sender_id=sender, direction='in',
                  content=text, meta_json={'session_type': 'private'}, created_at=now-timedelta(minutes=age))
    for target, kind, status, text in [('alice', 'private', 'sent', '新游戏没中文'),
                                       ('alice', 'group', 'sent', '群里讨论'),
                                       ('bob', 'private', 'sent', '别人的提醒'),
                                       ('alice', 'private', 'failed', '失败的消息')]:
        db.insert('outbox', platform='qq', target_id=target, session_type=kind, status=status,
                  bubbles_json=[text], reason='proactive_friend', created_at=now-timedelta(hours=9),
                  sent_at=now-timedelta(minutes=10))
    db.insert('episodes', source='tieba', title='什么玩意这个帖子')
    db.insert('episodes', source='manual', title='什么玩意私人笔记')
    msg = IncomingMessage('qq', 'alice', 'alice', '什么玩意')
    asyncio.run(brain.handle_incoming_message(msg))
    sent = llm.complete.await_args
    assert sent.kwargs['task_type'] == 'chat'
    prompt = sent.args[0]
    assert prompt[1:] == [{'role': 'assistant', 'content': '新游戏没中文'},
                           {'role': 'user', 'content': '什么玩意'}]
    assert '这个帖子' not in str(prompt) and '私人笔记' not in str(prompt)
    assert '只复述' in prompt[0]['content']
