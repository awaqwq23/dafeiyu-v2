"""Dafeiyu Core <-> Windows Host Resident Agent orchestrator (OpenClaw-style Tool-Use).

Supports two configurable orchestrator brains for owner QQ instructions (private chat
or group @mentions) and console commands:
1. `deepseek` (default): Multi-step native OpenAI function-calling Tool-Use loop using
   configured DeepSeek endpoints (fast, zero Codex quota), calling real Windows host
   tools (PID/process inspection, OneDrive/disk file locator, workspace read/search,
   bounded PowerShell, Codex & Antigravity session takeover, async job dispatch & image gen).
2. `gpt`: Uses either an OpenAI-compatible GPT HTTP endpoint (if `gpt_base_url` + key are
   configured) with the exact same Tool-Use loop, OR seamlessly delegates to local ChatGPT
   Codex (`gpt-6-luna` / `gpt-6.2-sol`) as the persistent host orchestrator brain with zero
   extra API keys required.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from difflib import get_close_matches
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from .config import Config, read_account_file
from .db import Database, timestamp
from .logging_setup import EventLogger
from .model_catalog import is_quota_query, owner_quota_summary

WORKBENCH_KEY = "agent_workbench"
PENDING_CONFIRM_KEY = "agent_pending_confirmations"
SESSION_IDLE_EXPIRE_HOURS = 6.0
CONFIRM_TTL_SEC = 300.0
JOB_HEARTBEAT_SEC = 120.0
MAX_BUBBLE_CHARS = 950
MAX_RESULT_BUBBLES = 3
MAX_TOOL_ROUNDS = 6

CONFIRM_REQUIRED_SHELL_RE = re.compile(
    r"(?:\bremove-item\b|\bdel\s+|\berase\s+|\brmdir\b|\brd\s+|\brm\s+|\bstop-process\b|\btaskkill\b|"
    r"\bkill\s+|\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f|\breg\s+delete\b|"
    r"\bset-itemproperty\s+.*hklm:|\bnet\s+stop\b|\bsc\s+delete\b|\bsetsuspendstate\b)",
    re.I,
)

KNOWN_SLASH_COMMANDS = (
    "help", "today", "alerts", "jobs", "status", "quota", "model", "sessions", "inspect",
    "use", "unbind", "stop", "cancel", "sh", "cmd", "shot", "screenshot", "clip",
    "open", "lock", "sleep", "mute", "vol", "sendfile", "ok", "confirm", "no",
    "ps", "ls", "cat", "find", "grep", "git", "locate", "cd", "brain", "codex",
    "agy", "new", "draw", "upgrade", "restart",
)

EXPLICIT_PREFIX_RE = re.compile(
    r"^[/／!！](help|帮助|today|日报|alerts?|告警|异常|jobs?|任务|"
    r"sh|cmd|终端|shot|screenshot|截屏|clip|剪贴板|open|打开|"
    r"lock|锁屏|sleep|睡眠|mute|静音|vol|音量|sendfile|发文件|"
    r"ok|confirm|确认|no|拒绝|"
    r"agent|codex|agy|antigravity|反重力|status|状态|ps|进程|"
    r"sessions?|会话|inspect|进度|use|切|切换|new|新建|unbind|解绑|exit|"
    r"brain|大脑|cd|workdir|工作区|ls|cat|read|find|grep|git|locate|找文件|"
    r"upgrade|升级|修自己|restart|重启|"
    r"draw|生图|画图|stop|cancel|停止)\b(?:\s+(.*))?$",
    re.I | re.S,
)

AGENT_CUE_RE = re.compile(
    r"(?:\bcodex\b|\bchatgpt\b|\bgpt\b|\bagy\b|\bantigravity\b|反重力|\bagent\b|小龙虾|"
    r"\bpid\b|进程|工作区|本地文件|文件夹|目录|本机|桌面|下载文件夹|文档目录|磁盘|[c-zC-Z]盘|"
    r"[A-Za-z]:\\|生图|画(?:一张|个|幅|张|出)|生成(?:一张|个|幅|张)?图|改图|p图|表情包.*画|用.{0,6}头像.{0,8}(?:画|做|改|生成)|"
    r"提示词|喂给|总管|大脑|powershell|终端|截屏|截图发我|剪贴板|锁屏|发文件|"
    r"(?:看下|看看|查下|查一下|检查).{0,6}(?:电脑|端口|任务|进度|状态|额度|会话|项目|代码|文件|在跑)|"
    r"(?:改|修|做|重写|重新生成).{0,8}(?:ppt|精编|代码|脚本|项目)|"
    r"修(?:一下)?自己|升级(?:一下)?自己|自我升级|自我修复|重启(?:一下)?(?:大肥鱼|自己|核心|astrbot|桥接|agent)|"
    r"(?:给大肥鱼|给你自己|帮自己)(?:装|安装|加|新增|升级|修|改)|装上.{0,12}插件|安装.{0,12}插件|"
    r"(?:列出|看看|查看|切到|切换|接管|续接).{0,12}(?:会话|对话|项目|工作区|模型)|"
    r"(?:停掉|停止|取消|中止).{0,8}(?:任务|codex|反重力|agent|进程))",
    re.I,
)

FOLLOWUP_CUE_RE = re.compile(
    r"(?:接着|继续|顺便再|再帮我|把刚才|刚才那个|当前会话|这个任务|那个任务|跑一下测试|跑个测试|"
    r"改一下|修一下|加上|重构|画.{0,6}一点|重新生成|换个风格|跑完没|怎么样了|在跑吗|pid)",
    re.I,
)

WIN_PATH_RE = re.compile(r"""([A-Za-z]:\\[^\s"'<>|]+|[A-Za-z]:/[^\s"'<>|]+)""")


AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "not_a_computer_task",
            "description": (
                "Call ONLY when the owner is just casually chatting, joking, or venting "
                "(e.g. '我今天用codex写代码累死了', '我电脑好卡') and is NOT asking to inspect/operate "
                "their PC, check tasks/PIDs/quotas, locate files, or run Codex/ChatGPT/Antigravity."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_agent_status",
            "description": (
                "Get full live host agent status: Codex & Antigravity availability, quotas, "
                "active desktop sessions, and QQ-dispatched jobs (including exact OS PID, workdir, "
                "command_preview, elapsed time, and live_log_tail)."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_processes",
            "description": (
                "List real live Windows OS processes (PID, parent_pid, name, working_set_mb, command_line) "
                "matching a keyword filter (e.g. 'agy', 'codex', 'python', 'chrome', or '' for all agent processes)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "string",
                        "description": "Process name/cmdline keyword filter, e.g. 'agy', 'codex', 'antigravity', or ''",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "locate_files",
            "description": (
                "Search across registered Codex/Antigravity workspaces FIRST, then OneDrive, Documents, Downloads, "
                "and Desktop on the Windows host to locate exact directory or file paths matching Chinese/English keywords "
                "(e.g. '数据库 第6章', '软工 26 ppt'). Each match includes its owning workspace_path and workspace_backends; "
                "ALWAYS prefer matches inside registered Codex/Antigravity workspaces (e.g. OneDrive 同步办公文件夹) "
                "over archive/misc copies in Desktop\\其他文件夹."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Space-separated search keywords"},
                    "root": {"type": "string", "description": "Optional root folder or alias (e.g. '同步办公文件夹', '下载', '桌面', 'D盘')"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_workspace",
            "description": (
                "Inspect local host workspaces/files directly: list all registered Codex & Antigravity workspaces "
                "('workspaces'), auto-rank the best Codex/Antigravity workspace for a task ('match_workspace'), "
                "list a directory (supports aliases like '同步办公文件夹', '下载', '桌面', '文档', 'D盘'), "
                "read text file lines, find files, search text, or check git status."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["workspaces", "match_workspace", "list_dir", "read_file", "find_files", "search_text", "git_status"],
                    },
                    "path": {"type": "string", "description": "Full Windows path or alias (同步办公文件夹/下载/桌面/文档/D盘)"},
                    "query": {"type": "string", "description": "Task description (for match_workspace), filename pattern, or text query"},
                    "backend": {"type": "string", "enum": ["", "codex", "antigravity"], "description": "Optional preferred backend for match_workspace"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_host_shell",
            "description": (
                "Run a bounded PowerShell command (max 25s) on the Windows host for quick checks not covered "
                "by other tools (checking task status, ports, disk space, file metadata, verifying PIDs, etc.)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "PowerShell command to execute"},
                    "cwd": {"type": "string", "description": "Optional working directory"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_sessions",
            "description": (
                "List recent/running Codex or Antigravity desktop sessions, inspect a session's recent "
                "messages & tools, bind an active session for multi-turn continuation, or unbind."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "inspect", "bind", "unbind"]},
                    "backend": {"type": "string", "enum": ["all", "codex", "antigravity"]},
                    "session_ref": {"type": "string", "description": "Index number, ID prefix, or title keyword"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dispatch_agent_job",
            "description": (
                "Launch an asynchronous background task on local ChatGPT Codex (`codex`) or Antigravity (`antigravity`). "
                "Use `codex` whenever the owner says ChatGPT / GPT / Codex (including feeding a prompt to ChatGPT/GPT "
                "or generating images with ChatGPT/Codex). Use `antigravity` when the owner names 反重力 / agy / Antigravity. "
                "Always pass the most accurate verified `workdir` located first. Returns job_id and OS PID immediately; "
                "completion text & generated images are pushed back to QQ automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "backend": {"type": "string", "enum": ["codex", "antigravity"]},
                    "prompt": {"type": "string", "description": "Complete task prompt including exact located file paths"},
                    "workdir": {"type": "string", "description": "Exact Windows directory path to run in"},
                    "session_ref": {"type": "string", "description": "Optional session index/ID/keyword to resume"},
                    "new_session": {"type": "boolean", "description": "True to start a brand-new session"},
                    "task_kind": {"type": "string", "enum": ["task", "image_gen", "review"]},
                    "model": {"type": "string", "description": "Optional explicit model slug"},
                    "use_avatar": {"type": "boolean", "description": "True when the user wants their QQ avatar used as a reference image"},
                    "use_context_images": {"type": "boolean", "description": "True when the user wants quoted/recent group images used as reference"},
                },
                "required": ["backend", "prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_agent_job",
            "description": "Cancel a currently running background Codex or Antigravity job and kill its process tree.",
            "parameters": {
                "type": "object",
                "properties": {"job_id": {"type": "string", "description": "Job ID to cancel (empty = latest running job)"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "switch_orchestrator_brain",
            "description": "Switch the host agent orchestrator brain between 'deepseek' and 'gpt' (and optionally set gpt_model).",
            "parameters": {
                "type": "object",
                "properties": {
                    "brain": {"type": "string", "enum": ["deepseek", "gpt"]},
                    "gpt_model": {"type": "string"},
                },
                "required": ["brain"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dispatch_self_upgrade",
            "description": (
                "Allow Dafeiyu to repair or upgrade HERSELF (the dafeiyu-v2 codebase: core/, extensions/, sensors/, "
                "bridges/astrbot_plugin/, data/config.yaml) by dispatching a verified coding task to Codex or Antigravity. "
                "Use whenever the owner asks to add a plugin/feature to Dafeiyu (e.g. '给大肥鱼装上情绪插件', '装上识图插件', "
                "'修一下你自己的bug', '升级大肥鱼系统'). When auto_restart=true (default), Host Agent runs py_compile safety "
                "verification and automatically restarts dafeiyu-core/astrbot after completion, then reports back to QQ."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "backend": {"type": "string", "enum": ["codex", "antigravity"], "description": "Default codex unless user specifies 反重力/antigravity"},
                    "prompt": {"type": "string", "description": "Detailed upgrade/repair specification for dafeiyu-v2"},
                    "auto_restart": {"type": "boolean", "description": "Whether to auto-verify syntax and restart Dafeiyu after code edits (default true)"},
                    "model": {"type": "string", "description": "Optional explicit model slug"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restart_dafeiyu",
            "description": (
                "Safely verify Python syntax (py_compile) and restart Dafeiyu services ('core', 'astrbot', 'host_agent', or 'all'). "
                "Always runs syntax check first and notifies the owner on QQ once health check passes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["core", "astrbot", "host_agent", "all"]},
                    "verify_first": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "capture_screenshot",
            "description": "Capture the Windows host primary screen screenshot and send it directly back to owner QQ.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_clipboard",
            "description": "Read or write the Windows host clipboard text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "set"]},
                    "text": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app_or_url",
            "description": "Open a URL (http/https), allowlisted app (notepad/calc/explorer/code/cmd/chrome/edge), or existing local path on the Windows host.",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_action",
            "description": "Perform a quick Windows desktop action: lock, mute, vol_up, vol_down, play_pause, or sleep (sleep requires owner confirmation).",
            "parameters": {
                "type": "object",
                "properties": {"action": {"type": "string", "enum": ["lock", "sleep", "mute", "vol_up", "vol_down", "play_pause"]}},
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_local_file",
            "description": "Send a local file (<= 25MB) from the Windows host directly to owner QQ.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
]


def _collect_draw_input_images(
    message: Any,
    prompt: str,
    *,
    task_kind: str = "task",
    use_avatar: bool | None = None,
    use_context_images: bool | None = None,
) -> list[str]:
    """Assemble labeled reference images (`ref|...`, `quote|...`, `avatar|...`) for Host Agent jobs."""
    collected: list[str] = []
    seen: set[str] = set()

    def add(label: str, url: str) -> None:
        clean = str(url or "").strip()
        if not clean or clean in seen:
            return
        seen.add(clean)
        collected.append(f"{label}|{clean}")

    for img in (getattr(message, "images", None) or [])[:3]:
        add("ref", img)

    ctx_imgs = getattr(message, "context_images", None) or []
    auto_ctx = bool(
        task_kind == "image_gen"
        or re.search(r"这个|这张|上面|刚才|原图|表情包|改图|p图|同款|照着|参考|换脸|换头", prompt or "", re.I)
    )
    want_ctx = auto_ctx if use_context_images is None else bool(use_context_images)
    if want_ctx and ctx_imgs:
        for item in ctx_imgs[:2]:
            if isinstance(item, dict) and item.get("url"):
                lbl = "quote" if item.get("from_reply") else "meme"
                add(lbl, str(item["url"]))

    auto_avatar = bool(re.search(r"头像|avatar", prompt or "", re.I))
    want_avatar = auto_avatar if use_avatar is None else bool(use_avatar)
    if want_avatar:
        avatar_url = str(getattr(message, "sender_avatar_url", "") or "").strip()
        if not avatar_url:
            sid = str(getattr(message, "sender_id", "") or "").strip()
            if sid.isdigit() and 5 <= len(sid) <= 16:
                avatar_url = f"https://q1.qlogo.cn/g?b=qq&nk={sid}&s=640"
        if avatar_url:
            add("avatar", avatar_url)
    return collected[:5]


def _format_recent_context_for_agent(message: Any) -> str:
    ctx = getattr(message, "recent_context", None) or []
    lines: list[str] = []
    for item in ctx[-12:]:
        if not isinstance(item, dict):
            continue
        who = str(item.get("sender_name") or item.get("sender_id") or "").strip()
        txt = str(item.get("text") or "").strip()[:200]
        if not txt and item.get("image_count"):
            txt = "[图片]"
        if not txt:
            continue
        age = item.get("time_ago_sec")
        when = f"{int(age)}s前 " if isinstance(age, (int, float)) and age < 120 else (
            f"{int(age // 60)}m前 " if isinstance(age, (int, float)) and age < 3600 else ""
        )
        lines.append(f"- [{when}{who}]: {txt}")
    ctx_imgs = getattr(message, "context_images", None) or []
    if ctx_imgs:
        lines.append(f"- (最近上下文包含 {len(ctx_imgs)} 张图片，可用于参考/改图)")
    return "\n".join(lines)


def _build_forward_nodes(title: str, body: str, *, meta_line: str = "") -> list[dict[str, str]]:
    nodes: list[dict[str, str]] = []
    if meta_line:
        nodes.append({"name": title[:36], "content": meta_line})
    remaining = (body or "").strip()
    chunk_size = 2800
    part = 1
    while remaining and len(nodes) < 12:
        if len(remaining) <= chunk_size:
            nodes.append({"name": f"{title[:28]} ({part})" if part > 1 else title[:36], "content": remaining})
            break
        cut = remaining.rfind("\n", 0, chunk_size)
        if cut < chunk_size // 3:
            cut = chunk_size
        nodes.append({"name": f"{title[:28]} ({part})", "content": remaining[:cut].rstrip()})
        remaining = remaining[cut:].lstrip()
        part += 1
    return nodes


def _split_bubbles(text: str, *, max_chars: int = MAX_BUBBLE_CHARS, max_bubbles: int = MAX_RESULT_BUBBLES) -> list[str]:
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    bubbles: list[str] = []
    remaining = cleaned
    while remaining and len(bubbles) < max_bubbles:
        if len(remaining) <= max_chars or len(bubbles) == max_bubbles - 1:
            chunk = remaining[:max_chars].rstrip()
            if len(remaining) > max_chars:
                chunk = chunk[: max_chars - 12].rstrip() + "\n…(内容已截断)"
            bubbles.append(chunk)
            break
        cut = remaining.rfind("\n", 0, max_chars)
        if cut < max_chars // 3:
            cut = max_chars
        bubbles.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [b for b in bubbles if b]


def _default_workbench() -> dict[str, Any]:
    return {
        "active_backend": "",
        "active_session_id": "",
        "active_session_title": "",
        "active_workdir": "",
        "orchestrator_brain": "",
        "gpt_model": "",
        "gpt_brain_session_id": "",
        "updated_at": "",
        "last_listed_sessions": [],
        "running_jobs": {},
    }


def _short_time(iso_str: str) -> str:
    if not iso_str:
        return ""
    if "T" in iso_str:
        return iso_str.replace("T", " ")[:16]
    return iso_str[:16]


def _backend_label(backend: str) -> str:
    return "反重力" if backend == "antigravity" else "Codex"


def _normalize_backend(raw: str, default: str = "codex") -> str:
    val = (raw or "").strip().lower()
    if val in {"antigravity", "agy", "反重力", "ag"}:
        return "antigravity"
    if val in {"codex", "gpt", "chatgpt", "openai"}:
        return "codex"
    return default


def _compact_json(data: Any, limit: int = 4500) -> str:
    raw = json.dumps(data, ensure_ascii=False)
    if len(raw) <= limit:
        return raw
    return raw[: limit - 24] + '... [truncated]"}'


class AgentBridge:
    """OpenClaw-style Tool-Use orchestrator connecting Dafeiyu Core to the Windows Host Agent."""

    def __init__(self, config: Config, db: Database, llm: Any = None, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.db = db
        self.llm = llm
        self.log = EventLogger(__name__)
        self._transport = transport
        self._watchers: dict[str, asyncio.Task[Any]] = {}
        self.media_dir = self.config.data_dir / "agent_media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return bool(self.config.settings.agent_bridge.enabled)

    def resolve_base_url(self) -> str:
        configured = (self.config.settings.agent_bridge.base_url or "").strip().rstrip("/")
        if configured:
            return configured
        if os.getenv("DAFEIYU_DOCKER_COMPOSE") == "1":
            return "http://host.docker.internal:18790"
        return "http://127.0.0.1:18790"

    def resolve_token(self) -> str:
        configured = self.config.settings.agent_bridge.token.get_secret_value().strip()
        if configured:
            return configured
        token_file = self.config.data_dir / "accounts" / "host_agent_token"
        if token_file.is_file():
            with suppress(OSError):
                val = token_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
        return ""

    def resolve_orchestrator_brain(self, wb: dict[str, Any] | None = None) -> tuple[str, str]:
        wb = wb if wb is not None else self.get_workbench()
        ab = self.config.settings.agent_bridge
        brain = str(wb.get("orchestrator_brain") or ab.orchestrator_brain or "deepseek").strip().lower()
        if brain not in {"deepseek", "gpt"}:
            brain = "deepseek"
        gpt_model = str(wb.get("gpt_model") or ab.gpt_model or "gpt-6-luna").strip()
        return brain, gpt_model

    def resolve_gpt_http_target(self, gpt_model: str) -> tuple[str, str, str] | None:
        ab = self.config.settings.agent_bridge
        base = (ab.gpt_base_url or "").strip()
        if not base:
            return None
        key_env = (ab.gpt_api_key_env or "OPENAI_API_KEY").strip()
        api_key = os.getenv(key_env, "").strip()
        if not api_key:
            secrets = read_account_file(self.config.data_dir / "accounts" / "secrets.json")
            val = secrets.get(key_env) or (secrets.get("openai") or {}).get("api_key") if isinstance(secrets, dict) else ""
            if isinstance(val, str):
                api_key = val.strip()
        if not api_key:
            return None
        return (base, gpt_model or ab.gpt_model or "gpt-5.4", api_key)

    def _client(self, timeout: float = 20.0) -> httpx.AsyncClient:
        token = self.resolve_token()
        headers = {"X-Host-Agent-Token": token} if token else {}
        kwargs: dict[str, Any] = {
            "base_url": self.resolve_base_url(),
            "headers": headers,
            "timeout": timeout,
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _request(self, method: str, path: str, *, timeout: float = 20.0, **kwargs) -> dict[str, Any]:
        async with self._client(timeout=timeout) as client:
            resp = await client.request(method, path, **kwargs)
            resp.raise_for_status()
            return resp.json() if resp.content else {}

    async def _download_artifact(self, artifact_id: str, filename_hint: str = "", *, allow_any_file: bool = False) -> str | None:
        ext = Path(filename_hint).suffix.lower() if filename_hint else ".png"
        if allow_any_file:
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
                ext = ".bin"
        elif ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
            ext = ".png"
        safe_name = f"{uuid4().hex[:16]}{ext}"
        target = self.media_dir / safe_name
        async with self._client(timeout=30.0) as client:
            resp = await client.get(f"/v1/artifacts/{artifact_id}")
            resp.raise_for_status()
            if not resp.content:
                return None
            target.write_bytes(resp.content)
        self._prune_media_dir()
        return safe_name

    def _prune_media_dir(self) -> None:
        try:
            files = sorted(self.media_dir.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        for extra in files[80:]:
            with suppress(OSError):
                extra.unlink()

    def get_workbench(self) -> dict[str, Any]:
        raw = self.db.get_state(WORKBENCH_KEY)
        wb = _default_workbench()
        if isinstance(raw, dict):
            wb.update(raw)
        if not isinstance(wb.get("last_listed_sessions"), list):
            wb["last_listed_sessions"] = []
        if not isinstance(wb.get("running_jobs"), dict):
            wb["running_jobs"] = {}
        # Auto-expire stale bound session after SESSION_IDLE_EXPIRE_HOURS when no job is running.
        if wb.get("active_session_id") and not wb.get("running_jobs"):
            updated_raw = str(wb.get("updated_at") or "").strip()
            if updated_raw:
                try:
                    dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    if datetime.now(UTC) - dt.astimezone(UTC) > timedelta(hours=SESSION_IDLE_EXPIRE_HOURS):
                        old_title = str(wb.get("active_session_title") or wb["active_session_id"][:8])
                        wb["expired_session_notice"] = f"上次绑定的会话「{old_title}」空闲已超过 {int(SESSION_IDLE_EXPIRE_HOURS)} 小时，已自动解绑。"
                        wb["active_session_id"] = ""
                        wb["active_session_title"] = ""
                        wb["updated_at"] = timestamp()
                        self.db.set_state(WORKBENCH_KEY, wb)
                except ValueError:
                    pass
        return wb

    def save_workbench(self, wb: dict[str, Any]) -> None:
        wb.pop("expired_session_notice", None)
        wb["updated_at"] = timestamp()
        self.db.set_state(WORKBENCH_KEY, wb)

    def _create_confirmation(self, kind: str, summary: str, payload: dict[str, Any]) -> str:
        raw = self.db.get_state(PENDING_CONFIRM_KEY)
        now = time.time()
        items = {
            k: v for k, v in (raw.items() if isinstance(raw, dict) else ())
            if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
        }
        cid = uuid4().hex[:6]
        items[cid] = {
            "id": cid,
            "kind": kind,
            "summary": summary[:300],
            "payload": payload,
            "created_at": timestamp(),
            "expires_at": now + CONFIRM_TTL_SEC,
        }
        self.db.set_state(PENDING_CONFIRM_KEY, items)
        return cid

    def _pop_confirmation(self, cid: str) -> dict[str, Any] | None:
        raw = self.db.get_state(PENDING_CONFIRM_KEY)
        if not isinstance(raw, dict):
            return None
        now = time.time()
        items = {
            k: v for k, v in raw.items()
            if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
        }
        key = cid.strip().lower()
        picked = items.pop(key, None) if key else (items.pop(next(iter(items)), None) if len(items) == 1 else None)
        self.db.set_state(PENDING_CONFIRM_KEY, items)
        return picked

    async def shutdown(self) -> None:
        tasks = list(self._watchers.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._watchers.clear()

    def recover_pending_watchers(self) -> int:
        """Resume watching in-flight jobs persisted in workbench across a Core self-restart."""
        if not self.enabled:
            return 0
        wb = self.get_workbench()
        running = wb.get("running_jobs") or {}
        restored = 0
        owner_id = (self.config.settings.owner.qq_id or "").strip()
        for job_id, meta in list(running.items()):
            if not isinstance(meta, dict) or not job_id or job_id in self._watchers:
                continue
            target_id = str(meta.get("target_id") or owner_id)
            if not target_id:
                continue
            self._start_job_watcher(
                job_id=str(job_id),
                backend=str(meta.get("backend") or "codex"),
                prompt=str(meta.get("prompt") or ""),
                target_id=target_id,
                session_type=str(meta.get("session_type") or "private"),
                owner_task_id=int(meta.get("owner_task_id") or 0),
                is_gpt_brain_turn=bool(meta.get("is_gpt_brain_turn")),
            )
            restored += 1
        return restored

    # ------------------------------------------------------------------
    # Direct API wrappers for Console & Brain
    # ------------------------------------------------------------------
    async def fetch_status(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/status", timeout=20.0)

    async def fetch_sessions(self, backend: str = "all", limit: int = 12) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/sessions", params={"backend": backend, "limit": limit}, timeout=20.0)
        return data.get("sessions", []) if isinstance(data, dict) else []

    async def fetch_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/jobs", params={"limit": limit}, timeout=12.0)
        return data.get("jobs", []) if isinstance(data, dict) else []

    async def fetch_processes(self, name_filter: str = "") -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/processes", params={"filter": name_filter}, timeout=15.0)
        return data.get("processes", []) if isinstance(data, dict) else []

    async def fetch_workspaces(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = getattr(self, "_workspaces_cache", None)
        cached_at = float(getattr(self, "_workspaces_cache_at", 0.0))
        if not force and isinstance(cached, list) and (now - cached_at) < 30.0:
            return cached
        data = await self._request("POST", "/v1/workspace/inspect", json={"action": "workspaces"}, timeout=10.0)
        ws = list(data.get("workspaces") or []) if isinstance(data, dict) else []
        self._workspaces_cache = ws
        self._workspaces_cache_at = now
        return ws

    async def match_workspace(self, query: str, *, backend: str = "", limit: int = 5) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/workspace/inspect",
            json={"action": "match_workspace", "query": query, "backend": backend, "limit": limit},
            timeout=10.0,
        )

    def _format_workspaces_context(self, workspaces: list[dict[str, Any]], *, limit: int = 16) -> str:
        lines: list[str] = []
        for ws in workspaces:
            if ws.get("is_archive"):
                continue
            backends = ws.get("backends") or []
            if "codex" in backends and "antigravity" in backends:
                tag = "Codex+反重力"
            elif "antigravity" in backends:
                tag = "反重力"
            elif "codex" in backends:
                tag = "Codex"
            else:
                tag = ws.get("source") or "本地"
            aliases = [str(a) for a in (ws.get("aliases") or []) if str(a).strip()]
            alias_str = f" (别名: {'/'.join(aliases[:2])})" if aliases else ""
            lines.append(f"- [{tag}] {ws.get('name', '')}{alias_str} -> {ws.get('path', '')}")
            if len(lines) >= limit:
                break
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Explicit Slash Commands & Fast Shortcuts
    # ------------------------------------------------------------------
    def _has_active_recent_session(self, wb: dict[str, Any]) -> bool:
        if not wb.get("active_session_id") and not wb.get("running_jobs"):
            return False
        updated = wb.get("updated_at") or ""
        if not updated:
            return True
        try:
            dt = datetime.fromisoformat(updated)
            return datetime.now(UTC) - dt.astimezone(UTC) <= timedelta(hours=3)
        except ValueError:
            return True

    def _parse_explicit_command(self, text: str, wb: dict[str, Any]) -> dict[str, Any] | None:
        m = EXPLICIT_PREFIX_RE.match(text.strip())
        if not m:
            return None
        cmd = m.group(1).lower()
        rest = (m.group(2) or "").strip()
        default_backend = wb.get("active_backend") or self.config.settings.agent_bridge.default_backend

        if cmd in {"help", "帮助"}:
            return {"is_agent_request": True, "action": "help"}
        if cmd in {"today", "日报"}:
            return {"is_agent_request": True, "action": "today"}
        if cmd in {"alert", "alerts", "告警", "异常"}:
            return {"is_agent_request": True, "action": "alerts"}
        if cmd in {"job", "jobs", "任务"}:
            return {"is_agent_request": True, "action": "jobs"}
        if cmd in {"ok", "confirm", "确认"}:
            return {"is_agent_request": True, "action": "confirm_action", "confirm_id": rest}
        if cmd in {"no", "拒绝"}:
            return {"is_agent_request": True, "action": "reject_action", "confirm_id": rest}
        if cmd in {"sh", "cmd", "终端"}:
            return {"is_agent_request": True, "action": "shell", "command": rest}
        if cmd in {"shot", "screenshot", "截屏"}:
            return {"is_agent_request": True, "action": "screenshot"}
        if cmd in {"clip", "剪贴板"}:
            if not rest or rest.lower() in {"get", "read", "看", "读"}:
                return {"is_agent_request": True, "action": "clipboard", "clip_action": "get", "text": ""}
            clip_text = rest[4:].strip() if rest.lower().startswith("set ") else rest
            return {"is_agent_request": True, "action": "clipboard", "clip_action": "set", "text": clip_text}
        if cmd in {"open", "打开"}:
            return {"is_agent_request": True, "action": "open_target", "target": rest}
        if cmd in {"lock", "锁屏"}:
            return {"is_agent_request": True, "action": "desktop_power", "power_action": "lock"}
        if cmd in {"sleep", "睡眠"}:
            return {"is_agent_request": True, "action": "desktop_power", "power_action": "sleep"}
        if cmd in {"mute", "静音"}:
            return {"is_agent_request": True, "action": "desktop_power", "power_action": "mute"}
        if cmd in {"vol", "音量"}:
            low = rest.lower()
            if low in {"up", "+", "大", "加"}:
                pa = "vol_up"
            elif low in {"down", "-", "小", "减"}:
                pa = "vol_down"
            elif low in {"mute", "静音"}:
                pa = "mute"
            elif low in {"play", "pause", "暂停", "播放"}:
                pa = "play_pause"
            else:
                return {"is_agent_request": True, "action": "help"}
            return {"is_agent_request": True, "action": "desktop_power", "power_action": pa}
        if cmd in {"sendfile", "发文件"}:
            return {"is_agent_request": True, "action": "sendfile", "path": rest}
        if cmd in {"agent", "status", "状态"}:
            return {"is_agent_request": True, "action": "status"}
        if cmd in {"ps", "进程"}:
            return {"is_agent_request": True, "action": "processes", "filter": rest}
        if cmd in {"brain", "大脑"}:
            parts = rest.split(maxsplit=1)
            target = parts[0].lower() if parts else ""
            if target in {"gpt", "codex", "openai"}:
                return {"is_agent_request": True, "action": "switch_brain", "brain": "gpt", "gpt_model": parts[1].strip() if len(parts) > 1 else ""}
            if target in {"deepseek", "ds"}:
                return {"is_agent_request": True, "action": "switch_brain", "brain": "deepseek"}
            return {"is_agent_request": True, "action": "brain_info"}
        if cmd in {"session", "sessions", "会话"}:
            backend = "all"
            if rest.lower() in {"codex", "gpt"}:
                backend = "codex"
            elif rest.lower() in {"agy", "antigravity", "反重力"}:
                backend = "antigravity"
            return {"is_agent_request": True, "action": "list_sessions", "backend": backend}
        if cmd in {"inspect", "进度"}:
            return {"is_agent_request": True, "action": "inspect_session", "session_ref": rest}
        if cmd in {"use", "切", "切换"}:
            parts = rest.split(maxsplit=1)
            backend = ""
            ref = rest
            if len(parts) == 2 and parts[0].lower() in {"codex", "gpt", "agy", "antigravity", "反重力"}:
                backend = _normalize_backend(parts[0])
                ref = parts[1].strip()
            return {"is_agent_request": True, "action": "bind_session", "backend": backend, "session_ref": ref}
        if cmd in {"unbind", "解绑", "exit"}:
            return {"is_agent_request": True, "action": "unbind_session"}
        if cmd in {"stop", "cancel", "停止"}:
            return {"is_agent_request": True, "action": "cancel_job", "job_id": rest}
        if cmd in {"upgrade", "升级", "修自己"}:
            backend = default_backend
            prompt = rest
            parts = rest.split(maxsplit=1)
            if parts and parts[0].lower() in {"codex", "gpt", "agy", "antigravity", "反重力"}:
                backend = _normalize_backend(parts[0], default_backend)
                prompt = parts[1].strip() if len(parts) > 1 else ""
            if not prompt:
                return {"is_agent_request": True, "action": "status"}
            return {"is_agent_request": True, "action": "self_upgrade", "backend": backend, "task_prompt": prompt}
        if cmd in {"restart", "重启"}:
            target = rest.lower().strip() if rest else "core"
            if target in {"bridge", "qq", "astrbot", "桥接"}:
                target = "astrbot"
            elif target in {"host", "host_agent", "agent", "守护"}:
                target = "host_agent"
            elif target in {"all", "全部", "所有"}:
                target = "all"
            else:
                target = "core"
            return {"is_agent_request": True, "action": "restart_dafeiyu", "target": target}
        if cmd in {"cd", "workdir"}:
            return {"is_agent_request": True, "action": "set_workdir", "workdir": rest}
        if cmd in {"locate", "找文件"}:
            return {"is_agent_request": True, "action": "workspace_inspect", "inspect_action": "locate", "query": rest}
        if cmd in {"工作区", "ls"}:
            return {
                "is_agent_request": True,
                "action": "workspace_inspect",
                "inspect_action": "list_dir" if rest else "workspaces",
                "path": rest,
            }
        if cmd in {"cat", "read"}:
            parts = rest.rsplit(maxsplit=1)
            path = rest
            start_line, end_line = 1, 160
            if len(parts) == 2 and re.fullmatch(r"\d+(?:-\d+)?", parts[1]):
                path = parts[0].strip()
                s, _, e = parts[1].partition("-")
                start_line = int(s)
                end_line = int(e) if e else start_line + 120
            return {
                "is_agent_request": True,
                "action": "workspace_inspect",
                "inspect_action": "read_file",
                "path": path,
                "start_line": start_line,
                "end_line": end_line,
            }
        if cmd == "find":
            parts = rest.split(maxsplit=1)
            if len(parts) == 2 and (":" in parts[0] or "\\" in parts[0] or "/" in parts[0]):
                path, pat = parts[0], parts[1]
            else:
                path, pat = wb.get("active_workdir", ""), rest
            return {"is_agent_request": True, "action": "workspace_inspect", "inspect_action": "find_files", "path": path, "query": pat}
        if cmd == "grep":
            parts = rest.split(maxsplit=1)
            if len(parts) == 2 and (":" in parts[0] or "\\" in parts[0] or "/" in parts[0]):
                path, q = parts[0], parts[1]
            else:
                path, q = wb.get("active_workdir", ""), rest
            return {"is_agent_request": True, "action": "workspace_inspect", "inspect_action": "search_text", "path": path, "query": q}
        if cmd == "git":
            return {"is_agent_request": True, "action": "workspace_inspect", "inspect_action": "git_status", "path": rest or wb.get("active_workdir", "")}
        if cmd in {"draw", "生图", "画图"}:
            backend = "codex"
            prompt = rest
            if prompt.lower().startswith(("agy ", "反重力 ", "antigravity ")):
                backend = "antigravity"
                prompt = prompt.split(maxsplit=1)[1].strip()
            elif prompt.lower().startswith(("codex ", "gpt ")):
                backend = "codex"
                prompt = prompt.split(maxsplit=1)[1].strip()
            return {"is_agent_request": True, "action": "image_gen", "backend": backend, "task_prompt": prompt or "请根据上下文生成一张图"}
        if cmd in {"new", "新建"}:
            backend = default_backend
            prompt = rest
            parts = rest.split(maxsplit=1)
            if parts and parts[0].lower() in {"codex", "gpt", "agy", "antigravity", "反重力"}:
                backend = _normalize_backend(parts[0], default_backend)
                prompt = parts[1].strip() if len(parts) > 1 else ""
            if not prompt:
                return {"is_agent_request": True, "action": "unbind_session", "backend": backend}
            return {"is_agent_request": True, "action": "run_agent", "backend": backend, "task_prompt": prompt, "new_session": True}
        if cmd in {"codex", "agy", "antigravity", "反重力"}:
            backend = _normalize_backend(cmd, default_backend)
            if not rest:
                return {"is_agent_request": True, "action": "status"}
            task_kind = "image_gen" if re.search(r"生图|画一张|画个|画幅|画张|生成.*图", rest) else "task"
            return {"is_agent_request": True, "action": "image_gen" if task_kind == "image_gen" else "run_agent", "backend": backend, "task_prompt": rest}
        return None

    def _fast_unambiguous_intent(self, text: str) -> dict[str, Any] | None:
        s = text.strip()
        if re.search(r"(?:把|将)?(?:总管|大脑|主脑|路由|agent).{0,6}(?:换成|切到|切换成?|改为)\s*(?:gpt|chatgpt|codex)", s, re.I):
            return {"is_agent_request": True, "action": "switch_brain", "brain": "gpt"}
        if re.search(r"(?:把|将)?(?:总管|大脑|主脑|路由|agent).{0,6}(?:换成|切回|切到|切换成?|改为)\s*deepseek", s, re.I):
            return {"is_agent_request": True, "action": "switch_brain", "brain": "deepseek"}
        m_num = re.search(r"^(?:请|帮我)?(?:切到|切换到?|接管|绑定|续接)\s*第?\s*(\d{1,2})\s*(?:号|个)?(?:会话|对话)?$", s)
        if m_num:
            return {"is_agent_request": True, "action": "bind_session", "session_ref": m_num.group(1)}
        if re.search(r"^(?:解绑|退出)(?:当前)?(?:会话|工作台|agent)$", s, re.I):
            return {"is_agent_request": True, "action": "unbind_session"}
        folder_match = re.search(
            r"^(?:请|帮我)?(?:看看|查看|列出)(?:我)?(?:电脑|本机)?(?:的|里|上)?(下载文件夹|下载目录|桌面文件夹|桌面目录|我的文档|文档文件夹|图片文件夹|下载|桌面|文档|[C-Zc-z]盘)(?:里|里面)?(?:有什么|有啥|的东西|文件)?[？?！!。]*$",
            s,
        )
        if folder_match:
            return {"is_agent_request": True, "action": "workspace_inspect", "inspect_action": "list_dir", "path": folder_match.group(1)}
        return None

    # ------------------------------------------------------------------
    # Resolution helpers
    # ------------------------------------------------------------------
    async def _resolve_session_ref(self, ref: str, backend_hint: str, wb: dict[str, Any]) -> dict[str, Any] | None:
        ref = (ref or "").strip()
        listed = wb.get("last_listed_sessions") or []
        if not ref:
            if wb.get("active_session_id"):
                return {
                    "backend": wb.get("active_backend") or "codex",
                    "id": wb["active_session_id"],
                    "title": wb.get("active_session_title", ""),
                    "cwd": wb.get("active_workdir", ""),
                }
            sessions = await self.fetch_sessions(backend=backend_hint or "all", limit=8)
            return sessions[0] if sessions else None
        if ref.isdigit():
            idx = int(ref) - 1
            if 0 <= idx < len(listed):
                return listed[idx]
        for pool in (listed, await self.fetch_sessions(backend=backend_hint or "all", limit=20)):
            ref_cf = ref.casefold()
            for item in pool:
                if backend_hint in {"codex", "antigravity"} and item.get("backend") != backend_hint:
                    continue
                if item.get("id", "").lower().startswith(ref_cf):
                    return item
            for item in pool:
                if backend_hint in {"codex", "antigravity"} and item.get("backend") != backend_hint:
                    continue
                hay = f"{item.get('title', '')} {item.get('cwd', '')}".casefold()
                if ref_cf in hay:
                    return item
        return None

    async def _resolve_workdir(self, raw_dir: str, wb: dict[str, Any]) -> str:
        raw_dir = (raw_dir or "").strip().strip("\"'")
        if raw_dir and (":" in raw_dir or raw_dir.startswith("\\\\")):
            return raw_dir
        if raw_dir:
            if re.fullmatch(
                r"(?:下载文件夹|下载目录|下载|downloads?|桌面文件夹|桌面目录|桌面|desktop|"
                r"我的文档|文档文件夹|文档目录|文档|documents?|docs|图片文件夹|我的图片|图片目录|图片|pictures|"
                r"视频文件夹|视频目录|视频|videos|音乐文件夹|音乐目录|音乐|music|用户目录|主目录|home|"
                r"[A-Za-z]\s*盘)(?:[\\/].*)?",
                raw_dir,
                re.I,
            ):
                return raw_dir
            with suppress(Exception):
                ws_resp = await self._request("POST", "/v1/workspace/inspect", json={"action": "workspaces"}, timeout=10.0)
                for ws in ws_resp.get("workspaces") or []:
                    hay = f"{ws.get('name', '')} {ws.get('path', '')}".casefold()
                    if raw_dir.casefold() in hay:
                        return str(ws["path"])
        return wb.get("active_workdir") or self.config.settings.agent_bridge.default_workdir or ""

    # ------------------------------------------------------------------
    # Formatting helpers (used by slash commands)
    # ------------------------------------------------------------------
    def _format_status(self, data: dict[str, Any], wb: dict[str, Any]) -> str:
        brain, gpt_model = self.resolve_orchestrator_brain(wb)
        brain_label = f"GPT ({gpt_model})" if brain == "gpt" else "DeepSeek Tool-Use"
        lines = [f"【本机 Agent 状态】（当前总管大脑：{brain_label}）"]
        codex = data.get("codex") or {}
        if codex.get("available"):
            c_run = len(codex.get("running_sessions") or [])
            c_state = f"运行中 {c_run} 个会话" if c_run else "空闲待命"
            quota_bits = []
            for qinfo in (codex.get("quotas") or {}).values():
                if not isinstance(qinfo, dict):
                    continue
                windows = qinfo.get("windows") or (qinfo.get("quota") or {}).get("windows") or []
                for w in windows:
                    used = w.get("used")
                    if used is not None:
                        quota_bits.append(f"{w.get('name')}已用{used}%")
            q_str = f"（{' / '.join(quota_bits)}）" if quota_bits else ""
            lines.append(f"• Codex：{c_state}，默认模型 {codex.get('default_model')}{q_str}")
            for s in (codex.get("running_sessions") or [])[:2]:
                lines.append(f"  ↳ 正在跑：{s.get('title', '')[:42]} [{s.get('id', '')[:8]}]")
        else:
            lines.append("• Codex：未检测到 codex.exe")

        agy = data.get("antigravity") or {}
        if agy.get("available"):
            a_run = len(agy.get("running_sessions") or [])
            a_state = f"运行中 {a_run} 个会话" if a_run else "空闲待命"
            u_bits = [f"{u['group'].split()[0]} {u['window'].split()[0]}剩{u['remaining']}" for u in (agy.get("usage") or [])[:4]]
            u_str = f"（{' / '.join(u_bits)}）" if u_bits else ""
            lines.append(f"• 反重力：{a_state}{u_str}")
            for s in (agy.get("running_sessions") or [])[:2]:
                lines.append(f"  ↳ 正在跑：{s.get('title', '')[:42]} [{s.get('id', '')[:8]}]")
        else:
            lines.append("• 反重力：未检测到 agy.exe")

        active_jobs = data.get("active_jobs") or []
        if active_jobs:
            lines.append(f"• QQ 派发进行中任务：{len(active_jobs)} 个")
            for j in active_jobs[:3]:
                pid_s = f" PID={j['pid']}" if j.get("pid") else ""
                wd_s = f" | 目录={j['workdir']}" if j.get("workdir") else ""
                lines.append(f"  ↳ [{j['job_id']}] {_backend_label(j['backend'])}{pid_s}：{j.get('progress', '运行中')}{wd_s}")

        if wb.get("active_session_id"):
            lines.append(
                f"• 当前绑定会话：{_backend_label(wb.get('active_backend', 'codex'))} "
                f"「{wb.get('active_session_title') or wb['active_session_id'][:8]}」"
                + (f" ({wb['active_workdir']})" if wb.get("active_workdir") else "")
            )
        else:
            lines.append("• 当前未绑定会话（发 /sessions 可选会话接管，发 /brain gpt 可切 GPT 总管）")
        return "\n".join(lines)

    def _format_sessions(self, sessions: list[dict[str, Any]]) -> str:
        if not sessions:
            return "本机暂时没查到最近的 Codex 或反重力会话。"
        lines = ["【本机最近会话】（回“切到 序号”可接管，回“看看 序号 进度”可查详情）"]
        for idx, s in enumerate(sessions, 1):
            badge = "🟢运行中" if s.get("status") == "running" else "⚪空闲"
            be = _backend_label(s.get("backend", "codex"))
            title = (s.get("title") or "(未命名)")[:46]
            cwd = f" | {Path(s['cwd']).name}" if s.get("cwd") else ""
            when = _short_time(s.get("updated_at", ""))
            lines.append(f"{idx}. [{be} {badge}] {title}{cwd} ({when})")
        return "\n".join(lines)

    def _format_session_detail(self, detail: dict[str, Any]) -> str:
        be = _backend_label(detail.get("backend", "codex"))
        badge = "运行中" if detail.get("status") == "running" else "空闲"
        lines = [
            f"【{be} 会话详情】{detail.get('title', '')[:60]}",
            f"ID：{detail.get('id', '')[:12]} | 状态：{badge}"
            + (f" | 目录：{detail.get('cwd')}" if detail.get("cwd") else ""),
        ]
        tools = detail.get("recent_tools") or []
        if tools:
            lines.append("最近工具：" + " -> ".join(tools[-5:]))
        msgs = detail.get("recent_messages") or []
        if msgs:
            lines.append("最近对话：")
            for m in msgs[-4:]:
                who = "你" if m.get("role") == "user" else be
                lines.append(f"- {who}：{m.get('text', '')[:180].replace(chr(10), ' ')}")
        else:
            lines.append("暂未读取到最近消息片段。")
        return "\n".join(lines)

    def _format_processes(self, procs: list[dict[str, Any]], filt: str) -> str:
        if not procs:
            return f"本机目前没查到匹配 `{filt or 'agent'}` 的运行中进程。"
        lines = [f"【本机进程】匹配 `{filt or 'agent'}`（共 {len(procs)} 个）"]
        for p in procs[:15]:
            cmd = (p.get("command_line") or "").strip()[:100]
            lines.append(f"• PID {p.get('pid')} | {p.get('name')} ({p.get('working_set_mb', 0)}MB)" + (f"\n  {cmd}" if cmd else ""))
        return "\n".join(lines)

    def _format_workspace_result(self, data: dict[str, Any]) -> str:
        act = data.get("action", "")
        if act == "workspaces":
            ws = data.get("workspaces") or []
            if not ws:
                return "本机暂未发现已知工作区，你可以直接告诉我完整路径（如 D:\\大肥鱼的文件夹）。"
            lines = ["【本机 Codex / 反重力工作区】"]
            for idx, item in enumerate(ws[:20], 1):
                backends = item.get("backends") or []
                if "codex" in backends and "antigravity" in backends:
                    be_tag = "[Codex+反重力]"
                elif "antigravity" in backends:
                    be_tag = "[反重力]"
                elif "codex" in backends:
                    be_tag = "[Codex]"
                else:
                    be_tag = ""
                aliases = item.get("aliases") or []
                al_str = f" ({'/'.join(aliases[:2])})" if aliases else ""
                git = " [git]" if item.get("is_git") else ""
                lines.append(f"{idx}. {be_tag} {item['name']}{al_str}{git} — {item['path']}".strip())
            return "\n".join(lines)
        if act == "match_workspace":
            best = data.get("best")
            cands = data.get("candidates") or []
            if not cands:
                return f"没找到与 `{data.get('query')}` 匹配的 Codex/反重力工作区。"
            lines = [f"【工作区匹配 `{data.get('query')}`】"]
            for idx, c in enumerate(cands[:5], 1):
                mark = "★ " if best and c.get("path") == best.get("path") else ""
                be = "/".join(c.get("backends") or []) or "local"
                lines.append(f"{idx}. {mark}[{be}] {c['name']} (score={c.get('score')}) — {c['path']}")
            return "\n".join(lines)
        if act == "locate":
            matches = data.get("matches") or []
            if not matches:
                return f"在 OneDrive/桌面/文档/下载及常用工作区里没定位到 `{data.get('query')}`。"
            lines = [f"【定位 `{data.get('query')}` 命中 {len(matches)} 项】"]
            for item in matches[:20]:
                icon = "📁" if item.get("type") == "dir" else "📄"
                lines.append(f"{icon} {item['path']}")
            return "\n".join(lines)
        if act == "list_dir":
            if data.get("drives"):
                return "本机磁盘：" + "、".join(data["drives"])
            entries = data.get("entries") or []
            lines = [f"【目录】{data.get('path', '')}（共 {len(entries)} 项）"]
            for e in entries[:35]:
                icon = "📁" if e.get("type") == "dir" else "📄"
                lines.append(f"{icon} {e['name']}")
            return "\n".join(lines)
        if act == "read_file":
            if not data.get("ok"):
                return f"无法直接读取 {data.get('path', '')}：{data.get('error', '未知原因')}"
            header = f"【文件】{data['path']}（第 {data['start_line']}-{data['end_line']} / 共 {data['total_lines']} 行）"
            return header + "\n" + (data.get("content") or "")[:1800]
        if act == "find_files":
            matches = data.get("matches") or []
            if not matches:
                return f"在 {data.get('path')} 下没找到匹配 `{data.get('pattern')}` 的文件。"
            return f"【找到 {len(matches)} 个文件】\n" + "\n".join(matches[:25])
        if act == "search_text":
            hits = data.get("hits") or []
            if not hits:
                return f"在 {data.get('path')} 下没搜到 `{data.get('query')}`。"
            lines = [f"【搜索 `{data.get('query')}` 命中 {len(hits)} 处】"]
            for h in hits[:15]:
                lines.append(f"- {h['path']}:{h['line']} | {h['text'][:90]}")
            return "\n".join(lines)
        if act == "git_status":
            lines = [f"【Git 状态】{data.get('path', '')}", data.get("status") or "(无输出)"]
            commits = data.get("recent_commits") or []
            if commits:
                lines.append("最近提交：\n" + "\n".join(commits[:5]))
            return "\n".join(lines)
        return json.dumps(data, ensure_ascii=False)[:1500]

    # ------------------------------------------------------------------
    # Shared Job Dispatch helper (used by both slash commands & Tool-Use)
    # ------------------------------------------------------------------
    async def _submit_and_watch_job(
        self,
        *,
        backend: str,
        prompt: str,
        workdir: str,
        session_id: str,
        session_title: str,
        task_kind: str,
        model: str,
        delivery_target: str,
        delivery_session_type: str,
        input_images: list[str],
        wb: dict[str, Any],
        is_gpt_brain_turn: bool = False,
        auto_restart: bool = False,
    ) -> dict[str, Any]:
        task_id = await asyncio.to_thread(
            self.db.insert, "owner_tasks", command=f"[{backend}/{task_kind}] {prompt[:300]}", status="running"
        )
        job_payload = {
            "backend": backend,
            "task_kind": task_kind,
            "prompt": prompt,
            "workdir": workdir,
            "session_id": session_id,
            "model": model,
            "queue_if_busy": bool(session_id and backend == "codex"),
            "auto_restart": auto_restart or (task_kind == "self_upgrade"),
            "timeout_sec": self.config.settings.agent_bridge.job_timeout_sec,
            "input_images": input_images,
            "delivery_meta": {
                "target_id": delivery_target,
                "session_type": delivery_session_type,
                "owner_task_id": task_id,
            },
        }
        created = await self._request("POST", "/v1/jobs", json=job_payload, timeout=15.0)
        job = created.get("job") or {}
        job_id = str(job.get("job_id") or "")

        # Wait briefly so the subprocess spawns and populates its real OS PID
        if job_id and not job.get("pid"):
            await asyncio.sleep(0.35)
            with suppress(Exception):
                refreshed = await self._request("GET", f"/v1/jobs/{job_id}", timeout=8.0)
                if refreshed.get("job"):
                    job = refreshed["job"]

        wb["running_jobs"][job_id] = {
            "backend": backend,
            "pid": int(job.get("pid") or 0),
            "workdir": job.get("workdir") or workdir,
            "prompt": prompt[:120],
            "target_id": delivery_target,
            "session_type": delivery_session_type,
            "owner_task_id": task_id,
            "is_gpt_brain_turn": is_gpt_brain_turn,
        }
        if not is_gpt_brain_turn:
            wb["active_backend"] = backend
            if workdir:
                wb["active_workdir"] = workdir
            if session_id:
                wb["active_session_id"] = session_id
                wb["active_session_title"] = session_title
        await asyncio.to_thread(self.save_workbench, wb)

        self._start_job_watcher(
            job_id=job_id,
            backend=backend,
            prompt=prompt,
            target_id=delivery_target,
            session_type=delivery_session_type,
            owner_task_id=task_id,
            is_gpt_brain_turn=is_gpt_brain_turn,
        )
        return job

    # ------------------------------------------------------------------
    # Real Multi-Step Tool-Use Loop (Scheme A)
    # ------------------------------------------------------------------
    async def _execute_tool_call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        wb: dict[str, Any],
        message: Any,
        delivery_target: str,
        delivery_session_type: str,
    ) -> tuple[Any, bool]:
        """Execute a single tool call. Returns (result_obj, dispatched_async_job)."""
        if name == "get_agent_status":
            st = await self.fetch_status()
            brain, gpt_model = self.resolve_orchestrator_brain(wb)
            return {
                "orchestrator_brain": brain,
                "gpt_model": gpt_model,
                "workbench": {
                    "active_backend": wb.get("active_backend"),
                    "active_session_id": wb.get("active_session_id"),
                    "active_session_title": wb.get("active_session_title"),
                    "active_workdir": wb.get("active_workdir"),
                },
                "host": st,
            }, False

        if name == "list_processes":
            procs = await self.fetch_processes(str(args.get("filter") or ""))
            return {"count": len(procs), "processes": procs[:20]}, False

        if name == "locate_files":
            resp = await self._request(
                "POST",
                "/v1/workspace/inspect",
                json={"action": "locate", "query": str(args.get("query") or ""), "path": str(args.get("root") or ""), "limit": 20},
                timeout=15.0,
            )
            return resp, False

        if name == "inspect_workspace":
            act = str(args.get("action") or "workspaces")
            raw_path = str(args.get("path") or "")
            resolved = await self._resolve_workdir(raw_path, wb) if raw_path else (
                wb.get("active_workdir", "") if act in {"find_files", "search_text", "git_status"} else ""
            )
            resp = await self._request(
                "POST",
                "/v1/workspace/inspect",
                json={
                    "action": act,
                    "path": resolved,
                    "query": str(args.get("query") or ""),
                    "pattern": str(args.get("query") or ""),
                    "backend": str(args.get("backend") or ""),
                    "start_line": int(args.get("start_line") or 1),
                    "end_line": int(args.get("end_line") or 160),
                },
                timeout=15.0,
            )
            return resp, False

        if name == "run_host_shell":
            cmd_str = str(args.get("command") or "").strip()
            if CONFIRM_REQUIRED_SHELL_RE.search(cmd_str):
                cid = await asyncio.to_thread(
                    self._create_confirmation,
                    "shell",
                    f"PowerShell: {cmd_str}",
                    {"command": cmd_str, "cwd": str(args.get("cwd") or "")},
                )
                return {
                    "ok": False,
                    "needs_confirmation": True,
                    "confirm_id": cid,
                    "message": f"该命令含高危操作，需要主人回复 `/ok {cid}` 确认执行（或 `/no {cid}` 取消）。",
                }, False
            resp = await self._request(
                "POST",
                "/v1/shell",
                json={"command": cmd_str, "cwd": str(args.get("cwd") or ""), "timeout_sec": 25},
                timeout=30.0,
            )
            return resp, False

        if name == "capture_screenshot":
            resp = await self._request("POST", "/v1/desktop/screenshot", timeout=20.0)
            if resp.get("ok") and isinstance(resp.get("artifact"), dict):
                art = resp["artifact"]
                saved = await self._download_artifact(art["artifact_id"], art.get("filename", "shot.png"))
                if saved:
                    await asyncio.to_thread(
                        self._queue_attachment_result,
                        target_id=delivery_target,
                        session_type=delivery_session_type,
                        bubbles=[f"当前桌面截屏（{resp.get('resolution') or ''}）"],
                        attachments=[{"kind": "image", "media_id": saved}],
                    )
                    return {"ok": True, "sent_to_qq": True, "resolution": resp.get("resolution")}, True
            return resp, False

        if name == "manage_clipboard":
            resp = await self._request(
                "POST",
                "/v1/desktop/clipboard",
                json={"action": str(args.get("action") or "get"), "text": str(args.get("text") or "")},
                timeout=15.0,
            )
            return resp, False

        if name == "open_app_or_url":
            resp = await self._request(
                "POST",
                "/v1/desktop/open",
                json={"target": str(args.get("target") or "")},
                timeout=15.0,
            )
            return resp, False

        if name == "desktop_action":
            pa = str(args.get("action") or "")
            if pa == "sleep":
                cid = await asyncio.to_thread(
                    self._create_confirmation,
                    "desktop_power",
                    "使电脑进入睡眠状态",
                    {"action": "sleep"},
                )
                return {
                    "ok": False,
                    "needs_confirmation": True,
                    "confirm_id": cid,
                    "message": f"睡眠会断开当前远控，请回复 `/ok {cid}` 确认（或 `/no {cid}` 取消）。",
                }, False
            resp = await self._request("POST", "/v1/desktop/power", json={"action": pa}, timeout=15.0)
            return resp, False

        if name == "send_local_file":
            resp = await self._request(
                "POST",
                "/v1/desktop/sendfile",
                json={"path": str(args.get("path") or "")},
                timeout=25.0,
            )
            if resp.get("ok") and isinstance(resp.get("artifact"), dict):
                art = resp["artifact"]
                kind = str(resp.get("kind") or "file")
                saved = await self._download_artifact(
                    art["artifact_id"], art.get("filename", "file.bin"), allow_any_file=(kind == "file")
                )
                if saved:
                    att = {"kind": kind, "media_id": saved}
                    if kind == "file":
                        att["filename"] = art.get("filename") or saved
                    await asyncio.to_thread(
                        self._queue_attachment_result,
                        target_id=delivery_target,
                        session_type=delivery_session_type,
                        bubbles=[f"已发你：{art.get('filename') or saved}"],
                        attachments=[att],
                    )
                    return {"ok": True, "sent_to_qq": True, "filename": art.get("filename")}, True
            return resp, False

        if name == "manage_sessions":
            act = str(args.get("action") or "list")
            be = str(args.get("backend") or "all")
            ref = str(args.get("session_ref") or "")
            if act == "list":
                sessions = await self.fetch_sessions(backend=be, limit=12)
                wb["last_listed_sessions"] = sessions[:15]
                await asyncio.to_thread(self.save_workbench, wb)
                return {"sessions": sessions}, False
            if act == "unbind":
                wb["active_session_id"] = ""
                wb["active_session_title"] = ""
                await asyncio.to_thread(self.save_workbench, wb)
                return {"ok": True, "unbound": True}, False
            resolved = await self._resolve_session_ref(ref, be, wb)
            if not resolved:
                return {"ok": False, "error": "session not found"}, False
            if act == "bind":
                wb["active_backend"] = resolved["backend"]
                wb["active_session_id"] = resolved["id"]
                wb["active_session_title"] = resolved.get("title", "")
                if resolved.get("cwd"):
                    wb["active_workdir"] = resolved["cwd"]
                await asyncio.to_thread(self.save_workbench, wb)
                return {"ok": True, "bound": resolved}, False
            detail = await self._request("GET", f"/v1/sessions/{resolved['backend']}/{resolved['id']}", timeout=15.0)
            return detail, False

        if name == "dispatch_agent_job":
            backend = _normalize_backend(str(args.get("backend") or "codex"), "codex")
            task_kind = str(args.get("task_kind") or "task")
            if task_kind not in {"task", "image_gen", "review"}:
                task_kind = "task"
            new_session = bool(args.get("new_session"))
            raw_workdir = str(args.get("workdir") or "").strip()
            workdir = await self._resolve_workdir(raw_workdir, wb)
            prompt_text = str(args.get("prompt") or message.content).strip()
            owner_msg_text = str(getattr(message, "content", "") or "")
            default_wd = (self.config.settings.agent_bridge.default_workdir or "").strip().lower()
            need_auto_ws = (
                task_kind != "image_gen"
                and (
                    not raw_workdir
                    or (workdir.strip().lower() == default_wd and "大肥鱼" not in owner_msg_text)
                    or (
                        "其他文件夹" in workdir
                        and not any(k in owner_msg_text for k in ("其他文件夹", "桌面", "旧版", "备份"))
                    )
                )
            )
            if need_auto_ws:
                with suppress(Exception):
                    matched = await self.match_workspace(owner_msg_text or prompt_text, backend=backend, limit=3)
                    best = matched.get("best") if isinstance(matched, dict) else None
                    if isinstance(best, dict) and best.get("path") and int(best.get("score") or 0) >= 28:
                        workdir = str(best["path"])
            session_id = ""
            session_title = ""
            if not new_session:
                ref = str(args.get("session_ref") or "").strip()
                if ref:
                    resolved = await self._resolve_session_ref(ref, backend, wb)
                    if resolved:
                        backend = resolved["backend"]
                        session_id = resolved["id"]
                        session_title = resolved.get("title", "")
                        if resolved.get("cwd") and not args.get("workdir"):
                            workdir = resolved["cwd"]
                elif wb.get("active_session_id") and wb.get("active_backend") == backend:
                    session_id = wb["active_session_id"]
                    session_title = wb.get("active_session_title", "")
            input_images = _collect_draw_input_images(
                message,
                str(args.get("prompt") or message.content).strip(),
                task_kind=task_kind,
                use_avatar=args.get("use_avatar"),
                use_context_images=args.get("use_context_images"),
            )
            eff_target, eff_session_type = delivery_target, delivery_session_type
            if (
                task_kind == "image_gen"
                and getattr(message, "session_type", "private") == "group"
                and "私聊" not in (getattr(message, "content", "") or "")
                and not WIN_PATH_RE.search(getattr(message, "content", "") or "")
            ):
                eff_session_type = "group"
                eff_target = str(getattr(message, "session_id", delivery_target))
            job = await self._submit_and_watch_job(
                backend=backend,
                prompt=str(args.get("prompt") or message.content).strip(),
                workdir=workdir,
                session_id=session_id,
                session_title=session_title,
                task_kind=task_kind,
                model=str(args.get("model") or "").strip(),
                delivery_target=eff_target,
                delivery_session_type=eff_session_type,
                input_images=input_images,
                wb=wb,
            )
            return {
                "ok": True,
                "job_id": job.get("job_id"),
                "backend": backend,
                "pid": job.get("pid", 0),
                "workdir": job.get("workdir") or workdir,
                "session_id": job.get("session_id") or session_id,
                "status": job.get("status"),
            }, True

        if name == "cancel_agent_job":
            target_job = str(args.get("job_id") or "").strip()
            if not target_job:
                jobs = await self.fetch_jobs(limit=10)
                active = [j for j in jobs if j.get("status") in {"queued", "running"}]
                if not active:
                    return {"ok": False, "error": "no running job found"}, False
                target_job = active[0]["job_id"]
            res = await self._request("POST", f"/v1/jobs/{target_job}/cancel", timeout=10.0)
            wb.get("running_jobs", {}).pop(target_job, None)
            await asyncio.to_thread(self.save_workbench, wb)
            return res, False

        if name == "switch_orchestrator_brain":
            target_brain = str(args.get("brain") or "deepseek").strip().lower()
            if target_brain not in {"deepseek", "gpt"}:
                return {"ok": False, "error": "brain must be deepseek or gpt"}, False
            wb["orchestrator_brain"] = target_brain
            if args.get("gpt_model"):
                wb["gpt_model"] = str(args["gpt_model"]).strip()
            await asyncio.to_thread(self.save_workbench, wb)
            return {"ok": True, "orchestrator_brain": target_brain, "gpt_model": wb.get("gpt_model") or self.config.settings.agent_bridge.gpt_model}, False

        if name == "dispatch_self_upgrade":
            backend = _normalize_backend(str(args.get("backend") or self.config.settings.agent_bridge.default_backend), "codex")
            auto_restart = bool(args.get("auto_restart", True))
            dafeiyu_info = await self._request("GET", "/v1/dafeiyu/info", timeout=10.0)
            workdir = str(dafeiyu_info.get("project_root") or "")
            job = await self._submit_and_watch_job(
                backend=backend,
                prompt=str(args.get("prompt") or message.content).strip(),
                workdir=workdir,
                session_id="",
                session_title="大肥鱼自我升级",
                task_kind="self_upgrade",
                model=str(args.get("model") or "").strip(),
                delivery_target=delivery_target,
                delivery_session_type=delivery_session_type,
                input_images=list(getattr(message, "images", []) or []),
                wb=wb,
                auto_restart=auto_restart,
            )
            return {
                "ok": True,
                "job_id": job.get("job_id"),
                "backend": backend,
                "pid": job.get("pid", 0),
                "workdir": job.get("workdir") or workdir,
                "auto_restart": auto_restart,
                "status": job.get("status"),
            }, True

        if name == "restart_dafeiyu":
            target = str(args.get("target") or "core")
            if target not in {"core", "astrbot", "host_agent", "all"}:
                target = "core"
            verify_first = bool(args.get("verify_first", True))
            delay_sec = 2.0 if target in {"core", "all", "host_agent"} else 0.0
            resp = await self._request(
                "POST",
                "/v1/dafeiyu/restart",
                json={"target": target, "verify_first": verify_first, "delay_sec": delay_sec, "notify_owner": True},
                timeout=45.0,
            )
            if resp.get("stage") == "running_jobs":
                cid = await asyncio.to_thread(
                    self._create_confirmation,
                    "restart_force",
                    f"强行重启 {target}（当前有运行中任务）",
                    {"target": target, "verify_first": verify_first, "delay_sec": delay_sec},
                )
                resp["needs_confirmation"] = True
                resp["confirm_id"] = cid
                resp["message"] = f"{resp.get('error')} 确认强行重启请回 `/ok {cid}`，取消回 `/no {cid}`。"
            return resp, False

        return {"ok": False, "error": f"unknown tool: {name}"}, False

    async def _run_tool_use_loop(
        self,
        *,
        text: str,
        wb: dict[str, Any],
        message: Any,
        delivery_target: str,
        delivery_session_type: str,
        custom_target: tuple[str, str, str] | None = None,
    ) -> tuple[str | None, bool]:
        """Run multi-step OpenAI-style function calling. Returns (final_reply_or_None, used_only_image_gen)."""
        if self.llm is None or not hasattr(self.llm, "complete_with_tools"):
            return None, False

        brain, gpt_model = self.resolve_orchestrator_brain(wb)
        wb_ctx = {
            "orchestrator_brain": brain,
            "gpt_model": gpt_model,
            "active_backend": wb.get("active_backend") or self.config.settings.agent_bridge.default_backend,
            "active_session_id": wb.get("active_session_id", ""),
            "active_session_title": wb.get("active_session_title", ""),
            "active_workdir": wb.get("active_workdir") or self.config.settings.agent_bridge.default_workdir,
            "running_jobs": wb.get("running_jobs") or {},
        }
        system_prompt = (
            "你是大肥鱼的 Windows 本机常驻 Agent 分身与总管，直接连着主人的 Windows 电脑。\n"
            "你手里有真实的本机工具：读取 Codex 与反重力 (Antigravity) 已注册工作区并自动匹配最佳工作目录、查进程 PID、全盘定位文件/OneDrive 目录、读写工作区、跑 PowerShell、管理并派发 Codex (ChatGPT) 与反重力后台任务、生图/改图（支持结合群里刚发的图和主人头像）、升级重启自己、切换总管大脑。\n\n"
            "必须遵守的规则：\n"
            "1. 如果主人只是日常闲聊吐槽、没有要求看电脑/查任务/生图改图/调 Codex 或 ChatGPT 或反重力，立刻调用 `not_a_computer_task`，不要硬接。\n"
            "2. **优先挑选 Codex / 反重力已注册工作区根目录**：接到涉及课程资料、PPT、文档、网页或软件项目的任务时，**先对照下方 `[本机 Codex / 反重力已注册工作区]`（必要时调用 1 次 `inspect_workspace(action='match_workspace')` 或 `locate_files`）**，优先选用已注册的正式工作区根目录（特别是 `OneDrive\\同步办公文件夹` 下的工作区），**绝不要误选 `Desktop\\其他文件夹` 里的旧备份副本**！\n"
            "3. **传工作区根目录 + 要求全链路收尾**：调用 `dispatch_agent_job` 时，尽量把所属**工作区根目录**（而不是孤立子文件夹）作为 `workdir`，并在 prompt 中明确要求子 Agent 先检查工作区根目录的 `AGENTS.md` / 构建与渲染脚本 / 总门户 HTML，不仅修改 Markdown，还要同步清理旧图片与旧临时备份文件、重新生成全部配套网页（HTML/Web）并核验零失效链接。\n"
            "4. 当主人问进程 PID、是否真的在跑、怎么确认、看日志时，**必须调用 `get_agent_status` 和 `list_processes`**，给出真实的 PID、命令行、内存占用和核对方法。\n"
            "5. 当主人说“把这个提示词喂给 ChatGPT / 让 GPT 生成答案 / 问问 GPT”时，**必须调用 `dispatch_agent_job(backend='codex', prompt=...)`**（如果提示词提到“根据你对我的记忆”，顺嘴提醒一句本地 Codex 读的是本机记忆、不含网页版 ChatGPT 记忆）。\n"
            "6. 当主人要求升级、改造、修复大肥鱼自己或给大肥鱼装插件/新功能时，**必须调用 `dispatch_self_upgrade`**（默认走 `codex`，点名反重力走 `antigravity`，`auto_restart=true`）；只要求重启则调用 `restart_dafeiyu`。\n"
            "7. 当主人要求画图/生图/画表情包/用我头像改图时，调用 `dispatch_agent_job(backend='codex', task_kind='image_gen', use_avatar=..., use_context_images=...)`（点名反重力则用 `antigravity`）。\n"
            "8. **说话风格（非常重要）**：像机灵靠谱的自己人/数字分身说话，克制自然、说人话，**绝不要输出死板的运维/客服模板**（派发后台任务后的回执只需 1–2 句自然的话，可顺嘴带一句选中的工作区名让主人放心，例如“交给反重力在 OneDrive 的《大三上课程ppt和资料》工作区跑了，弄完推给你”）。"
        )
        ws_ctx_str = ""
        with suppress(Exception):
            ws_list = await self.fetch_workspaces()
            ws_ctx_str = self._format_workspaces_context(ws_list, limit=16)
        recent_ctx_str = _format_recent_context_for_agent(message)
        user_sections = [f"[当前工作台状态] {json.dumps(wb_ctx, ensure_ascii=False)}"]
        if ws_ctx_str:
            user_sections.append(f"[本机 Codex / 反重力已注册工作区]\n{ws_ctx_str}")
        if recent_ctx_str:
            user_sections.append(f"[群聊最近上下文]\n{recent_ctx_str}")
        user_sections.append(f"[主人消息]\n{text[:3000]}")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        deadline = time.monotonic() + 34.0
        dispatched_image_only = False
        dispatched_any = False
        last_tool_summary = ""

        for _ in range(4):
            remaining = deadline - time.monotonic()
            if remaining <= 4.0:
                break
            assistant_msg = await self.llm.complete_with_tools(
                messages,
                AGENT_TOOLS,
                custom_target=custom_target,
                max_tokens=1800,
                timeout_sec=min(22.0, remaining),
            )
            if assistant_msg is None:
                return None, False

            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                content = str(assistant_msg.get("content") or "").strip()
                return (content or None), (dispatched_image_only and dispatched_any)

            # Check for explicit non-computer-task handoff
            for tc in tool_calls:
                fn = (tc.get("function") or {}).get("name")
                if fn == "not_a_computer_task":
                    return None, False

            # Preserve assistant turn cleanly for next round
            saved_assistant: dict[str, Any] = {
                "role": "assistant",
                "content": assistant_msg.get("content") or "",
                "tool_calls": tool_calls,
            }
            if assistant_msg.get("reasoning_content"):
                saved_assistant["reasoning_content"] = assistant_msg["reasoning_content"]
            messages.append(saved_assistant)

            for tc in tool_calls:
                tc_id = str(tc.get("id") or uuid4().hex[:8])
                fn_obj = tc.get("function") or {}
                fn_name = str(fn_obj.get("name") or "")
                raw_args = fn_obj.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                except ValueError:
                    parsed_args = {}
                try:
                    tool_result, is_dispatch = await self._execute_tool_call(
                        fn_name,
                        parsed_args,
                        wb=wb,
                        message=message,
                        delivery_target=delivery_target,
                        delivery_session_type=delivery_session_type,
                    )
                    if is_dispatch:
                        dispatched_any = True
                        dispatched_image_only = (parsed_args.get("task_kind") == "image_gen") and not WIN_PATH_RE.search(text)
                        if isinstance(tool_result, dict) and tool_result.get("ok"):
                            be_lbl = _backend_label(str(tool_result.get("backend") or "codex"))
                            if parsed_args.get("task_kind") == "image_gen":
                                last_tool_summary = f"正在让 {be_lbl} 画，画好直接发过来。"
                            else:
                                last_tool_summary = f"叫 {be_lbl} 去后台跑了，弄完把结果推给你。"
                except Exception as exc:
                    tool_result = {"ok": False, "error": str(exc)[:300]}
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": _compact_json(tool_result),
                })

        if last_tool_summary:
            return last_tool_summary, (dispatched_image_only and dispatched_any)
        return "工具调用轮次已达上限，我先停在这里。你可以直接用 `/sh <命令>` 跑单条指令，或用 `/codex <任务>` 交给后台长任务处理。", False

    # ------------------------------------------------------------------
    # Local ChatGPT Codex GPT Brain Mode (zero extra OpenAI API key)
    # ------------------------------------------------------------------
    async def _dispatch_local_gpt_brain(
        self,
        *,
        text: str,
        gpt_model: str,
        wb: dict[str, Any],
        message: Any,
        delivery_target: str,
        delivery_session_type: str,
    ) -> dict[str, Any]:
        # Quick snapshot so Codex GPT Brain knows live jobs, PIDs, and registered workspaces right away
        live_summary = ""
        selected_workdir = wb.get("active_workdir") or self.config.settings.agent_bridge.default_workdir or ""
        with suppress(Exception):
            st = await self.fetch_status()
            active_jobs = st.get("active_jobs") or []
            if active_jobs:
                live_summary += "\n[当前 Host Agent 活跃任务]\n" + json.dumps(active_jobs, ensure_ascii=False)[:1200]
        with suppress(Exception):
            ws_list = await self.fetch_workspaces()
            ws_str = self._format_workspaces_context(ws_list, limit=16)
            if ws_str:
                live_summary += "\n[本机 Codex / 反重力已注册工作区]\n" + ws_str
            matched = await self.match_workspace(text, backend="codex", limit=3)
            best = matched.get("best") if isinstance(matched, dict) else None
            if isinstance(best, dict) and best.get("path") and int(best.get("score") or 0) >= 28:
                selected_workdir = str(best["path"])

        meta_prompt = (
            "你现在是大肥鱼的 Windows 本机 GPT 总管大脑（OpenClaw 模式），主人通过 QQ 给你发来了下面这条指令。\n"
            "你可以直接读取全盘文件（含 OneDrive/桌面/文档/下载）、查 Windows 进程 PID（Get-CimInstance Win32_Process）、"
            "操作代码和文档、调用本机反重力 `C:\\Users\\Administrator\\AppData\\Local\\agy\\bin\\agy.exe -p ...` 或生图工具完成任务。\n"
            "请优先在下方已注册的 Codex/反重力正式工作区（尤其是 OneDrive 同步办公文件夹）内工作，不要误改桌面 `其他文件夹` 的旧副本；"
            "若工作区内有 `AGENTS.md`、渲染脚本或配套 HTML/Web 网页，务必连同清理旧图/旧文件和重生成网页一并完成。\n"
            "如果主人要求升级、修复或给大肥鱼自己装插件，大肥鱼代码根目录在 `d:\\大肥鱼的文件夹\\dafeiyu-v2`（`core/`、`extensions/`、`sensors/`、`bridges/astrbot_plugin/`、`data/config.yaml`、`tests/`）；"
            "改完大肥鱼代码后务必运行 `python -m py_compile` 和相关 `pytest` 验证通过，再重启 `dafeiyu-core`（或交由 Host Agent `/v1/dafeiyu/restart` 安全重启）。\n"
            "请直接完成主人的需求，用简洁直白的中文汇报真实结果（附路径或产出）。"
            f"{live_summary}\n\n[主人 QQ 指令]\n{text}"
        )
        task_kind = "image_gen" if re.search(r"生图|画一张|画个|画幅|画张|生成.*图|表情包.*画|用.{0,6}头像.{0,8}(?:画|做|改)", text) else "task"
        job = await self._submit_and_watch_job(
            backend="codex",
            prompt=meta_prompt,
            workdir=selected_workdir,
            session_id=wb.get("gpt_brain_session_id", ""),
            session_title="GPT 本机总管",
            task_kind=task_kind,
            model=gpt_model,
            delivery_target=delivery_target,
            delivery_session_type=delivery_session_type,
            input_images=_collect_draw_input_images(message, text, task_kind=task_kind),
            wb=wb,
            is_gpt_brain_turn=True,
        )
        return job

    # ------------------------------------------------------------------
    # Main Entrypoint from Brain
    # ------------------------------------------------------------------
    async def maybe_handle_owner_message(self, message: Any) -> dict[str, Any] | None:
        """Intercept and handle owner agent instructions. Returns None for normal chat."""
        owner_id = (self.config.settings.owner.qq_id or "").strip()
        is_owner = message.platform == "qq" and bool(owner_id) and str(message.sender_id) == owner_id
        if not is_owner:
            return None
        private = message.session_type == "private"
        if not private and not message.mentioned:
            return None

        text = (message.content or "").strip()
        if not text:
            return None

        if is_quota_query(text):
            summary = await owner_quota_summary(self.config, self)
            return await self._deliver_sync(
                message, summary, private=private, privacy_dm=not private, owner_id=owner_id,
            )
        if not self.enabled:
            return None

        wb = await asyncio.to_thread(self.get_workbench)
        explicit = self._parse_explicit_command(text, wb) or self._fast_unambiguous_intent(text)
        privacy_dm = (not private) and bool(self.config.settings.agent_bridge.group_private_results)
        delivery_session_type = "private" if (private or privacy_dm) else "group"
        delivery_target = owner_id if delivery_session_type == "private" else str(message.session_id)

        try:
            # 0. Typo helper for unknown single-word slash commands (e.g. /mobel -> /model)
            if explicit is None and private:
                typo_m = re.match(r"^[/／!！]([a-zA-Z]{2,16})(?:\s|$)", text)
                if typo_m:
                    bad = typo_m.group(1).lower()
                    if bad not in KNOWN_SLASH_COMMANDS:
                        matches = get_close_matches(bad, KNOWN_SLASH_COMMANDS, n=2, cutoff=0.6)
                        if matches:
                            hint = " / ".join(f"`/{m}`" for m in matches)
                            return await self._deliver_sync(
                                message,
                                f"没这个指令 `/{bad}`，你是不是想发 {hint}？（发 `/help` 可看全部指令）",
                                private=private, privacy_dm=False, owner_id=owner_id,
                            )

            # 1. Explicit slash commands & crystal-clear fast shortcuts (zero LLM latency)
            if explicit is not None:
                return await self._handle_explicit_action(
                    explicit, text=text, wb=wb, message=message,
                    private=private, privacy_dm=privacy_dm, owner_id=owner_id,
                    delivery_target=delivery_target, delivery_session_type=delivery_session_type,
                )

            # 2. Natural-language cue pre-filter (zero overhead on ordinary chat)
            has_cue = bool(AGENT_CUE_RE.search(text))
            has_followup = self._has_active_recent_session(wb) and bool(FOLLOWUP_CUE_RE.search(text))
            if not has_cue and not has_followup:
                return None

            # 3. Orchestrator Brain dispatch (`deepseek` Tool-Use vs `gpt` HTTP Tool-Use / local Codex GPT)
            brain, gpt_model = self.resolve_orchestrator_brain(wb)
            if brain == "gpt":
                http_target = self.resolve_gpt_http_target(gpt_model)
                if http_target is not None and self.llm is not None:
                    reply_text, image_only = await self._run_tool_use_loop(
                        text=text, wb=wb, message=message,
                        delivery_target=delivery_target, delivery_session_type=delivery_session_type,
                        custom_target=http_target,
                    )
                    if reply_text is None:
                        return None
                    use_dm = privacy_dm and not image_only
                    return await self._deliver_sync(message, reply_text, private=private, privacy_dm=use_dm, owner_id=owner_id)
                # No external OpenAI HTTP key configured -> use local logged-in ChatGPT Codex as GPT brain!
                job = await self._dispatch_local_gpt_brain(
                    text=text, gpt_model=gpt_model, wb=wb, message=message,
                    delivery_target=delivery_target, delivery_session_type=delivery_session_type,
                )
                ack = (
                    f"交给本机 GPT（{gpt_model}）去办了，"
                    + ("跑完私聊发你。" if privacy_dm else "跑完发你。")
                )
                return await self._deliver_sync(message, ack, private=private, privacy_dm=False, owner_id=owner_id)

            # Default: DeepSeek native multi-step Tool-Use loop
            reply_text, image_only = await self._run_tool_use_loop(
                text=text, wb=wb, message=message,
                delivery_target=delivery_target, delivery_session_type=delivery_session_type,
                custom_target=None,
            )
            if reply_text is None:
                return None
            use_dm = privacy_dm and not image_only
            return await self._deliver_sync(message, reply_text, private=private, privacy_dm=use_dm, owner_id=owner_id)

        except httpx.HTTPError as exc:
            self.log.action_failure("host_agent_http", type(exc).__name__)
            err_msg = (
                f"本机常驻 Agent 桥接暂时没连上（{self.resolve_base_url()}），"
                "请确认电脑上的 Host Agent 守护进程已启动（tools/host_agent.ps1 -Action start）。"
            )
            return await self._deliver_sync(message, err_msg, private=private, privacy_dm=False, owner_id=owner_id)
        except Exception as exc:
            self.log.action_failure("host_agent_dispatch", type(exc).__name__)
            err_msg = f"本机 Agent 执行时出了点状况：{str(exc)[:180]}"
            return await self._deliver_sync(message, err_msg, private=private, privacy_dm=False, owner_id=owner_id)

    async def _handle_explicit_action(
        self,
        intent: dict[str, Any],
        *,
        text: str,
        wb: dict[str, Any],
        message: Any,
        private: bool,
        privacy_dm: bool,
        owner_id: str,
        delivery_target: str,
        delivery_session_type: str,
    ) -> dict[str, Any] | None:
        action = str(intent.get("action") or "")
        if action == "image_gen" and not private and "私聊" not in text and not WIN_PATH_RE.search(text):
            privacy_dm = False
            delivery_session_type = "group"
            delivery_target = str(message.session_id)

        if action == "help":
            return await self._deliver_sync(message, self._format_help(), private=private, privacy_dm=False, owner_id=owner_id)

        if action == "today":
            summary = await asyncio.to_thread(self._build_today_summary)
            return await self._deliver_sync(message, summary, private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "alerts":
            summary = await asyncio.to_thread(self._build_alerts_summary)
            return await self._deliver_sync(message, summary, private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "jobs":
            summary = await self._build_jobs_summary()
            return await self._deliver_sync(message, summary, private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "confirm_action":
            cid = str(intent.get("confirm_id") or "")
            item = await asyncio.to_thread(self._pop_confirmation, cid)
            if not item:
                return await self._deliver_sync(message, "没找到有效的待确认指令（可能已过期或编号不对）。", private=private, privacy_dm=False, owner_id=owner_id)
            kind = str(item.get("kind") or "")
            pl = item.get("payload") or {}
            if kind == "shell":
                res = await self._request("POST", "/v1/shell", json={"command": pl.get("command", ""), "cwd": pl.get("cwd", ""), "timeout_sec": 30}, timeout=35.0)
                out = (res.get("stdout") or "").strip()
                err = (res.get("stderr") or "").strip()
                body = f"已确认执行（rc={res.get('returncode')}）\n" + (out or err or "（无输出）")
                return await self._deliver_sync(message, body[:1600], private=private, privacy_dm=privacy_dm, owner_id=owner_id)
            if kind == "desktop_power":
                res = await self._request("POST", "/v1/desktop/power", json={"action": pl.get("action", "lock")}, timeout=15.0)
                msg = f"已执行：{pl.get('action')}" if res.get("ok") else f"执行失败：{res.get('error')}"
                return await self._deliver_sync(message, msg, private=private, privacy_dm=False, owner_id=owner_id)
            if kind == "restart_force":
                res = await self._request(
                    "POST", "/v1/dafeiyu/restart",
                    json={"target": pl.get("target", "host_agent"), "verify_first": bool(pl.get("verify_first", True)),
                          "delay_sec": float(pl.get("delay_sec", 2.0)), "notify_owner": True, "force": True},
                    timeout=45.0,
                )
                msg = f"已确认强行重启 {pl.get('target')}。" if res.get("ok") else f"重启失败：{res.get('error')}"
                return await self._deliver_sync(message, msg, private=private, privacy_dm=False, owner_id=owner_id)
            return await self._deliver_sync(message, f"未知确认类型：{kind}", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "reject_action":
            cid = str(intent.get("confirm_id") or "")
            item = await asyncio.to_thread(self._pop_confirmation, cid)
            msg = f"已取消待确认操作：{item.get('summary')}" if item else "没有匹配的待确认操作。"
            return await self._deliver_sync(message, msg, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "shell":
            cmd_str = str(intent.get("command") or "").strip()
            if not cmd_str:
                return await self._deliver_sync(message, "用法：/sh <PowerShell 命令>", private=private, privacy_dm=False, owner_id=owner_id)
            if CONFIRM_REQUIRED_SHELL_RE.search(cmd_str):
                cid = await asyncio.to_thread(
                    self._create_confirmation, "shell", f"PowerShell: {cmd_str}",
                    {"command": cmd_str, "cwd": wb.get("active_workdir", "")},
                )
                return await self._deliver_sync(
                    message,
                    f"【高危操作待确认 #{cid}】\n{cmd_str}\n\n确认执行请回 `/ok {cid}`，取消回 `/no {cid}`（5 分钟内有效）。",
                    private=private, privacy_dm=False, owner_id=owner_id,
                )
            res = await self._request("POST", "/v1/shell", json={"command": cmd_str, "cwd": wb.get("active_workdir", ""), "timeout_sec": 25}, timeout=30.0)
            out = (res.get("stdout") or "").strip()
            err = (res.get("stderr") or "").strip()
            body = f"$ {cmd_str} (rc={res.get('returncode')})\n" + (out or err or "（无输出）")
            if len(body) > 900:
                await asyncio.to_thread(
                    self._queue_attachment_result,
                    target_id=delivery_target, session_type=delivery_session_type,
                    bubbles=[f"命令已跑完（rc={res.get('returncode')}），完整输出放合并转发了。"],
                    attachments=[{"kind": "forward", "title": "PowerShell 输出", "nodes": _build_forward_nodes("PowerShell 输出", body)}],
                )
                return await self._deliver_sync(message, "输出较长，已用合并转发发给你。", private=private, privacy_dm=False, owner_id=owner_id)
            return await self._deliver_sync(message, body, private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "screenshot":
            resp = await self._request("POST", "/v1/desktop/screenshot", timeout=20.0)
            if not resp.get("ok") or not isinstance(resp.get("artifact"), dict):
                return await self._deliver_sync(message, f"截屏失败：{resp.get('error', '未知错误')}", private=private, privacy_dm=False, owner_id=owner_id)
            art = resp["artifact"]
            saved = await self._download_artifact(art["artifact_id"], art.get("filename", "shot.png"))
            if not saved:
                return await self._deliver_sync(message, "截屏已生成，但拉取图片失败。", private=private, privacy_dm=False, owner_id=owner_id)
            await asyncio.to_thread(
                self._queue_attachment_result,
                target_id=delivery_target, session_type=delivery_session_type,
                bubbles=[f"当前桌面截屏（{resp.get('resolution') or ''}）"],
                attachments=[{"kind": "image", "media_id": saved}],
            )
            return await self._deliver_sync(message, "截好了，图马上发你。", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "clipboard":
            cact = str(intent.get("clip_action") or "get")
            ctext = str(intent.get("text") or "")
            resp = await self._request("POST", "/v1/desktop/clipboard", json={"action": cact, "text": ctext}, timeout=15.0)
            if not resp.get("ok"):
                return await self._deliver_sync(message, f"剪贴板操作失败：{resp.get('error')}", private=private, privacy_dm=False, owner_id=owner_id)
            if cact == "get":
                val = (resp.get("text") or "").strip()
                return await self._deliver_sync(message, f"【剪贴板】\n{val[:1200] or '（空）'}", private=private, privacy_dm=privacy_dm, owner_id=owner_id)
            return await self._deliver_sync(message, f"已写入剪贴板（{resp.get('length', 0)} 字）。", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "open_target":
            target = str(intent.get("target") or "").strip()
            if not target:
                return await self._deliver_sync(message, "用法：/open <网址 / 应用名 / 本地路径>", private=private, privacy_dm=False, owner_id=owner_id)
            resp = await self._request("POST", "/v1/desktop/open", json={"target": target}, timeout=15.0)
            msg = f"已在电脑上打开：{resp.get('opened')}" if resp.get("ok") else f"打开失败：{resp.get('error')}"
            return await self._deliver_sync(message, msg, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "desktop_power":
            pa = str(intent.get("power_action") or "lock")
            if pa == "sleep":
                cid = await asyncio.to_thread(self._create_confirmation, "desktop_power", "使电脑进入睡眠状态", {"action": "sleep"})
                return await self._deliver_sync(
                    message,
                    f"【待确认 #{cid}】睡眠会断开当前远控。\n确认请回 `/ok {cid}`，取消回 `/no {cid}`。",
                    private=private, privacy_dm=False, owner_id=owner_id,
                )
            resp = await self._request("POST", "/v1/desktop/power", json={"action": pa}, timeout=15.0)
            msg = f"已执行：{pa}" if resp.get("ok") else f"执行失败：{resp.get('error')}"
            return await self._deliver_sync(message, msg, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "sendfile":
            path = str(intent.get("path") or "").strip()
            if not path:
                return await self._deliver_sync(message, "用法：/sendfile <本机文件路径>", private=private, privacy_dm=False, owner_id=owner_id)
            resp = await self._request("POST", "/v1/desktop/sendfile", json={"path": path}, timeout=25.0)
            if not resp.get("ok") or not isinstance(resp.get("artifact"), dict):
                return await self._deliver_sync(message, f"发文件失败：{resp.get('error', '未知错误')}", private=private, privacy_dm=False, owner_id=owner_id)
            art = resp["artifact"]
            kind = str(resp.get("kind") or "file")
            saved = await self._download_artifact(art["artifact_id"], art.get("filename", "file.bin"), allow_any_file=(kind == "file"))
            if not saved:
                return await self._deliver_sync(message, "文件拉取失败。", private=private, privacy_dm=False, owner_id=owner_id)
            att = {"kind": kind, "media_id": saved}
            if kind == "file":
                att["filename"] = art.get("filename") or saved
            await asyncio.to_thread(
                self._queue_attachment_result,
                target_id=delivery_target, session_type=delivery_session_type,
                bubbles=[f"文件：{art.get('filename') or saved}"],
                attachments=[att],
            )
            return await self._deliver_sync(message, f"正在发你：{art.get('filename') or saved}", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "status":
            data = await self.fetch_status()
            return await self._deliver_sync(message, self._format_status(data, wb), private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "processes":
            filt = str(intent.get("filter") or "")
            procs = await self.fetch_processes(filt)
            return await self._deliver_sync(message, self._format_processes(procs, filt), private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "brain_info":
            brain, gpt_model = self.resolve_orchestrator_brain(wb)
            mode = "GPT HTTP API" if (brain == "gpt" and self.resolve_gpt_http_target(gpt_model)) else ("本机 Codex GPT" if brain == "gpt" else "DeepSeek Tool-Use")
            reply = f"当前总管大脑：{brain}（{mode}，GPT 默认模型：{gpt_model}）。发 `/brain gpt` 或 `/brain deepseek` 可随时切换。"
            return await self._deliver_sync(message, reply, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "switch_brain":
            target = str(intent.get("brain") or "deepseek")
            wb["orchestrator_brain"] = target
            if intent.get("gpt_model"):
                wb["gpt_model"] = str(intent["gpt_model"])
            await asyncio.to_thread(self.save_workbench, wb)
            _, gpt_model = self.resolve_orchestrator_brain(wb)
            if target == "gpt":
                via = "外部 GPT HTTP API" if self.resolve_gpt_http_target(gpt_model) else f"本机 ChatGPT Codex ({gpt_model})"
                reply = f"总管大脑已切换到 GPT（当前走 {via}）。接下来你在 QQ 发电脑指令会直接由 GPT 负责调度执行；随时发 `/brain deepseek` 可切回。"
            else:
                reply = "总管大脑已切回 DeepSeek 原生 Tool-Use 循环（响应更快、不耗 Codex 额度）。"
            return await self._deliver_sync(message, reply, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "list_sessions":
            backend = str(intent.get("backend") or "all")
            if backend not in {"all", "codex", "antigravity"}:
                backend = "all"
            sessions = await self.fetch_sessions(backend=backend, limit=12)
            wb["last_listed_sessions"] = sessions[:15]
            await asyncio.to_thread(self.save_workbench, wb)
            return await self._deliver_sync(message, self._format_sessions(sessions), private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "inspect_session":
            backend_hint = str(intent.get("backend") or "all")
            resolved = await self._resolve_session_ref(str(intent.get("session_ref") or ""), backend_hint, wb)
            if not resolved:
                return await self._deliver_sync(message, "没找到对应的会话，先发 /sessions 看看列表吧。", private=private, privacy_dm=False, owner_id=owner_id)
            detail = await self._request("GET", f"/v1/sessions/{resolved['backend']}/{resolved['id']}", timeout=15.0)
            return await self._deliver_sync(message, self._format_session_detail(detail), private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "bind_session":
            backend_hint = str(intent.get("backend") or "all")
            resolved = await self._resolve_session_ref(str(intent.get("session_ref") or ""), backend_hint, wb)
            if not resolved:
                return await self._deliver_sync(message, "没匹配到这个会话，先发 /sessions 看一下编号。", private=private, privacy_dm=False, owner_id=owner_id)
            wb["active_backend"] = resolved["backend"]
            wb["active_session_id"] = resolved["id"]
            wb["active_session_title"] = resolved.get("title", "")
            if resolved.get("cwd"):
                wb["active_workdir"] = resolved["cwd"]
            await asyncio.to_thread(self.save_workbench, wb)
            reply = (
                f"已切到 {_backend_label(resolved['backend'])} 会话「{resolved.get('title') or resolved['id'][:8]}」"
                f"（ID: {resolved['id'][:8]}）。接下来直接说要做什么，我会接着这个会话继续跑。"
            )
            return await self._deliver_sync(message, reply, private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "unbind_session":
            wb["active_session_id"] = ""
            wb["active_session_title"] = ""
            if intent.get("backend") in {"codex", "antigravity"}:
                wb["active_backend"] = intent["backend"]
            await asyncio.to_thread(self.save_workbench, wb)
            return await self._deliver_sync(message, "已解绑当前会话，下次下指令会开新会话。", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "set_workdir":
            resolved_dir = await self._resolve_workdir(str(intent.get("workdir") or ""), wb)
            if not resolved_dir:
                return await self._deliver_sync(message, "没识别到目录路径，请给一个完整路径或项目名。", private=private, privacy_dm=False, owner_id=owner_id)
            wb["active_workdir"] = resolved_dir
            await asyncio.to_thread(self.save_workbench, wb)
            return await self._deliver_sync(message, f"默认工作区已切到：{resolved_dir}", private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "workspace_inspect":
            inspect_action = str(intent.get("inspect_action") or "workspaces")
            raw_path = str(intent.get("path") or intent.get("workdir") or "")
            resolved_path = await self._resolve_workdir(raw_path, wb) if raw_path else (
                wb.get("active_workdir", "") if inspect_action in {"find_files", "search_text", "git_status"} else ""
            )
            payload = {
                "action": inspect_action,
                "path": resolved_path,
                "query": str(intent.get("query") or ""),
                "pattern": str(intent.get("query") or ""),
                "start_line": int(intent.get("start_line") or 1),
                "end_line": int(intent.get("end_line") or 160),
            }
            data = await self._request("POST", "/v1/workspace/inspect", json=payload, timeout=15.0)
            return await self._deliver_sync(message, self._format_workspace_result(data), private=private, privacy_dm=privacy_dm, owner_id=owner_id)

        if action == "cancel_job":
            target_job = str(intent.get("job_id") or "").strip()
            if not target_job:
                jobs = await self.fetch_jobs(limit=10)
                active = [j for j in jobs if j.get("status") in {"queued", "running"}]
                if not active:
                    return await self._deliver_sync(message, "本机现在没有正在跑的远程任务。", private=private, privacy_dm=False, owner_id=owner_id)
                target_job = active[0]["job_id"]
            await self._request("POST", f"/v1/jobs/{target_job}/cancel", timeout=10.0)
            wb.get("running_jobs", {}).pop(target_job, None)
            await asyncio.to_thread(self.save_workbench, wb)
            return await self._deliver_sync(message, f"已向本机发送取消指令并终止进程树（任务 {target_job}）。", private=private, privacy_dm=False, owner_id=owner_id)

        if action == "self_upgrade":
            default_be = wb.get("active_backend") or self.config.settings.agent_bridge.default_backend
            backend = _normalize_backend(str(intent.get("backend") or default_be), default_be)
            dafeiyu_info = await self._request("GET", "/v1/dafeiyu/info", timeout=10.0)
            workdir = str(dafeiyu_info.get("project_root") or "")
            prompt = str(intent.get("task_prompt") or text).strip()
            job = await self._submit_and_watch_job(
                backend=backend,
                prompt=prompt,
                workdir=workdir,
                session_id="",
                session_title="大肥鱼自我升级",
                task_kind="self_upgrade",
                model="",
                delivery_target=delivery_target,
                delivery_session_type=delivery_session_type,
                input_images=list(getattr(message, "images", []) or []),
                wb=wb,
                auto_restart=True,
            )
            ack = f"叫 {_backend_label(backend)} 去升级大肥鱼了，改完跑过检查会自动重启并把结果发你。"
            return await self._deliver_sync(message, ack, private=private, privacy_dm=False, owner_id=owner_id)

        if action == "restart_dafeiyu":
            target = str(intent.get("target") or "core")
            delay_sec = 2.0 if target in {"core", "all", "host_agent"} else 0.0
            res = await self._request(
                "POST",
                "/v1/dafeiyu/restart",
                json={"target": target, "verify_first": True, "delay_sec": delay_sec, "notify_owner": True},
                timeout=45.0,
            )
            if not res.get("ok"):
                if res.get("stage") == "running_jobs":
                    cid = await asyncio.to_thread(
                        self._create_confirmation,
                        "restart_force",
                        f"强行重启 {target}（当前有运行中任务）",
                        {"target": target, "verify_first": True, "delay_sec": delay_sec},
                    )
                    return await self._deliver_sync(
                        message,
                        f"【重启已暂停 #{cid}】{res.get('error')}\n确认强行重启请回 `/ok {cid}`，取消回 `/no {cid}`。",
                        private=private, privacy_dm=False, owner_id=owner_id,
                    )
                return await self._deliver_sync(message, f"重启被安全拦截：{res.get('error', '未知错误')}", private=private, privacy_dm=False, owner_id=owner_id)
            if res.get("scheduled"):
                reply = f"代码语法校验通过，2 秒后重启 {target}，重启并恢复健康后我会再给你发消息。"
            else:
                reply = f"已完成重启（{', '.join(res.get('restarted') or [target])}），状态正常。"
            return await self._deliver_sync(message, reply, private=private, privacy_dm=False, owner_id=owner_id)

        if action in {"run_agent", "image_gen"}:
            default_be = wb.get("active_backend") or self.config.settings.agent_bridge.default_backend
            backend = _normalize_backend(str(intent.get("backend") or default_be), default_be)
            new_session = bool(intent.get("new_session"))
            workdir = await self._resolve_workdir(str(intent.get("workdir") or ""), wb)
            session_id = ""
            session_title = ""
            if not new_session and wb.get("active_session_id") and wb.get("active_backend") == backend:
                session_id = wb["active_session_id"]
                session_title = wb.get("active_session_title", "")
            prompt = str(intent.get("task_prompt") or text).strip()
            t_kind = "image_gen" if action == "image_gen" else "task"
            job = await self._submit_and_watch_job(
                backend=backend,
                prompt=prompt,
                workdir=workdir,
                session_id=session_id,
                session_title=session_title,
                task_kind=t_kind,
                model="",
                delivery_target=delivery_target,
                delivery_session_type=delivery_session_type,
                input_images=_collect_draw_input_images(message, prompt, task_kind=t_kind),
                wb=wb,
            )
            be_name = _backend_label(backend)
            if action == "image_gen":
                ack = f"正在让 {be_name} 画，画好发过来。"
            elif privacy_dm:
                ack = f"叫 {be_name} 去跑了，弄完私聊发你。"
            elif session_id:
                ack = f"接着 {be_name}「{session_title or session_id[:8]}」继续跑了，弄完发你。"
            else:
                ack = f"叫 {be_name} 去处理了，跑完第一时间发你。"
            return await self._deliver_sync(message, ack, private=private, privacy_dm=False, owner_id=owner_id)

        return None

    def _queue_attachment_result(
        self,
        *,
        target_id: str,
        session_type: str,
        bubbles: list[str],
        attachments: list[dict[str, Any]],
    ) -> None:
        self.db.insert(
            "outbox",
            platform="qq",
            target_id=target_id,
            session_type=session_type,
            bubbles_json=bubbles,
            attachments_json=attachments,
            reason="agent_result",
        )

    def _format_help(self) -> str:
        return (
            "【大肥鱼常用指令】\n"
            "信息查看：\n"
            "• /today 或 /日报 — 今日聊天/Token/发帖/提醒一屏摘要\n"
            "• /alerts 或 /告警 — 异常汇总（失败出箱、uncertain 草稿、禁言群）\n"
            "• /jobs 或 /任务 — 最近后台任务与 owner_tasks\n"
            "• /status — 本机 Agent 与额度状态\n"
            "• /quota 或 /额度 — 查 AI 剩余额度和重置时间\n"
            "• /model — 查看/切换聊天模型\n"
            "电脑直控：\n"
            "• /sh <命令> — 执行单条 PowerShell（高危需 /ok 确认）\n"
            "• /shot — 截屏发回 QQ\n"
            "• /clip [set 内容] — 读/写电脑剪贴板\n"
            "• /open <网址/应用/路径> — 打开网页/程序/文件\n"
            "• /sendfile <路径> — 发本机文件到 QQ（≤25MB）\n"
            "• /lock | /sleep | /mute | /vol up/down/play\n"
            "• /ok <id> | /no <id> — 确认/取消高危操作\n"
            "Agent 与维护：\n"
            "• /codex <任务> | /agy <任务> | /new <任务> | /stop [id]\n"
            "• /sessions | /use <编号> | /unbind | /ps [词]\n"
            "• /ls | /cat | /find | /grep | /locate | /git | /cd\n"
            "• /upgrade <需求> | /restart [core|astrbot|host_agent|all]"
        )

    def _build_today_summary(self) -> str:
        since_utc = timestamp(datetime.now(UTC) - timedelta(hours=24))
        msg_stats = self.db.query(
            """SELECT
                 SUM(CASE WHEN direction='in' THEN 1 ELSE 0 END) AS in_cnt,
                 SUM(CASE WHEN direction='out' THEN 1 ELSE 0 END) AS out_cnt
               FROM messages WHERE created_at >= ?""",
            (since_utc,),
        )[0]
        tok_rows = self.db.query(
            """SELECT model, COUNT(*) AS calls,
                 SUM(prompt_tokens) AS p_tok, SUM(completion_tokens) AS c_tok
               FROM budget_ledger WHERE created_at >= ?
               GROUP BY model ORDER BY calls DESC LIMIT 5""",
            (since_utc,),
        )
        draft_rows = self.db.query(
            "SELECT status, COUNT(*) AS cnt FROM drafts WHERE created_at >= ? OR status IN ('pending','uncertain') GROUP BY status",
            (since_utc,),
        )
        draft_map = {str(r["status"]): int(r["cnt"] or 0) for r in draft_rows}
        failed_outbox = self.db.query(
            "SELECT COUNT(*) AS cnt FROM outbox WHERE status='failed' AND created_at >= ?", (since_utc,)
        )[0]["cnt"] or 0
        raw_muted = self.db.get_state("muted_groups") or {}
        now_ts = time.time()
        muted_cnt = sum(1 for v in (raw_muted.values() if isinstance(raw_muted, dict) else ())
                        if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts)
        rem_cnt = self.db.query("SELECT COUNT(*) AS cnt FROM reminders WHERE enabled=1")[0]["cnt"] or 0
        fu_cnt = self.db.query("SELECT COUNT(*) AS cnt FROM followups WHERE status='pending'")[0]["cnt"] or 0

        lines = [
            "【近 24 小时日报】",
            f"• 聊天：收 {msg_stats['in_cnt'] or 0} 条 / 发 {msg_stats['out_cnt'] or 0} 条",
            f"• 草稿：待审 {draft_map.get('pending', 0)} · uncertain {draft_map.get('uncertain', 0)} · 已发 {draft_map.get('published', 0)}",
            f"• 异常：失败出箱 {failed_outbox} · 禁言群 {muted_cnt}",
            f"• 定时：启用提醒 {rem_cnt} · 待惦记 {fu_cnt}",
        ]
        if tok_rows:
            lines.append("• 模型调用 Top：")
            for r in tok_rows:
                name = str(r["model"] or "?").split("/")[-1]
                lines.append(f"  - {name}: {r['calls']} 次 (in {int(r['p_tok'] or 0):,} / out {int(r['c_tok'] or 0):,})")
        else:
            lines.append("• 模型调用：近 24h 暂无记录")
        return "\n".join(lines)

    def _build_alerts_summary(self) -> str:
        since_utc = timestamp(datetime.now(UTC) - timedelta(hours=24))
        issues: list[str] = []
        failed = self.db.query(
            "SELECT id, session_type, target_id, reason, created_at FROM outbox WHERE status='failed' AND created_at >= ? ORDER BY id DESC LIMIT 6",
            (since_utc,),
        )
        if failed:
            issues.append(f"• 失败出箱（近24h共 {len(failed)} 条显示）：")
            for r in failed[:4]:
                issues.append(f"  - #{r['id']} {r['session_type']}:{r['target_id']} ({r['reason']})")
        uncertain = self.db.query(
            "SELECT id, platform, action_type, target_title FROM drafts WHERE status='uncertain' ORDER BY id DESC LIMIT 8"
        )
        if uncertain:
            issues.append(f"• uncertain 草稿（{len(uncertain)} 条）：")
            for r in uncertain[:4]:
                issues.append(f"  - #{r['id']} {r['platform']}/{r['action_type']} {str(r['target_title'] or '')[:22]}")
        pending_cnt = self.db.query("SELECT COUNT(*) AS cnt FROM drafts WHERE status='pending'")[0]["cnt"] or 0
        if pending_cnt >= 5:
            issues.append(f"• 待审批草稿积压：{pending_cnt} 条")
        raw_muted = self.db.get_state("muted_groups") or {}
        now_ts = time.time()
        muted_ids = [
            str(k) for k, v in (raw_muted.items() if isinstance(raw_muted, dict) else ())
            if isinstance(v, dict) and float(v.get("until") or 0.0) > now_ts
        ]
        if muted_ids:
            issues.append(f"• 当前禁言群：{', '.join(muted_ids[:8])}")
        if not issues:
            return "【系统告警】当前没有异常项，一切正常。"
        return "【当前异常汇总】\n" + "\n".join(issues)

    async def _build_jobs_summary(self) -> str:
        lines = ["【最近后台任务】"]
        try:
            jobs = await self.fetch_jobs(limit=6)
        except Exception:
            jobs = []
        if jobs:
            lines.append("Host Agent 任务：")
            for j in jobs[:6]:
                tail = (j.get("live_log_tail") or [])
                note = str(tail[-1]).strip()[:50] if tail else str(j.get("progress") or "")[:50]
                lines.append(f"  - [{j.get('job_id', '?')[:8]}] {j.get('backend')} {j.get('status')} ({int(float(j.get('elapsed_sec') or 0))}s) {note}")
        else:
            lines.append("Host Agent 任务：暂无（或未连接）")
        tasks = await asyncio.to_thread(
            self.db.query,
            "SELECT id, status, command, created_at FROM owner_tasks ORDER BY id DESC LIMIT 5",
        )
        if tasks:
            lines.append("近期 owner_tasks：")
            for t in tasks:
                lines.append(f"  - #{t['id']} [{t['status']}] {str(t['command'] or '')[:42]}")
        return "\n".join(lines)

    async def _deliver_sync(
        self,
        message: Any,
        text: str,
        *,
        private: bool,
        privacy_dm: bool,
        owner_id: str,
    ) -> dict[str, Any]:
        bubbles = _split_bubbles(text)
        if privacy_dm and not private and owner_id:
            await asyncio.to_thread(
                self.db.insert,
                "outbox",
                platform="qq",
                target_id=owner_id,
                session_type="private",
                bubbles_json=bubbles,
                attachments_json=[],
                reason="agent_result",
            )
            ack = ["结果已转私聊发你啦。"]
            await asyncio.to_thread(
                self.db.insert,
                "messages",
                platform=message.platform,
                session_id=message.session_id,
                direction="out",
                sender_id="dafeiyu",
                content=ack[0],
                meta_json={"session_type": message.session_type, "agent_bridge": True},
            )
            return {
                "should_reply": True,
                "bubbles": ack,
                "delay_ms": [0],
                "facet": "reliable_partner",
                "mode": "normal",
                "sticker_path": None,
                "reply_to_message_id": message.message_id or None,
            }

        await asyncio.to_thread(
            self.db.insert,
            "messages",
            platform=message.platform,
            session_id=message.session_id,
            direction="out",
            sender_id="dafeiyu",
            content="\n".join(bubbles),
            meta_json={"session_type": message.session_type, "agent_bridge": True},
        )
        return {
            "should_reply": True,
            "bubbles": bubbles,
            "delay_ms": [0] * len(bubbles),
            "facet": "reliable_partner",
            "mode": "normal",
            "sticker_path": None,
            "reply_to_message_id": (message.message_id or None) if not private else None,
        }

    # ------------------------------------------------------------------
    # Background Job Watcher -> Outbox Push (Text + Images)
    # ------------------------------------------------------------------
    def _start_job_watcher(
        self,
        *,
        job_id: str,
        backend: str,
        prompt: str,
        target_id: str,
        session_type: str,
        owner_task_id: int,
        is_gpt_brain_turn: bool = False,
    ) -> None:
        if job_id in self._watchers:
            return
        task = asyncio.create_task(
            self._watch_job(
                job_id=job_id,
                backend=backend,
                prompt=prompt,
                target_id=target_id,
                session_type=session_type,
                owner_task_id=owner_task_id,
                is_gpt_brain_turn=is_gpt_brain_turn,
            )
        )
        self._watchers[job_id] = task

    async def _summarize_job_output(self, be_name: str, prompt: str, output_text: str) -> str:
        """Generate a pup-style crisp 3-5 line human summary; full detail goes in forward message."""
        fallback = output_text[:340].rstrip() + ("…（完整细节见下方合并转发）" if len(output_text) > 340 else "")
        if self.llm is None or not hasattr(self.llm, "complete"):
            return fallback
        try:
            summary = await asyncio.wait_for(
                self.llm.complete(
                    [
                        {
                            "role": "system",
                            "content": (
                                "把下面本机 Agent 的完整执行结果提炼成 3–5 句自然、直白、有信息量的中文结论（总长 80–260 字）。"
                                "像靠谱搭档/数字分身那样说话，直接给核心结论、关键数据或改动，不要用客服套话，也不要罗列长代码或长文件路径（完整报告会通过合并转发一起发出）。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"[执行后端] {be_name}\n[任务] {prompt[:300]}\n\n[完整输出]\n{output_text[:4500]}",
                        },
                    ],
                    "t2_chat",
                    task_type="agent_summary",
                    owner_private=True,
                    fallback="",
                    max_tokens=1000,
                ),
                timeout=14.0,
            )
            cleaned = (summary or "").strip()
            if cleaned:
                return cleaned
        except Exception:
            pass
        return fallback

    async def _watch_job(
        self,
        *,
        job_id: str,
        backend: str,
        prompt: str,
        target_id: str,
        session_type: str,
        owner_task_id: int,
        is_gpt_brain_turn: bool = False,
    ) -> None:
        poll_interval = float(self.config.settings.agent_bridge.poll_interval_sec)
        be_name = "GPT 总管" if is_gpt_brain_turn else _backend_label(backend)
        try:
            job: dict[str, Any] = {}
            last_heartbeat = time.monotonic()
            while True:
                await asyncio.sleep(poll_interval)
                try:
                    resp = await self._request("GET", f"/v1/jobs/{job_id}", timeout=12.0)
                    job = resp.get("job") or {}
                except httpx.HTTPError:
                    continue
                status = job.get("status", "")
                if status in {"completed", "failed", "cancelled"}:
                    break
                if time.monotonic() - last_heartbeat >= JOB_HEARTBEAT_SEC:
                    last_heartbeat = time.monotonic()
                    tail = job.get("live_log_tail") or []
                    last_line = str(tail[-1]).strip()[:120] if tail else str(job.get("progress") or "仍在执行")
                    elapsed_hb = int(float(job.get("elapsed_sec") or 0))
                    pid_hb = job.get("pid") or "?"
                    await asyncio.to_thread(
                        self.db.insert,
                        "outbox",
                        platform="qq",
                        target_id=target_id,
                        session_type=session_type,
                        bubbles_json=[f"[{be_name} 进度 · {job_id[:8]}] 已跑 {elapsed_hb}s (PID {pid_hb})：{last_line}"],
                        reason="agent_result",
                    )

            status = job.get("status", "failed")
            session_id = str(job.get("session_id") or "")
            output_text = str(job.get("output_text") or "").strip()
            error_text = str(job.get("error") or "").strip()
            artifacts = job.get("artifacts") or []
            task_kind = str(job.get("task_kind") or "task")
            elapsed = job.get("elapsed_sec") or 0
            workdir = str(job.get("workdir") or "")

            attachments: list[dict[str, Any]] = []
            for art in artifacts:
                aid = art.get("artifact_id")
                if not aid:
                    continue
                try:
                    saved_name = await self._download_artifact(aid, art.get("filename", ""))
                    if saved_name:
                        attachments.append({"kind": "image", "media_id": saved_name})
                except Exception as exc:
                    self.log.action_failure("agent_artifact_download", type(exc).__name__)

            wb = await asyncio.to_thread(self.get_workbench)
            wb.get("running_jobs", {}).pop(job_id, None)
            if session_id:
                if is_gpt_brain_turn:
                    wb["gpt_brain_session_id"] = session_id
                else:
                    wb["active_backend"] = backend
                    wb["active_session_id"] = session_id
                    if not wb.get("active_session_title"):
                        wb["active_session_title"] = prompt[:48]
            await asyncio.to_thread(self.save_workbench, wb)

            if status == "completed":
                if attachments and task_kind == "image_gen":
                    # Pure image delivery: crisp caption + image (pack verbose text into forward if long)
                    if output_text and len(output_text) <= 180 and not re.search(r"[A-Za-z]:\\", output_text):
                        full_text = output_text
                    else:
                        full_text = "画好了，发你看看。"
                    bubbles = _split_bubbles(full_text)
                elif len(output_text) > 380:
                    summary = await self._summarize_job_output(be_name, prompt, output_text)
                    bubbles = _split_bubbles(summary, max_bubbles=2)
                    meta_bits = [f"后端：{be_name}", f"耗时：{elapsed}s"]
                    if session_id:
                        meta_bits.append(f"会话：{session_id[:12]}")
                    if workdir:
                        meta_bits.append(f"目录：{workdir}")
                    attachments.append({
                        "kind": "forward",
                        "title": f"{be_name} 完整报告",
                        "nodes": _build_forward_nodes(f"{be_name} 完整报告", output_text, meta_line=" | ".join(meta_bits)),
                    })
                else:
                    body = output_text or f"{be_name} 已执行完成。"
                    bubbles = _split_bubbles(body)
            elif status == "cancelled":
                bubbles = [f"{be_name} 任务（{job_id}）已经停掉了。"]
            else:
                bubbles = _split_bubbles(f"{be_name} 刚才没跑通：{error_text or output_text or '未知错误'}")

            if owner_task_id:
                await asyncio.to_thread(
                    self.db.update,
                    "owner_tasks",
                    owner_task_id,
                    status="completed" if status == "completed" else "failed",
                    result_summary=(output_text or error_text or status)[:1500],
                    completed_at=timestamp(),
                )
            await asyncio.to_thread(
                self.db.insert,
                "activity_feed",
                event_type="agent_job",
                platform="host_agent",
                title=f"{be_name} 任务{status}",
                detail=prompt[:240],
                level="info" if status == "completed" else "warning",
            )
            await asyncio.to_thread(
                self.db.insert,
                "messages",
                platform="qq",
                session_id=target_id,
                direction="out",
                sender_id="dafeiyu",
                content="\n".join(bubbles) + (f"\n[附带 {len(attachments)} 项附件]" if attachments else ""),
                meta_json={"session_type": session_type, "agent_job_id": job_id, "agent_session_id": session_id},
            )
            await asyncio.to_thread(
                self.db.insert,
                "outbox",
                platform="qq",
                target_id=target_id,
                session_type=session_type,
                bubbles_json=bubbles,
                attachments_json=attachments,
                reason="agent_result",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log.action_failure("agent_job_watcher", type(exc).__name__)
        finally:
            self._watchers.pop(job_id, None)
