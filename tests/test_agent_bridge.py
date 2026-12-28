"""Tests for Windows Host Resident Agent, Core AgentBridge, QQ privacy routing, and image delivery."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from core.agent_bridge import AgentBridge
from core.app import create_app
from tools.host_agent import (
    HostAgentService,
    _parse_agy_conversations_output,
    _parse_agy_usage_output,
    create_host_agent_app,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2m0AAAAASUVORK5CYII="
)


def _create_fake_codex_home(base: Path) -> Path:
    codex_home = base / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    proj = base / "demo_project"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "README.md").write_text("# Demo Project\nline two\nhello world\n", encoding="utf-8")
    (proj / "binary.bin").write_bytes(b"\x00\x01\x02\x03")

    rollout = codex_home / "rollout-demo.jsonl"
    rollout.write_text(
        "\n".join([
            json.dumps({"timestamp": "2026-12-21T10:00:00Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"text": "帮我修登录bug"}]}}, ensure_ascii=False),
            json.dumps({"timestamp": "2026-12-21T10:00:10Z", "type": "response_item",
                        "payload": {"type": "function_call", "name": "shell_command"}}, ensure_ascii=False),
            json.dumps({"timestamp": "2026-12-21T10:00:20Z", "type": "response_item",
                        "payload": {"type": "message", "role": "assistant", "content": [{"text": "已经修好并通过测试"}]}}, ensure_ascii=False),
        ]),
        encoding="utf-8",
    )

    db_path = codex_home / "state_5.sqlite"
    con = sqlite3.connect(db_path)
    con.execute(
        """CREATE TABLE threads (
            id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT, updated_at INTEGER,
            created_at INTEGER, model TEXT, tokens_used INTEGER, git_branch TEXT,
            rollout_path TEXT, archived INTEGER DEFAULT 0, source TEXT DEFAULT 'vscode'
        )"""
    )
    con.execute("CREATE TABLE project_roots (project_id TEXT, position INTEGER, path TEXT)")
    con.execute(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'vscode')",
        ("01a296e7-aaaa-bbbb-cccc-111111111111", "修复大肥鱼图片", "修复大肥鱼", str(proj),
         int(time.time()) - 120, int(time.time()) - 600, "gpt-6.2-sol", 4200, "main", str(rollout)),
    )
    con.execute("INSERT INTO project_roots VALUES ('p1', 0, ?)", (str(proj),))
    con.commit()
    con.close()

    (codex_home / "session_index.jsonl").write_text(
        json.dumps({"id": "01a296e7-aaaa-bbbb-cccc-111111111111", "thread_name": "大肥鱼媒体修复会话"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (codex_home / "config.toml").write_text(
        f'model = "gpt-6.2-sol"\n[mcp_servers.magpie-image]\ncommand = "magpie.exe"\n[projects."{proj.as_posix()}"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    (codex_home / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt"}), encoding="utf-8")
    return codex_home


def test_host_agent_auth_sessions_and_workspace_inspect(tmp_path):
    codex_home = _create_fake_codex_home(tmp_path)
    quotas = tmp_path / "quotas.json"
    quotas.write_text(json.dumps({
        "codex/user@example.com": {
            "plan": "plus",
            "windows": [{"name": "5 hours", "used": 25}, {"name": "7 days", "used": 40}],
        }
    }), encoding="utf-8")

    svc = HostAgentService(
        data_dir=tmp_path / "data",
        codex_home=codex_home,
        antigravity_home=tmp_path / "agy",
        magpie_quotas_path=quotas,
        codex_exe="",
        agy_exe="",
        default_workdir=str(tmp_path / "demo_project"),
    )
    app = create_host_agent_app(data_dir=tmp_path / "data", token="secret-xyz", service=svc)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/v1/status").status_code == 401
    assert client.get("/v1/status", headers={"X-Host-Agent-Token": "wrong"}).status_code == 401

    headers = {"X-Host-Agent-Token": "secret-xyz"}
    status = client.get("/v1/status", headers=headers).json()
    assert status["ok"] is True
    assert status["codex"]["has_image_mcp"] is True
    assert status["codex"]["quotas"]["codex/user@example.com"]["windows"][0]["used"] == 25

    sessions = client.get("/v1/sessions", params={"backend": "codex"}, headers=headers).json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["title"] == "大肥鱼媒体修复会话"

    detail = client.get(f"/v1/sessions/codex/{sessions[0]['id']}", headers=headers).json()
    assert detail["recent_tools"] == ["shell_command"]
    assert len(detail["recent_messages"]) == 2

    ws = client.post("/v1/workspace/inspect", json={"action": "workspaces"}, headers=headers).json()
    assert any(item["name"] == "demo_project" for item in ws["workspaces"])

    listing = client.post(
        "/v1/workspace/inspect",
        json={"action": "list_dir", "path": str(tmp_path / "demo_project")},
        headers=headers,
    ).json()
    assert any(e["name"] == "README.md" for e in listing["entries"])

    read_ok = client.post(
        "/v1/workspace/inspect",
        json={"action": "read_file", "path": str(tmp_path / "demo_project" / "README.md"), "start_line": 1, "end_line": 2},
        headers=headers,
    ).json()
    assert read_ok["ok"] is True and "Demo Project" in read_ok["content"]

    read_bin = client.post(
        "/v1/workspace/inspect",
        json={"action": "read_file", "path": str(tmp_path / "demo_project" / "binary.bin")},
        headers=headers,
    ).json()
    assert read_bin["ok"] is False

    search = client.post(
        "/v1/workspace/inspect",
        json={"action": "search_text", "path": str(tmp_path / "demo_project"), "query": "hello world"},
        headers=headers,
    ).json()
    assert len(search["hits"]) == 1 and search["hits"][0]["line"] == 3


def test_quota_request_waits_for_refresh_and_omits_failed_stale_result(tmp_path, monkeypatch):
    monkeypatch.setattr(HostAgentService, "_trigger_status_refresh", lambda self: None)
    monkeypatch.setattr("tools.host_agent.find_agy_exe", lambda _: None)
    svc = HostAgentService(data_dir=tmp_path, magpie_quotas_path=tmp_path / "empty.json")
    monkeypatch.setattr("tools.host_agent.find_agy_exe", lambda _: "fake-agy")
    results = iter([(0, "Gemini Models\tWeekly Limit Remaining\t92%\n", ""), (1, "", "failed")])
    monkeypatch.setattr("tools.host_agent._run_quick_cmd", lambda *a, **kw: next(results))
    app = create_host_agent_app(data_dir=tmp_path, token="testing", service=svc)
    with TestClient(app) as client:
        svc._agy_quota_cache = (time.monotonic() - 120, [{"remaining": "10%"}])
        headers = {"X-Host-Agent-Token": "testing"}
        result = client.get("/v1/quotas?fresh=true", headers=headers).json()["quotas"]
        assert result["antigravity"]["usage"][0]["remaining"] == "92%"
        svc._agy_quota_cache = (time.monotonic() - 120, result["antigravity"]["usage"])
        assert "antigravity" not in client.get("/v1/quotas?fresh=true", headers=headers).json()["quotas"]


def test_parse_agy_cli_outputs():
    usage_raw = (
        "Gemini Models\tWeekly Limit Remaining\t95%\t2026-12-27T12:50:24Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n"
    )
    usage = _parse_agy_usage_output(usage_raw)
    assert len(usage) == 2
    assert usage[0]["remaining"] == "95%"

    conv_raw = (
        "ID                                    SIZE      MODIFIED          STATUS   TITLE\n"
        "217b9e64-0241-48b8-8701-9036d4b8982c  1.2 MB    2026-12-21 19:00  running  大肥鱼接入 Codex\n"
        "2a78eb36-4b32-4e7d-aec5-79eb0272b541  1.4 MB    2026-12-07 14:49  idle     编译原理作业\n"
    )
    convs = _parse_agy_conversations_output(conv_raw)
    assert len(convs) == 2
    assert convs[0]["status"] == "running" and "Codex" in convs[0]["title"]


def test_core_bridge_owner_gate_session_resume_group_privacy_and_images(tmp_path, monkeypatch):
    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY",
                 "DAFEIYU_HOST_AGENT_URL", "DAFEIYU_HOST_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    data_dir = tmp_path / "core_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'agent_bridge: {enabled: true, base_url: "http://host.test", token: "tok-123", poll_interval_sec: 0.2}\n',
        encoding="utf-8",
    )

    # Set up fake Host Agent running in-process via httpx.ASGITransport
    codex_home = _create_fake_codex_home(tmp_path)
    svc = HostAgentService(
        data_dir=tmp_path / "host_data",
        codex_home=codex_home,
        antigravity_home=tmp_path / "agy",
        default_workdir=str(tmp_path / "demo_project"),
    )

    submitted_jobs: list[dict] = []

    async def fake_run_codex(job, timeout_sec, input_images, out_img_dir, wall_t0):
        submitted_jobs.append({
            "backend": job.backend,
            "task_kind": job.task_kind,
            "session_id": job.session_id,
            "prompt": job.prompt,
            "workdir": job.workdir,
        })
        if not job.session_id:
            job.session_id = "01a296e7-new-session-id"
        job.output_text = f"已完成：{job.prompt}"
        if job.task_kind == "image_gen":
            img = out_img_dir / "cat.png"
            img.write_bytes(TINY_PNG)
            rec = svc._register_artifact(img)
            if rec:
                job.artifacts.append(rec)

    monkeypatch.setattr(svc, "_run_codex_job", fake_run_codex)
    host_app = create_host_agent_app(data_dir=tmp_path / "host_data", token="tok-123", service=svc)
    transport = httpx.ASGITransport(app=host_app)

    app = create_app(data_dir, start_loop=False)
    with TestClient(app) as client:
        bridge: AgentBridge = client.app.state.agent_bridge
        bridge._transport = transport

        # 1. Non-owner MUST NOT trigger host agent
        stranger = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "999999",
            "sender_id": "999999", "sender_name": "路人", "content": "/status",
        }).json()
        assert "本机 Agent 状态" not in "\n".join(stranger["bubbles"])

        # 2. Owner in group WITHOUT @mention MUST NOT trigger host agent
        unmentioned = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "77777",
            "sender_id": "820288706", "sender_name": "主人", "content": "/status",
            "is_mentioned": False,
        }).json()
        assert "本机 Agent 状态" not in "\n".join(unmentioned["bubbles"])

        # 3. Owner in group WITH @mention -> short group ack + private DM in outbox!
        grp = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "77777",
            "sender_id": "820288706", "sender_name": "主人", "content": "/sessions",
            "is_mentioned": True,
        }).json()
        assert grp["should_reply"] is True
        assert "私聊" in "\n".join(grp["bubbles"])
        pending = client.get("/api/v1/outbox/pending", params={"platform": "qq"}).json()["items"]
        assert len(pending) == 1
        assert pending[0]["session_type"] == "private" and pending[0]["target_id"] == "820288706"
        assert "大肥鱼媒体修复会话" in "\n".join(pending[0]["bubbles"])
        client.post(f"/api/v1/outbox/{pending[0]['id']}/ack", json={"ok": True})

        # 4. Owner private chat: bind session #1 -> run /codex -> resumes exact desktop thread ID!
        bind = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人", "content": "切到第1个会话",
        }).json()
        assert "已切到 Codex 会话" in "\n".join(bind["bubbles"])

        run_reply = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人", "content": "/codex 帮我补两个单元测试",
        }).json()
        assert run_reply["should_reply"] is True and ("续接" in "\n".join(run_reply["bubbles"]) or "接着" in "\n".join(run_reply["bubbles"]))

        # Wait briefly for async job watcher to push completion to outbox
        deadline = time.monotonic() + 5.0
        items = []
        while time.monotonic() < deadline:
            items = client.get("/api/v1/outbox/pending", params={"platform": "qq"}).json()["items"]
            if items:
                break
            time.sleep(0.1)
        assert len(items) == 1
        assert submitted_jobs[-1]["session_id"] == "01a296e7-aaaa-bbbb-cccc-111111111111"
        assert "已完成：帮我补两个单元测试" in "\n".join(items[0]["bubbles"])
        client.post(f"/api/v1/outbox/{items[0]['id']}/ack", json={"ok": True})

        # 5. Image generation via Codex -> downloads artifact -> serves /api/v1/agent/media/{id} & attaches to outbox!
        draw_reply = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "77777",
            "sender_id": "820288706", "sender_name": "主人", "content": "/draw 赛博朋克橘猫",
            "is_mentioned": True,
        }).json()
        assert "画" in "\n".join(draw_reply["bubbles"]) or "生图" in "\n".join(draw_reply["bubbles"])

        deadline = time.monotonic() + 5.0
        draw_items = []
        while time.monotonic() < deadline:
            draw_items = client.get("/api/v1/outbox/pending", params={"platform": "qq"}).json()["items"]
            if draw_items:
                break
            time.sleep(0.1)
        assert len(draw_items) == 1
        assert draw_items[0]["session_type"] == "group" and draw_items[0]["target_id"] == "77777"
        assert len(draw_items[0]["attachments"]) == 1
        media_id = draw_items[0]["attachments"][0]["media_id"]
        media_resp = client.get(f"/api/v1/agent/media/{media_id}")
        assert media_resp.status_code == 200 and media_resp.content == TINY_PNG

        # 6. Console agent status endpoint works
        c_status = client.get("/api/v1/console/agent/status").json()
        assert c_status["ok"] is True and c_status["online"] is True


def test_astrbot_outbox_delivers_agent_images(monkeypatch):
    import logging
    import runpy
    import sys

    def decorator(*args, **kwargs):
        return lambda value: value

    class Star:
        def __init__(self, context):
            self.context = context

    modules = {
        "astrbot": SimpleNamespace(),
        "astrbot.api": SimpleNamespace(logger=logging.getLogger(__name__)),
        "astrbot.api.event": SimpleNamespace(
            AstrMessageEvent=object,
            MessageChain=object,
            filter=SimpleNamespace(event_message_type=decorator, EventMessageType=SimpleNamespace(ALL=0)),
        ),
        "astrbot.api.message_components": SimpleNamespace(At=object, Image=object, Record=object),
        "astrbot.api.star": SimpleNamespace(Star=Star, register=decorator),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    loaded = runpy.run_path(str(Path(__file__).parents[1] / "bridges/astrbot_plugin/main.py"))
    action = AsyncMock()
    adapter = SimpleNamespace(bot=SimpleNamespace(call_action=action), client_self_id="849697616")
    worker = loaded["DafeiyuBridge"](SimpleNamespace(get_platform_inst=lambda _: adapter), {})

    async def fake_request(method, path, **kwargs):
        if path == "outbox/pending":
            if kwargs["params"]["platform"] == "qq":
                return {
                    "items": [{
                        "id": 9,
                        "platform": "qq",
                        "reason": "agent_result",
                        "target_id": "820288706",
                        "session_type": "private",
                        "bubbles": ["【Codex 已完成】图画好啦"],
                        "attachments": [{"kind": "image", "media_id": "abcd1234.png"}],
                    }]
                }
            return {"items": []}
        return {"ok": True}

    async def fake_get(url):
        assert url == "/api/v1/agent/media/abcd1234.png"
        return SimpleNamespace(content=TINY_PNG, raise_for_status=lambda: None)

    ticks = [0.0]

    async def fake_sleep(sec):
        ticks[0] += sec

    worker.pacer = loaded["GlobalOutboundPacer"](10, 0, clock=lambda: ticks[0], sleep=fake_sleep)
    worker.request = fake_request
    worker.client = SimpleNamespace(get=fake_get)

    asyncio.run(worker.deliver_outbox())
    assert action.await_count == 2
    first_call = action.await_args_list[0]
    second_call = action.await_args_list[1]
    assert first_call.args[0] == "send_private_msg"
    assert first_call.kwargs["message"] == "【Codex 已完成】图画好啦"
    assert second_call.args[0] == "send_private_msg"
    img_seg = second_call.kwargs["message"][0]
    assert img_seg["type"] == "image"
    assert img_seg["data"]["file"] == "base64://" + base64.b64encode(TINY_PNG).decode("ascii")


def test_group_require_at_ignores_unmentioned_owner_messages_and_images(tmp_path, monkeypatch):
    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "strict_at_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'chat: {group_require_at: true, group_base_reply_rate: 0.0}\n',
        encoding="utf-8",
    )
    with TestClient(create_app(data_dir, start_loop=False)) as client:
        # Unmentioned owner image in group: must NOT reply and must NOT even log/monitor
        r1 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "1064721918",
            "sender_id": "820288706", "sender_name": "主人", "content": "",
            "images": ["data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")],
            "is_mentioned": False,
        }).json()
        assert r1["should_reply"] is False
        # Even calling bot's name without @ in group must NOT trigger
        r2 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "1064721918",
            "sender_id": "820288706", "sender_name": "主人", "content": "大肥鱼现在几点了",
            "is_mentioned": False,
        }).json()
        assert r2["should_reply"] is False
        assert client.app.state.db.query("SELECT COUNT(*) AS n FROM messages WHERE session_id='1064721918'")[0]["n"] == 0
        # Explicit @mention in group DOES reply
        r3 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "group", "session_id": "1064721918",
            "sender_id": "820288706", "sender_name": "主人", "content": "现在几点了",
            "is_mentioned": True,
        }).json()
        assert r3["should_reply"] is True and "北京时间" in r3["bubbles"][0]


def test_vision_routes_to_configured_deepseek_provider_with_headroom(tmp_path, monkeypatch):
    from core.config import Config
    from core.db import Database
    from core.llm import BudgetGovernor, OpenDesignClient

    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    monkeypatch.delenv("OPENDESIGN_API_KEY", raising=False)
    monkeypatch.delenv("WHU_DI_API_KEY", raising=False)
    monkeypatch.delenv("INTERN_AI_DISCOVERY_API_KEY", raising=False)

    data_dir = tmp_path / "vision_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "soul.yaml").write_text(
        (Path(__file__).parents[1] / "data" / "soul.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (data_dir / "config.yaml").write_text(
        (Path(__file__).parents[1] / "data" / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setenv("DAFEIYU_DATA_DIR", str(data_dir))
    cfg = Config(Path(__file__).parents[1])
    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "图里是一张聊天截图"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        })

    with Database(data_dir / "test.sqlite3") as db:
        budget = BudgetGovernor(cfg, db)
        async def run():
            async with OpenDesignClient(cfg, budget, transport=httpx.MockTransport(handler)) as llm:
                return await llm.chat(
                    [{"role": "user", "content": "描述图片"}],
                    route="vision",
                    images=["data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")],
                    max_tokens=800,
                )
        text = asyncio.run(run())
    assert text == "图里是一张聊天截图"
    assert seen and "api.deepseek.com" in seen[0][0]
    assert seen[0][1]["model"] == "deepseek-flash"
    assert seen[0][1]["max_tokens"] >= 2048


def test_natural_language_downloads_folder_inspection(tmp_path, monkeypatch):
    from tools.host_agent import resolve_host_path_alias

    resolved = resolve_host_path_alias("下载文件夹")
    assert resolved.lower().endswith("downloads")
    assert resolve_host_path_alias("D盘") == "D:\\"

    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY",
                 "DAFEIYU_HOST_AGENT_URL", "DAFEIYU_HOST_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "dl_core_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'agent_bridge: {enabled: true, base_url: "http://host.test", token: "tok-dl"}\n',
        encoding="utf-8",
    )
    fake_dl = tmp_path / "fake_downloads"
    fake_dl.mkdir()
    (fake_dl / "report.pdf").write_bytes(b"pdf")
    svc = HostAgentService(
        data_dir=tmp_path / "dl_host_data",
        codex_home=tmp_path / ".codex",
        antigravity_home=tmp_path / ".agy",
        default_workdir=str(fake_dl),
    )
    monkeypatch.setattr("tools.host_agent.resolve_host_path_alias", lambda raw, ws=None: str(fake_dl) if "下载" in raw else raw)
    host_app = create_host_agent_app(data_dir=tmp_path / "dl_host_data", token="tok-dl", service=svc)
    with TestClient(create_app(data_dir, start_loop=False)) as client:
        client.app.state.agent_bridge._transport = httpx.ASGITransport(app=host_app)
        reply = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "帮我看看我电脑的下载文件夹有什么",
        }).json()
        assert reply["should_reply"] is True
        assert "report.pdf" in "\n".join(reply["bubbles"])


def test_tool_use_multistep_locate_pid_and_gpt_brain_switch(tmp_path, monkeypatch):
    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY",
                 "DAFEIYU_HOST_AGENT_URL", "DAFEIYU_HOST_AGENT_TOKEN", "DAFEIYU_AGENT_BRAIN"):
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "tu_core"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'agent_bridge: {enabled: true, base_url: "http://host.test", token: "tok-tu", poll_interval_sec: 0.2}\n',
        encoding="utf-8",
    )
    course_dir = tmp_path / "OneDrive_mock" / "数据库第6章"
    course_dir.mkdir(parents=True)
    (course_dir / "精编资料.md").write_text("# ch6", encoding="utf-8")

    svc = HostAgentService(
        data_dir=tmp_path / "tu_host",
        codex_home=tmp_path / ".codex",
        antigravity_home=tmp_path / ".agy",
        default_workdir=str(tmp_path / "OneDrive_mock"),
    )
    monkeypatch.setattr(svc, "list_processes", lambda filt="": [
        {"pid": 28496, "parent_pid": 100, "name": "agy.exe", "working_set_mb": 120.5, "command_line": "agy.exe -p test"}
    ])

    dispatched: list[dict] = []

    async def fake_run_codex(job, timeout_sec, input_images, out_img_dir, wall_t0):
        job.pid = 44556
        dispatched.append({"backend": job.backend, "workdir": job.workdir, "model": job.model, "prompt": job.prompt})
        job.output_text = "GPT总管已完成检查"

    monkeypatch.setattr(svc, "_run_codex_job", fake_run_codex)
    host_app = create_host_agent_app(data_dir=tmp_path / "tu_host", token="tok-tu", service=svc)
    transport = httpx.ASGITransport(app=host_app)

    with TestClient(create_app(data_dir, start_loop=False)) as client:
        bridge: AgentBridge = client.app.state.agent_bridge
        bridge._transport = transport

        # 1. Tool-Use loop calls list_processes -> answers with exact PID 28496
        calls = iter([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "list_processes", "arguments": '{"filter":"agy"}'}}
            ]},
            {"role": "assistant", "content": "反重力正在跑，进程 PID 是 28496（agy.exe，占内存 120.5MB）。"},
        ])
        monkeypatch.setattr(bridge.llm, "complete_with_tools", AsyncMock(side_effect=lambda *a, **kw: next(calls)))
        r1 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "查看反重力任务的进程PID是多少",
        }).json()
        assert "28496" in "\n".join(r1["bubbles"])

        # 2. Tool-Use loop calls not_a_computer_task -> returns None from bridge (falls back to normal chat)
        monkeypatch.setattr(bridge.llm, "complete_with_tools", AsyncMock(return_value={
            "role": "assistant", "content": "", "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "not_a_computer_task", "arguments": '{"reason":"casual"}'}}
            ]
        }))
        monkeypatch.setattr(bridge.llm, "complete", AsyncMock(return_value="辛苦啦早点休息"))
        r2 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "我今天用codex写代码累死了",
        }).json()
        assert "辛苦啦" in "\n".join(r2["bubbles"])

        # 3. Switch orchestrator brain to GPT -> dispatches to local Codex GPT brain
        sw = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "把总管大脑换成 GPT",
        }).json()
        assert "GPT" in "\n".join(sw["bubbles"])

        gpt_turn = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "帮我检查一下电脑上的数据库第6章资料",
        }).json()
        assert "GPT" in "\n".join(gpt_turn["bubbles"])
        time.sleep(0.5)
        assert dispatched and dispatched[-1]["backend"] == "codex"
        assert dispatched[-1]["model"] == "gpt-6-luna"

        # 4. Switch back to DeepSeek
        sw2 = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "/brain deepseek",
        }).json()
        assert "DeepSeek" in "\n".join(sw2["bubbles"])


def test_self_upgrade_syntax_guard_and_post_restart_watcher_recovery(tmp_path, monkeypatch):
    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY",
                 "DAFEIYU_HOST_AGENT_URL", "DAFEIYU_HOST_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    fake_repo = tmp_path / "fake_dafeiyu"
    (fake_repo / "core").mkdir(parents=True)
    (fake_repo / "core" / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")

    svc = HostAgentService(
        data_dir=tmp_path / "su_host",
        codex_home=tmp_path / ".codex",
        antigravity_home=tmp_path / ".agy",
        default_workdir=str(fake_repo),
    )
    svc.dafeiyu_root = fake_repo

    # 1. Broken syntax MUST block restart
    host_app = create_host_agent_app(data_dir=tmp_path / "su_host", token="tok-su", service=svc)
    host_client = TestClient(host_app)
    res_bad = host_client.post(
        "/v1/dafeiyu/restart",
        json={"target": "core", "verify_first": True},
        headers={"X-Host-Agent-Token": "tok-su"},
    ).json()
    assert res_bad["ok"] is False and res_bad["stage"] == "py_compile"

    # Fix syntax -> verify passes
    (fake_repo / "core" / "broken.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    assert svc.verify_dafeiyu_code()["ok"] is True

    # 2. Dispatch self_upgrade & simulate Core restart recovery via recover_pending_watchers()
    data_dir = tmp_path / "su_core"
    data_dir.mkdir(parents=True)
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'agent_bridge: {enabled: true, base_url: "http://host.test", token: "tok-su", poll_interval_sec: 0.2}\n',
        encoding="utf-8",
    )

    seen_jobs: list[dict] = []

    async def fake_run_codex(job, timeout_sec, input_images, out_img_dir, wall_t0):
        job.pid = 77889
        seen_jobs.append({"task_kind": job.task_kind, "auto_restart": job.auto_restart, "workdir": job.workdir})
        job.output_text = "已安装情绪插件并通过全部单测"

    monkeypatch.setattr(svc, "_run_codex_job", fake_run_codex)
    monkeypatch.setattr(svc, "_detect_modified_dafeiyu_targets", lambda ts: [])
    transport = httpx.ASGITransport(app=host_app)

    with TestClient(create_app(data_dir, start_loop=False)) as client:
        bridge: AgentBridge = client.app.state.agent_bridge
        bridge._transport = transport
        reply = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "/upgrade 给大肥鱼装上情绪插件",
        }).json()
        assert "升级大肥鱼" in "\n".join(reply["bubbles"])
        assert seen_jobs and seen_jobs[0]["task_kind"] == "self_upgrade"
        assert seen_jobs[0]["auto_restart"] is True
        assert seen_jobs[0]["workdir"] == str(fake_repo)
        # Cancel watcher immediately to simulate Core restarting mid-job
        wb = bridge.get_workbench()
        job_id = next(iter(wb["running_jobs"]))
        # Let fake_run_codex finish inside host_app's event loop before closing client1's portal.
        client.portal.call(asyncio.sleep, 0.1)
        client.portal.call(bridge.shutdown)

    # Simulate fresh Core startup after restart -> recover_pending_watchers() delivers completion to outbox!
    with TestClient(create_app(data_dir, start_loop=False)) as client2:
        bridge2: AgentBridge = client2.app.state.agent_bridge
        bridge2._transport = transport
        # Manually keep running_jobs in workbench and trigger recovery inside event loop
        wb2 = bridge2.get_workbench()
        assert job_id in wb2["running_jobs"]
        restored = client2.portal.call(bridge2.recover_pending_watchers)
        assert restored == 1
        deadline = time.monotonic() + 5.0
        items = []
        while time.monotonic() < deadline:
            items = client2.get("/api/v1/outbox/pending", params={"platform": "qq"}).json()["items"]
            if items:
                break
            time.sleep(0.1)
        assert len(items) == 1
        assert "已安装情绪插件" in "\n".join(items[0]["bubbles"])


def test_pup_upgrades_context_forward_avatar_and_fast_lane(tmp_path, monkeypatch):
    import logging
    import runpy
    import sys
    from core.agent_bridge import _collect_draw_input_images, _build_forward_nodes

    # 1. On-demand group context + reply chain + recent/quoted images
    from bridges.astrbot_plugin.main import (
        BurstBuffer,
        InteractiveSendGuard,
        build_incoming_payload,
        fetch_group_context,
        qq_avatar_url,
    )

    now_ts = 1_800_000_000
    history_msgs = [
        {
            "message_id": "1001", "user_id": 51729575, "time": now_ts - 45,
            "sender": {"card": "quq", "nickname": "つへく"},
            "message": [{"type": "image", "data": {"url": "https://img.test/meme.jpg"}}],
        },
        {
            "message_id": "1002", "user_id": 2550838863, "time": now_ts - 20,
            "sender": {"card": "Animnia", "nickname": "Animnia"},
            "message": [{"type": "reply", "data": {"id": "1001"}}, {"type": "text", "data": {"text": "笑死"}}],
        },
        {
            "message_id": "1003", "user_id": 820288706, "time": now_ts - 1,
            "sender": {"card": "主人", "nickname": "awa"},
            "message": [{"type": "text", "data": {"text": "@大肥鱼 用我头像画个这个表情包"}}],
        },
    ]

    async def fake_call_action(action, **kwargs):
        if action == "get_group_msg_history":
            return {"data": {"messages": history_msgs}}
        if action == "get_msg":
            return {"data": history_msgs[0]}
        return {"data": {}}

    ctx, ctx_imgs = asyncio.run(fetch_group_context(
        fake_call_action, group_id="1064721918", bot_qq="849697616",
        current_msg_id="1003", reply_to_id="1001", now_ts=now_ts,
    ))
    assert len(ctx) == 2
    assert ctx[0]["sender_name"] == "quq" and ctx[0]["image_count"] == 1
    assert ctx[1]["reply_to_sender"] == "quq"
    assert len(ctx_imgs) == 1 and ctx_imgs[0]["from_reply"] is True and ctx_imgs[0]["url"] == "https://img.test/meme.jpg"

    # 2. Avatar + quoted reference image collection for draw jobs
    msg = SimpleNamespace(
        sender_id="820288706",
        images=[],
        context_images=ctx_imgs,
        sender_avatar_url=qq_avatar_url("820288706"),
    )
    draw_inputs = _collect_draw_input_images(msg, "用我头像画个这个表情包", task_kind="image_gen")
    assert any(item == "quote|https://img.test/meme.jpg" for item in draw_inputs)
    assert any(item == "avatar|https://q1.qlogo.cn/g?b=qq&nk=820288706&s=640" for item in draw_inputs)

    # 3. Fast-lane BurstBuffer + InteractiveSendGuard dedup
    buf = BurstBuffer(private_window=2.5, group_window=6.0, max_wait=7.0, fast_window=0.6)
    assert buf.add(("group", "1064721918", "820288706"), {"text": "@大肥鱼 笑点解析", "message_id": "m1"}, now=10.0, group=True, fast=True)
    assert buf.deadline(("group", "1064721918", "820288706")) == pytest.approx(10.6)

    ticks = [0.0]
    async def fake_sleep(sec):
        ticks[0] += sec
    guard = InteractiveSendGuard(min_gap_sec=0.35, dedup_ttl_sec=15.0, clock=lambda: ticks[0], sleep=fake_sleep)
    sent_texts = []
    async def fake_send(txt):
        sent_texts.append(txt)
        return "ok"
    asyncio.run(guard.send(fake_send, "你好", dedup_key=("group", "1", "h1")))
    asyncio.run(guard.send(fake_send, "你好", dedup_key=("group", "1", "h1")))  # duplicate suppressed
    asyncio.run(guard.send(fake_send, "第二条", dedup_key=("group", "1", "h2")))
    assert sent_texts == ["你好", "第二条"]
    assert ticks[0] == pytest.approx(0.35)

    # 4. Forward-message outbox delivery (send_group_forward_msg)
    def decorator(*args, **kwargs):
        return lambda value: value

    class Star:
        def __init__(self, context):
            self.context = context

    modules = {
        "astrbot": SimpleNamespace(),
        "astrbot.api": SimpleNamespace(logger=logging.getLogger(__name__)),
        "astrbot.api.event": SimpleNamespace(
            AstrMessageEvent=object,
            MessageChain=object,
            filter=SimpleNamespace(event_message_type=decorator, EventMessageType=SimpleNamespace(ALL=0)),
        ),
        "astrbot.api.message_components": SimpleNamespace(At=object, Image=object, Record=object),
        "astrbot.api.star": SimpleNamespace(Star=Star, register=decorator),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    loaded = runpy.run_path(str(Path(__file__).parents[1] / "bridges/astrbot_plugin/main.py"))
    action = AsyncMock()
    adapter = SimpleNamespace(bot=SimpleNamespace(call_action=action), client_self_id="849697616")
    worker = loaded["DafeiyuBridge"](SimpleNamespace(get_platform_inst=lambda _: adapter), {})
    worker.interactive_guard = loaded["InteractiveSendGuard"](min_gap_sec=0.0, dedup_ttl_sec=0.0)
    nodes = _build_forward_nodes("Codex 完整报告", "A" * 500, meta_line="后端：Codex | 耗时：4.2s")

    async def fake_req(method, path, **kwargs):
        if path == "outbox/pending" and kwargs["params"]["platform"] == "qq":
            return {
                "items": [{
                    "id": 42,
                    "platform": "qq",
                    "reason": "agent_result",
                    "target_id": "1064721918",
                    "session_type": "group",
                    "bubbles": ["Codex 翻完了，今天主要改了两个模块。"],
                    "attachments": [{"kind": "forward", "title": "Codex 完整报告", "nodes": nodes}],
                }]
            }
        return {"items": []} if path == "outbox/pending" else {"ok": True}

    worker.request = fake_req
    asyncio.run(worker.deliver_outbox())
    assert action.await_count == 2
    assert action.await_args_list[0].args[0] == "send_group_msg"
    assert action.await_args_list[1].args[0] == "send_group_forward_msg"
    assert len(action.await_args_list[1].kwargs["messages"]) == 2

    # 5. Host Agent materializes labeled data-URI images cleanly
    host_svc = HostAgentService(data_dir=tmp_path / "host_mat", default_workdir=str(tmp_path))
    mat_dir = tmp_path / "mat_out"
    mat_dir.mkdir()
    b64_png = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
    saved = host_svc._materialize_input_images([f"avatar|{b64_png}", f"quote|{b64_png}"], mat_dir)
    assert len(saved) == 2
    assert saved[0][0] == "avatar" and saved[0][1].name.startswith("avatar_") and saved[0][1].suffix == ".png"
    assert saved[1][0] == "quote" and saved[1][1].name.startswith("quote_") and saved[1][1].suffix == ".png"

    # 6. build_incoming_payload preserves recent_context, context_images, sender_avatar_url
    payload = build_incoming_payload(
        session_id="1064721918", sender_id="820288706", sender_name="主人", session_type="group",
        parts=[{"text": "笑点解析", "is_mentioned": True, "message_id": "1003"}],
        recent_context=ctx, context_images=ctx_imgs, sender_avatar_url=qq_avatar_url("820288706"),
    )
    assert payload["recent_context"] == ctx
    assert payload["context_images"] == ctx_imgs
    assert payload["sender_avatar_url"].endswith("nk=820288706&s=640")


def test_codex_and_antigravity_workspace_discovery_and_auto_selection(tmp_path, monkeypatch):
    import tools.host_agent as ha_mod
    for name in ("DAFEIYU_AUTH_TOKEN", "DAFEIYU_OWNER_QQ", "OPENDESIGN_API_KEY",
                 "DAFEIYU_HOST_AGENT_URL", "DAFEIYU_HOST_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ha_mod, "_is_ephemeral_workspace", lambda p: "ephemeral_tmp" in str(p).lower())

    # Create mock OneDrive active workspace vs Desktop/其他文件夹 archive copy
    od_ws = tmp_path / "OneDrive" / "同步办公文件夹" / "大三上课程ppt和资料"
    (od_ws / "27上数据库系统 第6章 完" / "精编复习").mkdir(parents=True)
    (od_ws / "27上数据库系统 第6章 完" / "软工26课件 第六章").mkdir(parents=True)
    dk_arch = tmp_path / "Desktop" / "其他文件夹" / "大三上课程ppt和资料"
    (dk_arch / "27上数据库系统 第6章 完" / "精编复习").mkdir(parents=True)

    # Populate Codex global-state local-projects + state_5.sqlite threads
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / ".codex-global-state.json").write_text(
        json.dumps({
            "local-projects": {
                "p1": {"id": "p1", "name": "大三上本学期课程实验作业", "rootPaths": [str(od_ws)], "updatedAt": 1795000000000},
                "p2": {"id": "p2", "name": "其他文件夹", "rootPaths": [str(tmp_path / "Desktop" / "其他文件夹")], "updatedAt": 1790000000000},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    con = sqlite3.connect(codex_home / "state_5.sqlite")
    con.execute("CREATE TABLE threads (id TEXT, title TEXT, name TEXT, cwd TEXT, updated_at INTEGER, created_at INTEGER, model TEXT, tokens_used INTEGER, git_branch TEXT, rollout_path TEXT, archived INTEGER)")
    con.execute("INSERT INTO threads VALUES ('t1','ch6','ch6',?,1795000000,1794000000,'gpt-6.2-sol',100,'','',0)", (str(od_ws),))
    con.commit()
    con.close()

    # Populate Antigravity agyhub_summaries_proto.pb + conversation_summaries.db
    agy_home = tmp_path / ".agy"
    agy_home.mkdir()
    uri_bytes = ("file:///" + str(od_ws).replace("\\", "/")).encode("utf-8")
    (agy_home / "agyhub_summaries_proto.pb").write_bytes(b"\x0a\x20" + uri_bytes + b"B*\x10\x01")
    con_a = sqlite3.connect(agy_home / "conversation_summaries.db")
    con_a.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INTEGER, last_modified_time INTEGER, project TEXT)")
    con_a.execute("INSERT INTO conversations_fts VALUES ('c1', -1, 1797404781079774500, '大三上课程ppt和资料')")
    con_a.commit()
    con_a.close()

    svc = HostAgentService(
        data_dir=tmp_path / "ws_host",
        codex_home=codex_home,
        antigravity_home=agy_home,
        default_workdir=str(tmp_path / "default_ws"),
    )
    (tmp_path / "default_ws").mkdir()

    # 1. list_known_workspaces merges BOTH Codex & Antigravity sources and aliases
    ws_list = svc.list_known_workspaces()
    od_entry = next((w for w in ws_list if Path(w["path"]).resolve() == od_ws.resolve()), None)
    assert od_entry is not None
    assert set(od_entry["backends"]) == {"antigravity", "codex"}
    assert "大三上本学期课程实验作业" in od_entry["aliases"]
    assert od_entry["session_count"] >= 2

    # 2. match_workspace picks OneDrive workspace over Desktop/其他文件夹
    matched = svc.match_workspace("让反重力把我数据库第6章的精编资料按照我最新的软工26ppt重新生成", backend="antigravity")
    assert matched["best"] is not None
    assert Path(matched["best"]["path"]).resolve() == od_ws.resolve()

    # 3. dispatch_agent_job auto-upgrades missing or 其他文件夹 workdir to the matched registered workspace
    dispatched: list[dict] = []

    async def fake_run_agy(job, timeout_sec, input_images, out_img_dir, wall_t0):
        job.pid = 77889
        dispatched.append({"backend": job.backend, "workdir": job.workdir, "prompt": job.prompt})
        job.output_text = "已在 OneDrive 工作区完成"

    monkeypatch.setattr(svc, "_run_agy_job", fake_run_agy)
    host_app = create_host_agent_app(data_dir=tmp_path / "ws_host", token="tok-ws", service=svc)
    transport = httpx.ASGITransport(app=host_app)

    data_dir = tmp_path / "ws_core"
    data_dir.mkdir()
    (data_dir / "config.yaml").write_text(
        'owner: {qq_id: "820288706", name: "主人"}\n'
        'agent_bridge: {enabled: true, base_url: "http://host.test", token: "tok-ws", default_workdir: "' + str(tmp_path / "default_ws").replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    with TestClient(create_app(data_dir, start_loop=False)) as client:
        bridge: AgentBridge = client.app.state.agent_bridge
        bridge._transport = transport
        # Simulate LLM accidentally passing Desktop\其他文件夹 -> bridge auto-upgrades to registered OneDrive workspace
        calls = iter([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "d1", "type": "function", "function": {
                    "name": "dispatch_agent_job",
                    "arguments": json.dumps({
                        "backend": "antigravity",
                        "workdir": str(dk_arch),
                        "prompt": "重新生成数据库第6章精编资料和网页",
                    }, ensure_ascii=False),
                }}
            ]},
            {"role": "assistant", "content": "交给反重力在 OneDrive 课程工作区跑了，弄完发你。"},
        ])
        monkeypatch.setattr(bridge.llm, "complete_with_tools", AsyncMock(side_effect=lambda *a, **kw: next(calls)))
        res = client.post("/api/v1/chat/incoming", json={
            "platform": "qq", "session_type": "private", "session_id": "820288706",
            "sender_id": "820288706", "sender_name": "主人",
            "content": "让反重力把我数据库第6章的精编资料按照我最新的软工26ppt重新生成",
        }).json()
        assert "OneDrive" in "\n".join(res["bubbles"]) or "反重力" in "\n".join(res["bubbles"])
        time.sleep(0.5)
        assert dispatched and Path(dispatched[-1]["workdir"]).resolve() == od_ws.resolve()

