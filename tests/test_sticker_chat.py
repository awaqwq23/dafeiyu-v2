import asyncio
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bridges.astrbot_plugin.main import (
    build_incoming_payload, extract_media_from_event, parse_core_reply,
)
from core.brain import Brain, IncomingMessage
from core.llm import BudgetGovernor, OpenDesignClient
from test_core import config, db
from tools.recover_legacy_stickers import PREFIX, recover


def test_neronet_market_stickers_and_builtin_face():
    event = SimpleNamespace(message_obj=SimpleNamespace(raw_message={"message": [
        {"type": "image", "data": {"sub_type": 0, "emoji_id": "123", "url": "https://sticker"}},
        {"type": "mface", "data": {}},
        {"type": "face", "data": {"id": "1"}},
        {"type": "image", "data": {"sub_type": 0, "url": "https://photo"}},
    ]}))
    assert extract_media_from_event(event) == {
        "images": ["https://photo"], "sticker_images": ["https://sticker", "[sticker]", "[sticker]"],
        "videos": [],
    }


def test_local_image_file_is_embedded_for_core_vision(tmp_path):
    path = tmp_path / "phone-sticker.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    event = SimpleNamespace(message_obj=SimpleNamespace(raw_message={"message": [
        {"type": "image", "data": {"file": str(path), "sub_type": "emoji"}},
    ]}))
    media = extract_media_from_event(event)
    assert media["sticker_images"][0].startswith("data:image/png;base64,")


def test_group_burst_keeps_text_and_photos_without_sticker_labels():
    payload = build_incoming_payload(session_id="1", sender_id="2", sender_name="a",
                                     session_type="group", parts=[{
        "text": "正文", "sticker_images": ["https://sticker"], "images": ["https://photo"],
    }])
    assert payload["content"] == "正文"
    assert payload["sticker_images"] == ["https://sticker"]
    assert payload["images"] == ["https://photo"]
    assert payload["media_descriptions"] == ["[image]"]


@pytest.mark.parametrize("text", ["", "哈哈"])
def test_private_sticker_battle_uses_local_images_without_llm(config, db, text):
    root = config.data_dir / "stickers"
    root.mkdir()
    (root / "real.gif").write_bytes(b"GIF89a\x01\x00\x01\x00")
    db.insert("stickers", name="missing", file_path="/old/missing.gif")
    sticker_id = db.insert("stickers", name="real", file_path=r"C:\old\real.gif")
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain.handle_incoming_message(IncomingMessage(
        "qq", "42", "42", text, sticker_images=["https://sticker"],
        media_descriptions=["[sticker]"],
    )))
    assert reply["should_reply"]
    assert reply["bubbles"] == []
    assert parse_core_reply(reply) == ([], "real.gif")
    assert db.get("stickers", sticker_id)["use_count"] == 1
    llm.complete.assert_not_awaited()
    llm.chat.assert_not_awaited()
    llm.describe_sticker.assert_not_awaited()


def test_group_pure_sticker_never_calls_llm_even_when_mentioned(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain.handle_incoming_message(IncomingMessage(
        "qq", "room", "42", "", session_type="group", mentioned=True,
        sticker_images=["https://sticker"], media_descriptions=["[sticker]"],
    )))
    assert not reply["should_reply"]
    assert db.query("SELECT content FROM messages WHERE direction='in'")[0]["content"] == "[表情包]"
    llm.complete.assert_not_awaited()
    llm.describe_sticker.assert_not_awaited()


def test_group_mixed_sticker_replies_to_text_without_vision(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    llm.complete.return_value = "好呀"
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain.handle_incoming_message(IncomingMessage(
        "qq", "room", "42", "一起玩吗", session_type="group", mentioned=True,
        sticker_images=["https://sticker"], media_descriptions=["[sticker]"],
    )))
    assert reply["should_reply"]
    assert llm.complete.await_args.args[0][-1]["content"] == "一起玩吗"
    llm.describe_sticker.assert_not_awaited()


def test_private_sticker_with_no_available_file_stays_silent(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    reply = asyncio.run(brain.handle_incoming_message(IncomingMessage(
        "qq", "42", "42", "", sticker_images=["[sticker]"],
    )))
    assert not reply["should_reply"]
    llm.complete.assert_not_awaited()


def test_restore_enabled_legacy_images_verified_and_idempotent(config, db, tmp_path):
    image = b"GIF89a\x01\x00\x01\x00"
    digest = hashlib.sha256(image).hexdigest()
    catalog = json.dumps({"items": [
        {"enabled": True, "scopes": ["private"], "stored_name": "old.gif", "sha256": digest},
        {"enabled": False, "scopes": ["private"], "stored_name": "disabled.gif"},
    ]}).encode()
    archive, index = tmp_path / "export.tar", tmp_path / "headers.sqlite3"
    archive.write_bytes(catalog + image)
    with sqlite3.connect(index) as headers:
        headers.execute("CREATE TABLE entries(path TEXT,type TEXT,size INTEGER,offset_data INTEGER)")
        headers.executemany("INSERT INTO entries VALUES(?, '0', ?, ?)", [
            (PREFIX + "catalog.json", len(catalog), 0),
            (PREFIX + "images/old.gif", len(image), len(catalog)),
        ])
    # Recovery targets the production filename; use a separate temporary database here.
    target = config.data_dir
    with sqlite3.connect(target / "dafeiyu.sqlite3") as dest:
        dest.execute("CREATE TABLE stickers(name TEXT,file_path TEXT,tags TEXT,emotion TEXT,use_count INT,enabled INT,created_at TEXT)")
    assert recover(archive, index, target)["recovered"] == 1
    assert not (target / "stickers").exists()
    assert recover(archive, index, target, apply=True)["recovered"] == 1
    assert (target / "stickers" / f"{digest}.gif").read_bytes() == image
    assert recover(archive, index, target, apply=True)["existing"] == 1
    archive.write_bytes(catalog + b"x" * len(image))
    with pytest.raises(ValueError, match="digest mismatch"):
        recover(archive, index, target, apply=True)


def test_matching_sticker_skips_missing_or_removed_files(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    db.insert("stickers", name="开心", file_path="/old/no.gif")
    assert brain._matching_sticker("开心") is None


def test_legacy_scope_and_disabled_policy_prevents_group_expansion(config, db):
    root = config.data_dir / "stickers"
    root.mkdir()
    for name in ("private", "disabled", "both", "unknown"):
        (root / f"{name}.gif").write_bytes(b"GIF89a")
        db.insert("stickers", name=name, file_path=f"/old/{name}.gif")
    (root / "legacy-policy.json").write_text(json.dumps({
        "private": {"enabled": True, "scopes": ["private"]},
        "disabled": {"enabled": False, "scopes": ["private", "group"]},
        "both": {"enabled": True, "scopes": ["private", "group"]},
    }), encoding="utf-8")
    brain = Brain(config, db, AsyncMock(spec=OpenDesignClient), BudgetGovernor(config, db))
    assert brain._matching_sticker("private", "private")
    assert brain._matching_sticker("private", "group") is None
    assert brain._matching_sticker("disabled", "private") is None
    assert brain._matching_sticker("disabled", "group") is None
    assert brain._matching_sticker("both", "group")
    assert brain._matching_sticker("unknown", "group")
    assert brain._battle_sticker()["name"] == "private"


def test_unmatched_sticker_does_not_open_image(config, db):
    brain = Brain(config, db, AsyncMock(spec=OpenDesignClient), BudgetGovernor(config, db))
    db.insert("stickers", name="开心", file_path="/old/no.gif")
    from unittest.mock import Mock
    brain._sticker_file = Mock(side_effect=AssertionError("unmatched file read"))
    assert brain._matching_sticker("完全无关") is None
    brain._sticker_file.assert_not_called()


def test_sticker_resolves_from_data_dir_when_db_is_in_separate_volume(config, tmp_path):
    from core.db import Database
    root = config.data_dir / "stickers"
    root.mkdir()
    (root / "happy.gif").write_bytes(b"GIF89a\x01\x00\x01\x00")
    (root / "legacy-policy.json").write_text(json.dumps({
        "happy": {"enabled": True, "scopes": ["private", "group"]},
    }), encoding="utf-8")
    separate_db_dir = tmp_path / "docker_db_volume"
    separate_db_dir.mkdir()
    with Database(separate_db_dir / "dafeiyu.sqlite3") as sep_db:
        sep_db.insert("stickers", name="企鹅亲昵", file_path=r"D:\old\happy.gif", tags=["开心", "可爱"])
        llm = AsyncMock(spec=OpenDesignClient)
        brain = Brain(config, sep_db, llm, BudgetGovernor(config, sep_db))
        assert brain._battle_sticker("private")["name"] == "企鹅亲昵"
        assert brain._matching_sticker("哈哈哈笑死了", "private")["name"] == "企鹅亲昵"
        # Group @ pure sticker battle works when group-allowed stickers exist
        reply = asyncio.run(brain.handle_incoming_message(IncomingMessage(
            "qq", "room", "42", "", session_type="group", mentioned=True,
            sticker_images=["https://sticker"], media_descriptions=["[sticker]"],
        )))
        assert reply["should_reply"] and parse_core_reply(reply) == ([], "happy.gif")


def test_incoming_sticker_remains_visible_in_private_history(config, db):
    llm = AsyncMock(spec=OpenDesignClient)
    brain = Brain(config, db, llm, BudgetGovernor(config, db))
    db.insert("messages", platform="qq", session_id="42", sender_id="42", sender_name="朋友",
              direction="in", content="", meta_json={
                  "session_type": "private",
                  "sticker_images": ["https://example.com/s.gif"],
                  "images": [],
                  "media_descriptions": [],
              })
    current_id = db.insert("messages", platform="qq", session_id="42", sender_id="42", sender_name="朋友",
                           direction="in", content="现在呢", meta_json={"session_type": "private"})
    history, _ = brain._topic_history(IncomingMessage("qq", "42", "42", "现在呢"), current_id, 10)
    assert any("[表情包]" in item["content"] for item in history)
