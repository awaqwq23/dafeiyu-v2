import asyncio
from unittest.mock import AsyncMock
import json
from datetime import UTC, datetime, timedelta

import pytest

from core.db import Database
from core.social_decay import apply_ignored_outreach_decay, greeting_probability

NOW = datetime(2026, 12, 5, tzinfo=UTC)

@pytest.fixture
def db(tmp_path):
    with Database(tmp_path / 'social.sqlite3') as value:
        value.insert('relations', entity_id='friend', platform='qq', role='friend', affinity=.8,
                     profile_json={'legacy_score': 80, 'note': 'keep'})
        yield value


def outreach(db, days=6, status='sent'):
    db.insert('outbox', platform='qq', target_id='friend', session_type='private',
              reason='greeting_morning', status=status, sent_at=NOW-timedelta(days=days),
              created_at=NOW-timedelta(days=days))


def test_only_confirmed_unanswered_outreach_decays_after_grace(db):
    apply_ignored_outreach_decay(db, NOW)
    assert db.get('relations', 'friend')['affinity'] == .8
    outreach(db, status='pending')
    apply_ignored_outreach_decay(db, NOW)
    assert db.get('relations', 'friend')['affinity'] == .8
    outreach(db, days=2)
    apply_ignored_outreach_decay(db, NOW)
    assert db.get('relations', 'friend')['affinity'] == .8


def test_decay_is_gradual_bounded_and_restart_safe(db):
    outreach(db)
    apply_ignored_outreach_decay(db, NOW)
    first = db.get('relations', 'friend')
    assert first['affinity'] == pytest.approx(.77)
    profile = json.loads(first['profile_json'])
    assert profile['legacy_score'] == 77 and profile['note'] == 'keep'
    assert greeting_probability(first) == pytest.approx(.9**3)
    apply_ignored_outreach_decay(db, NOW)
    assert db.get('relations', 'friend') == first
    apply_ignored_outreach_decay(db, NOW + timedelta(days=100))
    final = db.get('relations', 'friend')
    assert final['affinity'] == pytest.approx(.5)
    assert json.loads(final['profile_json'])['legacy_score'] == 50
    assert .1 <= greeting_probability(final) < greeting_probability(first)


@pytest.mark.parametrize('content,meta', [('', {'session_type':'private', 'sticker_images':['x']}),
                                         ('[戳一戳]', {'session_type':'private', 'poke_notice':True})])
def test_private_sticker_or_poke_ends_ignored_streak(db, content, meta):
    outreach(db)
    apply_ignored_outreach_decay(db, NOW)
    db.insert('messages', platform='qq', session_id='friend', sender_id='friend', direction='in',
              content=content, meta_json=meta, created_at=NOW)
    apply_ignored_outreach_decay(db, NOW + timedelta(days=5))
    assert db.get('relations', 'friend')['affinity'] == pytest.approx(.77)
    assert greeting_probability(db.get('relations', 'friend')) == 1


def test_group_messages_do_not_clear_private_ignored_streak(db):
    outreach(db)
    db.insert('messages', platform='qq', session_id='group', sender_id='friend', direction='in',
              content='hello', meta_json={'session_type':'group'}, created_at=NOW)
    apply_ignored_outreach_decay(db, NOW)
    assert db.get('relations', 'friend')['affinity'] == pytest.approx(.77)

@pytest.mark.parametrize('kind', ['morning', 'night'])
def test_both_greeting_kinds_use_probability_and_retry_cannot_bypass(db, tmp_path, monkeypatch, kind):
    import shutil
    from pathlib import Path
    from core.config import Config, resolve_timezone
    from core.life_loop import LifeLoop
    from core.llm import BudgetGovernor
    from core.db import timestamp

    data = tmp_path / 'data'
    data.mkdir()
    for name in ('config.yaml', 'soul.yaml'):
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'data' / name, data / name)
    config = Config(tmp_path)
    config.save_config({'life_loop': {'greetings': {'enabled': True, 'sample_friend_count': 1}}})
    llm = AsyncMock(spec=['chat'])
    llm.chat = AsyncMock()
    llm.chat.return_value = "早呀，今天顺利" if kind == "morning" else "今天辛苦啦，晚安"
    loop = LifeLoop(config, db, BudgetGovernor(config, db), llm=llm)
    now = NOW + timedelta(hours=15 if kind == "night" else 2)
    # A zero gate isolates filtering from affinity thresholds and scheduling.
    monkeypatch.setattr('core.life_loop.greeting_probability', lambda relation: 0)
    db.set_state('greeting_schedule', {'date': now.astimezone(resolve_timezone(config.settings.life_loop.timezone)).date().isoformat(),
                                     'morning': timestamp(now-timedelta(hours=2)),
                                     'night': timestamp(now-timedelta(hours=1) if kind=='night' else NOW+timedelta(hours=1))})
    asyncio.run(loop.run_daily_greetings(now))
    asyncio.run(loop.run_daily_greetings(now))
    assert not db.query("SELECT * FROM outbox WHERE target_id='friend'")
    monkeypatch.setattr('core.life_loop.greeting_probability', lambda relation: 1)
    asyncio.run(loop.run_daily_greetings(now))
    rows = db.query("SELECT * FROM outbox WHERE target_id='friend'")
    assert len(rows) == 1 and rows[0]['reason'] == f'greeting_{kind}'
    db.update('outbox', rows[0]['id'], status='sent', sent_at=NOW)
    config.save_config({'life_loop': {'greetings': {'enabled': False}}})
    assert asyncio.run(loop.run_daily_greetings(NOW+timedelta(days=6))) == 0
    assert db.get('relations', 'friend')['affinity'] == pytest.approx(.77)

def test_missing_relation_cools_and_owner_id_is_exempt(db):
    db.insert('outbox', platform='qq', target_id='new', session_type='private',
              reason='greeting_night', status='sent', sent_at=NOW-timedelta(days=6))
    outreach(db)
    apply_ignored_outreach_decay(db, NOW, owner_id='friend')
    assert db.get('relations', 'friend')['affinity'] == .8
    assert greeting_probability(db.get('relations', 'new')) == pytest.approx(.9**3)


def test_pruning_history_does_not_restart_or_erase_streak(db):
    outreach(db)
    apply_ignored_outreach_decay(db, NOW)
    db.query("DELETE FROM outbox")
    apply_ignored_outreach_decay(db, NOW+timedelta(days=2))
    assert db.get('relations', 'friend')['affinity'] == pytest.approx(.75)
    db.insert('messages', platform='qq', session_id='friend', sender_id='friend', direction='in',
              content='reply', meta_json={'session_type':'private'}, created_at=NOW+timedelta(days=3))
    apply_ignored_outreach_decay(db, NOW+timedelta(days=3))
    db.query("DELETE FROM messages")
    apply_ignored_outreach_decay(db, NOW+timedelta(days=8))
    assert db.get('relations', 'friend')['affinity'] == pytest.approx(.75)
    assert greeting_probability(db.get('relations', 'friend')) == 1

def test_bulk_reads_skip_untouched_contacts(db, monkeypatch):
    for index in range(100):
        db.insert('relations', entity_id=f'id-{index}', platform='qq', role='friend', affinity=.8)
    outreach(db)
    original = db.query
    reads = []
    def counted(sql, *args):
        reads.append(sql)
        return original(sql, *args)
    monkeypatch.setattr(db, 'query', counted)
    apply_ignored_outreach_decay(db, NOW)
    assert len(reads) == 3
    assert original("SELECT affinity FROM relations WHERE entity_id='id-0'")[0]['affinity'] == .8
