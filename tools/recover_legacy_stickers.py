"""Recover enabled reaction images from an already indexed, offline WSL export."""

import argparse
import hashlib
import json
import sqlite3
import os
from pathlib import Path, PureWindowsPath

PREFIX = "./opt/dafeiyu/AstrBot/data/plugin_data/astrbot_plugin_private_companion/reaction_expression_library/"
SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def recover(archive, index, target, *, apply=False):
    target = Path(target).resolve()
    images = target / "stickers"
    counts = {"enabled": 0, "existing": 0, "recovered": 0, "missing": 0}
    with sqlite3.connect(Path(index).resolve().as_uri() + "?mode=ro", uri=True) as headers, \
            Path(archive).open("rb") as source, \
            sqlite3.connect((target / "dafeiyu.sqlite3").as_uri() + "?mode=rw", uri=True) as db:
        def read(name):
            row = headers.execute("SELECT size, offset_data FROM entries WHERE path=? AND type='0'", (name,)).fetchone()
            if not row:
                return None
            size, offset = row
            if size > 20_000_000 or size < 0 or offset < 0:
                raise ValueError("invalid indexed image size or offset")
            source.seek(offset)
            data = source.read(size)
            if len(data) != size:
                raise ValueError("incomplete export")
            return data

        catalog = json.loads(read(PREFIX + "catalog.json"))
        policy = {item["sha256"]: {"enabled": bool(item.get("enabled")), "scopes": item.get("scopes", [])}
                  for item in catalog["items"] if item.get("sha256")}
        existing = {PureWindowsPath(row[0]).name for row in db.execute("SELECT file_path FROM stickers") if row[0]}
        for item in catalog["items"]:
            if not item.get("enabled") or "private" not in item.get("scopes", []):
                continue
            counts["enabled"] += 1
            name = item.get("stored_name", "")
            if PureWindowsPath(name).name != name or Path(name).suffix.lower() not in SUFFIXES:
                raise ValueError("invalid catalog image name")
            data = read(PREFIX + "images/" + name)
            if data is None:
                counts["missing"] += 1
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest != item.get("sha256"):
                raise ValueError("catalog image digest mismatch")
            destination = images / (digest + Path(name).suffix.lower())
            if destination.exists() and destination.read_bytes() != data:
                raise ValueError("existing image differs")
            if destination.name in existing and destination.is_file():
                counts["existing"] += 1
                continue
            if apply:
                images.mkdir(exist_ok=True)
                if not destination.exists():
                    with destination.open("xb") as output:
                        output.write(data)
                if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                    raise ValueError("written image digest mismatch")
                if destination.name not in existing:
                    db.execute(
                        "INSERT INTO stickers(name,file_path,tags,emotion,use_count,enabled,created_at) VALUES(?,?,?,?,?,1,datetime('now'))",
                        (item.get("name") or name, str(destination), json.dumps(item.get("tags", []), ensure_ascii=False),
                         "、".join(item.get("emotions", [])), item.get("usage_count", 0)),
                    )
                existing.add(destination.name)
            counts["recovered"] += 1
        if apply:
            # Only this source's hashes receive restrictions; unrelated existing assets keep their settings.
            images.mkdir(exist_ok=True)
            staging = images / "legacy-policy.json.tmp"
            staging.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")
            os.replace(staging, images / "legacy-policy.json")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("index", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(recover(args.archive, args.index, args.target, apply=args.apply)))
