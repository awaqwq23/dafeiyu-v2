import json
import sqlite3

import pytest

from core.db import Database
from tools.import_legacy_knowledge import migrate


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    schemas = {
        "memory.db": "CREATE TABLE paragraphs(hash TEXT,content TEXT,metadata TEXT,is_deleted INTEGER,expires_at REAL)",
        "people.db": "CREATE TABLE facts(id TEXT,person TEXT,scene TEXT,text TEXT,updated REAL,expires REAL); CREATE TABLE conversation_memories(id TEXT,scene TEXT,content TEXT)",
        "companion.db": "CREATE TABLE memories(id TEXT,content TEXT,metadata TEXT,scope TEXT,session_id TEXT,platform TEXT,validity_status TEXT)",
    }
    for name, schema in schemas.items():
        with sqlite3.connect(root / name) as db:
            db.executescript(schema)
    with sqlite3.connect(root / "memory.db") as db:
        db.executemany("INSERT INTO paragraphs VALUES (?,?,?,?,?)", [
            ("a", "private astronomy", '{"chat_id":"qq:private:42"}', 0, None),
            ("b", "unknown astronomy", '{}', 0, None),
            ("c", "deleted astronomy", '{}', 1, None),
            ("d", "expired astronomy", '{}', 0, 1),
        ])
    with sqlite3.connect(root / "people.db") as db:
        db.execute("INSERT INTO facts VALUES ('f','p','qq:group:9','group astronomy',1,0)")
    with sqlite3.connect(root / "companion.db") as db:
        db.execute("INSERT INTO memories VALUES ('m','companion astronomy','{}','private','dafeiyu-qq:FriendMessage:42','dafeiyu-qq','active')")
    return root


def test_scoped_searchable_archive_and_idempotence(source, tmp_path):
    target = tmp_path / "staging.sqlite3"
    result = migrate(source, target, dry_run=False)
    assert result == {"discovered": 4, "imported": 4, "duplicates": 0}
    assert migrate(source, target, dry_run=False) == {"discovered": 4, "imported": 0, "duplicates": 4}
    with Database(target) as db:
        hits = db.search_episodes("astronomy", limit=20)
        assert len(hits) == 4
        assert all(row["source"] == "legacy_private" for row in hits)
        by_text = {row["summary"]: row for row in hits}
        assert "entity:qq:42" in json.loads(by_text["private astronomy"]["tags"])
        assert "entity:qq:42" in json.loads(by_text["companion astronomy"]["tags"])
        assert not any(tag.startswith("entity:") for tag in json.loads(by_text["group astronomy"]["tags"]))
        assert json.loads(by_text["group astronomy"]["inner_thought"])["ownership"]["person"] == "p"
        assert db.list_rows("messages") == []
        assert db.list_rows("relations") == []


def test_dry_run_and_source_preserved(source, tmp_path):
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    target = tmp_path / "absent" / "staging.sqlite3"
    assert migrate(source, target)["imported"] == 4
    assert not target.parent.exists()
    assert before == {p.name: p.read_bytes() for p in source.iterdir()}


def test_failure_rolls_back_whole_batch(source, tmp_path):
    target = tmp_path / "staging.sqlite3"
    with Database(target) as db:
        db.insert("episodes", source="manual", summary="keep")
    with sqlite3.connect(source / "companion.db") as db:
        db.execute("UPDATE memories SET metadata='invalid json'")
    with pytest.raises(ValueError):
        migrate(source, target, dry_run=False)
    with Database(target) as db:
        assert len(db.list_rows("episodes")) == 1
        assert db.list_rows("episodes")[0]["summary"] == "keep"


def test_dry_run_copies_target_and_noop_rerun_does_not_update(source, tmp_path):
    target = tmp_path / "staging.sqlite3"
    migrate(source, target, dry_run=False)
    with sqlite3.connect(target) as db:
        db.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON episodes BEGIN SELECT RAISE(ABORT,'unexpected update'); END")
    before = target.read_bytes()
    assert migrate(source, target)["imported"] == 0
    assert target.read_bytes() == before
    assert migrate(source, target, dry_run=False)["imported"] == 0


def test_same_text_with_different_ownership_remains_separate(source, tmp_path):
    with sqlite3.connect(source / "companion.db") as db:
        db.execute("ALTER TABLE memories ADD COLUMN owner_bot_id TEXT")
        db.execute("ALTER TABLE memories ADD COLUMN visibility TEXT")
        db.execute("UPDATE memories SET owner_bot_id='bot-a',visibility='private'")
        db.execute("INSERT INTO memories SELECT 'other',content,metadata,scope,session_id,platform,validity_status,'bot-b',visibility FROM memories WHERE id='m'")
        db.execute("INSERT INTO memories SELECT 'third',content,metadata,scope,session_id,platform,validity_status,owner_bot_id,'restricted' FROM memories WHERE id='m'")
    target = tmp_path / "staging.sqlite3"
    assert migrate(source, target, dry_run=False)["imported"] == 6
    with Database(target) as db:
        assert len(db.search_episodes("companion astronomy", limit=20)) >= 3
