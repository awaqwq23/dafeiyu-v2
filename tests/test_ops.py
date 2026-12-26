import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import yaml


ROOT = Path(__file__).resolve().parents[1]


def wait_for(read, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := read():
            return result
        time.sleep(0.025)
    raise AssertionError("timed out waiting for supervisor state")


def test_supervisor_backoff_resets_after_stable_run(tmp_path):
    from supervisor import ManagedService

    service = ManagedService("core", {"enabled": True, "cmd": [sys.executable, "-c", "pass"]}, tmp_path)
    try:
        now = 0
        for delay in (2, 5, 15, 30, 30):
            service.tick(now)
            service.process.wait(timeout=5)
            service.tick(now)
            assert service.snapshot(now)["status"] == "backoff"
            service.tick(now + delay - 0.1)
            assert service.process is None
            now += delay

        service.config["cmd"] = [sys.executable, "-c", "import time; time.sleep(30)"]
        service.tick(now)
        assert service.snapshot(now + 60)["uptime_sec"] == 60
        service.tick(now + 60)
        service.process.terminate()
        service.process.wait(timeout=5)
        service.tick(now + 61)
        assert service.next_start == now + 63
        assert service.restarts == 5
    finally:
        service.stop()


def test_supervisor_command_file_and_cli(tmp_path):
    config = {"supervisor": {"poll_interval_sec": 0.05, "services": {
        "core": {"enabled": True, "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]},
        "astrbot": {"enabled": False},
    }}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    command_file = tmp_path / "supervisor_cmd.json"
    pid_file = tmp_path / "supervisor.pid"
    env = {**os.environ, "DAFEIYU_DATA_DIR": str(tmp_path)}
    cli = [sys.executable, str(ROOT / "supervisor.py")]
    root = subprocess.Popen(cli, env=env)

    def state():
        try:
            return json.loads((tmp_path / "supervisor_state.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, PermissionError):
            return {}

    def service_with_status(status):
        service = state().get("services", {}).get("core", {})
        return service if service.get("status") == status and not command_file.exists() else None

    def issue(action):
        staged = tmp_path / "command.tmp"
        staged.write_text(json.dumps({"command": action, "service": "core"}), encoding="utf-8")
        staged.replace(command_file)

    def restarted_service(original_pid):
        service = service_with_status("running")
        return service if service and service["pid"] != original_pid else None

    try:
        first = wait_for(lambda: service_with_status("running"))
        assert int(pid_file.read_text()) == root.pid
        snapshot = wait_for(state)
        assert snapshot["root_pid"] == root.pid
        assert snapshot["services"]["astrbot"]["status"] == "disabled"
        assert first["rss_mb"] is None or first["rss_mb"] >= 0
        duplicate = subprocess.run(cli, env=env, capture_output=True, timeout=5)
        assert duplicate.returncode != 0
        assert int(pid_file.read_text()) == root.pid
        issue("restart_service")
        assert wait_for(lambda: restarted_service(first["pid"]))["restarts"] == 1
        issue("stop_service")
        assert wait_for(lambda: service_with_status("stopped"))["pid"] is None
        issue("start_service")
        wait_for(lambda: service_with_status("running"))
        snapshot = subprocess.check_output([*cli, "--status"], env=env, timeout=5)
        assert json.loads(snapshot)["root_pid"] == root.pid
        subprocess.run([*cli, "--stop"], env=env, timeout=15, check=True)
        assert root.wait(timeout=5) == 0
        assert not pid_file.exists() and not command_file.exists()
        assert state()["services"]["core"]["pid"] is None
    finally:
        if root.poll() is None:
            issue("shutdown_all")
            try:
                root.wait(timeout=10)
            except subprocess.TimeoutExpired:
                root.kill()
                root.wait(timeout=5)


def test_burst_buffer_keeps_sessions_separate_and_caps_wait():
    from bridges.astrbot_plugin.main import BurstBuffer

    buffer = BurstBuffer(private_window=2.5, group_window=6, max_wait=7)
    buffer.add("private", "first", now=0)
    buffer.add("group", "group first", now=0, group=True)
    buffer.add("private", "second", now=2)
    buffer.add("group", "group second", now=5, group=True)
    assert buffer.pop_ready(4.4) == {}
    assert buffer.pop_ready(4.5) == {"private": ["first", "second"]}
    assert buffer.pop_ready(6.9) == {}
    assert buffer.pop_ready(7) == {"group": ["group first", "group second"]}


def test_resolve_adapter_state_uses_reverse_ws_clients_and_numeric_qq():
    from bridges.astrbot_plugin.main import _resolve_adapter_state

    bot_qq = "849697616"
    adapter = SimpleNamespace(bot=SimpleNamespace(_wsr_api_clients={}))
    assert _resolve_adapter_state(adapter, bot_qq) == (False, bot_qq)

    adapter.bot._wsr_api_clients[bot_qq] = object()
    assert _resolve_adapter_state(adapter, "") == (True, bot_qq)

    adapter = SimpleNamespace(client_self_id="a3b9f6c8d1e24a7f8b901234567890ab")
    assert _resolve_adapter_state(adapter, bot_qq) == (True, bot_qq)


def test_bridge_payload_and_reply_helpers():
    from bridges.astrbot_plugin.main import build_incoming_payload, parse_core_reply

    payload = build_incoming_payload(
        session_id=32, sender_id=17, sender_name="Alice", session_type="group", parts=[
            {"text": "hello", "images": 1},
            {"text": "there", "voices": 1, "is_mentioned": True},
        ],
    )
    assert payload["platform"] == "qq"
    assert (payload["session_id"], payload["sender_id"], payload["session_type"]) == ("32", "17", "group")
    assert payload["content"] == "hello\nthere"
    assert payload["is_mentioned"] is True
    assert payload["media_descriptions"] == ["[image]", "[voice]"]
    assert parse_core_reply({
        "should_reply": True, "bubbles": ["one", "", "two"],
        "delay_ms": [120, 200, -9], "sticker_path": "wave.png",
    }) == ([("one", 120), ("two", 0)], "wave.png")
    assert parse_core_reply({"should_reply": False, "bubbles": ["skip"]}) == ([], None)
    assert parse_core_reply({"should_reply": True, "sticker_path": r"D:\old\stickers\wave.png"}) == (
        [], "wave.png",
    )


def test_docker_bridge_init_uses_core_token_and_preserves_tuning(tmp_path, monkeypatch):
    from docker.astrbot import init_astrbot

    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.yaml").write_text('server: {auth_token: "yaml-test-token"}', encoding="utf-8")
    environment = {}
    monkeypatch.setattr(init_astrbot.subprocess, "check_output", lambda *args, **kwargs: json.dumps({
        "services": {
            "dafeiyu-core": {"environment": environment},
            "neronet": {"environment": {"ONEBOT_WS_TOKEN": "ws-test", "DAFEIYU_BOT_QQ": "12345"}},
        },
    }))
    path = data / "astrbot/config/astrbot_plugin_dafeiyu_core_config.json"
    assert init_astrbot.main(compose=True) == 0
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["auth_token"] == "yaml-test-token"
    assert config["bot_qq"] == "12345"
    config.pop("min_global_interval_sec", None)
    config["min_global_send_interval_sec"] = 25
    path.write_text(json.dumps(config), encoding="utf-8")
    environment["DAFEIYU_AUTH_TOKEN"] = ""
    assert init_astrbot.main(compose=True) == 0
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["auth_token"] == ""
    assert config["min_global_interval_sec"] == 25
    cmd_config = json.loads((data / "astrbot/cmd_config.json").read_text(encoding="utf-8"))
    assert cmd_config["platform_settings"]["ignore_bot_self_message"] is False


def test_qq_bridge_reports_send_errors_and_syncs_friends(monkeypatch):
    import asyncio
    import logging
    import runpy
    from unittest.mock import AsyncMock

    def decorator(*args, **kwargs):
        return lambda value: value

    class Star:
        def __init__(self, context):
            self.context = context

    modules = {
        "astrbot": SimpleNamespace(),
        "astrbot.api": SimpleNamespace(logger=logging.getLogger(__name__)),
        "astrbot.api.event": SimpleNamespace(
            AstrMessageEvent=object, MessageChain=object,
            filter=SimpleNamespace(event_message_type=decorator, EventMessageType=SimpleNamespace(ALL=0)),
        ),
        "astrbot.api.message_components": SimpleNamespace(At=object, Image=object, Record=object),
        "astrbot.api.star": SimpleNamespace(Star=Star, register=decorator),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    bridge_class = runpy.run_path(str(ROOT / "bridges" / "astrbot_plugin" / "main.py"))["DafeiyuBridge"]
    friends = [{"user_id": 111}, {"user_id": "222"}, {"user_id": "invalid"}, {}]
    action = AsyncMock(side_effect=[friends, {"data": friends}])
    adapter = SimpleNamespace(bot=SimpleNamespace(call_action=action), client_self_id="999")
    bridge = bridge_class(SimpleNamespace(get_platform_inst=lambda _: adapter), {})
    error = "NERONET_SEND_REJECTED: result=16 " + "x" * 500
    bridge.send_outbox_item = AsyncMock(side_effect=RuntimeError(error))
    bridge.request = AsyncMock(side_effect=[{"items": [{"id": 1}]}, {}, {"items": []}, {}, {}])

    async def exercise():
        await bridge.deliver_outbox()
        bridge.request.assert_any_await("POST", "outbox/1/ack", json={"ok": False, "error": error[:500]})
        for _ in range(2):
            await bridge.sync_friends()
            action.assert_awaited_with("get_friend_list", self_id="999")
            bridge.request.assert_awaited_with("POST", "bridge/friends", json={
                "platform": "qq", "bot_qq": "999", "friend_ids": ["111", "222"],
            })

    asyncio.run(exercise())


def test_legacy_migration_dry_run_and_rerun(tmp_path):
    legacy = tmp_path / "legacy"
    target = tmp_path / "target"
    reactions = legacy / "reactions"
    reactions.mkdir(parents=True)
    sticker = reactions / "happy_wave.png"
    sticker.write_bytes(bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
        "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
    ))
    source = legacy / "memory.db"
    with closing(sqlite3.connect(source)) as db:
        db.executescript("""
            CREATE TABLE person_memory (qq_id TEXT, nickname TEXT, notes TEXT);
            INSERT INTO person_memory VALUES ('17', 'Alice', 'Likes cats');
            CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT, created_at TEXT);
            INSERT INTO memories VALUES (1, 'A very memorable cat', '2025-01-01T00:00:00+00:00');
            INSERT INTO memories VALUES (2, 'A very memorable cat', '2025-01-01T00:00:00+00:00');
            CREATE TABLE reminders (user_id TEXT, content TEXT, remind_at TEXT);
            INSERT INTO reminders VALUES ('17', 'Feed cat', '2030-01-01T00:00:00+00:00');
            CREATE TABLE chat_history (user_id TEXT, message TEXT, timestamp TEXT);
            INSERT INTO chat_history VALUES ('17', 'Hello', '2025-01-01T00:00:00+00:00');
        """)
    original = source.read_bytes()
    cli = [sys.executable, str(ROOT / "tools" / "migrate_legacy.py"),
           "--legacy-root", str(legacy), "--target-data", str(target)]

    def migrate(*args):
        return json.loads(subprocess.check_output([*cli, *args], timeout=10))

    preview = migrate("--dry-run")
    assert preview["discovered"] == 6 and not target.exists()
    assert migrate()["imported"] == 5
    assert migrate()["imported"] == 0
    assert source.read_bytes() == original
    assert len(list((target / "stickers").glob("*.png"))) == 1
    with closing(sqlite3.connect(target / "dafeiyu.sqlite3")) as db:
        assert db.execute("SELECT display_name FROM relations").fetchall() == [("Alice",)]
        assert db.execute("SELECT count(*) FROM episodes_fts WHERE episodes_fts MATCH 'memorable'").fetchone() == (1,)
        assert db.execute("SELECT content FROM reminders").fetchall() == [("Feed cat",)]
        assert db.execute("SELECT content FROM messages").fetchall() == [("Hello",)]
        assert "happy" in db.execute("SELECT tags FROM stickers").fetchone()[0]


def test_astrbot_payload_preserves_latest_quote_metadata():
    from bridges.astrbot_plugin.main import build_incoming_payload

    payload = build_incoming_payload(
        session_id="room", sender_id="friend", sender_name="小羊", session_type="group",
        parts=[
            {"text": "上条", "message_id": "41"},
            {"text": "接着说", "message_id": "42", "reply_to_id": "9",
             "reply_to_text": "渐蓝虐新", "reply_to_sender": "小李"},
            {"text": "还有呢", "message_id": "43"},
        ],
    )

    assert payload["message_id"] == "42"
    assert payload["reply_to_id"] == "9"
    assert payload["reply_to_text"] == "渐蓝虐新"
    assert payload["reply_to_sender"] == "小李"
