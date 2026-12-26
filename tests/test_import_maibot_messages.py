import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from tools.import_maibot_messages import import_messages


class ImportMessagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / 'mai.db'
        self.target = Path(self.temp.name) / 'v2.db'
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript('''CREATE TABLE mai_messages(id INTEGER PRIMARY KEY,message_id,timestamp,
                platform,account_id,user_id,user_nickname,user_cardname,group_id,session_id,
                reply_to,is_mentioned,is_at,processed_plain_text,raw_content);
                CREATE TABLE chat_sessions(session_id,user_id,group_id);
                INSERT INTO chat_sessions VALUES ('p','200',NULL),('g',NULL,'300');''')
            db.executemany('INSERT INTO mai_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
                (1,'a','2026-12-01 09:00:00','qq','100','200','peer',None,None,'p',None,0,0,'hello',b'x'),
                (2,'b','2026-12-01 09:01:00','qq','100','100','bot',None,None,'p','a',0,0,'reply',b'y'),
                (3,'c','2026-12-01 09:02:00','qq','100','201','member',None,'300','g',None,1,0,'group',b'z')])
        with closing(sqlite3.connect(self.target)) as db, db:
            db.executescript('''CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,platform,
                sender_id,sender_name,direction,content,meta_json,created_at);
                INSERT INTO messages VALUES(-5460,'existing','qq','x','x','in','original','{}','2026-12-02');
                INSERT INTO messages VALUES(1,'live','qq','x','x','in','live','{}','2026-12-04');''')

    def run_import(self, **kw):
        return import_messages(self.source, self.target, '100', **kw)

    def test_mapping_dry_run_and_idempotence(self):
        before = self.target.read_bytes()
        self.assertEqual(self.run_import()['imported'], 3)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self.run_import(dry_run=False)['imported'], 3)
        with closing(sqlite3.connect(self.target)) as db, db:
            rows = db.execute('SELECT session_id,sender_id,direction,created_at,meta_json FROM messages WHERE id < -5460 ORDER BY id').fetchall()
            self.assertEqual([r[:3] for r in rows], [('200','200','in'),('200','dafeiyu','out'),('300','201','in')])
            self.assertEqual(rows[0][3], '2026-12-01T01:00:00.000000+00:00')
            self.assertTrue(json.loads(rows[0][4])['historical'])
            self.assertEqual(db.execute('SELECT content FROM messages WHERE id=-5460').fetchone()[0], 'original')
            self.assertEqual(db.execute('SELECT max(id) FROM messages').fetchone()[0], 1)
        self.assertEqual(self.run_import(dry_run=False)['imported'], 0)

    def test_changed_original_rolls_back(self):
        self.run_import(dry_run=False)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('UPDATE mai_messages SET raw_content=? WHERE id=2', (b'changed',))
        before = self.target.read_bytes()
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.run_import(dry_run=False)
        self.assertEqual(self.target.read_bytes(), before)

    def test_unresolved_outgoing_recipient_fails(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("DELETE FROM chat_sessions WHERE session_id='p'")
        with self.assertRaises(ValueError):
            self.run_import()

    def test_other_bot_is_excluded(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE mai_messages SET account_id='999' WHERE id=1")
        stats = self.run_import()
        self.assertEqual((stats['selected_rows'], stats['excluded_rows']), (2, 1))

    def test_same_platform_id_keeps_distinct_source_rows(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE mai_messages SET message_id='same'")
        self.assertEqual(self.run_import(dry_run=False)['imported'], 3)
        self.assertEqual(self.run_import(dry_run=False)['already_imported'], 3)


    def test_existing_platform_and_content_duplicates_are_preserved(self):
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("INSERT INTO messages VALUES(-1,'200','qq','200','peer','in','old',?,?)",
                       (json.dumps(dict(platform_msg_id='a', session_type='private')), '2026-12-01T01:00:00+00:00'))
            db.execute("INSERT INTO messages VALUES(-2,'200','qq','dafeiyu','bot','out','reply','{}',?)",
                       ('2026-12-01T01:01:00+00:00',))
        stats = self.run_import(dry_run=False)
        self.assertEqual((stats['imported'], stats['duplicate_existing']), (1, 2))

    def test_unresolved_sender_and_self_recipient_are_counted(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE mai_messages SET user_id='system' WHERE id=3")
            db.execute("UPDATE chat_sessions SET user_id='100' WHERE session_id='p'")
            db.execute("DELETE FROM mai_messages WHERE id=1")
        stats = self.run_import()
        self.assertEqual((stats['selected_rows'], stats['unresolved_rows']), (0, 2))
