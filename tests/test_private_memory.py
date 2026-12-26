import asyncio
from datetime import UTC, datetime
import json
from unittest.mock import AsyncMock

from core.db import Database
from core.private_memory import apply_changes, event_time, extract_memory, memory_context


def test_beijing_weekday_and_next_week():
    now = datetime(2026, 12, 7, 2, tzinfo=UTC)
    assert event_time('周五', now).isoformat() == '2026-12-11T17:00:00+08:00'
    assert event_time('下周五', now).isoformat() == '2026-12-18T17:00:00+08:00'
    assert event_time('明天 09:30', now).isoformat() == '2026-12-08T09:30:00+08:00'


def test_memory_correction_forgetting_and_scope(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        def change(value):
            apply_changes(db, 'qq', 'alice', {'facts': [value]}, now)
        change({'key': '饮料偏好', 'value': '喜欢咖啡'})
        change({'key': '饮料偏好', 'value': '现在只喝茶'})
        assert memory_context(db, 'qq', 'alice', now)['facts']['饮料偏好']['value'] == '现在只喝茶'
        assert memory_context(db, 'qq', 'bob', now)['facts'] == {}
        assert memory_context(db, 'other', 'alice', now)['facts'] == {}
        change({'key': '饮料偏好', 'action': 'forget'})
        assert 'value' not in memory_context(db, 'qq', 'alice', now)['facts']['饮料偏好']


def test_event_reschedule_cancel_and_queued_message(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        def event(action='schedule', when='周五'):
            apply_changes(db, 'qq', 'alice', {'events': [{'key': '毕业答辩', 'action': action, 'when': when,
                          'followup_question': '答辩还顺利吗？'}]}, now)
        event()
        row = db.list_rows('followups')[0]
        assert row['due_after'] == '2026-12-11T11:00:00+00:00'
        assert json.loads(row['context_hint'])['followup_question'] == '答辩还顺利吗？'
        out = db.insert('outbox', platform='qq', target_id='alice', status='pending')
        db.update('followups', row['id'], outbox_id=out, status='completed')
        event(when='下周三 10:00')
        assert db.get('outbox', out)['status'] == 'cancelled'
        assert db.get('followups', row['id'])['outbox_id'] is None
        assert db.get('followups', row['id'])['due_after'] == '2026-12-16T04:00:00+00:00'
        event('cancel')
        assert db.get('followups', row['id'])['status'] == 'cancelled'
        assert memory_context(db, 'qq', 'alice', now)['events'] == {}
        event()
        event('complete')
        assert db.get('followups', row['id'])['status'] == 'completed'
        assert memory_context(db, 'qq', 'alice', datetime(2026, 12, 20, tzinfo=UTC))['events'] == {}


def test_extractor_passes_only_same_person_memory(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        llm = type('LLM', (), {'complete': AsyncMock(return_value='{"facts":[{"key":"宠物","value":"养着一只猫"}]}')})()
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        apply_changes(db, 'qq', 'bob', {'facts': [{'key': '秘密', 'value': '不应发送'}]}, now)
        asyncio.run(extract_memory(db, llm, 'qq', 'alice', '我养了一只小猫', now=now))
        assert '不应发送' not in str(llm.complete.call_args)
        assert memory_context(db, 'qq', 'alice', now)['facts']['宠物']['value'] == '养着一只猫'


def test_duplicate_event_does_not_requeue_sent_followup(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        change = {'events': [{'key': '答辩', 'when': '周五'}]}
        apply_changes(db, 'qq', 'alice', change, now)
        row = db.list_rows('followups')[0]
        db.update('followups', row['id'], status='completed')
        apply_changes(db, 'qq', 'alice', change, now)
        assert len(db.list_rows('followups')) == 1
        assert db.get('followups', row['id'])['status'] == 'completed'


def test_correction_removes_old_chat_from_retrieval(config, db):
    from core.brain import Brain, IncomingMessage
    from core.llm import BudgetGovernor
    now = datetime.now(UTC)
    old = now.replace(year=now.year - 1)
    apply_changes(db, 'qq', 'alice', {'facts': [{'key': '口味', 'value': '爱吃辣'}]}, old)
    db.insert('messages', platform='qq', session_id='alice', sender_id='alice', direction='in',
              content='我爱吃辣，每天吃辣椒', meta_json={'session_type': 'private'}, created_at=old)
    apply_changes(db, 'qq', 'alice', {'facts': [{'key': '口味', 'value': '不再吃辣'}]}, now)
    current = db.insert('messages', platform='qq', session_id='alice', sender_id='alice', direction='in',
                        content='还记得我的口味吗', meta_json={'session_type': 'private'})
    brain = Brain(config, db, AsyncMock(), BudgetGovernor(config, db))
    history, _ = brain._topic_history(IncomingMessage('qq', 'alice', 'alice', '辣椒口味'), current, 10)
    assert history == []
    assert memory_context(db, 'qq', 'alice', now)['facts']['口味']['value'] == '不再吃辣'


def test_old_followups_schema_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE followups(id INTEGER PRIMARY KEY, target_entity_id TEXT, platform TEXT, topic TEXT, context_hint TEXT, due_after TEXT, status TEXT, created_at TEXT, completed_at TEXT)')
    with Database(path) as db:
        row = db.insert('followups', outbox_id=None, topic='答辩')
        assert db.get('followups', row)['outbox_id'] is None


from test_core import config, db


def test_private_context_never_reaches_other_person_or_group(config, db, monkeypatch):
    from core.brain import Brain, IncomingMessage
    from core.llm import BudgetGovernor
    now = datetime.now(UTC)
    apply_changes(db, 'qq', 'alice', {'facts': [{'key': '私人事实', 'value': '只给本人看的秘密'}],
                  'events': [{'key': '答辩', 'when': '明天'}]}, now)
    private = db.insert('episodes', source='manual', title='秘密', summary='只给本人看的秘密', tags=['entity:qq:alice'])
    brain = Brain(config, db, AsyncMock(), BudgetGovernor(config, db))
    monkeypatch.setattr(db, 'recall_episodes', lambda *args, **kwargs: [db.get('episodes', private)])
    for sender, kind in [('bob', 'private'), ('alice', 'group')]:
        message = IncomingMessage('qq', sender if kind == 'private' else 'room', sender, '秘密', session_type=kind)
        context = brain._context(message, 0, 'lazy_daily', 10)
        assert context[1] == []
        assert context[2] == []
        assert memory_context(db, 'qq', 'bob', now) == {'facts': {}, 'events': {}}


def test_followup_respects_beijing_clock_and_sleep_hours(tmp_path):
    now = datetime(2026, 12, 6, 17, tzinfo=UTC)  # Monday 01:00 in Beijing.
    assert event_time('周五', now).date().isoformat() == '2026-12-11'
    with Database(tmp_path / 'db.sqlite') as db:
        apply_changes(db, 'qq', 'alice', {'events': [{'key': '夜间比赛', 'when': '周五 22:00'}]}, now)
        assert db.list_rows('followups')[0]['due_after'] == '2026-12-12T01:00:00+00:00'


def test_absolute_date_without_clock_uses_evening_followup(tmp_path):
    now = datetime(2026, 12, 7, 2, tzinfo=UTC)
    assert event_time('2026-12-07', now).isoformat() == '2026-12-07T17:00:00+08:00'
    with Database(tmp_path / 'db.sqlite') as db:
        apply_changes(db, 'qq', 'alice', {'events': [{'key': '答辩', 'when': '2026-12-07'}]}, now)
        assert db.list_rows('followups')[0]['due_after'] == '2026-12-07T11:00:00+00:00'


def test_plain_technical_questions_skip_memory_extraction(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        llm = type('LLM', (), {'complete': AsyncMock(return_value='{}')})()
        for text in ['怎么提高学习效率？', 'Python的列表怎么排序', '谢谢你呀', '哈哈哈哈哈哈哈哈', '我在呢', '我先睡了', '我刚吃完饭']:
            asyncio.run(extract_memory(db, llm, 'qq', 'alice', text))
        llm.complete.assert_not_awaited()


def test_structured_followup_questions_never_in_conversation_context(config, db):
    from core.brain import Brain, IncomingMessage
    from core.llm import BudgetGovernor
    now = datetime.now(UTC)
    apply_changes(db, 'qq', 'alice', {'events': [{'key': '答辩', 'when': '明天', 'followup_question': '答辩怎么样？'}]}, now)
    db.insert('followups', platform='qq', target_entity_id='alice', topic='老约定',
              context_hint='之前约定的小事', due_after=now.isoformat())
    brain = Brain(config, db, AsyncMock(), BudgetGovernor(config, db))
    ctx = brain._context(IncomingMessage('qq', 'alice', 'alice', '晚上好'), 0, 'lazy_daily', 10)
    assert ctx[2] == []
    ctx = brain._context(IncomingMessage('qq', 'alice', 'alice', '还记得那个老约定吗'), 0, 'lazy_daily', 10)
    assert [row['topic'] for row in ctx[2]] == ['老约定']
    assert '答辩怎么样' not in str(ctx)
    assert '答辩' in memory_context(db, 'qq', 'alice', now)['events']


def test_failed_extraction_is_durable_cools_down_and_retries_with_original_date(tmp_path):
    from core.private_memory import memory_updates_pending, retry_memories
    from datetime import timedelta
    with Database(tmp_path / 'db.sqlite') as db:
        monday = datetime(2026, 12, 7, 2, tzinfo=UTC)
        llm = type('LLM', (), {'complete': AsyncMock(side_effect=['', '{"events":[{"key":"答辩","when":"周五"}],"facts":[]}'])})()
        asyncio.run(extract_memory(db, llm, 'qq', 'alice', '我周五要答辩', now=monday))
        assert memory_updates_pending(db, 'qq', 'alice')
        assert not memory_updates_pending(db, 'qq', 'bob')
        asyncio.run(retry_memories(db, llm, now=monday + timedelta(seconds=30)))
        assert llm.complete.await_count == 1
        tuesday = monday + timedelta(days=1)
        asyncio.run(retry_memories(db, llm, now=tuesday))
        assert not memory_updates_pending(db, 'qq', 'alice')
        assert db.list_rows('followups')[0]['due_after'] == '2026-12-11T11:00:00+00:00'
        prompt = json.loads(llm.complete.call_args.args[0][1]['content'])
        assert prompt['beijing_now'].startswith('2026-12-07')


def test_failed_correction_and_later_updates_are_retried_in_person_order(tmp_path):
    from core.private_memory import memory_updates_pending, retry_memories
    from datetime import timedelta
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        llm = type('LLM', (), {'complete': AsyncMock(side_effect=[
            '{}', '{"facts":[{"key":"饮料","value":"红茶"}]}',
            '{"facts":[{"key":"饮料","value":"绿茶"}]}',
        ])})()
        asyncio.run(extract_memory(db, llm, 'qq', 'alice', '我喜欢红茶', now=now))
        asyncio.run(extract_memory(db, llm, 'qq', 'alice', '改成绿茶，我更喜欢绿茶', now=now + timedelta(seconds=1)))
        assert llm.complete.await_count == 1
        assert memory_updates_pending(db, 'qq', 'alice')
        asyncio.run(retry_memories(db, llm, now=now + timedelta(minutes=2), limit=2))
        assert not memory_updates_pending(db, 'qq', 'alice')
        assert memory_context(db, 'qq', 'alice')['facts']['饮料']['value'] == '绿茶'
        prompts = [json.loads(call.args[0][1]['content']) for call in llm.complete.call_args_list]
        assert prompts[1]['message'] == '我喜欢红茶'
        assert prompts[2]['message'] == '改成绿茶，我更喜欢绿茶'


def test_retry_batch_is_bounded_and_plain_chat_does_not_queue(tmp_path):
    from core.private_memory import memory_updates_pending, retry_memories
    from datetime import timedelta
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        llm = type('LLM', (), {'complete': AsyncMock(return_value='')})()
        asyncio.run(extract_memory(db, llm, 'qq', 'plain', '哈哈谢谢你', now=now))
        assert not memory_updates_pending(db, 'qq', 'plain')
        llm.complete.assert_not_awaited()
        for entity in ['alice', 'bob', 'carol']:
            asyncio.run(extract_memory(db, llm, 'qq', entity, '我喜欢红茶', now=now))
        llm.complete.reset_mock()
        llm.complete.return_value = '{"facts":[],"events":[]}'
        assert asyncio.run(retry_memories(db, llm, now=now + timedelta(minutes=2), limit=2)) == 2
        assert llm.complete.await_count == 2
        assert sum(memory_updates_pending(db, 'qq', entity) for entity in ['alice', 'bob', 'carol']) == 1


def test_older_successful_retry_never_overwrites_newer_correction(tmp_path):
    from datetime import timedelta
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        apply_changes(db, 'qq', 'alice', {'facts': [{'key': '饮料', 'value': '绿茶'}]}, now)
        apply_changes(db, 'qq', 'alice', {'facts': [{'key': '饮料', 'value': '红茶'}]}, now - timedelta(days=1))
        assert memory_context(db, 'qq', 'alice')['facts']['饮料']['value'] == '绿茶'


def test_first_retry_uses_chat_route_once_then_returns_to_eco(tmp_path):
    from core.private_memory import retry_memories
    from datetime import timedelta
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        llm = type('LLM', (), {'complete': AsyncMock(return_value='')})()
        asyncio.run(extract_memory(db, llm, 'qq', 'alice', '我喜欢红茶', now=now))
        asyncio.run(retry_memories(db, llm, now=now + timedelta(minutes=2)))
        asyncio.run(retry_memories(db, llm, now=now + timedelta(minutes=5)))
        assert [call.args[1] for call in llm.complete.call_args_list] == ['t1_eco', 't2_chat', 't1_eco']
        assert all(call.kwargs['background'] for call in llm.complete.call_args_list)


def test_profile_summary_persists_and_event_schedule_does_not_wipe_history_floor(tmp_path):
    with Database(tmp_path / 'db.sqlite') as db:
        now = datetime(2026, 12, 7, 2, tzinfo=UTC)
        apply_changes(db, 'qq', 'alice', {
            'facts': [{'key': '常玩游戏', 'value': '空洞骑士'}],
            'events': [{'key': '答辩', 'when': '周五'}],
            'profile_summary': '在读计算机学生，喜欢独立游戏空洞骑士。',
        }, now)
        apply_changes(db, 'qq', 'alice', {'events': [{'key': '答辩', 'action': 'complete'}]}, now)
        ctx = memory_context(db, 'qq', 'alice', now)
        assert ctx['summary'] == '在读计算机学生，喜欢独立游戏空洞骑士。'
        assert db.get_state('private_memory:["qq", "alice"]').get('history_floor') is None
