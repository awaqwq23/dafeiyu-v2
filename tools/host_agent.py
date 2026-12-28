"""Windows Host Resident Agent Daemon for Dafeiyu v2.

Runs natively on the Windows host (outside Docker) as an OpenClaw-style persistent
background service. Exposes a token-authenticated local HTTP API that allows Dafeiyu
Core (whether in Docker via host.docker.internal or native) to:
- Inspect Codex & Antigravity (agy) health, quotas, and live/recent desktop sessions
- Browse and read arbitrary host workspaces/files and git repositories
- Start, resume, queue, monitor, and cancel multi-turn Codex & Antigravity jobs
- Generate and collect images via Codex (native / magpie-image MCP) or Antigravity
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import glob
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import deque
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from hmac import compare_digest
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

log = logging.getLogger("dafeiyu.host_agent")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", "dist", "build"}
MAX_TEXT_READ_CHARS = 24_000
MAX_ARTIFACTS_PER_JOB = 6
MAX_STORED_JOBS = 60

IMAGE_PATH_RE = re.compile(
    r"""(?:[A-Za-z]:\\[^\r\n"'<>|*?\]]+?\.(?:png|jpg|jpeg|webp|gif)|[A-Za-z]:/[^\r\n"'<>|*?\]]+?\.(?:png|jpg|jpeg|webp|gif))""",
    re.I,
)

ARCHIVE_PATH_HINTS = ("其他文件夹", "旧版", "备份", "backup", "archive", "副本", "\\old\\", "/old/")
EPHEMERAL_PATH_HINTS = (
    "\\appdata\\local\\temp",
    "/appdata/local/temp",
    "\\temp\\",
    "/.codex/worktrees",
    "\\.codex\\worktrees",
    "/.codex/visualizations",
    "\\.codex\\visualizations",
    "\\documents\\codex\\",
    "\\appdata\\local\\magpiequotaledger",
)
QUERY_STOP_WORDS = {
    "帮我", "把我", "让我", "请你", "一下", "那个", "这个", "里面", "里的", "我的", "我们",
    "最新", "新的", "老版", "旧版", "按照", "根据", "重新", "生成", "修改", "更新", "替换",
    "查看", "看看", "检查", "运行", "执行", "调用", "使用", "反重力", "codex", "chatgpt",
    "gpt", "agy", "antigravity", "工作区", "文件夹", "目录", "文件", "资料", "内容",
}


def _is_ephemeral_workspace(path_obj: Path) -> bool:
    s = str(path_obj).lower()
    if any(h in s for h in EPHEMERAL_PATH_HINTS):
        return True
    if path_obj.name.startswith("."):
        return True
    if re.fullmatch(r"[a-z]:\\", s):
        return True
    return False


def _is_archive_path(path_str: str) -> bool:
    low = path_str.lower()
    return any(h in low for h in ARCHIVE_PATH_HINTS)


def _extract_agy_workspace_paths(pb_path: Path) -> list[str]:
    """Extract existing local workspace directory paths from Antigravity's agyhub_summaries_proto.pb."""
    if not pb_path.is_file():
        return []
    try:
        data = pb_path.read_bytes()
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for raw_uri in re.findall(rb"file:///[^\x00-\x1f\"'<>]+", data):
        decoded = unquote(raw_uri.decode("utf-8", errors="ignore"))
        path_part = decoded[8:] if decoded.startswith("file:///") else decoded
        if re.match(r"^[A-Za-z]:/", path_part):
            path_part = path_part[0].upper() + path_part[1:]
        norm = path_part.replace("/", "\\").rstrip("\\")
        # Protobuf string bytes may be immediately followed by 1-3 ASCII field-tag bytes (e.g. 'B*').
        # Try exact string first, then strip up to 3 trailing characters until a real directory matches.
        matched_dir: Path | None = None
        for trim in range(0, 4):
            cand = norm[:-trim] if trim else norm
            if len(cand) < 4:
                break
            p = Path(cand)
            try:
                if p.is_dir():
                    matched_dir = p.resolve()
                    break
            except OSError:
                continue
        if matched_dir is None or _is_ephemeral_workspace(matched_dir):
            continue
        key = str(matched_dir).lower()
        if key not in seen:
            seen.add(key)
            found.append(str(matched_dir))
    return found


def _extract_query_terms(query: str) -> list[str]:
    """Extract meaningful Chinese & English tokens (plus short CJK chunks) for workspace matching."""
    raw = (query or "").strip()
    if not raw:
        return []
    # Keep alphanumeric words and CJK runs
    parts = re.findall(r"[A-Za-z0-9_.\-]+|[\u4e00-\u9fff]+", raw)
    terms: list[str] = []
    seen: set[str] = set()

    def add_term(t: str) -> None:
        tl = t.casefold().strip()
        if not tl or len(tl) < 2 and not tl.isdigit():
            return
        if tl in QUERY_STOP_WORDS:
            return
        if tl not in seen:
            seen.add(tl)
            terms.append(tl)

    for p in parts:
        pl = p.casefold()
        if re.fullmatch(r"[A-Za-z0-9_.\-]+", p):
            add_term(pl)
            for sub in re.findall(r"[A-Za-z]{2,}|[0-9]{2,}", p):
                add_term(sub)
        else:
            # Strip filler substrings from long CJK clauses
            cleaned = p
            for sw in sorted(QUERY_STOP_WORDS, key=len, reverse=True):
                if re.search(r"[\u4e00-\u9fff]", sw) and len(cleaned) > len(sw):
                    cleaned = cleaned.replace(sw, " ")
            for seg in cleaned.split():
                seg = seg.strip("的了在第章节里中上下和与把")
                if not seg:
                    continue
                add_term(seg)
                if len(seg) >= 4:
                    for n in (3, 2):
                        for i in range(0, len(seg) - n + 1):
                            add_term(seg[i : i + n])
    return terms[:32]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def strip_win_extended_prefix(path_str: str) -> str:
    if not path_str:
        return ""
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def resolve_host_path_alias(raw: str, workspaces: list[dict[str, Any]] | None = None) -> str:
    """Resolve Chinese/English Windows well-known folder aliases, drive letters, and workspace names."""
    cleaned = strip_win_extended_prefix(raw or "").strip().strip("\"'")
    if not cleaned:
        return ""
    # Already a Windows or UNC path
    if re.match(r"^[A-Za-z]:[\\/]", cleaned) or cleaned.startswith("\\\\"):
        return cleaned
    # Bare drive letter like "D:" or "d盘" or "D盘根目录"
    m_drive = re.fullmatch(r"([A-Za-z])\s*(?::|盘(?:根目录|目录|里)?)(?:[\\/](.*))?", cleaned, re.I)
    if m_drive:
        drive = f"{m_drive.group(1).upper()}:\\"
        sub = (m_drive.group(2) or "").strip("\\/")
        return str(Path(drive) / sub) if sub else drive

    home = Path.home()
    onedrive_sync = home / "OneDrive" / "同步办公文件夹"
    alias_map = [
        (("同步办公文件夹", "同步办公"), onedrive_sync if onedrive_sync.is_dir() else (home / "OneDrive")),
        (("onedrive", "云盘", "网盘"), home / "OneDrive"),
        (("下载文件夹", "下载目录", "下载", "downloads", "download"), home / "Downloads"),
        (("桌面文件夹", "桌面目录", "桌面", "desktop"), home / "Desktop"),
        (("我的文档", "文档文件夹", "文档目录", "文档", "documents", "docs"), home / "Documents"),
        (("图片文件夹", "我的图片", "图片目录", "图片", "pictures"), home / "Pictures"),
        (("视频文件夹", "视频目录", "视频", "videos"), home / "Videos"),
        (("音乐文件夹", "音乐目录", "音乐", "music"), home / "Music"),
        (("用户目录", "主目录", "家目录", "home"), home),
    ]
    norm = cleaned.replace("\\", "/")
    head, _, tail = norm.partition("/")
    head_cf = head.strip().casefold()
    for keys, target_base in alias_map:
        if head_cf in keys:
            return str(target_base / tail.strip("/")) if tail.strip("/") else str(target_base)

    # Fuzzy match known workspace name or project alias (preferring non-archive registered workspaces)
    cleaned_cf = cleaned.casefold()
    for ws in (workspaces or []):
        path_val = str(ws.get("path") or "")
        if not path_val:
            continue
        names = [str(ws.get("name") or "")] + [str(a) for a in (ws.get("aliases") or [])]
        for nm in names:
            nm_cf = nm.casefold().strip()
            if nm_cf and (cleaned_cf == nm_cf or cleaned_cf in nm_cf or nm_cf in cleaned_cf):
                return path_val
    return cleaned


def is_local_or_docker_ip(host: str | None) -> bool:
    if not host:
        return True
    if host in {"localhost", "testclient"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def load_or_create_token(data_dir: Path) -> str:
    env_token = os.getenv("DAFEIYU_HOST_AGENT_TOKEN", "").strip()
    if env_token:
        return env_token
    accounts_dir = data_dir / "accounts"
    accounts_dir.mkdir(parents=True, exist_ok=True)
    token_file = accounts_dir / "host_agent_token"
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    tmp = accounts_dir / f".host_agent_token.{os.getpid()}.tmp"
    tmp.write_text(token, encoding="utf-8")
    tmp.replace(token_file)
    return token


_CODEX_EXE_CACHE: str = ""


def find_codex_exe(override: str = "", codex_home: Path | None = None) -> str:
    global _CODEX_EXE_CACHE
    if override and Path(override).is_file():
        return override
    env_override = os.getenv("CODEX_EXE_PATH", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override
    if _CODEX_EXE_CACHE and Path(_CODEX_EXE_CACHE).is_file():
        return _CODEX_EXE_CACHE
    for name in ("codex", "codex.exe"):
        which = shutil.which(name)
        if which and Path(which).is_file():
            _CODEX_EXE_CACHE = which
            return which
    # Fast check: Codex Desktop records its exact WindowsApps path in config.toml
    cfg_path = (codex_home or (Path.home() / ".codex")) / "config.toml"
    if cfg_path.is_file():
        with suppress(Exception):
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
            cli_path = (((cfg.get("mcp_servers") or {}).get("node_repl") or {}).get("env") or {}).get("CODEX_CLI_PATH", "")
            if isinstance(cli_path, str) and cli_path.strip() and Path(cli_path.strip()).is_file():
                _CODEX_EXE_CACHE = cli_path.strip()
                return _CODEX_EXE_CACHE
    if os.name == "nt":
        # WindowsApps denies directory listing, so query Appx package install location first
        ps_cmd = (
            "(Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue "
            "| Sort-Object Version -Descending | Select-Object -First 1).InstallLocation"
        )
        code, stdout, _ = _run_quick_cmd(["powershell", "-NoProfile", "-Command", ps_cmd], timeout=8.0)
        loc = stdout.strip() if code == 0 else ""
        if loc:
            cand = Path(loc) / "app" / "resources" / "codex.exe"
            if cand.is_file():
                _CODEX_EXE_CACHE = str(cand)
                return _CODEX_EXE_CACHE
    candidates = sorted(
        glob.glob(r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe"),
        reverse=True,
    )
    for cand in candidates:
        if Path(cand).is_file():
            _CODEX_EXE_CACHE = cand
            return cand
    return ""


def find_agy_exe(override: str = "") -> str:
    if override and Path(override).is_file():
        return override
    env_override = os.getenv("AGY_EXE_PATH", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override
    which = shutil.which("agy")
    if which and Path(which).is_file():
        return which
    local_app = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    cand = Path(local_app) / "agy" / "bin" / "agy.exe"
    if cand.is_file():
        return str(cand)
    return ""


def _run_quick_cmd(args: list[str], *, cwd: str | None = None, timeout: float = 12.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "cwd": cwd,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(args, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)


def _read_tail_lines(path: Path, max_lines: int = 80, max_bytes: int = 256_000) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            data = fh.read().decode("utf-8", errors="replace")
        return list(deque(data.splitlines(), maxlen=max_lines))
    except OSError:
        return []


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("output_text") or item.get("input_text") or ""
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        text = content.get("text") or content.get("message") or ""
        return str(text).strip()
    return ""


def _parse_codex_rollout_tail(rollout_path: Path, limit: int = 8) -> dict[str, Any]:
    lines = _read_tail_lines(rollout_path, max_lines=160, max_bytes=320_000)
    messages: list[dict[str, str]] = []
    last_tools: list[str] = []
    last_timestamp = ""
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        ts = str(obj.get("timestamp") or "")
        if ts:
            last_timestamp = ts
        entry_type = obj.get("type", "")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type", "")
        if entry_type == "response_item":
            if ptype == "message":
                role = str(payload.get("role") or "")
                text = _extract_text_from_content(payload.get("content"))
                if role in {"user", "assistant"} and text:
                    messages.append({"role": role, "text": text[:600], "timestamp": ts})
            elif ptype in {"function_call", "custom_tool_call", "mcp_tool_call"}:
                name = str(payload.get("name") or payload.get("tool") or ptype)
                last_tools.append(name)
        elif entry_type == "event_msg":
            if ptype in {"user_message", "agent_message"}:
                role = "user" if ptype == "user_message" else "assistant"
                text = str(payload.get("message") or "").strip()
                if text:
                    messages.append({"role": role, "text": text[:600], "timestamp": ts})
    # Deduplicate consecutive identical messages
    deduped: list[dict[str, str]] = []
    for msg in messages:
        if deduped and deduped[-1]["role"] == msg["role"] and deduped[-1]["text"] == msg["text"]:
            continue
        deduped.append(msg)
    return {
        "recent_messages": deduped[-limit:],
        "recent_tools": last_tools[-6:],
        "last_event_at": last_timestamp,
    }


def _parse_agy_transcript_tail(transcript_path: Path, limit: int = 8) -> dict[str, Any]:
    lines = _read_tail_lines(transcript_path, max_lines=120, max_bytes=320_000)
    messages: list[dict[str, str]] = []
    last_tools: list[str] = []
    last_timestamp = ""
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        ts = str(obj.get("timestamp") or obj.get("created_at") or "")
        if ts:
            last_timestamp = ts
        role = str(obj.get("role") or obj.get("type") or "").lower()
        if role in {"user", "assistant", "model"}:
            norm_role = "assistant" if role == "model" else role
            text = _extract_text_from_content(obj.get("content") or obj.get("text") or obj.get("parts"))
            if text:
                messages.append({"role": norm_role, "text": text[:600], "timestamp": ts})
        tool_name = obj.get("tool") or obj.get("tool_name") or obj.get("name")
        if isinstance(tool_name, str) and ("tool" in role or obj.get("tool_call")):
            last_tools.append(tool_name)
    return {
        "recent_messages": messages[-limit:],
        "recent_tools": last_tools[-6:],
        "last_event_at": last_timestamp,
    }


def _parse_agy_usage_output(raw: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in re.split(r"\t+|\s{2,}", line) if part.strip()]
        if len(parts) >= 3:
            items.append({
                "group": parts[0],
                "window": parts[1],
                "remaining": parts[2],
                "reset_at": parts[3] if len(parts) > 3 else "",
            })
    return items


def _parse_agy_conversations_output(raw: str) -> list[dict[str, Any]]:
    sessions: list[dict[str, Any]] = []
    row_re = re.compile(
        r"^([0-9a-fA-F-]{16,})\s+([0-9.]+\s*[KMGTP]?B)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$"
    )
    for line in raw.splitlines():
        m = row_re.match(line.strip())
        if not m:
            continue
        conv_id, size_str, modified, status, title = m.groups()
        sessions.append({
            "backend": "antigravity",
            "id": conv_id,
            "title": title.strip(),
            "status": status.lower(),
            "updated_at": modified.strip(),
            "size": size_str.strip(),
            "cwd": "",
        })
    return sessions


def _find_image_paths_in_text(text: str) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for match in IMAGE_PATH_RE.findall(text or ""):
        cleaned = match.strip().rstrip(".,;:)]}`'\"")
        p = Path(cleaned)
        key = str(p).lower()
        if key not in seen and p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            seen.add(key)
            found.append(p)
    return found


@dataclass
class ArtifactRecord:
    artifact_id: str
    filename: str
    path: str
    mime: str
    size_bytes: int
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class AgentJob:
    job_id: str
    backend: Literal["codex", "antigravity"]
    task_kind: Literal["task", "image_gen", "review", "self_upgrade"]
    prompt: str
    workdir: str
    session_id: str = ""
    model: str = ""
    sandbox: str = "default"
    queue_if_busy: bool = False
    auto_restart: bool = False
    status: Literal["queued", "running", "completed", "failed", "cancelled"] = "queued"
    progress: str = "等待启动"
    pid: int = 0
    command_preview: str = ""
    live_log_tail: list[str] = field(default_factory=list)
    output_text: str = ""
    error: str = ""
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    started_at: str = ""
    finished_at: str = ""
    elapsed_sec: float = 0.0
    delivery_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class JobCreateRequest(BaseModel):
    backend: Literal["codex", "antigravity"] = "codex"
    task_kind: Literal["task", "image_gen", "review", "self_upgrade"] = "task"
    prompt: str = Field(min_length=1, max_length=32000)
    workdir: str = ""
    session_id: str = ""
    model: str = ""
    sandbox: Literal["default", "read-only", "workspace-write", "danger-full-access"] = "default"
    queue_if_busy: bool = False
    auto_restart: bool = False
    timeout_sec: int = Field(default=600, ge=30, le=3600)
    input_images: list[str] = Field(default_factory=list)
    delivery_meta: dict[str, Any] = Field(default_factory=dict)


class DafeiyuRestartRequest(BaseModel):
    target: Literal["core", "astrbot", "host_agent", "all"] = "core"
    verify_first: bool = True
    delay_sec: float = Field(default=0.0, ge=0.0, le=15.0)
    notify_owner: bool = True
    force: bool = False


class ClipboardRequest(BaseModel):
    action: Literal["get", "set"] = "get"
    text: str = Field(default="", max_length=20000)


class DesktopOpenRequest(BaseModel):
    target: str = Field(min_length=1, max_length=1000)


class DesktopPowerRequest(BaseModel):
    action: Literal["lock", "sleep", "mute", "vol_up", "vol_down", "play_pause"]


class SendFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=1000)


class WorkspaceInspectRequest(BaseModel):
    action: Literal["workspaces", "match_workspace", "list_dir", "read_file", "find_files", "search_text", "git_status", "locate"] = "workspaces"
    path: str = ""
    pattern: str = ""
    query: str = ""
    backend: str = ""
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=200, ge=1)
    limit: int = Field(default=50, ge=1, le=200)


class ShellExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=4000)
    cwd: str = ""
    timeout_sec: int = Field(default=25, ge=2, le=60)


class ChatCompletionRequest(BaseModel):
    provider: Literal["codex", "agy", "auto"] = "codex"
    model: str = "gpt-6-luna"
    messages: list[dict[str, Any]] = Field(default_factory=list)
    timeout_sec: int = Field(default=40, ge=5, le=120)
    effort: Literal["low", "medium", "high"] = "low"


DANGEROUS_SHELL_RE = re.compile(
    r"(?:format-volume|clear-disk|remove-item\s+.*-recurse\s+.*(?:[cC]:\\windows|[cC]:\\users\\?$|[cC]:\\?$)|"
    r"\brm\s+-rf\s+/|\bshutdown\b|\brestart-computer\b|\bstop-computer\b)",
    re.I,
)


class HostAgentService:
    """Persistent host-side agent controller for Codex, Antigravity, and local files."""

    def __init__(
        self,
        *,
        data_dir: Path,
        codex_home: Path | None = None,
        antigravity_home: Path | None = None,
        magpie_quotas_path: Path | None = None,
        codex_exe: str = "",
        agy_exe: str = "",
        default_workdir: str = "",
    ):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.codex_home = (codex_home or (Path.home() / ".codex")).resolve()
        self.antigravity_home = (antigravity_home or (Path.home() / ".gemini" / "antigravity")).resolve()
        self.magpie_quotas_path = (
            magpie_quotas_path or (Path.home() / ".config" / "magpie" / "quotas.json")
        ).resolve()
        self.codex_exe_override = codex_exe
        self.agy_exe_override = agy_exe
        self.default_workdir = default_workdir or str(self.data_dir.parent.parent)
        self.dafeiyu_root = Path(__file__).resolve().parents[1]
        self.started_at = time.monotonic()

        self.runtime_dir = self.data_dir / "host_agent"
        self.artifacts_dir = self.runtime_dir / "artifacts"
        self.jobs_file = self.runtime_dir / "jobs.json"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

        self.jobs: dict[str, AgentJob] = {}
        self.artifacts: dict[str, ArtifactRecord] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._agy_quota_cache: tuple[float, list[dict[str, str]]] = (0.0, [])
        self._agy_quota_lock = threading.Lock()
        self._agy_quota_thread: threading.Thread | None = None
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._status_refreshing = False
        self._load_persisted_jobs()
        # Pre-warm agy quota & status caches asynchronously so /v1/status responds instantly.
        self._trigger_agy_quota_refresh()
        self._trigger_status_refresh()

    def _load_persisted_jobs(self) -> None:
        if not self.jobs_file.is_file():
            return
        try:
            raw = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, list):
            return
        for item in raw[-MAX_STORED_JOBS:]:
            if not isinstance(item, dict) or not item.get("job_id"):
                continue
            try:
                job = AgentJob(**item)
            except TypeError:
                continue
            if job.status in {"queued", "running"}:
                job.status = "failed"
                job.error = "host agent restarted while job was in progress"
                job.finished_at = job.finished_at or utc_now_iso()
            self.jobs[job.job_id] = job
            for art in job.artifacts:
                aid = art.get("artifact_id")
                apath = art.get("path")
                if aid and apath and Path(apath).is_file():
                    self.artifacts[aid] = ArtifactRecord(
                        artifact_id=aid,
                        filename=art.get("filename", Path(apath).name),
                        path=apath,
                        mime=art.get("mime", "image/png"),
                        size_bytes=int(art.get("size_bytes", 0)),
                        created_at=art.get("created_at", utc_now_iso()),
                    )

    def _save_jobs(self) -> None:
        items = list(self.jobs.values())[-MAX_STORED_JOBS:]
        self.jobs = {job.job_id: job for job in items}
        payload = json.dumps([job.to_dict() for job in items], ensure_ascii=False, indent=2)
        tmp = self.runtime_dir / f".jobs.{os.getpid()}.tmp"
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.jobs_file)
        except OSError as exc:
            log.warning("Failed to persist host agent jobs: %s", exc)

    def _prune_old_artifacts(self) -> None:
        try:
            files = sorted(self.artifacts_dir.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        keep_paths = {Path(rec.path).resolve() for rec in self.artifacts.values()}
        cutoff = time.time() - 48 * 3600
        for idx, fpath in enumerate(files):
            if not fpath.is_file():
                continue
            if idx >= 80 or (fpath.stat().st_mtime < cutoff and fpath.resolve() not in keep_paths):
                with suppress(OSError):
                    fpath.unlink()

    def _register_artifact(self, src_path: Path, *, allow_any_file: bool = False) -> dict[str, Any] | None:
        if not src_path.is_file():
            return None
        if not allow_any_file and src_path.suffix.lower() not in IMAGE_EXTS:
            return None
        try:
            size = src_path.stat().st_size
        except OSError:
            return None
        max_bytes = 25 * 1024 * 1024 if allow_any_file else 20 * 1024 * 1024
        if size <= 0 or size > max_bytes:
            return None
        artifact_id = uuid4().hex[:16]
        ext = src_path.suffix.lower()[:12] or (".bin" if allow_any_file else ".png")
        dst = self.artifacts_dir / f"{artifact_id}{ext}"
        try:
            shutil.copy2(src_path, dst)
        except OSError:
            return None
        mime = mimetypes.guess_type(dst.name)[0] or ("application/octet-stream" if allow_any_file else "image/png")
        rec = ArtifactRecord(
            artifact_id=artifact_id,
            filename=src_path.name if allow_any_file else dst.name,
            path=str(dst),
            mime=mime,
            size_bytes=dst.stat().st_size,
        )
        self.artifacts[artifact_id] = rec
        self._prune_old_artifacts()
        return asdict(rec)

    # ------------------------------------------------------------------
    # Discovery & Status
    # ------------------------------------------------------------------
    def _codex_config(self) -> dict[str, Any]:
        cfg_path = self.codex_home / "config.toml"
        if not cfg_path.is_file():
            return {}
        try:
            return tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return {}

    def _codex_index_names(self) -> dict[str, str]:
        names: dict[str, str] = {}
        idx_path = self.codex_home / "session_index.jsonl"
        if not idx_path.is_file():
            return names
        for line in _read_tail_lines(idx_path, max_lines=500, max_bytes=200_000):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            tid = str(row.get("id") or "")
            name = str(row.get("thread_name") or "").strip()
            if tid and name:
                names[tid] = name
        return names

    def _is_codex_thread_busy(self, thread_id: str, rollout_path: str = "") -> bool:
        lock_dir = self.codex_home / "thread-writer-locks"
        if lock_dir.is_dir():
            for item in lock_dir.iterdir():
                if thread_id in item.name:
                    try:
                        # Lock files are touched while an active writer holds the thread.
                        if time.time() - item.stat().st_mtime < 300:
                            return True
                    except OSError:
                        pass
        if rollout_path:
            rp = Path(strip_win_extended_prefix(rollout_path))
            try:
                if rp.is_file() and (time.time() - rp.stat().st_mtime) < 20:
                    return True
            except OSError:
                pass
        return False

    def list_codex_sessions(self, limit: int = 15) -> list[dict[str, Any]]:
        db_path = self.codex_home / "state_5.sqlite"
        if not db_path.is_file():
            return []
        names = self._codex_index_names()
        sessions: list[dict[str, Any]] = []
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute(
                    """SELECT id, title, name, cwd, updated_at, created_at, model,
                              tokens_used, git_branch, rollout_path, source
                       FROM threads
                       WHERE coalesce(archived, 0) = 0
                         AND coalesce(source, '') NOT LIKE '{"subagent"%'
                       ORDER BY updated_at DESC
                       LIMIT ?""",
                    (max(1, min(limit, 50)),),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error as exc:
            log.warning("Failed reading Codex state_5.sqlite: %s", exc)
            return []

        for row in rows:
            tid = str(row["id"])
            raw_title = (names.get(tid) or row["name"] or row["title"] or "").strip()
            title = re.sub(r"\s+", " ", raw_title)[:120] or "(未命名会话)"
            cwd = strip_win_extended_prefix(str(row["cwd"] or ""))
            rollout = strip_win_extended_prefix(str(row["rollout_path"] or ""))
            updated_ts = row["updated_at"]
            updated_iso = ""
            if isinstance(updated_ts, (int, float)) and updated_ts > 0:
                updated_iso = datetime.fromtimestamp(updated_ts, UTC).isoformat()
            busy = self._is_codex_thread_busy(tid, rollout)
            sessions.append({
                "backend": "codex",
                "id": tid,
                "title": title,
                "cwd": cwd,
                "model": str(row["model"] or ""),
                "git_branch": str(row["git_branch"] or ""),
                "tokens_used": int(row["tokens_used"] or 0),
                "status": "running" if busy else "idle",
                "updated_at": updated_iso,
                "rollout_path": rollout,
            })
        return sessions

    def list_antigravity_sessions(self, limit: int = 15) -> list[dict[str, Any]]:
        agy = find_agy_exe(self.agy_exe_override)
        if not agy:
            return []
        code, stdout, _ = _run_quick_cmd(
            [agy, "conversations", "list", "--sort", "age", "--limit", str(max(1, min(limit, 50)))],
            timeout=15.0,
        )
        if code != 0 and not stdout.strip():
            return []
        return _parse_agy_conversations_output(stdout)[:limit]

    def list_sessions(self, backend: str = "all", limit: int = 12) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if backend in {"all", "codex"}:
            results.extend(self.list_codex_sessions(limit=limit))
        if backend in {"all", "antigravity"}:
            results.extend(self.list_antigravity_sessions(limit=limit))
        results.sort(key=lambda item: (item.get("status") == "running", item.get("updated_at") or ""), reverse=True)
        return results[: limit * (2 if backend == "all" else 1)]

    def inspect_session(self, backend: str, session_id: str) -> dict[str, Any]:
        if backend == "codex":
            db_path = self.codex_home / "state_5.sqlite"
            if not db_path.is_file():
                raise HTTPException(404, "Codex session store not found")
            names = self._codex_index_names()
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            con.row_factory = sqlite3.Row
            try:
                row = con.execute(
                    """SELECT id, title, name, cwd, updated_at, model, tokens_used, git_branch, rollout_path
                       FROM threads WHERE id = ? OR id LIKE ? ORDER BY updated_at DESC LIMIT 1""",
                    (session_id, f"{session_id}%"),
                ).fetchone()
            finally:
                con.close()
            if not row:
                raise HTTPException(404, f"Codex session not found: {session_id}")
            tid = str(row["id"])
            rollout = strip_win_extended_prefix(str(row["rollout_path"] or ""))
            tail = _parse_codex_rollout_tail(Path(rollout)) if rollout else {"recent_messages": [], "recent_tools": [], "last_event_at": ""}
            updated_ts = row["updated_at"]
            updated_iso = datetime.fromtimestamp(updated_ts, UTC).isoformat() if isinstance(updated_ts, (int, float)) and updated_ts > 0 else ""
            return {
                "backend": "codex",
                "id": tid,
                "title": (names.get(tid) or row["name"] or row["title"] or "")[:160],
                "cwd": strip_win_extended_prefix(str(row["cwd"] or "")),
                "model": str(row["model"] or ""),
                "git_branch": str(row["git_branch"] or ""),
                "tokens_used": int(row["tokens_used"] or 0),
                "status": "running" if self._is_codex_thread_busy(tid, rollout) else "idle",
                "updated_at": updated_iso,
                **tail,
            }
        if backend == "antigravity":
            sessions = self.list_antigravity_sessions(limit=50)
            matched = next((s for s in sessions if s["id"] == session_id or s["id"].startswith(session_id)), None)
            conv_id = matched["id"] if matched else session_id
            transcript = self.antigravity_home / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            if not matched and not transcript.is_file():
                raise HTTPException(404, f"Antigravity conversation not found: {session_id}")
            tail = _parse_agy_transcript_tail(transcript)
            return {
                "backend": "antigravity",
                "id": conv_id,
                "title": matched["title"] if matched else conv_id,
                "status": matched["status"] if matched else "idle",
                "updated_at": matched["updated_at"] if matched else "",
                "cwd": "",
                **tail,
            }
        raise HTTPException(400, f"Unknown backend: {backend}")

    def list_known_workspaces(self) -> list[dict[str, Any]]:
        """Discover and merge known workspaces from both Codex and Antigravity (projects, active roots, sessions)."""
        entries: dict[str, dict[str, Any]] = {}

        def add_dir(
            raw: str,
            source: str,
            *,
            backend: str = "",
            alias: str = "",
            sessions: int = 0,
            last_used: float = 0.0,
            allow_ephemeral: bool = False,
        ) -> None:
            cleaned = strip_win_extended_prefix(raw).strip()
            if not cleaned:
                return
            try:
                p = Path(cleaned)
                if not p.is_dir():
                    return
                rp = p.resolve()
            except OSError:
                return
            if not allow_ephemeral and _is_ephemeral_workspace(rp):
                return
            key = str(rp).lower()
            rec = entries.get(key)
            if rec is None:
                path_str = str(rp)
                rec = {
                    "name": rp.name or path_str,
                    "path": path_str,
                    "source": source,
                    "sources": [source],
                    "backends": [],
                    "aliases": [],
                    "session_count": 0,
                    "last_used": 0.0,
                    "is_git": (rp / ".git").exists(),
                    "is_onedrive": ("onedrive" in key or "同步办公文件夹" in path_str),
                    "is_archive": _is_archive_path(path_str),
                }
                entries[key] = rec
            else:
                if source not in rec["sources"]:
                    rec["sources"].append(source)
            if backend and backend not in rec["backends"]:
                rec["backends"].append(backend)
            al = (alias or "").strip()
            if al and al != rec["name"] and al not in rec["aliases"]:
                rec["aliases"].append(al)
            if sessions > 0:
                rec["session_count"] += int(sessions)
            if last_used > rec["last_used"]:
                rec["last_used"] = float(last_used)

        # 1. Default & Dafeiyu roots
        add_dir(self.default_workdir, "default", allow_ephemeral=True)
        add_dir(str(self.data_dir.parent), "dafeiyu", allow_ephemeral=True)

        # 2. Codex Desktop global state (.codex-global-state.json): local-projects + active/saved roots
        gs_path = self.codex_home / ".codex-global-state.json"
        if gs_path.is_file():
            with suppress(OSError, ValueError):
                gs = json.loads(gs_path.read_text(encoding="utf-8"))
                if isinstance(gs, dict):
                    local_projects = gs.get("local-projects")
                    if isinstance(local_projects, dict):
                        for proj in local_projects.values():
                            if not isinstance(proj, dict):
                                continue
                            pname = str(proj.get("name") or "").strip()
                            updated = float(proj.get("updatedAt") or 0) / 1000.0
                            for rpath in proj.get("rootPaths") or []:
                                add_dir(str(rpath), "codex_project", backend="codex", alias=pname, last_used=updated, allow_ephemeral=True)
                    for k, v in gs.items():
                        if not isinstance(v, list):
                            continue
                        if ":active-workspace-roots:" in k:
                            for rpath in v:
                                add_dir(str(rpath), "codex_active", backend="codex", allow_ephemeral=True)
                        elif ":electron-saved-workspace-roots:" in k:
                            for rpath in v:
                                add_dir(str(rpath), "codex_saved", backend="codex", allow_ephemeral=True)

        # 3. Codex config.toml trusted projects
        cfg = self._codex_config()
        projects = cfg.get("projects")
        if isinstance(projects, dict):
            for path_key in projects:
                add_dir(str(path_key), "codex_trusted", backend="codex")

        # 4. Codex state_5.sqlite (project_roots if present + threads cwds)
        db_path = self.codex_home / "state_5.sqlite"
        if db_path.is_file():
            with suppress(sqlite3.Error):
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
                try:
                    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "project_roots" in tables:
                        for (path_val,) in con.execute("SELECT path FROM project_roots ORDER BY rowid DESC LIMIT 30"):
                            add_dir(str(path_val), "codex_project", backend="codex")
                    if "threads" in tables:
                        rows = con.execute(
                            "SELECT cwd, COUNT(*), MAX(updated_at) FROM threads "
                            "WHERE cwd IS NOT NULL AND cwd != '' GROUP BY cwd ORDER BY MAX(updated_at) DESC LIMIT 40"
                        ).fetchall()
                        for cwd_val, cnt, max_ts in rows:
                            add_dir(
                                str(cwd_val),
                                "codex_session",
                                backend="codex",
                                sessions=int(cnt or 0),
                                last_used=float(max_ts or 0),
                            )
                finally:
                    con.close()

        # 5. Antigravity workspaces from agyhub_summaries_proto.pb + conversation_summaries.db
        agy_pb = self.antigravity_home / "agyhub_summaries_proto.pb"
        for agy_dir in _extract_agy_workspace_paths(agy_pb):
            add_dir(agy_dir, "antigravity_workspace", backend="antigravity")

        agy_db = self.antigravity_home / "conversation_summaries.db"
        if agy_db.is_file():
            with suppress(sqlite3.Error):
                con = sqlite3.connect(f"file:{agy_db}?mode=ro", uri=True, timeout=2.0)
                try:
                    rows = con.execute(
                        "SELECT project, COUNT(*), MAX(last_modified_time) FROM conversations_fts "
                        "WHERE chunk_index = -1 AND project IS NOT NULL AND project != '' "
                        "GROUP BY project ORDER BY MAX(last_modified_time) DESC LIMIT 40"
                    ).fetchall()
                    for proj_name, cnt, max_ns in rows:
                        pn = str(proj_name).strip()
                        ts = float(max_ns or 0) / 1e9
                        # Attach Antigravity session count/recency to matching discovered workspace
                        for rec in entries.values():
                            if rec["name"].casefold() == pn.casefold() or any(a.casefold() == pn.casefold() for a in rec["aliases"]):
                                if "antigravity" not in rec["backends"]:
                                    rec["backends"].append("antigravity")
                                if "antigravity_project" not in rec["sources"]:
                                    rec["sources"].append("antigravity_project")
                                rec["session_count"] += int(cnt or 0)
                                if ts > rec["last_used"]:
                                    rec["last_used"] = ts
                finally:
                    con.close()

        def sort_rank(rec: dict[str, Any]) -> tuple[int, int, int, float]:
            srcs = set(rec["sources"])
            registered = 1 if (srcs & {"codex_project", "codex_active", "antigravity_workspace", "antigravity_project"}) else 0
            dual = 1 if len(rec["backends"]) >= 2 else 0
            non_archive = 0 if rec["is_archive"] else 1
            onedrive_bonus = 1 if rec["is_onedrive"] else 0
            return (non_archive, registered * 2 + dual + onedrive_bonus, rec["session_count"], rec["last_used"])

        result = sorted(entries.values(), key=sort_rank, reverse=True)
        for rec in result:
            rec["backends"] = sorted(rec["backends"])
        return result

    def match_workspace(self, query: str, *, backend: str = "", limit: int = 5) -> dict[str, Any]:
        """Rank known Codex & Antigravity workspaces for a natural-language task query."""
        raw_q = (query or "").strip()
        workspaces = self.list_known_workspaces()
        if not raw_q or not workspaces:
            return {"ok": True, "action": "match_workspace", "query": raw_q, "best": None, "candidates": []}

        q_low = raw_q.casefold()
        terms = _extract_query_terms(raw_q)
        want_onedrive = any(k in q_low for k in ("onedrive", "同步办公", "同步"))
        want_desktop = any(k in q_low for k in ("桌面", "desktop"))
        want_archive = any(k in q_low for k in ("其他文件夹", "旧版", "备份"))

        ranked: list[tuple[int, int, dict[str, Any]]] = []
        for ws in workspaces:
            ws_path = Path(ws["path"])
            ws_path_low = ws["path"].casefold()
            name_blob = " ".join([ws["name"]] + list(ws.get("aliases") or [])).casefold()
            reasons: list[str] = []
            matched_children: list[str] = []
            term_scores: dict[str, int] = {}

            def bump_term(term: str, pts: int) -> None:
                prev = term_scores.get(term, 0)
                if pts > prev:
                    term_scores[term] = pts

            for t in terms:
                if t in name_blob:
                    bump_term(t, 20 if len(t) >= 3 else 14)
                elif t in ws_path_low:
                    bump_term(t, 10)

            # Fast bounded depth 1-2 child name scan inside this workspace (scores distinct terms, not repetition)
            child_match_count = 0
            try:
                with os.scandir(ws_path) as it1:
                    entries1 = []
                    for e in it1:
                        if e.name in SKIP_DIRS or e.name.startswith("."):
                            continue
                        entries1.append(e)
                        if len(entries1) >= 45:
                            break
                for e1 in entries1:
                    n1 = e1.name.casefold()
                    hit1 = [t for t in terms if len(t) >= 2 and t in n1]
                    if hit1:
                        child_match_count += 1
                        for t in hit1:
                            bump_term(t, 15 if len(t) >= 3 else 10)
                        if len(matched_children) < 5:
                            matched_children.append(e1.path)
                    if e1.is_dir(follow_symlinks=False):
                        try:
                            with os.scandir(e1.path) as it2:
                                count2 = 0
                                for e2 in it2:
                                    if e2.name in SKIP_DIRS or e2.name.startswith("."):
                                        continue
                                    count2 += 1
                                    if count2 > 25:
                                        break
                                    n2 = e2.name.casefold()
                                    hit2 = [t for t in terms if len(t) >= 2 and t in n2]
                                    if hit2:
                                        child_match_count += 1
                                        for t in hit2:
                                            bump_term(t, 12 if len(t) >= 3 else 8)
                                        if len(matched_children) < 5:
                                            matched_children.append(e2.path)
                        except OSError:
                            pass
            except OSError:
                pass

            if not term_scores:
                continue

            # Distinct-term coverage score + modest breadth bonus
            score = sum(term_scores.values()) + min(len(term_scores) * 6, 30) + min(child_match_count, 3)
            if matched_children:
                reasons.append(f"子目录/文件命中({len(matched_children)})")

            srcs = set(ws.get("sources") or [])
            if srcs & {"codex_project", "codex_active", "antigravity_workspace", "antigravity_project"}:
                score += 22
                reasons.append("已注册工作区")
            if len(ws.get("backends") or []) >= 2:
                score += 8
                reasons.append("Codex+反重力共用")
            if ws.get("is_onedrive"):
                score += 12
                reasons.append("OneDrive同步目录")
            if want_onedrive and ws.get("is_onedrive"):
                score += 30
            if want_desktop and "\\desktop\\" in ws_path_low and not ws.get("is_archive"):
                score += 24
            if ws.get("is_archive") and not want_archive:
                score -= 45
                reasons.append("归档/其他目录降权")
            if backend and backend in (ws.get("backends") or []):
                score += 5

            cand = {
                "name": ws["name"],
                "path": ws["path"],
                "aliases": ws.get("aliases") or [],
                "backends": ws.get("backends") or [],
                "sources": ws.get("sources") or [],
                "score": score,
                "matched_terms": sorted(term_scores.keys())[:10],
                "matched_paths": matched_children,
                "reasons": reasons,
            }
            ranked.append((score, int(ws.get("session_count") or 0), cand))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        top = [item[2] for item in ranked[: max(1, min(limit, 10))]]
        best = top[0] if top and top[0]["score"] >= 20 else None
        return {
            "ok": True,
            "action": "match_workspace",
            "query": raw_q,
            "best": best,
            "candidates": top,
        }

    def _read_codex_quotas(self) -> dict[str, Any]:
        raw = self.read_all_quotas()
        return {k: v for k, v in raw.items() if str(k).lower().startswith("codex")}

    def _trigger_agy_quota_refresh(self) -> threading.Thread | None:
        def _worker() -> None:
            code, stdout, _ = _run_quick_cmd([agy_exe, "usage"], timeout=10.0)
            items = _parse_agy_usage_output(stdout) if code == 0 else []
            if items or not self._agy_quota_cache[1]:
                self._agy_quota_cache = (time.monotonic(), items)

        with self._agy_quota_lock:
            if self._agy_quota_thread and self._agy_quota_thread.is_alive():
                return self._agy_quota_thread
            agy_exe = find_agy_exe(self.agy_exe_override)
            if not agy_exe:
                return None
            self._agy_quota_thread = threading.Thread(target=_worker, daemon=True, name="agy-quota-refresh")
            self._agy_quota_thread.start()
            return self._agy_quota_thread

    def read_all_quotas(self, *, fresh: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.magpie_quotas_path.is_file():
            try:
                raw = json.loads(self.magpie_quotas_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    result.update(raw)
            except (OSError, ValueError):
                pass
        # Stale-while-revalidate Antigravity quota cache: never block HTTP /v1/status.
        cached_at, cached_items = self._agy_quota_cache
        if not cached_at or time.monotonic() - cached_at >= 60 or (fresh and not cached_items):
            worker = self._trigger_agy_quota_refresh()
            if fresh:
                # Only direct owner queries wait. Never report the previous cycle after a failed refresh.
                if worker:
                    worker.join(timeout=11)
                updated_at, items = self._agy_quota_cache
                cached_items = items if updated_at > cached_at else []
        if cached_items:
            result["antigravity"] = {"usage": cached_items}
        return result

    def _build_chat_prompt(self, messages: list[dict[str, Any]]) -> str:
        lines: list[str] = [
            "你现在只负责直接输出一段自然聊天气泡文本，不要调用任何工具、不要读文件、不要执行命令、不要输出思考过程或 markdown 代码块。",
            "",
        ]
        for msg in messages[-32:]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                text_parts = [
                    str(p.get("text") or "")
                    for p in raw_content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                content = "\n".join(t for t in text_parts if t).strip()
            else:
                content = str(raw_content or "").strip()
            if not content:
                continue
            if role == "system":
                lines.append(f"[系统设定]\n{content[:6000]}\n")
            elif role == "assistant":
                lines.append(f"[你之前说]: {content[:1200]}")
            else:
                lines.append(f"[对方]: {content[:2000]}")
        lines.append("\n请直接输出你的本轮聊天回复正文（每行一个气泡，不加任何前缀）：")
        return "\n".join(lines)

    def run_fast_agy_chat(self, req: ChatCompletionRequest) -> dict[str, Any]:
        """Run a lightweight stateless chat completion via Google Antigravity CLI (agy.exe)."""
        agy_exe = find_agy_exe(self.agy_exe_override)
        if not agy_exe:
            return {"ok": False, "error": "agy.exe not found"}
        chosen_model = (req.model or "Gemini Hydrogen (Low)").strip()
        if chosen_model.lower() in {"auto", "default", "google", "gemini"}:
            chosen_model = "Gemini Hydrogen (Low)"
        prompt = self._build_chat_prompt(req.messages)
        chat_dir = self.runtime_dir / "chat_scratch"
        chat_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            agy_exe,
            "--no-server",
            "--disable-slash-commands",
            "--output-format", "json",
            "--model", chosen_model,
            "-p", prompt,
        ]
        env = dict(os.environ)
        env.setdefault("PYTHONUTF8", "1")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        t0 = time.monotonic()
        proc: subprocess.Popen[bytes] | None = None
        cid = ""
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(chat_dir),
                env=env,
                creationflags=creationflags,
            )
            stdout_b, stderr_b = proc.communicate(timeout=req.timeout_sec)
            stdout_s = stdout_b.decode("utf-8", errors="replace").strip()
            stderr_s = stderr_b.decode("utf-8", errors="replace").strip()
            elapsed = round(time.monotonic() - t0, 2)
            content = ""
            if stdout_s:
                try:
                    parsed = json.loads(stdout_s)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    cid = str(parsed.get("conversation_id") or "").strip()
                    status = str(parsed.get("status") or "").upper()
                    if status == "ERROR":
                        return {
                            "ok": False,
                            "provider": "agy",
                            "model": chosen_model,
                            "elapsed_sec": elapsed,
                            "error": str(parsed.get("error") or stderr_s or "agy error")[:400],
                        }
                    raw_resp = parsed.get("response") or parsed.get("result") or ""
                    if isinstance(raw_resp, str):
                        content = raw_resp.strip()
                    agy_usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
                else:
                    content = stdout_s
                    agy_usage = {}
            else:
                agy_usage = {}
            if proc.returncode != 0 or not content:
                return {
                    "ok": False,
                    "provider": "agy",
                    "model": chosen_model,
                    "elapsed_sec": elapsed,
                    "error": (stderr_s or stdout_s)[-400:] or f"exit {proc.returncode}",
                }
            return {
                "ok": True,
                "provider": "agy",
                "model": chosen_model,
                "elapsed_sec": elapsed,
                "content": content,
                "usage": agy_usage,
            }
        except subprocess.TimeoutExpired:
            if proc is not None:
                with suppress(Exception):
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=5)
                    else:
                        proc.kill()
            return {"ok": False, "provider": "agy", "model": chosen_model, "error": f"timeout after {req.timeout_sec}s"}
        except Exception as exc:
            return {"ok": False, "provider": "agy", "model": chosen_model, "error": str(exc)[:300]}
        finally:
            if cid and re.fullmatch(r"[0-9a-fA-F-]{8,64}", cid):
                with suppress(Exception):
                    subprocess.Popen(
                        [agy_exe, "conversations", "clean", "-y", cid],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd=str(chat_dir),
                        creationflags=creationflags,
                    )

    def run_fast_codex_chat(self, req: ChatCompletionRequest) -> dict[str, Any]:
        """Run a lightweight stateless chat completion via local ChatGPT Codex CLI."""
        codex_exe = find_codex_exe(self.codex_exe_override, self.codex_home)
        if not codex_exe:
            return {"ok": False, "error": "codex.exe not found"}
        chosen_model = (req.model or "gpt-6-luna").strip()
        lines: list[str] = [
            "你现在只负责直接输出一段自然聊天气泡文本，不要调用任何工具、不要读文件、不要执行命令、不要输出思考过程或 markdown 代码块。",
            "",
        ]
        for msg in req.messages[-32:]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                text_parts = [
                    str(p.get("text") or "")
                    for p in raw_content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                content = "\n".join(t for t in text_parts if t).strip()
            else:
                content = str(raw_content or "").strip()
            if not content:
                continue
            if role == "system":
                lines.append(f"[系统设定]\n{content[:6000]}\n")
            elif role == "assistant":
                lines.append(f"[你之前说]: {content[:1200]}")
            else:
                lines.append(f"[对方]: {content[:2000]}")
        lines.append("\n请直接输出你的本轮聊天回复正文（每行一个气泡，不加任何前缀）：")
        prompt = "\n".join(lines)

        chat_dir = self.runtime_dir / "chat_scratch"
        chat_dir.mkdir(parents=True, exist_ok=True)
        out_path = chat_dir / f"chat_{uuid4().hex[:12]}.txt"
        cmd = [
            codex_exe,
            "exec",
            "--ignore-user-config",
            "-c", "features.respect_system_proxy=true",
            "-c", 'windows.sandbox="elevated"',
            "-c", 'shell_environment_policy.inherit="all"',
            "-m", chosen_model,
            "-c", f'model_reasoning_effort="{req.effort}"',
            "-C", str(chat_dir),
            "-s", "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "-o", str(out_path),
            "-",
        ]
        env = dict(os.environ)
        env.setdefault("PYTHONUTF8", "1")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        t0 = time.monotonic()
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(chat_dir),
                env=env,
                creationflags=creationflags,
            )
            stdout_b, stderr_b = proc.communicate(input=prompt.encode("utf-8"), timeout=req.timeout_sec)
            content = ""
            if out_path.is_file():
                content = out_path.read_text(encoding="utf-8", errors="replace").strip()
            if not content and proc.returncode == 0:
                content = stdout_b.decode("utf-8", errors="replace").strip()
            elapsed = round(time.monotonic() - t0, 2)
            if proc.returncode != 0 or not content:
                err = (stderr_b.decode("utf-8", errors="replace") or stdout_b.decode("utf-8", errors="replace")).strip()
                return {"ok": False, "model": chosen_model, "elapsed_sec": elapsed, "error": err[-400:] or f"exit {proc.returncode}"}
            return {"ok": True, "model": chosen_model, "elapsed_sec": elapsed, "content": content}
        except subprocess.TimeoutExpired:
            if proc is not None:
                with suppress(Exception):
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=5)
                    else:
                        proc.kill()
            return {"ok": False, "model": chosen_model, "error": f"timeout after {req.timeout_sec}s"}
        except Exception as exc:
            return {"ok": False, "model": chosen_model, "error": str(exc)[:300]}
        finally:
            with suppress(OSError):
                out_path.unlink(missing_ok=True)

    def _build_status_snapshot(self) -> dict[str, Any]:
        codex_exe = find_codex_exe(self.codex_exe_override, self.codex_home)
        agy_exe = find_agy_exe(self.agy_exe_override)

        codex_version = ""
        if codex_exe:
            code, stdout, _ = _run_quick_cmd([codex_exe, "--version"], timeout=6.0)
            if code == 0:
                codex_version = stdout.strip()

        codex_auth_file = self.codex_home / "auth.json"
        codex_auth = {"present": codex_auth_file.is_file()}
        if codex_auth_file.is_file():
            with suppress(OSError, ValueError):
                auth_data = json.loads(codex_auth_file.read_text(encoding="utf-8"))
                codex_auth["auth_mode"] = auth_data.get("auth_mode", "")
                codex_auth["last_refresh"] = auth_data.get("last_refresh", "")

        codex_cfg = self._codex_config()
        codex_mcp = sorted((codex_cfg.get("mcp_servers") or {}).keys()) if isinstance(codex_cfg.get("mcp_servers"), dict) else []
        codex_sessions = self.list_codex_sessions(limit=8)

        # Reuse async-cached Antigravity usage instead of blocking /v1/status on CLI.
        _, agy_usage = self._agy_quota_cache
        agy_sessions = self.list_antigravity_sessions(limit=8)

        return {
            "codex": {
                "available": bool(codex_exe),
                "exe_path": codex_exe,
                "version": codex_version,
                "default_model": str(codex_cfg.get("model") or "gpt-6.2-sol"),
                "auth": codex_auth,
                "mcp_servers": codex_mcp,
                "has_image_mcp": any("image" in name.lower() for name in codex_mcp),
                "quotas": self._read_codex_quotas(),
                "running_sessions": [s for s in codex_sessions if s["status"] == "running"],
                "recent_sessions": codex_sessions[:5],
            },
            "antigravity": {
                "available": bool(agy_exe),
                "exe_path": agy_exe,
                "usage": agy_usage,
                "running_sessions": [s for s in agy_sessions if s["status"] == "running"],
                "recent_sessions": agy_sessions[:5],
            },
            "workspace_count": len(self.list_known_workspaces()),
        }

    def _trigger_status_refresh(self) -> None:
        if self._status_refreshing:
            return
        self._status_refreshing = True

        def _worker() -> None:
            try:
                snap = self._build_status_snapshot()
                self._status_cache = (time.monotonic(), snap)
            finally:
                self._status_refreshing = False

        threading.Thread(target=_worker, daemon=True, name="status-cache-refresh").start()

    def get_status(self) -> dict[str, Any]:
        now_m = time.monotonic()
        if self._status_cache is None:
            snap = self._build_status_snapshot()
            self._status_cache = (now_m, snap)
        else:
            cached_at, snap = self._status_cache
            if (now_m - cached_at) >= 20.0:
                self._trigger_status_refresh()
        running_jobs = [job.to_dict() for job in self.jobs.values() if job.status in {"queued", "running"}]
        recent_jobs = [job.to_dict() for job in list(self.jobs.values())[-8:]]
        return {
            "ok": True,
            "service": "dafeiyu-host-agent",
            "uptime_sec": round(time.monotonic() - self.started_at, 1),
            "default_workdir": self.default_workdir,
            **snap,
            "active_jobs": running_jobs,
            "recent_jobs": recent_jobs,
        }

    # ------------------------------------------------------------------
    # Full Host Filesystem Inspection
    # ------------------------------------------------------------------
    def inspect_workspace(self, req: WorkspaceInspectRequest) -> dict[str, Any]:
        if req.action == "workspaces":
            return {"ok": True, "action": "workspaces", "workspaces": self.list_known_workspaces()}

        if req.action == "match_workspace":
            return self.match_workspace(req.query or req.pattern or req.path, backend=req.backend, limit=min(req.limit, 10))

        if req.action == "locate":
            return self.locate_paths(req.query or req.pattern or req.path, root_hint=req.path if req.query else "", limit=req.limit)

        target_raw = resolve_host_path_alias(req.path or "", self.list_known_workspaces())
        if req.action == "list_dir" and not target_raw:
            drives = [f"{letter}:\\" for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{letter}:\\").exists()]
            return {
                "ok": True,
                "action": "list_dir",
                "path": "",
                "drives": drives,
                "workspaces": self.list_known_workspaces()[:20],
            }

        target = Path(target_raw or self.default_workdir).expanduser()
        if not target.exists():
            raise HTTPException(404, f"Path does not exist: {target}")

        if req.action == "list_dir":
            if not target.is_dir():
                raise HTTPException(400, f"Not a directory: {target}")
            entries = []
            try:
                for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                    if len(entries) >= req.limit:
                        break
                    try:
                        st = entry.stat()
                        entries.append({
                            "name": entry.name,
                            "type": "dir" if entry.is_dir() else "file",
                            "size_bytes": 0 if entry.is_dir() else st.st_size,
                            "modified_at": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                        })
                    except OSError:
                        entries.append({"name": entry.name, "type": "unknown"})
            except PermissionError as exc:
                raise HTTPException(403, f"Permission denied: {exc}") from exc
            return {"ok": True, "action": "list_dir", "path": str(target), "entries": entries}

        if req.action == "read_file":
            if not target.is_file():
                raise HTTPException(400, f"Not a file: {target}")
            try:
                with target.open("rb") as fb:
                    sample = fb.read(4096)
                if b"\x00" in sample:
                    return {
                        "ok": False,
                        "action": "read_file",
                        "path": str(target),
                        "error": "binary file cannot be read as text",
                        "size_bytes": target.stat().st_size,
                    }
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise HTTPException(403, f"Unable to read file: {exc}") from exc
            lines = text.splitlines()
            start = max(1, req.start_line)
            end = min(len(lines), max(start, req.end_line))
            selected = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
            truncated = len(selected) > MAX_TEXT_READ_CHARS
            if truncated:
                selected = selected[:MAX_TEXT_READ_CHARS] + "\n... [truncated]"
            return {
                "ok": True,
                "action": "read_file",
                "path": str(target),
                "total_lines": len(lines),
                "start_line": start,
                "end_line": end,
                "truncated": truncated,
                "content": selected,
            }

        if req.action == "find_files":
            root = target if target.is_dir() else target.parent
            pattern = (req.pattern or req.query or "*").strip().lower()
            matches: list[str] = []
            deadline = time.monotonic() + 5.0
            for dirpath, dirnames, filenames in os.walk(root):
                if time.monotonic() > deadline or len(matches) >= req.limit:
                    break
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fname in filenames:
                    if pattern in {"", "*"} or pattern in fname.lower() or Path(fname).match(pattern):
                        matches.append(str(Path(dirpath) / fname))
                        if len(matches) >= req.limit:
                            break
            return {"ok": True, "action": "find_files", "path": str(root), "pattern": pattern, "matches": matches}

        if req.action == "search_text":
            root = target if target.is_dir() else target.parent
            needle = (req.query or req.pattern or "").strip()
            if not needle:
                raise HTTPException(400, "search_text requires query")
            hits: list[dict[str, Any]] = []
            deadline = time.monotonic() + 6.0
            needle_cf = needle.casefold()
            for dirpath, dirnames, filenames in os.walk(root):
                if time.monotonic() > deadline or len(hits) >= min(req.limit, 40):
                    break
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    try:
                        if fpath.stat().st_size > 512_000:
                            continue
                        with fpath.open("rb") as fb:
                            if b"\x00" in fb.read(1024):
                                continue
                        for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                            if needle_cf in line.casefold():
                                hits.append({"path": str(fpath), "line": lineno, "text": line.strip()[:240]})
                                if len(hits) >= min(req.limit, 40):
                                    break
                    except OSError:
                        continue
            return {"ok": True, "action": "search_text", "path": str(root), "query": needle, "hits": hits}

        if req.action == "git_status":
            root = target if target.is_dir() else target.parent
            code1, status_out, status_err = _run_quick_cmd(["git", "status", "-sb"], cwd=str(root), timeout=8.0)
            code2, log_out, _ = _run_quick_cmd(["git", "log", "-n", "5", "--oneline"], cwd=str(root), timeout=8.0)
            return {
                "ok": code1 == 0,
                "action": "git_status",
                "path": str(root),
                "status": status_out.strip() or status_err.strip(),
                "recent_commits": [line.strip() for line in log_out.splitlines() if line.strip()] if code2 == 0 else [],
            }

        raise HTTPException(400, f"Unsupported inspect action: {req.action}")

    def locate_paths(self, query: str, *, root_hint: str = "", limit: int = 25) -> dict[str, Any]:
        """Search known Codex/Antigravity workspaces FIRST, then common user roots, ranking active workspaces above archives."""
        raw_q = (query or "").strip()
        if not raw_q:
            return {"ok": True, "action": "locate", "query": "", "matches": []}
        tokens = [t.casefold() for t in re.split(r"[\s,，、/+]+", raw_q) if t.strip()]
        if not tokens:
            tokens = [raw_q.casefold()]

        known_ws = self.list_known_workspaces()
        ws_by_prefix = sorted(
            [(ws["path"].lower().rstrip("\\"), ws) for ws in known_ws if ws.get("path")],
            key=lambda kv: len(kv[0]),
            reverse=True,
        )

        def owning_workspace(path_str: str) -> dict[str, Any] | None:
            low = path_str.lower()
            for pref, ws in ws_by_prefix:
                if low == pref or low.startswith(pref + "\\"):
                    return ws
            return None

        search_roots: list[Path] = []
        seen_roots: set[str] = set()

        def add_root(p: Path) -> None:
            try:
                rp = p.resolve()
                key = str(rp).lower()
                if key not in seen_roots and rp.is_dir():
                    seen_roots.add(key)
                    search_roots.append(rp)
            except OSError:
                pass

        if root_hint:
            resolved = resolve_host_path_alias(root_hint, known_ws)
            if resolved:
                add_root(Path(resolved))
        else:
            # 1. Non-archive registered Codex/Antigravity workspaces FIRST so they never get starved by Desktop clutter
            for ws in known_ws:
                if not ws.get("is_archive"):
                    add_root(Path(ws["path"]))
            home = Path.home()
            for candidate in (
                home / "OneDrive" / "同步办公文件夹",
                home / "OneDrive",
                home / "Documents",
                home / "Downloads",
                home / "Desktop",
                Path(self.default_workdir),
            ):
                add_root(candidate)

        scored: list[tuple[int, int, dict[str, Any]]] = []
        seen_paths: set[str] = set()
        deadline = time.monotonic() + 6.0
        want_archive = any(k in raw_q.casefold() for k in ("其他文件夹", "旧版", "备份"))

        def score_path(path_obj: Path) -> tuple[int, dict[str, Any] | None]:
            name_cf = path_obj.name.casefold()
            full_str = str(path_obj)
            full_cf = full_str.casefold()
            hits = 0
            for tok in tokens:
                if tok in name_cf:
                    hits += 4
                elif tok in full_cf:
                    hits += 2
            if hits < len(tokens) * 2:
                return 0, None
            ws = owning_workspace(full_str)
            bonus = 0
            if ws is not None:
                srcs = set(ws.get("sources") or [])
                if srcs & {"codex_project", "codex_active", "antigravity_workspace", "antigravity_project"}:
                    bonus += 12
                if len(ws.get("backends") or []) >= 2:
                    bonus += 4
            if "onedrive" in full_cf or "同步办公文件夹" in full_str:
                bonus += 6
            if _is_archive_path(full_str) and not want_archive:
                bonus -= 18
            return hits + bonus, ws

        for root in search_roots:
            if time.monotonic() > deadline:
                break
            root_depth = len(root.parts)
            for dirpath, dirnames, filenames in os.walk(root):
                if time.monotonic() > deadline or len(scored) >= 240:
                    break
                cur = Path(dirpath)
                depth = len(cur.parts) - root_depth
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                if depth > 4:
                    dirnames[:] = []
                for dname in dirnames:
                    dp = cur / dname
                    sc, ws = score_path(dp)
                    if sc > 0:
                        key = str(dp).lower()
                        if key not in seen_paths:
                            seen_paths.add(key)
                            item: dict[str, Any] = {"path": str(dp), "type": "dir", "name": dname}
                            if ws:
                                item["workspace_path"] = ws["path"]
                                item["workspace_name"] = ws["name"]
                                item["workspace_backends"] = ws.get("backends") or []
                            scored.append((sc, 1, item))
                for fname in filenames:
                    fp = cur / fname
                    sc, ws = score_path(fp)
                    if sc > 0:
                        key = str(fp).lower()
                        if key not in seen_paths:
                            seen_paths.add(key)
                            item = {"path": str(fp), "type": "file", "name": fname}
                            if ws:
                                item["workspace_path"] = ws["path"]
                                item["workspace_name"] = ws["name"]
                                item["workspace_backends"] = ws.get("backends") or []
                            scored.append((sc, 0, item))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return {
            "ok": True,
            "action": "locate",
            "query": raw_q,
            "matches": [item[2] for item in scored[:max(1, min(limit, 40))]],
        }

    def list_processes(self, name_filter: str = "") -> list[dict[str, Any]]:
        """List running Windows processes with exact PID, name, memory, and command line."""
        raw_filter = (name_filter or "").strip()
        if os.name != "nt":
            return []
        ps_script = (
            "$procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue; "
            "$out = @(); "
            "foreach ($p in $procs) { "
            "  $out += [PSCustomObject]@{ "
            "    pid = [int]$p.ProcessId; "
            "    parent_pid = [int]$p.ParentProcessId; "
            "    name = [string]$p.Name; "
            "    command_line = [string]$p.CommandLine; "
            "    working_set_mb = [math]::Round(($p.WorkingSetSize / 1MB), 1); "
            "  } "
            "} "
            "$out | ConvertTo-Json -Compress"
        )
        code, stdout, _ = _run_quick_cmd(["powershell", "-NoProfile", "-Command", ps_script], timeout=10.0)
        if code != 0 or not stdout.strip():
            return []
        try:
            parsed = json.loads(stdout)
        except ValueError:
            return []
        rows = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        keywords = [k.strip().casefold() for k in re.split(r"[,，\s]+", raw_filter) if k.strip()] if raw_filter else [
            "agy", "antigravity", "codex", "host_agent", "docker", "python"
        ]
        matched: list[dict[str, Any]] = []
        for row in rows:
            hay = f"{row.get('name', '')} {row.get('command_line', '')}".casefold()
            if any(k in hay for k in keywords) or raw_filter.strip() in {"*", "all"}:
                row["command_line"] = str(row.get("command_line") or "")[:360]
                matched.append(row)
        matched.sort(key=lambda r: (r.get("name", "").lower(), r.get("pid", 0)))
        return matched[:40]

    def run_shell_command(self, req: ShellExecRequest) -> dict[str, Any]:
        """Run a bounded PowerShell command on the Windows host."""
        cmd = req.command.strip()
        if DANGEROUS_SHELL_RE.search(cmd):
            raise HTTPException(400, "Refused destructive system command")
        cwd = resolve_host_path_alias(req.cwd or "", self.list_known_workspaces()) or self.default_workdir
        if cwd and not Path(cwd).is_dir():
            cwd = self.default_workdir
        code, stdout, stderr = _run_quick_cmd(
            ["powershell", "-NoProfile", "-Command", cmd],
            cwd=cwd or None,
            timeout=float(req.timeout_sec),
        )
        return {
            "ok": code == 0,
            "returncode": code,
            "cwd": cwd,
            "stdout": stdout[:12000],
            "stderr": stderr[:4000],
        }

    # ------------------------------------------------------------------
    # Direct Windows Desktop Controls (screenshot / clipboard / open / power / sendfile)
    # ------------------------------------------------------------------
    def capture_screenshot(self) -> dict[str, Any]:
        """Capture primary screen PNG and register as an artifact."""
        tmp_path = self.artifacts_dir / f"shot-{uuid4().hex[:10]}.png"
        ps_path = str(tmp_path).replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
            "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
            "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
            "$g = [System.Drawing.Graphics]::FromImage($bmp); "
            "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
            f"$bmp.Save('{ps_path}', [System.Drawing.Imaging.ImageFormat]::Png); "
            "$g.Dispose(); $bmp.Dispose(); "
            "Write-Output \"$($b.Width)x$($b.Height)\""
        )
        code, stdout, stderr = _run_quick_cmd(["powershell", "-NoProfile", "-Command", script], timeout=15.0)
        if code != 0 or not tmp_path.is_file():
            return {"ok": False, "error": (stderr or stdout or "screenshot failed")[:400]}
        art = self._register_artifact(tmp_path)
        with suppress(OSError):
            tmp_path.unlink()
        if not art:
            return {"ok": False, "error": "failed to register screenshot artifact"}
        return {"ok": True, "resolution": stdout.strip(), "artifact": art}

    def clipboard_action(self, req: ClipboardRequest) -> dict[str, Any]:
        if req.action == "get":
            code, stdout, stderr = _run_quick_cmd(
                ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-Clipboard -Raw"],
                timeout=10.0,
            )
            if code != 0:
                return {"ok": False, "error": (stderr or "Get-Clipboard failed")[:300]}
            return {"ok": True, "action": "get", "text": stdout[:8000]}
        encoded = base64.b64encode(req.text.encode("utf-8")).decode("ascii")
        script = (
            f"$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{encoded}')); "
            "Set-Clipboard -Value $t"
        )
        code, _, stderr = _run_quick_cmd(["powershell", "-NoProfile", "-Command", script], timeout=10.0)
        if code != 0:
            return {"ok": False, "error": (stderr or "Set-Clipboard failed")[:300]}
        return {"ok": True, "action": "set", "length": len(req.text)}

    def open_app_or_url(self, req: DesktopOpenRequest) -> dict[str, Any]:
        raw = req.target.strip()
        allowed_apps = {
            "notepad", "calc", "explorer", "cmd", "powershell", "code",
            "wt", "mspaint", "taskmgr", "msedge", "chrome", "firefox",
        }
        if re.match(r"^https?://", raw, re.I):
            safe_target = raw
        elif raw.lower() in allowed_apps or raw.lower().removesuffix(".exe") in allowed_apps:
            safe_target = raw
        else:
            resolved = resolve_host_path_alias(raw, self.list_known_workspaces())
            if not resolved or not Path(resolved).exists():
                return {"ok": False, "error": f"找不到路径或不在常用应用白名单内：{raw[:120]}"}
            safe_target = resolved
        ps_target = safe_target.replace("'", "''")
        code, _, stderr = _run_quick_cmd(
            ["powershell", "-NoProfile", "-Command", f"Start-Process -FilePath '{ps_target}'"],
            timeout=10.0,
        )
        if code != 0:
            return {"ok": False, "error": (stderr or "Start-Process failed")[:300]}
        return {"ok": True, "opened": safe_target}

    def desktop_power_action(self, req: DesktopPowerRequest) -> dict[str, Any]:
        act = req.action
        key_codes = {"mute": 173, "vol_down": 174, "vol_up": 175, "play_pause": 179}
        if act == "lock":
            cmd = ["rundll32.exe", "user32.dll,LockWorkStation"]
        elif act == "sleep":
            cmd = [
                "powershell", "-NoProfile", "-Command",
                "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)",
            ]
        elif act in key_codes:
            vk = key_codes[act]
            cmd = [
                "powershell", "-NoProfile", "-Command",
                f"$ws = New-Object -ComObject WScript.Shell; $ws.SendKeys([char]{vk})",
            ]
        else:
            return {"ok": False, "error": f"unsupported action: {act}"}
        code, _, stderr = _run_quick_cmd(cmd, timeout=10.0)
        if code != 0:
            return {"ok": False, "error": (stderr or f"{act} failed")[:300]}
        return {"ok": True, "action": act}

    def send_local_file(self, req: SendFileRequest) -> dict[str, Any]:
        resolved = resolve_host_path_alias(req.path.strip(), self.list_known_workspaces())
        target = Path(resolved)
        if not target.is_file():
            return {"ok": False, "error": f"文件不存在：{req.path[:180]}"}
        if target.stat().st_size > 25 * 1024 * 1024:
            return {"ok": False, "error": "文件超过 25 MB 上限，请先压缩后再发。"}
        art = self._register_artifact(target, allow_any_file=True)
        if not art:
            return {"ok": False, "error": "注册文件附件失败（可能为空或无权限）。"}
        is_image = target.suffix.lower() in IMAGE_EXTS
        return {"ok": True, "kind": "image" if is_image else "file", "artifact": art, "path": str(target)}

    # ------------------------------------------------------------------
    # Dafeiyu Self-Repair / Self-Upgrade & Safe Restart
    # ------------------------------------------------------------------
    def get_dafeiyu_info(self) -> dict[str, Any]:
        root = self.dafeiyu_root
        containers: list[dict[str, str]] = []
        code, stdout, _ = _run_quick_cmd(
            ["docker", "ps", "--filter", "name=dafeiyu-", "--format", "{{.Names}}\t{{.Status}}"],
            timeout=6.0,
        )
        if code == 0:
            for line in stdout.splitlines():
                name, _, status = line.partition("\t")
                if name.strip():
                    containers.append({"name": name.strip(), "status": status.strip()})
        return {
            "ok": True,
            "project_root": str(root),
            "deployment": "docker_compose" if containers else "native",
            "containers": containers,
            "core_health_url": "http://127.0.0.1:18765/health" if containers else "http://127.0.0.1:8765/health",
            "modules": {
                "core": str(root / "core"),
                "extensions": str(root / "extensions"),
                "sensors": str(root / "sensors"),
                "astrbot_bridge": str(root / "bridges" / "astrbot_plugin"),
                "host_agent": str(root / "tools" / "host_agent.py"),
                "config": str(root / "data" / "config.yaml"),
                "tests": str(root / "tests"),
            },
        }

    def verify_dafeiyu_code(self, root: Path | None = None) -> dict[str, Any]:
        """Run py_compile across Dafeiyu Python modules to prevent restarting into broken syntax."""
        base = Path(root or self.dafeiyu_root)
        py_files: list[str] = []
        for sub in ("core", "extensions", "sensors", "bridges/astrbot_plugin"):
            d = base / sub
            if d.is_dir():
                for f in sorted(d.rglob("*.py")):
                    if "__pycache__" not in f.parts:
                        py_files.append(str(f))
        host_script = base / "tools" / "host_agent.py"
        if host_script.is_file():
            py_files.append(str(host_script))
        if not py_files:
            return {"ok": True, "checked": 0, "errors": []}
        code, stdout, stderr = _run_quick_cmd([sys.executable, "-m", "py_compile", *py_files], timeout=20.0)
        return {
            "ok": code == 0,
            "checked": len(py_files),
            "error": (stderr.strip() or stdout.strip())[:1000] if code != 0 else "",
        }

    def _notify_core_owner(self, message: str, core_url: str = "http://127.0.0.1:18765") -> bool:
        import urllib.request

        payload = json.dumps({"content": message[:1800]}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            core_url.rstrip("/") + "/api/v1/console/notify",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=8) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _wait_core_healthy(self, core_url: str = "http://127.0.0.1:18765", timeout_sec: float = 30.0) -> bool:
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                with opener.open(core_url.rstrip("/") + "/health", timeout=3) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass
            time.sleep(1.0)
        return False

    def restart_dafeiyu_sync(self, target: str = "core", *, verify_first: bool = True, notify_owner: bool = False) -> dict[str, Any]:
        if verify_first:
            check = self.verify_dafeiyu_code()
            if not check["ok"]:
                return {"ok": False, "stage": "py_compile", "error": f"代码语法校验未通过，已拒绝重启：{check['error']}"}

        info = self.get_dafeiyu_info()
        is_docker = info["deployment"] == "docker_compose"
        core_url = "http://127.0.0.1:18765" if is_docker else "http://127.0.0.1:8765"
        restarted: list[str] = []

        if is_docker and target in {"core", "astrbot", "all"}:
            services = ["dafeiyu-core", "astrbot"] if target == "all" else (["dafeiyu-core"] if target == "core" else ["astrbot"])
            env_cmd = (
                f"$env:DOCKER_CONTEXT='desktop-linux'; "
                f"$env:COMPOSE_PROJECT_NAME='dafeiyu-v2'; "
                f"$env:COMPOSE_FILE='{self.dafeiyu_root / 'docker-compose.yml'}'; "
                f"docker compose restart {' '.join(services)}"
            )
            code, stdout, stderr = _run_quick_cmd(["powershell", "-NoProfile", "-Command", env_cmd], cwd=str(self.dafeiyu_root), timeout=45.0)
            if code != 0:
                return {"ok": False, "stage": "docker_restart", "error": (stderr or stdout)[:600]}
            restarted.extend(services)
            if "dafeiyu-core" in services:
                healthy = self._wait_core_healthy(core_url, timeout_sec=35.0)
                if not healthy:
                    return {"ok": False, "stage": "health_check", "restarted": restarted, "error": "dafeiyu-core 重启后健康检查超时"}

        if target in {"host_agent", "all"}:
            ps_script = str(self.dafeiyu_root / "tools" / "host_agent.ps1")
            if Path(ps_script).is_file():
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-Command", f"Start-Sleep -Seconds 2; & '{ps_script}' -Action restart"],
                    cwd=str(self.dafeiyu_root),
                    creationflags=creationflags,
                )
                restarted.append("host_agent(scheduled)")

        if notify_owner and "dafeiyu-core" in restarted:
            self._notify_core_owner(f"大肥鱼已完成重启（{', '.join(restarted)}），健康检查已通过，现在恢复在线啦。", core_url)

        return {"ok": True, "restarted": restarted, "healthy": True}

    def _detect_modified_dafeiyu_targets(self, since_wall_ts: float) -> list[str]:
        targets: list[str] = []
        for sub, svc_name in (("core", "core"), ("extensions", "core"), ("sensors", "core"), ("bridges/astrbot_plugin", "astrbot")):
            d = self.dafeiyu_root / sub
            if not d.is_dir():
                continue
            for f in d.rglob("*.py"):
                if "__pycache__" in f.parts:
                    continue
                with suppress(OSError):
                    if f.stat().st_mtime >= since_wall_ts - 2.0:
                        if svc_name not in targets:
                            targets.append(svc_name)
                        break
        return targets

    # ------------------------------------------------------------------
    # Async Job Management (Codex & Antigravity)
    # ------------------------------------------------------------------
    @staticmethod
    def _detect_image_ext(raw: bytes, hint: str = "") -> str:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if raw.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            return ".webp"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return ".gif"
        if raw.startswith(b"BM"):
            return ".bmp"
        lowered = (hint or "").lower()
        for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
            if ext in lowered:
                return ".jpg" if ext == ".jpeg" else ext
        return ".png"

    @staticmethod
    def _download_image_bytes(url: str) -> bytes | None:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DafeiyuHostAgent/1.0"}
        try:
            import httpx
            for trust_env in (False, True):
                try:
                    with httpx.Client(follow_redirects=True, timeout=15.0, trust_env=trust_env) as client:
                        resp = client.get(url, headers=headers)
                        if resp.status_code == 200 and resp.content and len(resp.content) <= 15_000_000:
                            return resp.content
                except Exception:
                    continue
        except ImportError:
            pass
        try:
            import urllib.request
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read(15_000_001)
                if data and len(data) <= 15_000_000:
                    return data
        except Exception:
            return None
        return None

    def _materialize_input_images(self, raw_images: list[str], target_dir: Path) -> list[tuple[str, Path]]:
        saved: list[tuple[str, Path]] = []
        for idx, item in enumerate(raw_images[:5]):
            if not isinstance(item, str) or not item.strip():
                continue
            item = item.strip()
            label = "ref"
            if "|" in item:
                maybe_label, rest = item.split("|", 1)
                if maybe_label.strip().lower() in {"avatar", "ref", "quote", "meme", "image"}:
                    label = maybe_label.strip().lower()
                    item = rest.strip()
            safe_prefix = re.sub(r"[^a-z0-9_]+", "_", label) or "input"
            if item.startswith("data:image/"):
                header, _, b64 = item.partition(",")
                try:
                    raw = base64.b64decode(b64)
                    ext = self._detect_image_ext(raw, header)
                    out = target_dir / f"{safe_prefix}_{idx}{ext}"
                    out.write_bytes(raw)
                    saved.append((label, out))
                except Exception:
                    continue
            elif item.startswith(("http://", "https://")):
                raw = self._download_image_bytes(item)
                if raw:
                    ext = self._detect_image_ext(raw, item)
                    out = target_dir / f"{safe_prefix}_{idx}{ext}"
                    out.write_bytes(raw)
                    saved.append((label, out))
            elif Path(item).is_file():
                saved.append((label, Path(item)))
        return saved

    def submit_job(self, req: JobCreateRequest) -> AgentJob:
        if req.task_kind == "self_upgrade" and not (req.workdir or "").strip():
            workdir = str(self.dafeiyu_root)
        else:
            workdir = resolve_host_path_alias(req.workdir or "", self.list_known_workspaces()) or self.default_workdir
        if workdir and not Path(workdir).exists():
            workdir = str(self.dafeiyu_root) if req.task_kind == "self_upgrade" else self.default_workdir
        job_id = uuid4().hex[:12]
        job = AgentJob(
            job_id=job_id,
            backend=req.backend,
            task_kind=req.task_kind,
            prompt=req.prompt,
            workdir=workdir,
            session_id=req.session_id.strip(),
            model=req.model.strip(),
            sandbox=req.sandbox,
            queue_if_busy=req.queue_if_busy,
            auto_restart=req.auto_restart or (req.task_kind == "self_upgrade"),
            delivery_meta=dict(req.delivery_meta),
        )
        self.jobs[job_id] = job
        self._save_jobs()
        task = asyncio.create_task(self._execute_job(job, req.timeout_sec, req.input_images))
        self._tasks[job_id] = task
        return job

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if not job:
            raise HTTPException(404, f"Job not found: {job_id}")
        if job.status not in {"queued", "running"}:
            return {"ok": True, "job_id": job_id, "status": job.status}
        job.status = "cancelled"
        job.progress = "已收到取消指令"
        job.finished_at = utc_now_iso()
        proc = self._procs.get(job_id)
        if proc and proc.returncode is None:
            if os.name == "nt" and proc.pid:
                with suppress(Exception):
                    _run_quick_cmd(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=5.0)
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
        elif job.pid and os.name == "nt":
            with suppress(Exception):
                _run_quick_cmd(["taskkill", "/F", "/T", "/PID", str(job.pid)], timeout=5.0)
        task = self._tasks.get(job_id)
        if task and not task.done():
            task.cancel()
        self._save_jobs()
        return {"ok": True, "job_id": job_id, "status": "cancelled"}

    async def _execute_job(self, job: AgentJob, timeout_sec: int, input_images: list[str]) -> None:
        t0 = time.monotonic()
        wall_t0 = time.time()
        job.status = "running"
        job.started_at = utc_now_iso()
        job.progress = f"正在调用 {job.backend}..."
        self._save_jobs()

        job_tmp = Path(tempfile.mkdtemp(prefix=f"dafeiyu_job_{job.job_id}_"))
        out_img_dir = job_tmp / "out_images"
        out_img_dir.mkdir(parents=True, exist_ok=True)
        in_img_dir = job_tmp / "in_images"
        in_img_dir.mkdir(parents=True, exist_ok=True)
        local_inputs = await asyncio.to_thread(self._materialize_input_images, input_images, in_img_dir)

        try:
            if job.backend == "codex":
                await self._run_codex_job(job, timeout_sec, local_inputs, out_img_dir, wall_t0)
            else:
                await self._run_agy_job(job, timeout_sec, local_inputs, out_img_dir, wall_t0)
            if job.status == "running" and job.task_kind == "self_upgrade":
                check = await asyncio.to_thread(self.verify_dafeiyu_code)
                if not check["ok"]:
                    job.output_text = (job.output_text + f"\n\n[自我升级安全拦截] 语法校验失败，未执行自动重启：\n{check['error']}").strip()
                    if (self.dafeiyu_root / ".git").is_dir():
                        _, diff_stat, _ = await asyncio.to_thread(
                            _run_quick_cmd, ["git", "-C", str(self.dafeiyu_root), "diff", "--stat"], timeout=10.0,
                        )
                        if diff_stat.strip():
                            job.output_text += f"\n[待回滚改动]\n{diff_stat.strip()[:400]}\n（可执行 `git checkout -- .` 回滚）"
                else:
                    # Run lightweight pytest smoke gate before restarting (only if test files exist)
                    smoke_files = [
                        rel for rel in ("tests/test_api.py", "tests/test_user_improvements.py")
                        if (self.dafeiyu_root / rel).is_file()
                    ]
                    if smoke_files:
                        smoke_code, smoke_out, smoke_err = await asyncio.to_thread(
                            _run_quick_cmd,
                            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *smoke_files, "-q"],
                            cwd=str(self.dafeiyu_root),
                            timeout=60.0,
                        )
                    else:
                        smoke_code, smoke_out, smoke_err = 0, "", ""
                    if smoke_code != 0:
                        tail = (smoke_err.strip() or smoke_out.strip())[-600:]
                        job.output_text = (
                            job.output_text + f"\n\n[自我升级测试拦截] pytest 冒烟测试未通过，已暂停自动重启：\n{tail}"
                        ).strip()
                    elif job.auto_restart:
                        changed = await asyncio.to_thread(self._detect_modified_dafeiyu_targets, wall_t0)
                        if changed:
                            target = "all" if ("core" in changed and "astrbot" in changed) else ("astrbot" if changed == ["astrbot"] else "core")
                            job.progress = f"语法与测试校验通过，正在重启大肥鱼 ({target})..."
                            self._save_jobs()
                            res = await asyncio.to_thread(self.restart_dafeiyu_sync, target, verify_first=False, notify_owner=False)
                            if res.get("ok"):
                                job.output_text = (
                                    job.output_text + f"\n\n[自动重启生效] 已通过语法及冒烟测试校验并重启 {', '.join(res.get('restarted') or [target])}（健康检查通过）。"
                                ).strip()
                            else:
                                job.output_text = (
                                    job.output_text + f"\n\n[自动重启异常] {res.get('error', '未知错误')}"
                                ).strip()
            if job.status == "running":
                job.status = "completed"
                job.progress = "已完成"
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.progress = "已取消"
        except TimeoutError:
            job.status = "failed"
            job.error = f"执行超时（超过 {timeout_sec} 秒）"
            job.progress = "已超时"
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc) or type(exc).__name__
            job.progress = "执行失败"
            log.error("Host agent job %s failed: %s", job.job_id, job.error)
        finally:
            self._procs.pop(job.job_id, None)
            self._tasks.pop(job.job_id, None)
            job.elapsed_sec = round(time.monotonic() - t0, 2)
            job.finished_at = utc_now_iso()
            self._save_jobs()
            shutil.rmtree(job_tmp, ignore_errors=True)

    async def _run_codex_job(
        self,
        job: AgentJob,
        timeout_sec: int,
        input_images: list[tuple[str, Path]],
        out_img_dir: Path,
        wall_t0: float,
    ) -> None:
        codex_exe = find_codex_exe(self.codex_exe_override, self.codex_home)
        if not codex_exe:
            raise RuntimeError("本机未找到 codex.exe，请先确认已安装 ChatGPT Codex 桌面端/CLI。")

        prompt = job.prompt
        input_paths = [p for _, p in input_images]
        if input_images:
            role_names = {"avatar": "主人 QQ 头像", "quote": "被引用的参考图", "ref": "参考原图", "meme": "表情包参考图", "image": "附带图片"}
            img_lines = "\n".join(f"- {role_names.get(lbl, '参考图')}：{p}" for lbl, p in input_images)
            prompt = f"{prompt}\n\n[本地已下载的输入参考图]\n{img_lines}"
        if job.task_kind == "self_upgrade":
            prompt = (
                f"你正在执行【大肥鱼 V2 自我升级/修复任务】，项目根目录为：{self.dafeiyu_root}。\n"
                f"核心目录：core/（大脑、路由、API、人设、记忆）、extensions/（插件扩展）、sensors/（媒体感知）、"
                f"bridges/astrbot_plugin/（QQ 桥接）、data/config.yaml、tests/。\n"
                f"硬性要求：\n"
                f"1. 修改完成后必须运行 `python -m py_compile` 检查改动文件，并运行相关 `python -m pytest -p no:cacheprovider ...` 验证通过；\n"
                f"2. 严禁破坏 core/app.py 启动或 /health 接口，严禁删改用户 data/dafeiyu.sqlite3 数据；\n"
                f"3. 完成后不需要手动重启 Docker（Host Agent 会在语法校验通过后自动重启），请简明汇报改动文件与测试结果。\n\n"
                f"【主人升级需求】\n{job.prompt}"
            )
        elif job.task_kind == "image_gen":
            prompt = (
                f"{prompt}\n\n"
                f"[系统要求] 请直接调用你可用的生图/改图工具（例如 magpie-image MCP 或内置生图能力；若有输入参考图和头像请直接基于这些本地图片文件融合/改图），"
                f"将生成的最终图片保存到目录 {out_img_dir} 中，并在最终回复里明确写出生成图片的完整本地文件路径。"
            )

        # If resuming a Codex Desktop thread that currently holds a writer lock and caller opted to queue
        if job.session_id and job.queue_if_busy and self._is_codex_thread_busy(job.session_id):
            args = [codex_exe, "queue", "--thread", job.session_id, "--message", prompt, "--resume"]
            code, stdout, stderr = await asyncio.to_thread(_run_quick_cmd, args, cwd=job.workdir or None, timeout=30.0)
            if code == 0:
                job.output_text = (stdout.strip() or f"已把指令排入正在运行的 Codex 会话（{job.session_id[:8]}），它会在当前步骤结束后继续执行。")
                return
            log.warning("codex queue failed (%s), falling back to exec resume", stderr.strip()[:120])

        last_msg_file = out_img_dir.parent / "last_message.txt"
        args: list[str] = [codex_exe, "exec"]
        if job.session_id:
            args.append("resume")
            if job.model:
                args.extend(["-m", job.model])
            for img in input_paths:
                args.extend(["-i", str(img)])
            args.extend(["--json", "--skip-git-repo-check", "-o", str(last_msg_file), job.session_id, prompt])
        else:
            if job.workdir:
                args.extend(["-C", job.workdir])
            if job.sandbox and job.sandbox != "default":
                args.extend(["-s", job.sandbox])
            if job.model:
                args.extend(["-m", job.model])
            for img in input_paths:
                args.extend(["-i", str(img)])
            args.extend(["--json", "--skip-git-repo-check", "-o", str(last_msg_file), prompt])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=job.workdir or None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        self._procs[job.job_id] = proc
        job.pid = int(proc.pid or 0)
        job.command_preview = " ".join(str(a) for a in args[:10])[:300]
        job.progress = f"Codex 执行中 (PID {job.pid})"
        job.live_log_tail = [f"启动 PID {job.pid}，工作区 {job.workdir}"]
        self._save_jobs()

        json_messages: list[str] = []
        raw_stdout_lines: list[str] = []

        async def read_stdout() -> None:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                raw_stdout_lines.append(line)
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    tid = ev.get("thread_id") or (ev.get("thread") or {}).get("id")
                    if isinstance(tid, str) and tid and not job.session_id:
                        job.session_id = tid
                        self._save_jobs()
                    ev_type = str(ev.get("type") or "")
                    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                    if ev_type == "item.started":
                        itype = item.get("type", "")
                        if itype == "command_execution":
                            cmd_preview = str(item.get("command") or "")[:60]
                            job.progress = f"Codex 正在执行命令: {cmd_preview}"
                            job.live_log_tail = [*job.live_log_tail, job.progress][-20:]
                            self._save_jobs()
                        elif itype == "mcp_tool_call":
                            job.progress = f"Codex 正在调用工具: {item.get('tool') or item.get('server') or 'MCP'}"
                            job.live_log_tail = [*job.live_log_tail, job.progress][-20:]
                            self._save_jobs()
                    elif ev_type == "item.completed":
                        itype = item.get("type", "")
                        if itype == "agent_message":
                            text = str(item.get("text") or "").strip()
                            if text:
                                json_messages.append(text)
                                job.progress = "Codex 已生成阶段回复"
                                job.live_log_tail = [*job.live_log_tail, text[:120]][-20:]
                                self._save_jobs()

        async def read_stderr() -> str:
            assert proc.stderr is not None
            data = await proc.stderr.read()
            return data.decode("utf-8", errors="replace")

        stderr_task = asyncio.create_task(read_stderr())
        try:
            await asyncio.wait_for(asyncio.gather(read_stdout(), proc.wait()), timeout=timeout_sec)
        except TimeoutError:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
            raise
        stderr_text = await stderr_task

        final_text = ""
        if last_msg_file.is_file():
            final_text = last_msg_file.read_text(encoding="utf-8", errors="replace").strip()
        if not final_text and json_messages:
            final_text = json_messages[-1]
        if not final_text and raw_stdout_lines:
            final_text = "\n".join(raw_stdout_lines[-10:])

        if proc.returncode != 0 and not final_text:
            raise RuntimeError(stderr_text.strip()[:800] or f"codex exited with code {proc.returncode}")

        job.output_text = final_text or "Codex 已执行完成。"
        if proc.returncode != 0:
            job.error = stderr_text.strip()[:500]

        # Collect generated images
        candidate_paths: list[Path] = []
        for p in sorted(out_img_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                candidate_paths.append(p)
        if job.session_id:
            gen_dir = self.codex_home / "generated_images" / job.session_id
            if gen_dir.is_dir():
                for p in sorted(gen_dir.iterdir(), key=lambda f: f.stat().st_mtime):
                    if p.is_file() and p.suffix.lower() in IMAGE_EXTS and p.stat().st_mtime >= wall_t0 - 3:
                        candidate_paths.append(p)
        for p in _find_image_paths_in_text(job.output_text + "\n" + "\n".join(raw_stdout_lines[-30:])):
            with suppress(OSError):
                if p.stat().st_mtime >= wall_t0 - 15 or job.task_kind == "image_gen":
                    candidate_paths.append(p)

        seen_real: set[str] = set()
        for p in candidate_paths:
            key = str(p.resolve()).lower()
            if key in seen_real:
                continue
            seen_real.add(key)
            rec = self._register_artifact(p)
            if rec:
                job.artifacts.append(rec)
                if len(job.artifacts) >= MAX_ARTIFACTS_PER_JOB:
                    break

    async def _run_agy_job(
        self,
        job: AgentJob,
        timeout_sec: int,
        input_images: list[tuple[str, Path]],
        out_img_dir: Path,
        wall_t0: float,
    ) -> None:
        agy_exe = find_agy_exe(self.agy_exe_override)
        if not agy_exe:
            raise RuntimeError("本机未找到 agy.exe，请先确认已安装反重力（Antigravity）CLI。")

        prompt = job.prompt
        if input_images:
            role_names = {"avatar": "主人 QQ 头像", "quote": "被引用的参考图", "ref": "参考原图", "meme": "表情包参考图", "image": "附带图片"}
            img_lines = "\n".join(f"- {role_names.get(lbl, '参考图')}：{p}" for lbl, p in input_images)
            prompt = f"{prompt}\n\n[附带本地图片文件]\n{img_lines}"
        if job.task_kind == "self_upgrade":
            prompt = (
                f"你正在执行【大肥鱼 V2 自我升级/修复任务】，项目根目录为：{self.dafeiyu_root}。\n"
                f"核心目录：core/、extensions/、sensors/、bridges/astrbot_plugin/、data/config.yaml、tests/。\n"
                f"硬性要求：改完后运行 py_compile 与针对性 pytest 验证，不破坏 core/app.py 启动和 /health，不手动重启容器（Host Agent 校验通过后会自动重启），简明汇报改动文件和测试结果。\n\n"
                f"【主人升级需求】\n{prompt}"
            )
        elif job.task_kind == "image_gen":
            prompt = (
                f"{prompt}\n\n"
                f"[系统要求] 请调用 image-generator 生成图片并保存到本地（可保存到 {out_img_dir} 或默认目录），"
                f"在最终回复中务必给出图片文件的完整绝对路径。"
            )

        before_ids = {s["id"] for s in self.list_antigravity_sessions(limit=10)} if not job.session_id else set()

        args: list[str] = [agy_exe, "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"]
        if job.session_id:
            args.extend(["-r", job.session_id])
        elif job.workdir:
            args.extend(["--add-dir", job.workdir])
        if job.model:
            args.extend(["--model", job.model])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=job.workdir or None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        self._procs[job.job_id] = proc
        job.pid = int(proc.pid or 0)
        job.command_preview = " ".join(str(a) for a in args[:8])[:300]
        job.progress = f"反重力（Antigravity）执行中 (PID {job.pid})"
        job.live_log_tail = [f"启动 PID {job.pid}，工作区 {job.workdir}"]
        self._save_jobs()

        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
            raise

        stdout_text = raw_out.decode("utf-8", errors="replace").strip()
        stderr_text = raw_err.decode("utf-8", errors="replace").strip()

        final_text = stdout_text
        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
                if isinstance(parsed, dict):
                    cid = parsed.get("conversation_id") or parsed.get("conversationId") or parsed.get("session_id")
                    if isinstance(cid, str) and cid and not job.session_id:
                        job.session_id = cid
                    for key in ("result", "response", "text", "output", "message"):
                        val = parsed.get(key)
                        if isinstance(val, str) and val.strip():
                            final_text = val.strip()
                            break
            except ValueError:
                pass

        if not job.session_id:
            after_sessions = self.list_antigravity_sessions(limit=5)
            for sess in after_sessions:
                if sess["id"] not in before_ids:
                    job.session_id = sess["id"]
                    break

        if proc.returncode != 0 and not final_text:
            raise RuntimeError(stderr_text[:800] or f"agy exited with code {proc.returncode}")

        job.output_text = final_text or "反重力已执行完成。"
        if proc.returncode != 0:
            job.error = stderr_text[:500]

        candidate_paths: list[Path] = []
        for p in sorted(out_img_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                candidate_paths.append(p)
        if job.session_id:
            brain_dir = self.antigravity_home / "brain" / job.session_id
            if brain_dir.is_dir():
                for p in brain_dir.iterdir():
                    if p.is_file() and p.suffix.lower() in IMAGE_EXTS and p.stat().st_mtime >= wall_t0 - 3:
                        candidate_paths.append(p)
        for p in _find_image_paths_in_text(job.output_text):
            with suppress(OSError):
                if p.stat().st_mtime >= wall_t0 - 15 or job.task_kind == "image_gen":
                    candidate_paths.append(p)

        seen_real: set[str] = set()
        for p in candidate_paths:
            key = str(p.resolve()).lower()
            if key in seen_real:
                continue
            seen_real.add(key)
            rec = self._register_artifact(p)
            if rec:
                job.artifacts.append(rec)
                if len(job.artifacts) >= MAX_ARTIFACTS_PER_JOB:
                    break


def create_host_agent_app(
    *,
    data_dir: Path | None = None,
    token: str | None = None,
    service: HostAgentService | None = None,
) -> FastAPI:
    root = Path(__file__).resolve().parents[1]
    resolved_data = Path(data_dir or os.getenv("DAFEIYU_DATA_DIR") or (root / "data")).resolve()
    expected_token = token if token is not None else load_or_create_token(resolved_data)
    svc = service or HostAgentService(data_dir=resolved_data)

    app = FastAPI(title="Dafeiyu Host Resident Agent")
    app.state.service = svc
    app.state.token = expected_token

    def verify_request(
        request: Request,
        x_host_agent_token: str = Header(default="", alias="X-Host-Agent-Token"),
    ) -> None:
        client_host = request.client.host if request.client else None
        if not is_local_or_docker_ip(client_host):
            raise HTTPException(403, "Host agent accepts only local or Docker bridge requests")
        if expected_token and not compare_digest(x_host_agent_token.encode(), expected_token.encode()):
            raise HTTPException(401, "Invalid host agent token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        active = sum(1 for j in svc.jobs.values() if j.status in {"queued", "running"})
        return {
            "ok": True,
            "service": "dafeiyu-host-agent",
            "uptime_sec": round(time.monotonic() - svc.started_at, 1),
            "active_jobs": active,
        }

    @app.get("/v1/status", dependencies=[Depends(verify_request)])
    async def status() -> dict[str, Any]:
        return await asyncio.to_thread(svc.get_status)

    @app.get("/v1/quotas", dependencies=[Depends(verify_request)])
    async def quotas(fresh: bool = False) -> dict[str, Any]:
        return {"ok": True, "quotas": await asyncio.to_thread(svc.read_all_quotas, fresh=fresh)}

    @app.post("/v1/chat", dependencies=[Depends(verify_request)])
    async def fast_chat(payload: ChatCompletionRequest) -> dict[str, Any]:
        model_low = (payload.model or "").strip().lower()
        use_agy = payload.provider == "agy" or (
            payload.provider == "auto" and model_low.startswith(("gemini ", "gemini-"))
        )
        if use_agy:
            return await asyncio.to_thread(svc.run_fast_agy_chat, payload)
        return await asyncio.to_thread(svc.run_fast_codex_chat, payload)

    @app.get("/v1/sessions", dependencies=[Depends(verify_request)])
    async def sessions(backend: Literal["all", "codex", "antigravity"] = "all", limit: int = 12) -> dict[str, Any]:
        items = await asyncio.to_thread(svc.list_sessions, backend, limit)
        return {"ok": True, "sessions": items}

    @app.get("/v1/sessions/{backend}/{session_id}", dependencies=[Depends(verify_request)])
    async def inspect_session(backend: Literal["codex", "antigravity"], session_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(svc.inspect_session, backend, session_id)

    @app.post("/v1/workspace/inspect", dependencies=[Depends(verify_request)])
    async def inspect_workspace(payload: WorkspaceInspectRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.inspect_workspace, payload)

    @app.get("/v1/processes", dependencies=[Depends(verify_request)])
    async def list_processes(filter: str = "") -> dict[str, Any]:
        procs = await asyncio.to_thread(svc.list_processes, filter)
        return {"ok": True, "processes": procs}

    @app.post("/v1/shell", dependencies=[Depends(verify_request)])
    async def run_shell(payload: ShellExecRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.run_shell_command, payload)

    @app.post("/v1/desktop/screenshot", dependencies=[Depends(verify_request)])
    async def desktop_screenshot() -> dict[str, Any]:
        return await asyncio.to_thread(svc.capture_screenshot)

    @app.post("/v1/desktop/clipboard", dependencies=[Depends(verify_request)])
    async def desktop_clipboard(payload: ClipboardRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.clipboard_action, payload)

    @app.post("/v1/desktop/open", dependencies=[Depends(verify_request)])
    async def desktop_open(payload: DesktopOpenRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.open_app_or_url, payload)

    @app.post("/v1/desktop/power", dependencies=[Depends(verify_request)])
    async def desktop_power(payload: DesktopPowerRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.desktop_power_action, payload)

    @app.post("/v1/desktop/sendfile", dependencies=[Depends(verify_request)])
    async def desktop_sendfile(payload: SendFileRequest) -> dict[str, Any]:
        return await asyncio.to_thread(svc.send_local_file, payload)

    @app.get("/v1/dafeiyu/info", dependencies=[Depends(verify_request)])
    async def dafeiyu_info() -> dict[str, Any]:
        return await asyncio.to_thread(svc.get_dafeiyu_info)

    @app.post("/v1/dafeiyu/restart", dependencies=[Depends(verify_request)])
    async def dafeiyu_restart(payload: DafeiyuRestartRequest) -> dict[str, Any]:
        if payload.target in {"host_agent", "all"} and not payload.force:
            running = [
                {"job_id": j.job_id, "backend": j.backend, "pid": j.pid, "elapsed_sec": round(float(j.elapsed_sec or 0.0), 1)}
                for j in svc.jobs.values() if j.status in {"queued", "running"}
            ]
            if running:
                return {
                    "ok": False,
                    "stage": "running_jobs",
                    "running_jobs": running,
                    "error": f"当前有 {len(running)} 个任务正在运行，为避免中断已暂停重启（确认强行重启请加 force=true）。",
                }
        if payload.verify_first:
            check = await asyncio.to_thread(svc.verify_dafeiyu_code)
            if not check["ok"]:
                return {"ok": False, "stage": "py_compile", "error": f"代码语法校验未通过，已拒绝重启：{check['error']}"}
        if payload.delay_sec > 0:
            async def _delayed() -> None:
                await asyncio.sleep(payload.delay_sec)
                await asyncio.to_thread(
                    svc.restart_dafeiyu_sync,
                    payload.target,
                    verify_first=False,
                    notify_owner=payload.notify_owner,
                )
            asyncio.create_task(_delayed())
            return {"ok": True, "scheduled": True, "target": payload.target, "delay_sec": payload.delay_sec}
        return await asyncio.to_thread(
            svc.restart_dafeiyu_sync,
            payload.target,
            verify_first=False,
            notify_owner=payload.notify_owner,
        )

    @app.post("/v1/jobs", dependencies=[Depends(verify_request)])
    async def create_job(payload: JobCreateRequest) -> dict[str, Any]:
        job = svc.submit_job(payload)
        return {"ok": True, "job": job.to_dict()}

    @app.get("/v1/jobs", dependencies=[Depends(verify_request)])
    async def list_jobs(limit: int = 20) -> dict[str, Any]:
        items = [j.to_dict() for j in list(svc.jobs.values())[-max(1, min(limit, 50)):]]
        items.reverse()
        return {"ok": True, "jobs": items}

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(verify_request)])
    async def get_job(job_id: str) -> dict[str, Any]:
        job = svc.jobs.get(job_id)
        if not job:
            raise HTTPException(404, f"Job not found: {job_id}")
        return {"ok": True, "job": job.to_dict()}

    @app.post("/v1/jobs/{job_id}/cancel", dependencies=[Depends(verify_request)])
    async def cancel_job(job_id: str) -> dict[str, Any]:
        return svc.cancel_job(job_id)

    @app.get("/v1/artifacts/{artifact_id}", dependencies=[Depends(verify_request)])
    async def get_artifact(artifact_id: str):
        rec = svc.artifacts.get(artifact_id)
        if not rec or not Path(rec.path).is_file():
            raise HTTPException(404, f"Artifact not found: {artifact_id}")
        return FileResponse(rec.path, media_type=rec.mime, filename=rec.filename)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Dafeiyu Windows Host Resident Agent Daemon")
    parser.add_argument("--host", default=os.getenv("DAFEIYU_HOST_AGENT_BIND", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DAFEIYU_HOST_AGENT_PORT", "18790")))
    parser.add_argument("--data-dir", default=os.getenv("DAFEIYU_DATA_DIR", ""))
    parser.add_argument("--pid-file", default="")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = Path(__file__).resolve().parents[1]
    data_dir = Path(args.data_dir).resolve() if args.data_dir else (root / "data").resolve()

    if args.pid_file:
        pid_path = Path(args.pid_file)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()), encoding="utf-8")

    import uvicorn

    app = create_host_agent_app(data_dir=data_dir)
    log.info("Dafeiyu Host Resident Agent listening on %s:%s", args.host, args.port)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        if args.pid_file:
            with suppress(OSError):
                pid_path = Path(args.pid_file)
                if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_path.unlink()


if __name__ == "__main__":
    main()
