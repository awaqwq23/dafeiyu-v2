"""Import supported legacy SQLite records and sticker folders into Dafeiyu data."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.db import SCHEMA, timestamp


DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
IMAGE_FOLDERS = {"reactions", "stickers", "emojis", "memes", "可发表情", "表情包", "表情"}

# These column maps are also the allowlist of tables read from legacy databases.
TABLES = {
    "person_memory": ("relations", {
        "entity_id": ("qq_id", "user_id", "entity_id"),
        "display_name": ("nickname", "display_name", "name"),
        "style_notes": ("notes", "style_notes", "memory"),
        "profile_json": ("profile_json",),
    }),
    "relations": ("relations", {
        "entity_id": ("entity_id", "qq_id", "user_id"),
        "display_name": ("display_name", "nickname", "name"),
        "style_notes": ("style_notes", "notes"),
        "profile_json": ("profile_json",),
        "role": ("role",),
        "affinity": ("affinity",),
        "last_interaction_at": ("last_interaction_at",),
    }),
    "memories": ("episodes", {
        "title": ("title",),
        "summary": ("content", "summary", "memory"),
        "created_at": ("created_at", "timestamp"),
    }),
    "reminders": ("reminders", {
        "target_entity_id": ("user_id", "target_entity_id", "qq_id"),
        "session_type": ("session_type",),
        "content": ("content", "message"),
        "cron_or_once": ("cron_or_once", "cron"),
        "next_run_at": ("remind_at", "next_run_at"),
        "enabled": ("enabled",),
        "last_sent_at": ("last_sent_at",),
        "created_at": ("created_at",),
    }),
    "chat_history": ("messages", {
        "sender_id": ("user_id", "sender_id", "qq_id"),
        "session_id": ("session_id", "group_id"),
        "sender_name": ("sender_name", "nickname"),
        "direction": ("direction",),
        "content": ("message", "content"),
        "created_at": ("timestamp", "created_at"),
    }),
}


@contextmanager
def read_legacy(path):
    # A private copy lets SQLite recover journaled rows without writing next to the source.
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    live_sidecars = [file for file in sidecars if file.is_file() and file.stat().st_size]
    if live_sidecars:
        with TemporaryDirectory() as directory:
            snapshot = Path(directory) / path.name
            files = [path, *live_sidecars]
            before = [(file.stat().st_size, file.stat().st_mtime_ns) for file in files]
            for file in files:
                shutil.copyfile(file, snapshot.with_name(file.name))
            if before != [(file.stat().st_size, file.stat().st_mtime_ns) for file in files]:
                raise ValueError(f"legacy database changed while copying {path}")
            with closing(sqlite3.connect(snapshot)) as db:
                yield db
    else:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db


def mapped_rows(path, now):
    with read_legacy(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        # table_list excludes views and SQLite virtual tables from the import.
        tables = {row["name"] for row in db.execute("PRAGMA main.table_list") if row["type"] == "table"}
        for source, (table, mapping) in TABLES.items():
            if source not in tables:
                continue
            for row in db.execute(f"SELECT * FROM main.{source}"):
                legacy = dict(row)
                values = {
                    col: next((legacy[key] for key in aliases if legacy.get(key) is not None), None)
                    for col, aliases in mapping.items()
                }
                if table == "relations":
                    if not values["entity_id"]:
                        continue
                    values.update(platform="qq", updated_at=now, role=values.get("role") or "friend")
                elif table == "episodes":
                    if not values["summary"]:
                        continue
                    values.update(source="legacy")
                elif table == "reminders":
                    if not values["target_entity_id"] or not values["content"] or not values["next_run_at"]:
                        continue
                    values.update(
                        platform="qq", session_type=values["session_type"] or "private",
                        cron_or_once=values["cron_or_once"] or "once",
                        enabled=1 if values["enabled"] is None else values["enabled"],
                    )
                else:
                    if not values["sender_id"] or not values["content"]:
                        continue
                    values.update(
                        platform="qq", session_id=values["session_id"] or values["sender_id"],
                        direction=values["direction"] or "incoming",
                    )
                yield table, values


def insert_once(db, table, values, identity):
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    conditions = " AND ".join(f"{col} IS ?" for col in identity)
    result = db.execute(
        f"INSERT INTO {table} ({columns}) SELECT {placeholders} "
        f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {conditions})",
        (*values.values(), *(values[col] for col in identity)),
    )
    return result.rowcount


def copy_sticker(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    if path.exists() or path.is_symlink():
        raise ValueError(f"sticker destination already exists with different contents: {path}")
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        staging = Path(file.name)
        try:
            file.write(data)
            file.close()
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)


def migrate(legacy_root, target, dry_run):
    legacy_root, target = legacy_root.resolve(), target.resolve()
    if not legacy_root.is_dir():
        raise ValueError(f"legacy root is not a directory: {legacy_root}")
    if target.is_relative_to(legacy_root) or legacy_root.is_relative_to(target):
        raise ValueError("legacy root and target data directories must be separate")

    now = timestamp()
    rows = []
    stickers = []
    for path in sorted(legacy_root.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(legacy_root) or not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix in DATABASE_SUFFIXES:
            rows.extend(mapped_rows(path, now))
        elif suffix in IMAGE_SUFFIXES and any(
            part.lower() in IMAGE_FOLDERS for part in path.relative_to(legacy_root).parts[:-1]
        ):
            stickers.append(path)

    stats = {"discovered": len(rows) + len(stickers), "imported": 0}
    if dry_run or not stats["discovered"]:
        return stats

    database = target / "dafeiyu.sqlite3"
    sticker_dir = target / "stickers"
    for path in (database, sticker_dir, *(target / (database.name + suffix)
                    for suffix in ("-wal", "-shm", "-journal"))):
        if path.is_symlink() or path.resolve() != path or (path.is_file() and path.stat().st_nlink > 1):
            raise ValueError(f"unsafe migration destination: {path}")

    target.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        with db:
            for table, values in rows:
                identity = {
                    "relations": ("entity_id",),
                    "episodes": ("source", "summary", "title", "created_at"),
                    "messages": ("platform", "session_id", "sender_id", "direction", "content", "created_at"),
                    "reminders": ("platform", "target_entity_id", "session_type", "content", "cron_or_once", "next_run_at"),
                }[table]
                stats["imported"] += insert_once(db, table, values, identity)

            for source in stickers:
                data = source.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                sticker_dir.mkdir(exist_ok=True)
                path = sticker_dir / (digest + source.suffix.lower())
                copy_sticker(path, data)
                tags = list(dict.fromkeys(re.findall(r"[^\W_]+", source.stem.lower())))
                values = {
                    "name": source.stem, "file_path": str(path), "tags": json.dumps(tags, ensure_ascii=False),
                    "created_at": now,
                }
                stats["imported"] += insert_once(db, "stickers", values, ("file_path",))
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root", type=Path, required=True)
    parser.add_argument("--target-data", type=Path, default=ROOT / "data")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(migrate(args.legacy_root, args.target_data, args.dry_run)))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Migration failed: {exc}\n")


if __name__ == "__main__":
    main()
