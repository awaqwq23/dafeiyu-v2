"""Import a frozen MaiBot SQLite snapshot; only aggregate counts are printed.

Naive MaiBot datetimes are Asia/Shanghai. Supply the bot QQ explicitly.
Historical IDs are allocated below existing IDs without changing existing rows.
Readers combining multiple imports must order by created_at and id.
"""
import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

SHANGHAI = timezone(timedelta(hours=8))


def _account(value):
    value = str(value or '')
    if not re.fullmatch(r'[0-9]+', value):
        raise ValueError('invalid QQ identity in source')
    return value


def _stamp(value):
    stamp = datetime.fromisoformat(str(value))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=SHANGHAI)
    if stamp.timestamp() <= 0:
        raise ValueError('invalid source timestamp')
    return stamp.astimezone(timezone.utc).isoformat(timespec='microseconds')


def import_messages(source, target, bot_qq, *, dry_run=True):
    source, target = Path(source).resolve(), Path(target).resolve()
    bot_qq = _account(bot_qq)
    if source == target or not source.is_file() or not target.is_file():
        raise ValueError('source and existing target must be different files')
    records = []
    excluded = 0
    unresolved = 0
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as old:
        old.row_factory = sqlite3.Row
        if [r[0] for r in old.execute('PRAGMA integrity_check')] != ['ok']:
            raise ValueError('source integrity check failed')
        sessions = {r['session_id']: dict(r) for r in old.execute('SELECT * FROM chat_sessions')}
        for row in old.execute("SELECT * FROM mai_messages WHERE lower(platform)='qq' ORDER BY id"):
            row = dict(row)
            if str(row.get('account_id') or '') != bot_qq:
                excluded += 1
                continue
            if not re.fullmatch(r'[0-9]+', str(row['user_id'] or '')):
                unresolved += 1
                continue
            sender = _account(row['user_id'])
            outgoing = sender == bot_qq
            group = row.get('group_id')
            session = sessions.get(row['session_id'], {})
            if group:
                session_type, peer = 'group', _account(group)
                if session.get('group_id') and str(session['group_id']) != peer:
                    raise ValueError('source group route conflict')
            else:
                session_type = 'private'
                peer = _account(session.get('user_id') if outgoing else sender)
                if peer == bot_qq:
                    unresolved += 1
                    continue
                if session.get('group_id'):
                    raise ValueError('private recipient cannot be resolved')
                if session.get('user_id') and str(session['user_id']) != peer:
                    raise ValueError('source private route conflict')
            # Fingerprint includes every source column, including raw message bytes.
            encoded = json.dumps(row, sort_keys=True, ensure_ascii=False,
                                 default=lambda v: {'bytes': v.hex()}, separators=(',', ':'))
            fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
            meta = dict(source='maibot', historical=True, session_type=session_type,
                        platform_msg_id=str(row['message_id']), reply_to_id=row.get('reply_to'),
                        mentioned=bool(row.get('is_mentioned') or row.get('is_at')),
                        legacy_row_id=row['id'], legacy_fingerprint=fingerprint,
                        legacy_session_id=row['session_id'], legacy_account_id=row.get('account_id'))
            if not row['message_id']:
                raise ValueError('missing platform message ID')
            records.append((_stamp(row['timestamp']), row['id'], peer,
                            'dafeiyu' if outgoing else sender,
                            row.get('user_cardname') or row.get('user_nickname') or '',
                            'out' if outgoing else 'in', row.get('processed_plain_text') or '', meta))
    records.sort(key=lambda r: (r[0], r[1]))
    stats = dict(source_rows=len(records) + excluded + unresolved, selected_rows=len(records), excluded_rows=excluded, unresolved_rows=unresolved,
                 imported=0, already_imported=0, duplicate_existing=0, dry_run=dry_run)
    with closing(sqlite3.connect(':memory:' if dry_run else target, timeout=30)) as db:
        if dry_run:
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as original:
                original.backup(db)
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('target integrity check failed')
            known = {}
            for (raw,) in db.execute("SELECT meta_json FROM messages WHERE json_valid(meta_json) AND json_extract(meta_json,'$.source')='maibot'"):
                meta = json.loads(raw)
                key = meta['legacy_row_id']
                if key in known:
                    raise ValueError('duplicate imported source row')
                known[key] = meta['legacy_fingerprint']
            platform_keys, content_keys = set(), set()
            for session_id, sender, direction, content, raw, stamp in db.execute(
                    "SELECT session_id,sender_id,direction,content,meta_json,created_at FROM messages WHERE platform='qq'"):
                try:
                    meta = json.loads(raw or '{}')
                except (ValueError, TypeError):
                    meta = {}
                kind = meta.get('session_type', 'private')
                key = (session_id, kind, direction)
                if meta.get('platform_msg_id'):
                    platform_keys.add((*key, str(meta['platform_msg_id'])))
                content_keys.add((*key, sender, content, _stamp(stamp)))
            pending = []
            for record in records:
                meta = record[-1]
                previous = known.get(meta['legacy_row_id'])
                if previous is not None:
                    if previous != meta['legacy_fingerprint']:
                        raise ValueError('previously imported source row changed')
                    stats['already_imported'] += 1
                else:
                    stamp, _, peer, sender, _, direction, text, meta = record
                    key = (peer, meta['session_type'], direction)
                    if ((*key, meta['platform_msg_id']) in platform_keys or
                            (*key, sender, text, stamp) in content_keys):
                        stats['duplicate_existing'] += 1
                        continue
                    pending.append(record)
            next_id = min(0, db.execute('SELECT coalesce(min(id),0) FROM messages').fetchone()[0]) - len(pending)
            for stamp, _, peer, sender, name, direction, text, meta in pending:
                db.execute('''INSERT INTO messages
                    (id,session_id,platform,sender_id,sender_name,direction,content,meta_json,created_at)
                    VALUES (?,?,'qq',?,?,?,?,?,?)''',
                    (next_id, peer, sender, name, direction, text, json.dumps(meta, ensure_ascii=False), stamp))
                next_id += 1
            stats['imported'] = len(pending)
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('result integrity check failed')
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--target', required=True, type=Path)
    parser.add_argument('--bot-qq', required=True)
    parser.add_argument('--apply', action='store_true', help='Write target; default is an in-memory dry run')
    args = parser.parse_args()
    try:
        print(json.dumps(import_messages(args.source, args.target, args.bot_qq, dry_run=not args.apply)))
    except (ValueError, sqlite3.Error, KeyError, TypeError, OverflowError):
        parser.exit(1, 'Import failed: source/schema/mapping validation failed; no message data printed.\n')


if __name__ == '__main__':
    main()
