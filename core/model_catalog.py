"""Chat model catalog, live quota/balance lookup, and `/model` selector."""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Config, read_account_file, resolve_timezone
from .db import Database, timestamp

CHAT_MODEL_STATE_KEY = "chat_model_override"
_QUOTA_CACHE_TTL_SEC = 45.0
_QUOTA_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_PROVIDER_HEALTH: dict[str, tuple[float, str]] = {}


def record_provider_status(provider_key: str, status: str) -> None:
    """Record a lightweight runtime status hint (e.g. '可用', '积分不足', '需充值') for a provider."""
    if not provider_key:
        return
    _PROVIDER_HEALTH[provider_key] = (time.monotonic(), status)


def provider_key_from_url(base_url: str) -> str:
    host = (urlsplit(base_url or "").hostname or "").lower()
    if "api.deepseek.com" in host:
        return "deepseek"
    if "intern-ai.org.cn" in host:
        return "intern_ai"
    if "di.whu.edu.cn" in host:
        return "whu_di"
    if "open-design.ai" in host:
        return "opendesign"
    if "opencode.ai" in host:
        return "opencode_go"
    return host or "custom"


@dataclass(frozen=True)
class ChatModelOption:
    id: str
    label: str
    provider: str
    provider_label: str
    transport: str  # "agy_host" | "openai_http" | "codex_host"
    model: str
    base_url: str = ""
    api_key: str = ""
    note: str = ""
    effort: str = "low"

    def to_public_dict(self, *, active: bool = False, quota: str = "") -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "provider": self.provider,
            "provider_label": self.provider_label,
            "transport": self.transport,
            "model": self.model,
            "base_url": self.base_url,
            "note": self.note,
            "effort": self.effort,
            "quota": quota,
            "active": active,
        }


def _resolve_secret(config: Config, env_name: str, *, dict_key: str = "") -> str:
    val = os.getenv(env_name, "").strip()
    if val:
        return val
    secrets = read_account_file(config.data_dir / "accounts" / "secrets.json")
    raw = secrets.get(env_name)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if dict_key:
        entry = secrets.get(dict_key)
        if isinstance(entry, dict):
            nested = entry.get("api_key")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
        elif isinstance(entry, str) and entry.strip():
            return entry.strip()
    return ""


def build_chat_model_catalog(config: Config, *, include_codex: bool | None = None) -> list[ChatModelOption]:
    """Build the ordered list of selectable chat models from configured APIs and local GPT/Codex."""
    snapshot = config.snapshot
    settings = snapshot.settings
    options: list[ChatModelOption] = []
    seen_ids: set[str] = set()

    def add(opt: ChatModelOption) -> None:
        if opt.id in seen_ids:
            return
        seen_ids.add(opt.id)
        options.append(opt)

    # 0. Google CLI (Antigravity agy) — only exposed for chat when explicitly enabled
    host_enabled = settings.agent_bridge.enabled if include_codex is None else include_codex
    if host_enabled and settings.agent_bridge.google_cli_first:
        add(ChatModelOption(
            id="agy:Gemini Hydrogen (Low)",
            label="Gemini Hydrogen (Low)（谷歌CLI）",
            provider="agy",
            provider_label="谷歌CLI",
            transport="agy_host",
            model="Gemini Hydrogen (Low)",
            note="首选免费额度",
            effort="low",
        ))
        add(ChatModelOption(
            id="agy:Gemini Helium (Low)",
            label="Gemini Helium (Low)（谷歌CLI）",
            provider="agy",
            provider_label="谷歌CLI",
            transport="agy_host",
            model="Gemini Helium (Low)",
            note="谷歌CLI轻量",
            effort="low",
        ))

    # 1. DeepSeek Official API
    ds_key = _resolve_secret(config, "DEEPSEEK_API_KEY", dict_key="deepseek")
    if ds_key:
        ds_base = "https://api.deepseek.com/v1"
        add(ChatModelOption(
            id="deepseek:deepseek-flash",
            label="DeepSeek-V4.1-Flash（deepseek-flash）",
            provider="deepseek",
            provider_label="官方",
            transport="openai_http",
            model="deepseek-flash",
            base_url=ds_base,
            api_key=ds_key,
        ))
        add(ChatModelOption(
            id="deepseek:deepseek-v4-pro",
            label="DeepSeek-V4-Pro（deepseek-v4-pro）",
            provider="deepseek",
            provider_label="官方",
            transport="openai_http",
            model="deepseek-v4-pro",
            base_url=ds_base,
            api_key=ds_key,
        ))

    # 2. Local ChatGPT / Codex GPT (via Windows Host Agent) - includes gpt-6.3-astra (轻度)
    if host_enabled:
        for cid, label, slug, note, effort in (
            ("codex:gpt-6.3-astra-low", "gpt-6.3-astra（轻度）", "gpt-6.3-astra", "轻度推理", "low"),
            ("codex:gpt-6-luna", "gpt-6-luna", "gpt-6-luna", "快聊", "low"),
            ("codex:gpt-6.2-sol", "gpt-6.2-sol", "gpt-6.2-sol", "主力", "low"),
            ("codex:gpt-6.2-astra", "gpt-6.2-astra", "gpt-6.2-astra", "强推理", "low"),
        ):
            add(ChatModelOption(
                id=cid,
                label=label,
                provider="codex",
                provider_label="GPT/Codex",
                transport="codex_host",
                model=slug,
                note=note,
                effort=effort,
            ))

    # 3. Intern-AI / 上海API
    intern_key = _resolve_secret(config, "INTERN_AI_DISCOVERY_API_KEY")
    if intern_key:
        intern_base = "https://discovery-api.intern-ai.org.cn/v1"
        for slug in (
            "deepseek-v4.1-flash-1214",
            "deepseek-v4.1-flash-1017",
            "kimi-k3.1-pro",
            "glm-5.3",
            "qwen3.8-27b",
        ):
            add(ChatModelOption(
                id=f"intern_ai:{slug}",
                label=slug,
                provider="intern_ai",
                provider_label="上海API",
                transport="openai_http",
                model=slug,
                base_url=intern_base,
                api_key=intern_key,
            ))

    # 4. WHU DI API (武大DI)
    whu_key = _resolve_secret(config, "WHU_DI_API_KEY")
    if whu_key:
        whu_base = "https://di.whu.edu.cn/api/v3"
        for slug in (
            "kimi-k3.1-pro-highspeed",
            "deepseek-v4.1-flash-1017",
            "deepseek-v4-pro-0813",
            "glm-5.3-flash",
        ):
            add(ChatModelOption(
                id=f"whu_di:{slug}",
                label=slug,
                provider="whu_di",
                provider_label="武大DI",
                transport="openai_http",
                model=slug,
                base_url=whu_base,
                api_key=whu_key,
            ))

    # 5. OpenDesign API
    od_key = snapshot.api_key.get_secret_value().strip()
    if od_key:
        od_base = settings.opendesign.base_url
        for slug in ("deepseek-v4.1-flash", "deepseek-v4.1-flash-1214", "glm-5.3-flash"):
            add(ChatModelOption(
                id=f"opendesign:{slug}",
                label=slug,
                provider="opendesign",
                provider_label="OpenDesign",
                transport="openai_http",
                model=slug,
                base_url=od_base,
                api_key=od_key,
            ))

    # 6. Any extra configured chat route providers not covered above
    for ep, secret in snapshot.route_providers.get("chat", ()):
        pkey = provider_key_from_url(ep.base_url)
        cid = f"{pkey}:{ep.model}"
        add(ChatModelOption(
            id=cid,
            label=ep.model,
            provider=pkey,
            provider_label=urlsplit(ep.base_url).hostname or pkey,
            transport="openai_http",
            model=ep.model,
            base_url=ep.base_url,
            api_key=secret.get_secret_value(),
        ))

    return options


def get_chat_model_override(db: Database) -> dict[str, Any] | None:
    raw = db.get_state(CHAT_MODEL_STATE_KEY)
    if isinstance(raw, dict) and isinstance(raw.get("id"), str) and raw["id"].strip():
        return raw
    return None


def resolve_active_chat_option(config: Config, db: Database) -> ChatModelOption | None:
    override = get_chat_model_override(db)
    if not override:
        return None
    target_id = str(override.get("id") or "").strip()
    if not target_id:
        return None
    for opt in build_chat_model_catalog(config):
        if opt.id == target_id:
            return opt
    return None


def default_chat_model_id(config: Config) -> str:
    snapshot = config.snapshot
    ab = snapshot.settings.agent_bridge
    if ab.enabled and ab.google_cli_first:
        return f"agy:{ab.google_cli_model}"
    endpoints = snapshot.route_providers.get("chat") or snapshot.text_providers or ()
    if endpoints:
        ep, _ = endpoints[0]
        return f"{provider_key_from_url(ep.base_url)}:{ep.model}"
    return f"opendesign:{snapshot.settings.opendesign.models['chat'].id}"


def default_chat_model_label(config: Config) -> str:
    default_id = default_chat_model_id(config)
    for opt in build_chat_model_catalog(config):
        if opt.id == default_id:
            return opt.label
    snapshot = config.snapshot
    endpoints = snapshot.route_providers.get("chat") or snapshot.text_providers or ()
    if endpoints:
        return endpoints[0][0].model
    return snapshot.settings.opendesign.models["chat"].id


def select_chat_model(config: Config, db: Database, selector: str) -> tuple[bool, ChatModelOption | None, str]:
    """Select a chat model by 1-based index, id, model name, or '默认'.

    Returns (ok, selected_option_or_none_for_default, message).
    """
    raw = (selector or "").strip()
    if not raw:
        return False, None, "缺少序号或模型名"
    if raw.lower() in {"默认", "default", "auto", "自动", "0", "reset", "恢复"}:
        db.set_state(CHAT_MODEL_STATE_KEY, None)
        label = default_chat_model_label(config)
        return True, None, f"已切回默认自动路由（首选：{label}）"

    catalog = build_chat_model_catalog(config)
    if not catalog:
        return False, None, "当前没有可用的聊天模型配置"

    chosen: ChatModelOption | None = None
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(catalog):
            chosen = catalog[idx - 1]
        else:
            return False, None, f"序号超出范围（1~{len(catalog)}），先发 /model 看一下列表"
    else:
        key_cf = raw.casefold()
        for opt in catalog:
            if opt.id.casefold() == key_cf or opt.model.casefold() == key_cf or opt.label.casefold() == key_cf:
                chosen = opt
                break
        if chosen is None:
            matches = [
                opt for opt in catalog
                if key_cf in opt.id.casefold() or key_cf in opt.model.casefold() or key_cf in opt.label.casefold()
            ]
            if matches:
                chosen = matches[0]

    if chosen is None:
        return False, None, f"没找到叫「{raw}」的模型，发 /model 看序号列表吧"

    db.set_state(CHAT_MODEL_STATE_KEY, {
        "id": chosen.id,
        "model": chosen.model,
        "provider": chosen.provider,
        "label": chosen.label,
        "updated_at": timestamp(),
    })
    return True, chosen, f"聊天模型已切换到：{chosen.label} [{chosen.provider_label}]"


_AI_NAME = r"(?<![a-z])ai(?![a-z])|模型|codex|gpt|反重力|antigravity|agy|gemini|claude|deepseek|深度求索"


def is_quota_query(text: str) -> bool:
    if re.fullmatch(r"[/／!！](?:quota|额度|用量)(?:\s+.*)?", text.strip(), re.I):
        return True
    s = re.sub(r"\s+", "", text).lower().strip("。！？!?，,~～")
    if not s or s[0] in "/／!！" or len(s) > 80:
        return False
    if re.fullmatch(r"(?:帮我|给我)?(?:查一下|查查|看看|查下)?(?:剩余)?额度(?:还剩多少|剩余多少|还有多少)?", s):
        return True
    if re.search(r"怎么查|如何查|哪里查|在哪|开发|写个|做个|实现|修复|修改|别查|不用查", s):
        return False
    if re.search(rf"(?:{_AI_NAME})(?:现在|今天|本周|这周)?(?:还剩多少|还能用多少|还有多少次|还剩几次)", s):
        return True
    return bool(
        re.search(rf"电脑|本机|{_AI_NAME}", s)
        and re.search(r"额度|用量|配额|余量|余额|quota", s)
        and re.search(r"多少|几成|百分之几|查|看看|看下|看一下|报一下|还有没|用完了?[吗没]|什么时候|多久|怎么样|"
                      r"(?:额度|用量|余额|配额|余量|quota)呢?$", s)
    )


def _quota_time(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.astimezone(resolve_timezone("Asia/Shanghai")) if dt.tzinfo else None
    except ValueError:
        return None


def _format_codex_quota(raw_quotas: dict[str, Any], *, detailed: bool = False) -> str:
    if not isinstance(raw_quotas, dict):
        return ""
    for key, entry in raw_quotas.items():
        if not str(key).lower().startswith("codex"):
            continue
        quota = entry.get("quota") if isinstance(entry, dict) and isinstance(entry.get("quota"), dict) else entry
        if not isinstance(quota, dict):
            continue
        windows = quota.get("windows") or []
        parts: list[str] = []
        for win in windows if isinstance(windows, list) else []:
            if not isinstance(win, dict):
                continue
            name = str(win.get("name") or "")
            used = win.get("used")
            if type(used) in (int, float) and 0 <= used <= 100:
                reset = _quota_time(win.get("resetsAt"))
                if reset and reset <= datetime.now(UTC):
                    continue
                short = "5h" if "5" in name else ("7d" if "7" in name else name)
                suffix = f"（{reset:%m-%d %H:%M} 重置）" if detailed and reset else ""
                parts.append(f"{short}剩{100 - used:.4g}%{suffix}")
        if parts:
            read_at = _quota_time(quota.get("readAt") or entry.get("at"))
            if detailed and read_at:
                return f"{read_at:%m-%d %H:%M} 快照，" + " / ".join(parts)
            return " / ".join(parts)
    return ""


async def _fetch_deepseek_balance(api_key: str, *, bypass_proxy: bool = True) -> str:
    if not api_key:
        return ""
    try:
        async with httpx.AsyncClient(trust_env=not bypass_proxy, timeout=4.0) as client:
            resp = await client.get(
                "https://api.deepseek.com/user/balance",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            infos = data.get("balance_infos") or []
            if infos and isinstance(infos[0], dict):
                bal = str(infos[0].get("total_balance") or "").strip()
                cur = str(infos[0].get("currency") or "CNY").upper()
                sym = "¥" if cur == "CNY" else ("$" if cur == "USD" else f"{cur} ")
                if bal:
                    return f"余额 {sym}{bal}"
    except Exception:
        pass
    return ""


async def _quota_sources(
    config: Config, agent_bridge: Any, *, fresh: bool = False,
) -> tuple[str, dict[str, Any] | None, bool]:
    ds_key = _resolve_secret(config, "DEEPSEEK_API_KEY", dict_key="deepseek")

    async def get_host_quotas() -> dict[str, Any] | None:
        if not getattr(agent_bridge, "enabled", False):
            return None
        try:
            data = await agent_bridge._request(
                "GET", "/v1/quotas", params={"fresh": True} if fresh else {}, timeout=13.0 if fresh else 3.5,
            )
            if isinstance(data, dict) and data.get("ok", True) and isinstance(data.get("quotas"), dict):
                return data["quotas"]
        except (httpx.HTTPError, ValueError, TimeoutError):
            pass
        return None

    balance, host = await asyncio.gather(
        _fetch_deepseek_balance(ds_key, bypass_proxy=config.settings.opendesign.bypass_proxy),
        get_host_quotas(),
    )
    return balance, host, bool(ds_key)


async def owner_quota_summary(config: Config, agent_bridge: Any) -> str:
    """Only display usage values, never account identifiers or menu health badges."""
    balance, host, has_deepseek = await _quota_sources(config, agent_bridge, fresh=True)
    lines = []
    if host is None:
        lines.append("未连上本机额度接口，暂时查不到 Codex 和反重力。")
    else:
        codex = _format_codex_quota(host, detailed=True)
        lines.append("Codex：" + (codex or "暂无有效额度快照"))
        agy = host.get("antigravity")
        rows = agy.get("usage") if isinstance(agy, dict) else None
        groups: dict[str, list[str]] = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            group = str(row.get("group") or "").removesuffix(" Models").removesuffix(" models")
            window = str(row.get("window") or "").removesuffix(" Limit Remaining")
            window = {"Weekly": "7d", "Five Hour": "5h"}.get(window, window)
            remaining = str(row.get("remaining") or "")
            if not group or not window or not re.fullmatch(r"(?:\d{1,2}(?:\.\d+)?|100(?:\.0+)?)%|disabled", remaining):
                continue
            reset = _quota_time(row.get("reset_at"))
            if reset and reset <= datetime.now(UTC):
                continue
            value = "未启用" if remaining == "disabled" else f"剩{remaining}"
            suffix = f"（{reset:%m-%d %H:%M} 重置）" if reset else ""
            groups.setdefault(group, []).append(f"{window}{value}{suffix}")
        for group, parts in groups.items():
            lines.append(f"反重力 {group}：" + " / ".join(parts))
        if not groups:
            lines.append("反重力：暂未获取到有效用量")
    if balance or has_deepseek:
        lines.append("DeepSeek：" + (balance or "余额查询失败"))
    return "\n".join(lines)


async def fetch_provider_quotas(
    config: Config,
    db: Database,
    *,
    agent_bridge: Any = None,
    force: bool = False,
) -> dict[str, str]:
    """Fetch concise human-readable quota/balance strings per provider key."""
    cache_key = str(config.data_dir)
    now = time.monotonic()
    cached = _QUOTA_CACHE.get(cache_key)
    if not force and cached and (now - cached[0]) < _QUOTA_CACHE_TTL_SEC:
        return dict(cached[1])

    quotas: dict[str, str] = {}
    ds_bal, host_quotas, _ = await _quota_sources(config, agent_bridge)
    host_quotas = host_quotas or {}

    if ds_bal:
        quotas["deepseek"] = ds_bal
    else:
        # Fallback to magpie snapshot if live balance call failed
        for k, entry in host_quotas.items():
            if str(k).lower().startswith("deepseek") and isinstance(entry, dict):
                q = entry.get("quota") if isinstance(entry.get("quota"), dict) else entry
                bal = q.get("balance") if isinstance(q, dict) else ""
                if bal:
                    quotas["deepseek"] = f"余额 {bal}"
                    break

    codex_q = _format_codex_quota(host_quotas)
    if codex_q:
        quotas["codex"] = codex_q
    elif agent_bridge is not None and getattr(agent_bridge, "enabled", False):
        quotas["codex"] = "本机订阅"

    agy_entry = host_quotas.get("antigravity")
    if isinstance(agy_entry, dict) and isinstance(agy_entry.get("usage"), list) and agy_entry["usage"]:
        first = agy_entry["usage"][0]
        if isinstance(first, dict) and first.get("remaining"):
            quotas["agy"] = f"周剩{first['remaining']}"
    elif agent_bridge is not None and getattr(agent_bridge, "enabled", False):
        agy_h = _PROVIDER_HEALTH.get("agy")
        quotas["agy"] = agy_h[1] if (agy_h and (now - agy_h[0]) < 1800) else "谷歌CLI"

    # OpenDesign remaining weekly credits from local ledger + runtime health
    try:
        usage = await asyncio.to_thread(
            db.get_budget_usage, tz=resolve_timezone(config.settings.life_loop.timezone),
        )
        week_limit = config.settings.budget.weekly_quota_credits
        week_used = float(usage.get("7d") or 0.0)
        rem = max(0.0, week_limit - week_used)
        od_text = f"周剩 {rem:,.0f}/{week_limit:,.0f}"
    except Exception:
        od_text = ""
    od_health = _PROVIDER_HEALTH.get("opendesign")
    if od_health and (now - od_health[0]) < 1800 and od_health[1] in {"需充值", "余额不足"}:
        quotas["opendesign"] = f"{od_health[1]}"
    elif od_text:
        quotas["opendesign"] = od_text

    # Runtime health badges for Intern-AI / WHU DI
    for pkey, default_tag in (("intern_ai", "可用"), ("whu_di", "已配Key")):
        h = _PROVIDER_HEALTH.get(pkey)
        if h and (now - h[0]) < 1800:
            quotas[pkey] = h[1]
        else:
            quotas[pkey] = default_tag

    _QUOTA_CACHE[cache_key] = (now, dict(quotas))
    return quotas


def format_model_menu(
    config: Config,
    db: Database,
    quotas: dict[str, str] | None = None,
) -> str:
    """Format the numbered `/model` reply matching the compact QQ style."""
    quotas = quotas or {}
    catalog = build_chat_model_catalog(config)
    override = get_chat_model_override(db)
    override_id = str(override.get("id") or "") if override else ""
    default_id = default_chat_model_id(config)
    active_id = override_id or default_id

    active_opt = next((o for o in catalog if o.id == active_id), None)
    if override_id and active_opt:
        header = f"现在用的：{active_opt.label}（{active_opt.provider_label}）"
    elif active_opt:
        header = f"现在用的：{active_opt.label}（默认路由）"
    else:
        header = f"现在用的：{default_chat_model_label(config)}（默认路由）"

    lines = [header]
    for idx, opt in enumerate(catalog, 1):
        q = quotas.get(opt.provider, "")
        meta = f"{opt.provider_label} · {q}" if q else opt.provider_label
        mark = "  ← 当前" if opt.id == active_id else ""
        lines.append(f"{idx}. {opt.label} [{meta}]{mark}")
    lines.append("发 /model 序号 换，/model 模型名 直切，/model 默认 恢复自动路由")
    return "\n".join(lines)
