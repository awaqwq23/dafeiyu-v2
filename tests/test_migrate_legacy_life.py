import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from tools.migrate_legacy_life import SHANGHAI, migrate, owner_from_config


class LifeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / 'life.sqlite3'
        self.target = Path(self.temp.name) / 'v2.sqlite3'
        self.now = datetime(2026, 12, 4, 12, tzinfo=SHANGHAI)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript('''
                CREATE TABLE affinity_people(platform,account,name,score,owner,interactions,note);
                CREATE TABLE delivered_greetings(user_id,sent_at);
                CREATE TABLE durable_reminders(scope,body,due,repeat,state);
            ''')
            db.executemany('INSERT INTO affinity_people VALUES(?,?,?,?,?,?,?)', [
                ('qq','100','Owner',10,0,2,'owner note'),
                ('qq','200','Friend',80,0,5,'friend note'),
                ('qq','300','New',1,0,1,''),
                ('qq','400','Flag owner',120,1,0,''),
                ('wechat','500','Other',99,0,0,''),
                ('qq','not-numeric','Invalid',99,0,0,''),
            ])
            db.executemany('INSERT INTO delivered_greetings VALUES(?,?)', [
                ('300',self.now.timestamp()), ('600',(self.now-timedelta(days=8)).timestamp()),
                ('700',self.now.timestamp()), ('bad',self.now.timestamp()),
            ])
            due = (self.now-timedelta(days=2, hours=3)).timestamp()
            db.executemany('INSERT INTO durable_reminders VALUES(?,?,?,?,?)', [
                ('qq:private:200','daily',due,'daily','active'),
                ('qq:group:888','once',due,'','active'),
                ('qq:private:200','inactive',due,'','sent'),
                ('wechat:private:200','other',due,'','active'),
            ])

    def run_migration(self, **kwargs):
        return migrate(self.source, self.target, '100', now=self.now, **kwargs)

    def test_dry_run_and_idempotence(self):
        before = self.source.read_bytes()
        stats = self.run_migration(dry_run=True)
        self.assertEqual((stats['relations'],stats['reminders']), (5,2))
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), before)
        self.run_migration()
        target_before = self.target.read_bytes()
        self.assertEqual(self.run_migration(dry_run=True)['relations'], 0)
        self.assertEqual(self.target.read_bytes(), target_before)
        stats = self.run_migration()
        self.assertEqual((stats['relations'],stats['reminders']), (0,0))
        with closing(sqlite3.connect(self.target)) as db, db:
            people = {r[0]:r[1:] for r in db.execute('SELECT entity_id,role,affinity,profile_json FROM relations')}
            self.assertEqual(people['100'][0], 'owner')
            self.assertEqual(people['200'][:2], ('close_friend',.8))
            self.assertEqual(people['300'][:2], ('friend',.45))
            self.assertEqual(people['400'][:2], ('owner',1))
            self.assertTrue(json.loads(people['700'][2])['greeting_opt_in'])
            reminders = {r[0]:r[1:] for r in db.execute('SELECT content,cron_or_once,next_run_at,session_type FROM reminders')}
            self.assertEqual(reminders['daily'], ('0 9 * * *','2026-12-05T09:00:00+08:00','private'))
            self.assertEqual(reminders['once'][0], 'once')
            self.assertEqual(reminders['once'][2], 'group')

    def test_preserve_existing_affinity_owner_and_profile(self):
        self.run_migration()
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute('UPDATE relations SET role=?,affinity=?,profile_json=? WHERE entity_id=?',
                       ('owner',.99,json.dumps({'existing':'keep'}),'300'))
        self.run_migration()
        with closing(sqlite3.connect(self.target)) as db, db:
            role, affinity, profile = db.execute("SELECT role,affinity,profile_json FROM relations WHERE entity_id='300'").fetchone()
            self.assertEqual((role,affinity),('owner',.99))
            self.assertEqual(json.loads(profile)['existing'],'keep')

    def test_explicit_today_flag_keeps_due(self):
        self.run_migration(include_today_reminders=True)
        with closing(sqlite3.connect(self.target)) as db, db:
            due = db.execute("SELECT next_run_at FROM reminders WHERE content='daily'").fetchone()[0]
            self.assertEqual(due, '2026-12-02T09:00:00+08:00')

    def test_owner_config(self):
        path = Path(self.temp.name) / 'config.yaml'
        path.write_text("owner:\n  qq_id: '123'\nplatforms:\n  qq_id: '456'\n",encoding='utf-8')
        self.assertEqual(owner_from_config(path),'123')

    def test_interactions_join_the_existing_history_once(self):
        from core.db import Database, timestamp
        from tools.migrate_legacy_life import migrate_interactions

        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('''CREATE TABLE interaction_messages (
                scope, account, message_id, session_id, text, occurred_at, role, addressed, evaluation, reply_to
            )''')
            earlier = (self.now - timedelta(hours=1)).timestamp()
            db.executemany('INSERT INTO interaction_messages VALUES (?,?,?,?,?,?,?,?,?,?)', [
                ('qq:private:200', '200', '2001', 'old-private', '历史海豚记忆', earlier, 'user', 1, None, ''),
                ('qq:private:200', '200', '2002', 'old-private', '收到', earlier + 1, 'assistant', 0, None, '2001'),
                ('qq:group:800', '300', '3001', 'old-group', '群聊旧消息', earlier, 'user', 1, None, ''),
            ])
        source_before = self.source.read_bytes()
        with Database(self.target) as db:
            live_id = db.insert('messages', platform='qq', session_id='200', direction='in',
                                content='新版来信', created_at=timestamp(self.now))
        db_before = self.target.read_bytes()
        self.assertEqual(migrate_interactions(self.source, self.target, dry_run=True)['imported'], 3)
        self.assertEqual(self.target.read_bytes(), db_before)
        self.assertEqual(migrate_interactions(self.source, self.target)['imported'], 3)
        self.assertEqual(migrate_interactions(self.source, self.target)['imported'], 0)
        with closing(sqlite3.connect(self.target)) as connection, connection:
            connection.execute("INSERT INTO messages(id,meta_json,created_at) VALUES(-100,?,?)",
                               (json.dumps({'source': 'maibot', 'historical': True}), timestamp(self.now)))
        self.assertEqual(migrate_interactions(self.source, self.target)['imported'], 0)
        self.assertEqual(self.source.read_bytes(), source_before)
        with Database(self.target) as db:
            rows = db.recent_messages('qq', '200', 10)
            self.assertEqual([row['direction'] for row in rows], ['in', 'out', 'in'])
            self.assertEqual(rows[-1]['id'], live_id)
            self.assertEqual(json.loads(rows[1]['meta_json'])['reply_to_id'], '2001')
            self.assertEqual(db.find_message_by_platform_id('qq', '200', '2001')['content'], '历史海豚记忆')
            self.assertIsNone(db.find_message_by_platform_id('qq', '200', '3001'))
            group = db.find_message_by_platform_id('qq', '800', '3001')
            self.assertEqual(json.loads(group['meta_json'])['session_type'], 'group')
            self.assertEqual(db.query("SELECT rowid FROM messages_fts WHERE messages_fts MATCH '海豚记'"),
                             [{'rowid': rows[0]['id']}])
            self.assertEqual(db.query('SELECT COUNT(*) AS n FROM outbox'), [{'n': 0}])
            self.assertGreater(db.insert('messages', content='之后'), live_id)

    def test_history_import_preserves_v2_on_failure(self):
        from core.db import Database, timestamp
        from tools.migrate_legacy_life import migrate_interactions

        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('''CREATE TABLE interaction_messages (
                scope, account, message_id, session_id, text, occurred_at, role, addressed, evaluation, reply_to
            )''')
            for index in (0, 1):
                db.execute('INSERT INTO interaction_messages VALUES (?,?,?,?,?,?,?,?,?,?)',
                           ('qq:private:200', '200', str(index), 'old', '历史', self.now.timestamp()+index,
                            'user', 1, None, ''))
        with Database(self.target) as db:
            live_id = db.insert('messages', created_at=timestamp(self.now))
            with self.assertRaisesRegex(ValueError, 'overlap'):
                migrate_interactions(self.source, self.target)
            db.update('messages', live_id, created_at=timestamp(self.now+timedelta(seconds=2)))
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute('''CREATE TRIGGER block_second BEFORE INSERT ON messages WHEN NEW.id=-1
                          BEGIN SELECT RAISE(ABORT, 'test interruption'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'test interruption'):
            migrate_interactions(self.source, self.target)
        with closing(sqlite3.connect(self.target)) as db, db:
            self.assertEqual(db.execute('SELECT id FROM messages').fetchall(), [(live_id,)])
            db.execute('DROP TRIGGER block_second')
        self.assertEqual(migrate_interactions(self.source, self.target)['imported'], 2)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE interaction_messages SET text='changed' WHERE message_id='0'")
        with self.assertRaisesRegex(ValueError, 'different historical import'):
            migrate_interactions(self.source, self.target)


if __name__ == '__main__':
    unittest.main()

