"""Migrate QQ relationships and active reminders from the legacy life database."""

import argparse
import json
import math
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.db import SCHEMA, timestamp
from tools.migrate_legacy import read_legacy

# Shanghai has used UTC+08:00 throughout the supported reminder dates.
SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')


def owner_from_config(path):
    owner = False
    for line in path.read_text(encoding='utf-8').splitlines():
        if line and not line[0].isspace():
            owner = line.strip() == 'owner:'
        if owner:
            match = re.fullmatch(r'\s+qq_id:\s*[\"\']?(\d+)[\"\']?\s*(?:#.*)?', line)
            if match:
                return match[1]
    raise ValueError('owner.qq_id missing from data/config.yaml; supply --owner-qq')


def migrate(source, target, owner_qq, dry_run=False, include_today_reminders=False, now=None):
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or source == target:
        raise ValueError('source must exist and differ from target')
    if not re.fullmatch(r'[0-9]+', str(owner_qq)):
        raise ValueError('owner QQ must be numeric')
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    stamp = now.isoformat()
    people = {}
    reminders = []
    with read_legacy(source) as legacy:
        legacy.row_factory = sqlite3.Row
        tables = {r[0] for r in legacy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'affinity_people' in tables:
            for row in legacy.execute('SELECT * FROM affinity_people'):
                account = str(row['account'])
                if row['platform'] != 'qq' or not re.fullmatch(r'[0-9]+', account):
                    continue
                score = float(row['score'])
                if not math.isfinite(score):
                    continue
                people[account] = dict(
                    display_name=row['name'],
                    role='owner' if row['owner'] or account == str(owner_qq) else
                    'close_friend' if score >= 70 else 'friend' if score >= 25 else 'acquaintance',
                    affinity=round(max(0, min(1, score / 100)), 2),
                    profile=dict(legacy_score=score, interactions=row['interactions'], note=row['note'], greeting_opt_in=False),
                )
        if 'delivered_greetings' in tables:
            for row in legacy.execute('SELECT DISTINCT user_id FROM delivered_greetings WHERE sent_at >= ? AND sent_at <= ?',
                                      ((now - timedelta(days=7)).timestamp(), now.timestamp())):
                account = str(row['user_id'])
                if not re.fullmatch(r'[0-9]+', account):
                    continue
                person = people.setdefault(account, dict(display_name='', role='acquaintance', affinity=0,
                    profile=dict(legacy_score=0, interactions=0, note='', greeting_opt_in=False)))
                person['profile']['greeting_opt_in'] = True
                person['affinity'] = max(.45, person['affinity'])
                if person['role'] == 'acquaintance':
                    person['role'] = 'friend'
                if account == str(owner_qq):
                    person['role'] = 'owner'
        if 'durable_reminders' in tables:
            for row in legacy.execute("SELECT * FROM durable_reminders WHERE state='active'"):
                match = re.fullmatch(r'qq:(private|group):([0-9]+)', row['scope'])
                if not match or not row['body'].strip():
                    continue
                due = datetime.fromtimestamp(float(row['due']), SHANGHAI)
                cron = 'once'
                if row['repeat'] == 'daily':
                    cron = f'{due.minute} {due.hour} * * *'
                    if due <= now and not include_today_reminders:
                        due = now.replace(hour=due.hour, minute=due.minute, second=due.second, microsecond=0)
                        if due <= now:
                            due += timedelta(days=1)
                reminders.append((match[2], 'qq', match[1], row['body'], cron, due.isoformat(), 1, stamp))

    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(':memory:' if dry_run else target)) as db:
        if dry_run and target.exists():
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as existing:
                existing.backup(db)
        db.executescript(SCHEMA)
        stats = dict(dry_run=dry_run, relations=0, reminders=0)
        with db:
            for account, person in people.items():
                old = db.execute('SELECT role, affinity, profile_json, display_name FROM relations WHERE entity_id=?', (account,)).fetchone()
                profile = json.loads(old[2] or '{}') if old else {}
                if not isinstance(profile, dict):
                    raise ValueError(f'profile_json for {account} must be an object')
                profile.update(person['profile'])
                role = 'owner' if old and old[0] == 'owner' else person['role']
                affinity = max(float(old[1] or 0), person['affinity']) if old else person['affinity']
                name = old[3] if old and old[3] else person['display_name']
                encoded = json.dumps(profile, ensure_ascii=False, sort_keys=True)
                if old and (old[0], old[1], old[2], old[3]) == (role, affinity, encoded, name):
                    continue
                db.execute('''INSERT INTO relations(entity_id,platform,display_name,role,affinity,profile_json,updated_at)
                    VALUES (?, 'qq', ?, ?, ?, ?, ?) ON CONFLICT(entity_id) DO UPDATE SET
                    display_name=excluded.display_name,role=excluded.role,affinity=excluded.affinity,
                    profile_json=excluded.profile_json,updated_at=excluded.updated_at''',
                    (account, name, role, affinity, encoded, stamp))
                stats['relations'] += 1
            for values in reminders:
                result = db.execute('''INSERT INTO reminders(target_entity_id,platform,session_type,content,
                    cron_or_once,next_run_at,enabled,created_at) SELECT ?,?,?,?,?,?,?,?
                    WHERE NOT EXISTS (SELECT 1 FROM reminders WHERE target_entity_id=? AND platform=?
                    AND session_type=? AND content=?)''', (*values, *values[:4]))
                stats['reminders'] += result.rowcount
        return stats


def migrate_interactions(source, target, dry_run=False):
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or not target.is_file() or source == target:
        raise ValueError('source and existing V2 database must be different files')
    messages = []
    with read_legacy(source) as legacy:
        legacy.row_factory = sqlite3.Row
        for row in legacy.execute('SELECT * FROM interaction_messages ORDER BY occurred_at, rowid'):
            scope = re.fullmatch(r'qq:(private|group):([0-9]+)', row['scope'])
            role = row['role']
            account = row['account']
            if (not scope or role not in {'user', 'assistant'} or not re.fullmatch(r'[0-9]+', account)
                    or (scope[1] == 'private' and account != scope[2]) or not row['message_id']
                    or not row['text'].strip() or not math.isfinite(row['occurred_at']) or row['occurred_at'] <= 0):
                raise ValueError(f'unsupported interaction record at position {len(messages) + 1}')
            meta = {
                'source': 'legacy_life', 'session_type': scope[1], 'platform_msg_id': row['message_id'],
                'reply_to_id': row['reply_to'], 'mentioned': bool(row['addressed']),
                'legacy_account': account, 'legacy_session_id': row['session_id'],
                'legacy_evaluation': row['evaluation'],
            }
            messages.append((scope[2], 'qq', account if role == 'user' else 'dafeiyu',
                             'in' if role == 'user' else 'out', row['text'],
                             json.dumps(meta, ensure_ascii=False),
                             timestamp(datetime.fromtimestamp(row['occurred_at'], timezone.utc))))

    stats = dict(dry_run=dry_run, source_rows=len(messages), imported=0)
    if not messages:
        return stats
    # The complete legacy history predates the V2 timeline. Negative IDs keep live IDs and reply ordering intact.
    rows = [(index, *message) for index, message in enumerate(messages, start=-len(messages))]
    with closing(sqlite3.connect(':memory:' if dry_run else target, timeout=10)) as db:
        if dry_run:
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=10)) as existing:
                existing.backup(db)
        with db:
            db.execute('BEGIN IMMEDIATE')
            stored = db.execute('''SELECT id, session_id, platform, sender_id, direction, content, meta_json, created_at
                FROM messages WHERE id < 0 AND CASE WHEN json_valid(meta_json) THEN
                    json_extract(meta_json, '$.source') END = 'legacy_life' ORDER BY id''').fetchall()
            if stored == rows:
                return stats
            if stored:
                raise ValueError('the V2 database already contains a different historical import')
            if db.execute('''SELECT 1 FROM messages WHERE julianday(created_at) IS NULL
                    OR julianday(created_at) <= julianday(?) LIMIT 1''', (messages[-1][-1],)).fetchone():
                raise ValueError('legacy and V2 message timelines overlap; reconcile before importing')
            db.executemany('''INSERT INTO messages
                (id, session_id, platform, sender_id, direction, content, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', rows)
            stats['imported'] = len(rows)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / 'data/legacy_snapshot/life.sqlite3')
    parser.add_argument('--target', type=Path, default=ROOT / 'data/dafeiyu.sqlite3')
    parser.add_argument('--owner-qq')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--include-today-reminders', action='store_true')
    parser.add_argument('--history-only', action='store_true', help='Migrate historical interactions without changing reminders')
    args = parser.parse_args()
    try:
        if args.history_only:
            stats = migrate_interactions(args.source, args.target, args.dry_run)
        else:
            owner = args.owner_qq or owner_from_config(ROOT / 'data/config.yaml')
            stats = migrate(args.source, args.target, owner, args.dry_run, args.include_today_reminders)
        print(json.dumps(stats))
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        parser.exit(1, f'Migration failed: {exc}\n')


if __name__ == '__main__':
    main()
