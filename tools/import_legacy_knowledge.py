"""Import legacy knowledge into scoped, searchable V2 archives; never start services.

legacy_private must be filtered by the conversation context before automatic use.
Unknown/group scopes remain searchable archives, never global conversation knowledge.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.db import SCHEMA, timestamp
from tools.migrate_legacy import read_legacy


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def expired(value, now):
    if value in (None, "", 0, "0"):
        return False
    try:
        return float(value) <= now
    except (TypeError, ValueError):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).timestamp() <= now


def created_time(value):
    if not value:
        return timestamp()
    try:
        return timestamp(datetime.fromtimestamp(float(value), UTC))
    except (ValueError, TypeError):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return timestamp(parsed.replace(tzinfo=parsed.tzinfo or UTC))


def scope_tags(scene):
    parts = str(scene or "").split(":", 2)
    if len(parts) == 3 and parts[1] in {"private", "group", "public"} and parts[2]:
        tags = ["scope:" + str(scene)]
        if parts[1] == "private":
            tags.append(f"entity:{parts[0]}:{parts[2]}")
        return tags
    return []


def records(source, now):
    specs = (("memory.db", "paragraphs", "content", "hash"),
             ("people.db", "facts", "text", "id"),
             ("people.db", "conversation_memories", "content", "id"),
             ("companion.db", "memories", "content", "id"))
    for filename, table, content_key, id_key in specs:
        path = source / filename
        if not path.is_file():
            raise ValueError("required legacy database missing")
        with read_legacy(path) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            tables = {r["name"] for r in db.execute("PRAGMA main.table_list") if r["type"] == "table"}
            if table not in tables:
                raise ValueError("required legacy table missing")
            for row in db.execute(f"SELECT * FROM {table}"):
                item = dict(row)
                text = item.get(content_key)
                if not isinstance(text, str) or not text.strip():
                    continue
                if item.get("is_deleted") or item.get("validity_status", "active") != "active":
                    continue
                if expired(item.get("expires_at", item.get("expires")), now):
                    continue
                metadata = json.loads(item.get("metadata") or "{}")
                if not isinstance(metadata, dict):
                    raise ValueError("legacy metadata must be an object")
                scene = item.get("scene") or metadata.get("chat_id") or metadata.get("legacy_scope") or ""
                if filename == "companion.db":
                    session = str(item.get("session_id") or "")
                    platform = item.get("platform") or ""
                    platform = {"aiocqhttp": "qq", "dafeiyu-qq": "qq"}.get(platform, platform)
                    scene = session
                    for kind, mode in (("FriendMessage", "private"), ("GroupMessage", "group")):
                        marker = ":" + kind + ":"
                        if marker in session and platform and item.get("scope") == mode:
                            scene = f"{platform}:{mode}:{session.split(marker, 1)[1]}"
                ownership = {key: item.get(key) for key in (
                    "person", "subject_id", "subject_kind", "object_id", "group_id", "session_id",
                    "scope", "sensitivity", "visibility", "sayability", "owner_bot_id") if key in item}
                ownership.update(scene=scene, metadata=metadata)
                tags = ["legacy_knowledge", *scope_tags(scene)]
                # Unknown owners remain distinct; names or participants never establish a private scope.
                identity = encode([text.strip(), ownership])
                digest = hashlib.sha256(identity.encode()).hexdigest()
                yield dict(summary=text.strip(), tags=encode(tags), url="legacy-knowledge:" + digest,
                           inner_thought=encode({"ownership": ownership, "references": [
                               {"database": filename, "table": table, "id": item[id_key], "ownership": ownership}]}),
                           created_at=created_time(item.get("created_at") or item.get("updated")))


def migrate(source, target, dry_run=True):
    target = Path(target).absolute()
    if any(part.is_symlink() for part in (target, *target.parents)):
        raise ValueError("unsafe target")
    source, target = Path(source).resolve(), target.resolve()
    if not source.is_dir() or target.is_relative_to(source):
        raise ValueError("source and target must be separate")
    if target.is_symlink() or (target.exists() and target.stat().st_nlink > 1):
        raise ValueError("unsafe target")
    stats = {"discovered": 0, "imported": 0, "duplicates": 0}
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:" if dry_run else target)) as db:
        try:
            if dry_run and target.exists():
                with read_legacy(target) as existing:
                    existing.backup(db)
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            db.execute("CREATE INDEX IF NOT EXISTS episodes_legacy_knowledge ON episodes(source,url)")
            for values in records(source, datetime.now(UTC).timestamp()):
                stats["discovered"] += 1
                old = db.execute("SELECT id, inner_thought FROM episodes WHERE source='legacy_private' AND url=?",
                                 (values["url"],)).fetchone()
                if old:
                    previous, incoming = json.loads(old[1]), json.loads(values["inner_thought"])
                    changed = False
                    for ref in incoming["references"]:
                        if ref not in previous["references"]:
                            previous["references"].append(ref)
                            changed = True
                    if changed:
                        db.execute("UPDATE episodes SET inner_thought=? WHERE id=?", (encode(previous), old[0]))
                    stats["duplicates"] += 1
                    continue
                db.execute("""INSERT INTO episodes(source,title,summary,inner_thought,tags,url,created_at)
                              VALUES ('legacy_private','Legacy knowledge',?,?,?,?,?)""",
                           tuple(values[k] for k in ("summary", "inner_thought", "tags", "url", "created_at")))
                stats["imported"] += 1
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="write only to a staging database")
    args = parser.parse_args()
    try:
        print(encode(migrate(args.source, args.target, dry_run=not args.apply)))
    except (ValueError, OSError, sqlite3.Error):
        parser.exit(1, "Knowledge import failed; no private details logged.\n")


if __name__ == "__main__":
    main()
