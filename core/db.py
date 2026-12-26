"""SQLite storage, searchable episodes, and verified rolling snapshots."""

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Lock, RLock
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS relations (
    entity_id TEXT PRIMARY KEY, platform TEXT, display_name TEXT, role TEXT,
    affinity REAL DEFAULT 0, profile_json TEXT, style_notes TEXT,
    last_interaction_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, session_id TEXT, platform TEXT, sender_id TEXT,
    sender_name TEXT, direction TEXT, content TEXT, meta_json TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY, source TEXT, title TEXT, summary TEXT,
    inner_thought TEXT, emotion TEXT, tags TEXT, importance REAL DEFAULT 0,
    url TEXT, shared_with_owner INTEGER DEFAULT 0, created_at TEXT
);
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY, target_entity_id TEXT, platform TEXT, topic TEXT,
    context_hint TEXT, due_after TEXT, status TEXT DEFAULT 'pending',
    created_at TEXT, completed_at TEXT, outbox_id INTEGER
);
CREATE TABLE IF NOT EXISTS evolution_pool (
    id INTEGER PRIMARY KEY, kind TEXT, content TEXT, source_ref TEXT,
    status TEXT DEFAULT 'pending', weight REAL DEFAULT 1, created_at TEXT, reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, platform TEXT, target_id TEXT, session_type TEXT,
    bubbles_json TEXT, attachments_json TEXT DEFAULT '[]', reason TEXT, status TEXT DEFAULT 'pending',
    created_at TEXT, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS owner_tasks (
    id INTEGER PRIMARY KEY, command TEXT, status TEXT DEFAULT 'pending',
    result_summary TEXT, created_at TEXT, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS budget_ledger (
    id INTEGER PRIMARY KEY, model TEXT, tier TEXT, task_type TEXT, prompt_tokens INTEGER,
    completion_tokens INTEGER, multiplier REAL, credits_used REAL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS activity_feed (
    id INTEGER PRIMARY KEY, event_type TEXT, platform TEXT, title TEXT,
    detail TEXT, level TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY, target_entity_id TEXT, platform TEXT, session_type TEXT,
    content TEXT, cron_or_once TEXT, next_run_at TEXT, enabled INTEGER DEFAULT 1,
    last_sent_at TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS stickers (
    id INTEGER PRIMARY KEY, name TEXT, file_path TEXT, tags TEXT, emotion TEXT,
    category TEXT DEFAULT '', ocr_text TEXT DEFAULT '',
    use_count INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1, created_at TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL, action_type TEXT NOT NULL DEFAULT 'comment',
    target_id TEXT NOT NULL DEFAULT '', target_title TEXT NOT NULL DEFAULT '',
    target_url TEXT NOT NULL DEFAULT '', content TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending', result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, published_at TEXT
);
CREATE TABLE IF NOT EXISTS daily_routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'custom',
    schedule_time TEXT NOT NULL DEFAULT '09:00', prompt TEXT NOT NULL,
    target_platform TEXT NOT NULL DEFAULT 'qq', enabled INTEGER NOT NULL DEFAULT 1,
    last_run_date TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(platform, session_id, id DESC);
CREATE INDEX IF NOT EXISTS messages_inbound_event ON messages(
    platform, session_id, sender_id,
    json_extract(CASE WHEN json_valid(meta_json) THEN meta_json END, '$.platform_msg_id')
) WHERE direction='in';
CREATE INDEX IF NOT EXISTS episodes_source ON episodes(source, id DESC);
CREATE INDEX IF NOT EXISTS ledger_created ON budget_ledger(julianday(created_at));
CREATE INDEX IF NOT EXISTS followups_due ON followups(status, julianday(due_after));
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(enabled, julianday(next_run_at));
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(platform, status, id);
CREATE INDEX IF NOT EXISTS evolution_status ON evolution_pool(status, weight DESC, id DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, sender_name, content='messages', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content, sender_name)
    VALUES (new.id, new.content, new.sender_name);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, sender_name)
    VALUES ('delete', old.id, old.content, old.sender_name);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, sender_name)
    VALUES ('delete', old.id, old.content, old.sender_name);
    INSERT INTO messages_fts(rowid, content, sender_name)
    VALUES (new.id, new.content, new.sender_name);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    title, summary, inner_thought, tags, content='episodes', content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
    INSERT INTO episodes_fts(rowid, title, summary, inner_thought, tags)
    VALUES (new.id, new.title, new.summary, new.inner_thought, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, title, summary, inner_thought, tags)
    VALUES ('delete', old.id, old.title, old.summary, old.inner_thought, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, title, summary, inner_thought, tags)
    VALUES ('delete', old.id, old.title, old.summary, old.inner_thought, old.tags);
    INSERT INTO episodes_fts(rowid, title, summary, inner_thought, tags)
    VALUES (new.id, new.title, new.summary, new.inner_thought, new.tags);
END;
"""

KEYS = {"kv_state": "key", "relations": "entity_id"}
TABLES = (*KEYS, "messages", "episodes", "followups", "evolution_pool", "outbox",
          "owner_tasks", "budget_ledger", "activity_feed", "reminders", "stickers", "drafts", "daily_routines")
BACKUPS = "dafeiyu-auto-*.sqlite3"
CJK = re.compile(r"[\u3400-\u9fff]+")


def timestamp(value: datetime | None = None) -> str:
    value = value or datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("timestamps must have a timezone")
    return value.astimezone(UTC).isoformat()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _value(value):
    if isinstance(value, (dict, list, tuple)):
        return _json(value)
    if isinstance(value, datetime):
        return timestamp(value)
    return value


def _has_tag(stored: str | None, tag: str) -> bool:
    return tag.casefold() in {value.casefold() for value in parse_tags(stored)}


def parse_tags(stored: str | None) -> list[str]:
    if not stored:
        return []
    try:
        parsed = json.loads(stored)
    except ValueError:
        return [part.strip() for part in re.split(r"[,，;|]", stored) if part.strip()]
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    return [str(parsed)]


class Database:
    def __init__(self, path: str | Path = "data/dafeiyu.sqlite3", *, backup_dir: str | Path | None = None):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        env_backup = os.getenv("DAFEIYU_BACKUP_DIR", "").strip()
        self.backup_dir = Path(backup_dir or env_backup).resolve() if (backup_dir or env_backup) else (self.path.parent / "backups")
        self._lock = RLock()
        self._backup_lock = Lock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.create_function("has_tag", 2, _has_tag, deterministic=True)
        try:
            mode = os.getenv("DAFEIYU_SQLITE_JOURNAL_MODE", "WAL").strip().upper()
            if mode not in {"WAL", "DELETE", "TRUNCATE"}:
                mode = "WAL"
            self._connection.execute("PRAGMA busy_timeout=5000")
            self._connection.execute(f"PRAGMA journal_mode={mode}")
            self._connection.execute("PRAGMA foreign_keys=ON")
            existing_fts = {
                row["name"] for row in self._connection.execute(
                    "SELECT name FROM sqlite_master WHERE name IN ('episodes_fts', 'messages_fts')"
                )
            }
            self._connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            for table in ("episodes_fts", "messages_fts"):
                if table not in existing_fts:
                    self._connection.execute(f"INSERT INTO {table}({table}) VALUES ('rebuild')")
            if 'outbox_id' not in {row['name'] for row in self._connection.execute('PRAGMA table_info(followups)')}:
                self._connection.execute('ALTER TABLE followups ADD COLUMN outbox_id INTEGER')
            if 'attachments_json' not in {row['name'] for row in self._connection.execute('PRAGMA table_info(outbox)')}:
                self._connection.execute("ALTER TABLE outbox ADD COLUMN attachments_json TEXT DEFAULT '[]'")
            sticker_cols = {row['name'] for row in self._connection.execute('PRAGMA table_info(stickers)')}
            if 'category' not in sticker_cols:
                self._connection.execute("ALTER TABLE stickers ADD COLUMN category TEXT DEFAULT ''")
            if 'ocr_text' not in sticker_cols:
                self._connection.execute("ALTER TABLE stickers ADD COLUMN ocr_text TEXT DEFAULT ''")
            self._connection.commit()
            self.cleanup_old_backups_on_startup()
        except BaseException:
            self._connection.close()
            raise
        self._columns = {
            table: {row["name"] for row in self._connection.execute(f"PRAGMA table_info({table})")}
            for table in TABLES
        }

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def transaction(self):
        """Group reads and writes so a failed operation rolls back the entire batch."""
        with self._lock:
            if self._connection.in_transaction:
                yield
                return
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def query(self, sql: str, params=()) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._connection.execute(sql, params)]

    def _validate(self, table: str, columns=()) -> None:
        if table not in self._columns or not self._columns[table].issuperset(columns):
            raise ValueError("unknown database table or column")

    def insert(self, table: str, **values) -> int:
        self._validate(table, values)
        if "created_at" in self._columns[table]:
            values.setdefault("created_at", timestamp())
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        sql = f"INSERT INTO {table} ({columns}) VALUES ({placeholders})" if values else f"INSERT INTO {table} DEFAULT VALUES"
        with self.transaction():
            return self._connection.execute(sql, tuple(map(_value, values.values()))).lastrowid

    def get(self, table: str, key) -> dict | None:
        self._validate(table)
        rows = self.query(f"SELECT * FROM {table} WHERE {KEYS.get(table, 'id')} = ?", (key,))
        return rows[0] if rows else None

    def list_rows(self, table: str, *, limit: int = 50, **filters) -> list[dict]:
        self._validate(table, filters)
        conditions = " AND ".join(f"{key} IS ?" for key in filters) or "1"
        order = "julianday(created_at) DESC, id" if table == "messages" else KEYS.get(table, "id")
        return self.query(
            f"SELECT * FROM {table} WHERE {conditions} ORDER BY {order} DESC LIMIT ?",
            (*map(_value, filters.values()), max(0, limit)),
        )

    def update(self, table: str, key, **values) -> bool:
        self._validate(table, values)
        if not values:
            return False
        assignments = ", ".join(f"{column} = ?" for column in values)
        with self.transaction():
            cursor = self._connection.execute(
                f"UPDATE {table} SET {assignments} WHERE {KEYS.get(table, 'id')} = ?",
                (*map(_value, values.values()), key),
            )
            return bool(cursor.rowcount)

    def delete(self, table: str, key) -> bool:
        self._validate(table)
        with self.transaction():
            cursor = self._connection.execute(f"DELETE FROM {table} WHERE {KEYS.get(table, 'id')} = ?", (key,))
            return bool(cursor.rowcount)

    def set_state(self, key: str, value) -> None:
        with self.transaction():
            self._connection.execute(
                """INSERT INTO kv_state VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET
                   value_json=excluded.value_json, updated_at=excluded.updated_at""",
                (key, _json(value), timestamp()),
            )

    def get_state(self, key: str, default=None):
        row = self.get("kv_state", key)
        return json.loads(row["value_json"]) if row else default

    def claim_social_write(self, hours: float) -> bool:
        if not hours:
            return True
        with self.transaction():
            now = datetime.now(UTC)
            due = self.get_state("next_social_write_at")
            if due and now < datetime.fromisoformat(due):
                return False
            self.set_state("next_social_write_at", timestamp(now + timedelta(hours=hours)))
            return True

    def add_draft(self, platform: str, content: str, *, action_type="comment",
                  target_id="", target_title="", target_url="", reason="") -> int:
        return self.insert("drafts", platform=platform, content=content, action_type=action_type,
                           target_id=target_id, target_title=target_title, target_url=target_url, reason=reason)

    def list_drafts(self, status=None, platform=None, limit=50) -> list[dict]:
        filters = {key: value for key, value in {"status": status, "platform": platform}.items()
                   if value is not None}
        return self.list_rows("drafts", limit=limit, **filters)

    def queue_qzone(self, draft_id, content, owner_id, **options):
        with self.transaction():
            draft = self.get_draft(draft_id)
            if not draft or draft["status"] != "pending":
                return {"ok": False, "error": "说说已处理"}
            item_id = self.insert("outbox", platform="qzone", target_id=owner_id,
                                  session_type="private", bubbles_json=[content], reason="qzone_post")
            details = json.loads(draft["result_json"])
            qq = (self.get_state("qq_heartbeat", {}) or {}).get("bot_qq") or ""
            self.update_draft(draft_id, status="queued", result={**details, **options, "outbox_id": item_id, "qq": qq})
            return {"ok": True, "id": draft_id, "queued": True, "outbox_id": item_id}

    def get_draft(self, draft_id) -> dict | None:
        return self.get("drafts", draft_id)

    def update_draft(self, draft_id, content=None, status=None, result=None, published_at=None) -> bool:
        values = dict(content=content, status=status, result_json=result, published_at=published_at)
        return self.update("drafts", draft_id, **{key: value for key, value in values.items()
                                                  if value is not None})

    def add_daily_routine(self, name: str, prompt: str, *, kind="custom", schedule_time="09:00",
                          target_platform="qq", enabled=True) -> int:
        schedule_time = self._routine_time(schedule_time)
        return self.insert("daily_routines", name=name, prompt=prompt, kind=kind,
                           schedule_time=schedule_time, target_platform=target_platform, enabled=enabled)

    @staticmethod
    def _routine_time(schedule_time: str) -> str:
        parsed = time.fromisoformat(schedule_time)
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
            raise ValueError("daily routine schedule must use local HH:MM")
        return parsed.isoformat(timespec="minutes")

    def list_daily_routines(self, enabled_only=False) -> list[dict]:
        return self.query(
            "SELECT * FROM daily_routines WHERE (? = 0 OR enabled = 1) ORDER BY schedule_time, id",
            (enabled_only,),
        )

    def update_daily_routine(self, routine_id, *, name=None, kind=None, schedule_time=None,
                             prompt=None, target_platform=None, enabled=None) -> bool:
        if schedule_time is not None:
            schedule_time = self._routine_time(schedule_time)
        values = dict(name=name, kind=kind, schedule_time=schedule_time, prompt=prompt,
                      target_platform=target_platform, enabled=enabled)
        return self.update("daily_routines", routine_id, **{key: value for key, value in values.items()
                                                            if value is not None})

    def delete_daily_routine(self, routine_id) -> bool:
        return self.delete("daily_routines", routine_id)

    def mark_daily_routine_ran(self, routine_id, date_str) -> bool:
        return self.update("daily_routines", routine_id, last_run_date=date_str)

    def list_diaries(self, limit=30) -> list[dict]:
        return self.query(
            "SELECT * FROM episodes WHERE source='diary' ORDER BY julianday(created_at) DESC, id DESC LIMIT ?",
            (max(0, limit),),
        )

    def list_sent_history(self, limit=60) -> list[dict]:
        return self.query(
            """SELECT kind, platform, target, content, reason, status, created_at, sent_at FROM (
                   SELECT id, 'message' AS kind, platform, session_id AS target, content,
                          '' AS reason, 'sent' AS status, created_at, NULL AS sent_at
                   FROM messages WHERE direction='out'
                   UNION ALL
                   SELECT o.id, 'outbox', o.platform, o.target_id,
                          (SELECT group_concat(value, char(10))
                           FROM json_each(CASE WHEN json_valid(o.bubbles_json) THEN o.bubbles_json ELSE '[]' END)),
                          o.reason, o.status, o.created_at, o.sent_at
                   FROM outbox o
               ) ORDER BY julianday(coalesce(sent_at, created_at)) DESC, id DESC, kind LIMIT ?""",
            (max(0, limit),),
        )

    def get_recent_active_entities(self, platform="qq", hours=48, *, now=None) -> list[str]:
        now = now or datetime.now(UTC)
        rows = self.query(
            """SELECT DISTINCT CASE WHEN direction='in' THEN sender_id ELSE session_id END AS entity_id
               FROM messages WHERE platform=? AND direction IN ('in', 'out')
               AND julianday(created_at) BETWEEN julianday(?) AND julianday(?)
               AND COALESCE(CASE WHEN json_valid(meta_json) THEN json_extract(meta_json, '$.session_type')
                   END, CASE WHEN direction='in' AND session_id=sender_id THEN 'private' END)='private'
               AND entity_id IS NOT NULL AND entity_id != ''
               ORDER BY entity_id""",
            (platform, timestamp(now - timedelta(hours=hours)), timestamp(now)),
        )
        return [row["entity_id"] for row in rows]

    def touch_relation(self, entity_id: str, platform: str, display_name: str, *, owner: bool) -> dict:
        now = timestamp()
        with self.transaction():
            self._connection.execute(
                """INSERT INTO relations(entity_id, platform, display_name, role, last_interaction_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(entity_id) DO UPDATE SET
                   display_name=COALESCE(NULLIF(excluded.display_name, ''), relations.display_name),
                   platform=excluded.platform, last_interaction_at=excluded.last_interaction_at,
                   updated_at=excluded.updated_at, role=CASE
                     WHEN excluded.role='owner' THEN 'owner'
                     WHEN relations.role='owner' THEN 'friend'
                     ELSE relations.role END""",
                (entity_id, platform, display_name, "owner" if owner else "friend", now, now),
            )
            return self.get("relations", entity_id)

    def recent_messages(self, platform: str, session_id: str, limit: int) -> list[dict]:
        rows = self.query(
            """SELECT * FROM messages WHERE platform = ? AND session_id = ?
               ORDER BY julianday(created_at) DESC, id DESC LIMIT ?""", (platform, session_id, max(0, limit))
        )
        return rows[::-1]

    def search_session_messages(self, platform: str, session_id: str, query: str, *,
                                before_id: int | None = None, days: int = 14,
                                limit: int = 8) -> list[dict]:
        text = re.sub(r"哈哈+|好的|嗯嗯+|什么|怎么|这个|那个|可以|不是|就是|我们|你们|他们", " ", query)
        fts_terms, like_terms = {}, {}
        for word in re.findall(r"[\u3400-\u9fff]{2,}|[a-zA-Z0-9]{2,}", text.lower()):
            if CJK.fullmatch(word):
                if len(word) >= 3:
                    for index in range(len(word) - 2):
                        fts_terms[word[index:index + 3]] = None
                        if len(fts_terms) == 6:
                            break
                for index in range(len(word) - 1):
                    like_terms[word[index:index + 2]] = None
                    if len(like_terms) == 8:
                        break
            else:
                (fts_terms if len(word) >= 3 else like_terms)[word] = None
        if (not fts_terms and not like_terms) or limit <= 0:
            return []

        cutoff = timestamp(datetime.now(UTC) - timedelta(days=days))
        found = []
        seen = set()
        if fts_terms:
            fts_query = " OR ".join(f'"{term}"' for term in list(fts_terms)[:6])
            rows = self.query(
                """SELECT m.id, m.sender_id, m.sender_name, m.direction, m.content, m.meta_json, m.created_at
                   FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid
                   WHERE m.platform = ? AND m.session_id = ?
                     AND (? IS NULL OR (julianday(m.created_at), m.id) <
                         (SELECT julianday(created_at), id FROM messages WHERE id=?)) AND julianday(m.created_at) >= julianday(?)
                     AND (messages_fts MATCH ?) ORDER BY bm25(messages_fts), julianday(m.created_at) DESC, m.id DESC LIMIT ?""",
                (platform, session_id, before_id, before_id, cutoff, fts_query, limit),
            )
            for row in rows:
                seen.add(row["id"])
                found.append(row)
        if len(found) < limit and like_terms:
            terms_list = list(like_terms)[:8]
            match = " OR ".join("(m.content LIKE ? OR m.sender_name LIKE ?)" for _ in terms_list)
            values = [f"%{term}%" for term in terms_list for _ in range(2)]
            rows = self.query(
                f"""SELECT m.id, m.sender_id, m.sender_name, m.direction, m.content, m.meta_json, m.created_at
                    FROM messages m WHERE m.platform = ? AND m.session_id = ?
                      AND (? IS NULL OR (julianday(m.created_at), m.id) <
                         (SELECT julianday(created_at), id FROM messages WHERE id=?)) AND julianday(m.created_at) >= julianday(?)
                      AND ({match}) ORDER BY julianday(m.created_at) DESC, m.id DESC LIMIT ?""",
                (platform, session_id, before_id, before_id, cutoff, *values, limit),
            )
            for row in rows:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    found.append(row)
                    if len(found) >= limit:
                        break
        return found

    def find_message_by_platform_id(self, platform: str, session_id: str, platform_msg_id: str) -> dict | None:
        rows = self.query(
            """SELECT * FROM messages WHERE platform = ? AND session_id = ?
               AND CASE WHEN json_valid(meta_json) THEN json_extract(meta_json, '$.platform_msg_id') END = ?
               ORDER BY julianday(created_at) DESC, id DESC LIMIT 1""",
            (platform, session_id, platform_msg_id),
        )
        return rows[0] if rows else None

    def get_message_neighbors(self, platform: str, session_id: str, anchor_id: int, *,
                              window: int = 2) -> list[dict]:
        window = max(0, window)
        return self.query(
            """WITH anchor AS (
                   SELECT julianday(created_at) AS time, id FROM messages
                   WHERE platform=? AND session_id=? AND id=?
               ), previous AS (
                   SELECT m.* FROM messages m, anchor a
                   WHERE platform=? AND session_id=? AND (julianday(m.created_at),m.id)<(a.time,a.id)
                   ORDER BY julianday(m.created_at) DESC,m.id DESC LIMIT ?
               ), following AS (
                   SELECT m.* FROM messages m, anchor a
                   WHERE platform=? AND session_id=? AND (julianday(m.created_at),m.id)>(a.time,a.id)
                   ORDER BY julianday(m.created_at),m.id LIMIT ?
               )
               SELECT * FROM (
                   SELECT * FROM previous UNION ALL
                   SELECT * FROM messages WHERE platform=? AND session_id=? AND id=? UNION ALL
                   SELECT * FROM following
               ) ORDER BY julianday(created_at),id""",
            (platform, session_id, anchor_id, platform, session_id, window,
             platform, session_id, window, platform, session_id, anchor_id),
        )

    def search_episodes(self, text: str, *, source: str | None = None, limit: int = 5,
                        include_legacy_private: bool = True) -> list[dict]:
        words = re.findall(r"[^\W_]+", text[:300])
        terms = list(dict.fromkeys(word for word in words if len(word) >= 3))
        # Overlapping trigrams let a Chinese sentence recall a shorter phrase.
        for phrase in CJK.findall(text[:150]):
            terms.extend(phrase[index:index + 3] for index in range(min(24, len(phrase) - 2)))
        terms = list(dict.fromkeys(terms))[:40]
        limit = max(0, limit)
        if terms:
            match = " OR ".join(f'"{term}"' for term in terms)
            hits = self.query(
                """SELECT e.* FROM episodes_fts JOIN episodes e ON e.id = episodes_fts.rowid
                   WHERE episodes_fts MATCH ? AND (? IS NULL OR e.source = ?)
                     AND (? OR coalesce(e.source, '') <> 'legacy_private')
                   ORDER BY bm25(episodes_fts), e.importance DESC, e.id DESC LIMIT ?""",
                (match, source, source, include_legacy_private, limit),
            )
            if hits:
                return hits
        if not words:
            return []
        short = [word for word in words if len(word) < 3][:12]
        if not short:
            return []
        match = " OR ".join(
            "instr(lower(coalesce(title,'') || ' ' || coalesce(summary,'') || ' ' || "
            "coalesce(inner_thought,'') || ' ' || coalesce(tags,'')), lower(?)) > 0"
            for _ in short
        )
        return self.query(
            f"""SELECT * FROM episodes WHERE (? IS NULL OR source = ?) AND ({match})
                AND (? OR coalesce(source, '') <> 'legacy_private')
                ORDER BY importance DESC, id DESC LIMIT ?""",
            (source, source, *short, include_legacy_private, limit)
        )

    def recall_episodes(self, text: str = "", *, tags=(), entity_id: str | None = None,
                        limit: int = 5) -> list[dict]:
        limit = max(0, limit)
        hits = self.search_episodes(text, limit=limit, include_legacy_private=False) if text else []
        wanted = list(dict.fromkeys([*tags, *([entity_id, f"entity:{entity_id}"] if entity_id else [])]))
        if wanted:
            match = " OR ".join("has_tag(tags, ?)" for _ in wanted)
            hits.extend(self.query(
                f"SELECT * FROM episodes WHERE coalesce(source, '') <> 'legacy_private' AND ({match}) "
                "ORDER BY importance DESC, id DESC LIMIT ?",
                (*wanted, limit),
            ))
        unique = {row["id"]: row for row in hits}
        return list(unique.values())[:limit]

    def get_budget_usage(self, now: datetime | None = None, tz=UTC) -> dict[str, float]:
        now = now or datetime.now(UTC)
        local = now.astimezone(tz)
        midnight = datetime.combine(local.date(), time.min, tz)
        return self.query(
            """SELECT COALESCE(SUM(CASE WHEN julianday(created_at) >= julianday(?)
                       THEN credits_used ELSE 0 END), 0.0) AS today,
                      COALESCE(SUM(credits_used), 0.0) AS "7d"
               FROM budget_ledger
               WHERE julianday(created_at) BETWEEN julianday(?) AND julianday(?)""",
            (timestamp(midnight), timestamp(now - timedelta(days=7)), timestamp(now)),
        )[0]

    @staticmethod
    def _verify_backup(path: Path) -> bool:
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as snapshot:
                return snapshot.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        except sqlite3.DatabaseError:
            return False

    def _backup_paths(self) -> list[Path]:
        return [path for path in self.backup_dir.glob(BACKUPS) if path.is_file() and not path.is_symlink()]

    def cleanup_old_backups_on_startup(self) -> Path | None:
        with self._backup_lock:
            backups = sorted(self._backup_paths(), key=lambda path: path.stat().st_mtime_ns, reverse=True)
            latest = next((path for path in backups if self._verify_backup(path)), None)
            if latest is not None:
                for path in backups:
                    if path != latest:
                        path.unlink(missing_ok=True)
            return latest

    def create_verified_backup(self) -> Path:
        with self._backup_lock:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            final = self.backup_dir / f"dafeiyu-auto-{now}-{uuid4().hex[:8]}.sqlite3"
            temporary = final.with_suffix(".tmp")
            try:
                with (closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as source,
                      closing(sqlite3.connect(temporary)) as snapshot):
                    source.backup(snapshot)
                    snapshot.execute("PRAGMA journal_mode=DELETE")
                if not self._verify_backup(temporary):
                    raise sqlite3.DatabaseError("snapshot failed integrity_check")
                temporary.replace(final)
                for previous in self._backup_paths():
                    if previous != final:
                        previous.unlink(missing_ok=True)
                return final
            finally:
                temporary.unlink(missing_ok=True)
