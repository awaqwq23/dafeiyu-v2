"""OpenDesign chat completions and credit accounting."""

import asyncio
import json
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Config, LEGACY_ROUTES, Model, ModelRoute, resolve_timezone
from .db import Database
from .logging_setup import EventLogger
from .model_catalog import provider_key_from_url, record_provider_status, resolve_active_chat_option

PROVIDER_REJECTION = re.compile(
    r"request was rejected|considered high risk|content[_ ]filter|content policy|"
    r"I can(?:no|')t (?:assist|help) with|as an AI language model",
    re.I,
)
_HOST_COOLDOWNS: dict[str, float] = {}
_HTTP_402_COOLDOWNS: dict[str, float] = {}
_HTTP_402_COOLDOWN_SEC: float = 21600.0


def _needs_reasoning_headroom(model_id: str) -> bool:
    lowered = (model_id or "").lower()
    return any(token in lowered for token in ("pro", "reasoner", "kimi-k3", "glm-5"))


def _estimate_custom_multiplier(host: str, model_id: str) -> float:
    low = (model_id or "").lower()
    if "pro" in low:
        return 1.0
    if "kimi" in low:
        return 1.2
    if "qwen" in low or "glm" in low:
        return 0.4
    if "flash" in low or "eco" in low:
        return 0.5
    return 0.6 if "api.deepseek.com" in (host or "").lower() else 0.5


def beijing_period(now: datetime) -> str:
    return next(label for end, label in (
        (6, "凌晨"), (9, "早上"), (11, "上午"), (13, "中午"), (18, "下午"), (24, "晚上"),
    ) if now.hour < end)


def correct_current_period(content: str, period: str, *, context: str = "", now: datetime | None = None) -> str:
    if re.search(r"明天|后天|昨天|前天|当地|那边|时区|时差|几点|地区|国家|国外|引用|原话|解释|[“”「」\"]", context):
        return content
    if period != "中午" and re.fullmatch(r"大中午的晚安(?:喵)?[！!。～~]*", content):
        return content.removeprefix("大中午的")
    if now is not None:
        # Render explicit current clock readings from the clock at response time.
        content = re.sub(
            r"(?<![\w“「])((?:现在|此刻|这会儿)(?:已经是|就是|已经|都|才|是)?(?:北京时间)?)\s*"
            r"(?:凌晨|早上|清晨|上午|中午|下午|傍晚|晚上|深夜)?\s*"
            r"(?:\d{1,2}\s*点(?:多|半|整|\s*\d{1,2}\s*分)?\s*[（(]\d{1,2}[:：]\d{2}[）)]|"
            r"\d{1,2}[:：]\d{2}|[零〇一二两三四五六七八九十\d]{1,3}\s*点"
            r"(?:[零〇一二三四五六七八九十\d]{1,3}分?|半|多|整)?)"
            r"(?=$|[了呀啊啦呢哦嘛吧喵，,。!！?？~～\s])",
            lambda m: f"{m[1]}{period} {now:%H:%M}", content)
    # Only explicit present-time assertions; plans such as “明天中午” stay intact.
    return re.sub(
        r"((?:现在|此刻|这会儿|眼下)(?:已经|正|都|才)?(?:是|到)?)(?:中午)",
        lambda match: match[1] + period, content,
    )


class BudgetGovernor:
    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db
        self.log = EventLogger(__name__)

    def get_budget_mode(self, now=None):
        settings = self.config.settings
        limits = settings.budget
        if not limits.enforce_limits:
            return "normal"
        usage = self.db.get_budget_usage(now=now, tz=resolve_timezone(settings.life_loop.timezone))
        today, week = usage["today"], usage["7d"]
        if today >= limits.daily_hard_limit_credits or week >= limits.weekly_hard_limit_credits:
            mode = "power_save"
        elif today >= limits.daily_soft_limit_credits or week >= limits.weekly_soft_limit_credits:
            mode = "throttle"
        else:
            mode = "normal"
        self.log.transition("budget", mode)
        return mode

    @property
    def allow_background(self) -> bool:
        return self.get_budget_mode() != "power_save"

    @property
    def allow_owner_chat(self) -> bool:
        return True

    def route(self, tier: ModelRoute | None = None, *, owner_private: bool = False,
              background: bool = False, route: ModelRoute | None = None,
              images: list[str] | None = None, is_owner_private: bool = False) -> ModelRoute | None:
        selected = route or tier or "background"
        if images and LEGACY_ROUTES.get(selected, selected) not in {"chat", "sticker_vision"}:
            selected = "vision"
        if not self.config.settings.budget.enforce_limits:
            return selected
        mode = self.get_budget_mode()
        if mode == "power_save":
            if not (owner_private or is_owner_private) or background:
                return None
            return "t1_eco" if selected in LEGACY_ROUTES else "background"
        if mode == "throttle" and background and selected in LEGACY_ROUTES and not images:
            return "t1_eco"
        return selected

    def record_usage(self, tier: ModelRoute, task_type: str, prompt_tokens: int,
                     completion_tokens: int, *, model: Model | None = None,
                     credits_per_1k: float | None = None) -> float:
        if type(prompt_tokens) is not int or type(completion_tokens) is not int:
            raise ValueError("token counts must be integers")
        if min(prompt_tokens, completion_tokens) < 0:
            raise ValueError("token counts must be nonnegative")
        settings = self.config.settings
        model = model or settings.opendesign.models[tier]
        if credits_per_1k is None:
            credits_per_1k = settings.budget.credits_per_1k_weighted_tokens
        credits = (prompt_tokens + completion_tokens) / 1000.0 * model.multiplier * credits_per_1k
        self.db.insert("budget_ledger", model=model.id, tier=tier, task_type=task_type,
                       prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                       multiplier=model.multiplier, credits_used=credits)
        return credits


class OpenDesignClient:
    def __init__(self, config: Config, budget: BudgetGovernor,
                 *, transport: httpx.AsyncBaseTransport | None = None,
                 agent_bridge: Any = None):
        self.config = config
        self.budget = budget
        self.agent_bridge = agent_bridge
        self.log = EventLogger(__name__)
        self._transport = transport
        self._clients: dict[bool, httpx.AsyncClient] = {}
        self._last_agy_usage: tuple[int, int] = (0, 0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def aclose(self) -> None:
        clients, self._clients = self._clients, {}
        for client in clients.values():
            await client.aclose()

    async def chat(self, messages: list[dict[str, Any]], *, route: ModelRoute = "background",
                   images: list[str] | None = None, is_owner_private: bool = False,
                   task_type: str = "chat", fallback: str = "", max_tokens: int = 1200) -> str:
        return await self.complete(messages, route, images=images, owner_private=is_owner_private,
                                   task_type=task_type, fallback=fallback, max_tokens=max_tokens)

    async def describe_sticker(self, image_url_or_data_uri: str) -> dict:
        raw = await self.chat([{"role": "user", "content": (
            "识别这张表情包，只返回 JSON 对象，包含 tags（字符串数组）、emotion 和 description（字符串）。"
        )}], route="sticker_vision", images=[image_url_or_data_uri], task_type="sticker_vision", max_tokens=800)
        try:
            result = json.loads(raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip())
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        tags = result.get("tags")
        return {
            "tags": [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
            **{key: result[key] if isinstance(result.get(key), str) else ""
               for key in ("emotion", "description")},
        }

    async def complete(self, messages: list[dict[str, Any]], tier: ModelRoute = "t2_chat", *,
                       task_type: str = "chat", owner_private: bool = False,
                       background: bool = False, fallback: str = "", max_tokens: int = 1200,
                       images: list[str] | None = None) -> str:
        tier = await asyncio.to_thread(self.budget.route, tier, owner_private=owner_private,
                                       background=background, images=images)
        if tier is None:
            return ""
        if images:
            messages = messages.copy()
            index = next((i for i in range(len(messages) - 1, -1, -1)
                          if messages[i]["role"] == "user"), len(messages))
            if index == len(messages):
                messages.append({"role": "user", "content": ""})
            user = messages[index]
            content = user.get("content")
            parts = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            messages[index] = {**user, "content": [
                *parts, *({"type": "image_url", "image_url": {"url": img}} for img in images),
            ]}
        snapshot = self.config.snapshot
        settings = snapshot.settings
        provider = settings.opendesign
        canonical_route = (
            "sticker_vision" if images and tier == "sticker_vision"
            else "vision" if images
            else LEGACY_ROUTES.get(tier, tier)
        )
        endpoints = snapshot.route_providers.get(canonical_route) or snapshot.text_providers or ()
        if not endpoints and not snapshot.api_key.get_secret_value():
            self.log.error_once("opendesign", "missing API key")
            return fallback
        model = provider.models[tier]
        base_max_tokens = max(max_tokens, 2048) if images else max_tokens
        now = datetime.now(resolve_timezone("Asia/Shanghai"))
        weekday = "一二三四五六日"[now.weekday()]
        period = beijing_period(now)
        clock = (f"当前北京时间（UTC+8）{now:%Y-%m-%d %H:%M:%S}，星期{weekday}。当前时段：{period}。"
                 "这是此刻唯一的时钟。历史回复、截图和引用中的时间不能用来推断现在。")
        if messages and messages[0]["role"] == "system" and isinstance(messages[0]["content"], str):
            messages = [{**messages[0], "content": messages[0]["content"] + "\n" + clock}, *messages[1:]]
        else:
            messages = [{"role": "system", "content": clock}, *messages]
        trust_env = not provider.bypass_proxy
        if trust_env not in self._clients:
            self._clients[trust_env] = httpx.AsyncClient(
                trust_env=trust_env, transport=self._transport,
            )
        targets = [(ep.base_url, ep.model, secret, True) for ep, secret in endpoints]
        if snapshot.api_key.get_secret_value() or not targets:
            targets.append((provider.base_url, model.id, snapshot.api_key, False))

        # Apply owner-selected `/model` override for interactive chat turns.
        override = None
        if task_type in {"chat", "chat_search"} and not background and not images:
            override = await asyncio.to_thread(resolve_active_chat_option, self.config, self.budget.db)
            if override is not None:
                if override.transport == "agy_host" and self.agent_bridge is not None and getattr(self.agent_bridge, "enabled", False):
                    agy_reply = await self._complete_via_agy_host(messages, override.model)
                    if agy_reply:
                        if not PROVIDER_REJECTION.search(agy_reply):
                            record_provider_status("agy", "可用")
                            in_tok, out_tok = self._last_agy_usage
                            await asyncio.to_thread(
                                self.budget.record_usage, tier, task_type,
                                in_tok, out_tok, model=Model(id=f"agy/{override.model}", multiplier=1),
                                credits_per_1k=0,
                            )
                            current = next((message.get("content", "") for message in reversed(messages)
                                            if message.get("role") == "user"), "")
                            context = current if isinstance(current, str) else ""
                            if task_type == "chat":
                                finished = datetime.now(resolve_timezone("Asia/Shanghai"))
                                return correct_current_period(
                                    agy_reply.strip(), beijing_period(finished), context=context, now=finished,
                                )
                            return agy_reply.strip()
                elif override.transport == "codex_host" and self.agent_bridge is not None and getattr(self.agent_bridge, "enabled", False):
                    codex_reply = await self._complete_via_codex_host(
                        messages, override.model, effort=getattr(override, "effort", "low") or "low",
                    )
                    if codex_reply:
                        if not PROVIDER_REJECTION.search(codex_reply):
                            record_provider_status("codex", "可用")
                            await asyncio.to_thread(
                                self.budget.record_usage, tier, task_type,
                                0, 0, model=Model(id=f"codex/{override.model}", multiplier=1),
                                credits_per_1k=0,
                            )
                            current = next((message.get("content", "") for message in reversed(messages)
                                            if message.get("role") == "user"), "")
                            context = current if isinstance(current, str) else ""
                            if task_type == "chat":
                                finished = datetime.now(resolve_timezone("Asia/Shanghai"))
                                return correct_current_period(
                                    codex_reply.strip(), beijing_period(finished), context=context, now=finished,
                                )
                            return codex_reply.strip()
                elif override.transport == "openai_http" and override.base_url and override.api_key:
                    from pydantic import SecretStr
                    is_od = override.provider == "opendesign"
                    pinned = (override.base_url, override.model, SecretStr(override.api_key), not is_od)
                    targets = [
                        pinned,
                        *[t for t in targets if (t[0].rstrip("/"), t[1]) != (pinned[0].rstrip("/"), pinned[1])],
                    ]

        # Default interactive chat priority: Google CLI (agy) > DeepSeek > gpt-6.3-astra (low) > others
        use_cli_priority = (
            override is None
            and task_type == "chat"
            and not background
            and not images
            and self.agent_bridge is not None
            and getattr(self.agent_bridge, "enabled", False)
            and settings.agent_bridge.google_cli_first
        )
        other_targets: list[Any] = []
        if use_cli_priority:
            agy_model = settings.agent_bridge.google_cli_model or "Gemini Hydrogen (Low)"
            agy_reply = await self._complete_via_agy_host(messages, agy_model, timeout_sec=28.0)
            if agy_reply and not PROVIDER_REJECTION.search(agy_reply):
                record_provider_status("agy", "可用")
                in_tok, out_tok = self._last_agy_usage
                await asyncio.to_thread(
                    self.budget.record_usage, tier, task_type,
                    in_tok, out_tok, model=Model(id=f"agy/{agy_model}", multiplier=1),
                    credits_per_1k=0,
                )
                current = next((message.get("content", "") for message in reversed(messages)
                                if message.get("role") == "user"), "")
                context = current if isinstance(current, str) else ""
                finished = datetime.now(resolve_timezone("Asia/Shanghai"))
                return correct_current_period(
                    agy_reply.strip(), beijing_period(finished), context=context, now=finished,
                )
            # Order strictly: DeepSeek -> gpt-6.3-astra (low) -> remaining fallbacks
            ds_targets = [t for t in targets if "deepseek" in (t[1] or "").lower() or "api.deepseek.com" in (t[0] or "").lower()]
            other_targets = [t for t in targets if t not in ds_targets]
            targets = ds_targets

        async def _try_http_target(index: int, target_tuple, total_count: int) -> str | None:
            base_url, model_id, secret, is_custom = target_tuple
            action = urlsplit(base_url).hostname if is_custom else "opendesign"
            pkey = provider_key_from_url(base_url)
            if _HTTP_402_COOLDOWNS.get(pkey, 0.0) > time.monotonic():
                return None
            timeout = provider.timeout_sec
            if is_custom:
                primary_limit = 30 if images else 28
                backup_timeout = max(12.0, 36.0 / max(1, total_count - 1))
                timeout = min(timeout, primary_limit if index == 0 and total_count > 1 else backup_timeout)
            effective_max_tokens = (
                max(base_max_tokens, 3072) if _needs_reasoning_headroom(model_id) else base_max_tokens
            )
            payload = None
            content = ""
            for attempt in range(2):
                try:
                    async with asyncio.timeout(timeout):
                        response = await self._clients[trust_env].post(
                            base_url.rstrip("/") + "/chat/completions",
                            headers={"Authorization": f"Bearer {secret.get_secret_value()}"},
                            json={"model": model_id, "messages": messages, "max_tokens": effective_max_tokens},
                            timeout=httpx.Timeout(timeout, connect=min(4, timeout)) if is_custom else timeout,
                        )
                    response.raise_for_status()
                    payload = response.json()
                    content = payload["choices"][0]["message"]["content"]
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("empty completion")
                    break
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code == 402:
                        record_provider_status(pkey, "积分不足" if pkey == "whu_di" else "需充值")
                        if _HTTP_402_COOLDOWN_SEC > 0:
                            _HTTP_402_COOLDOWNS[pkey] = time.monotonic() + _HTTP_402_COOLDOWN_SEC
                    if attempt == 0 and (status_code == 429 or status_code >= 500):
                        await asyncio.sleep(0.5)
                        continue
                    self.log.error_once(action, f"HTTP {status_code}")
                    payload = None
                    break
                except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
                    if attempt == 0 and isinstance(exc, (httpx.TransportError, ValueError)):
                        await asyncio.sleep(0.4)
                        continue
                    self.log.error_once(action, type(exc).__name__)
                    payload = None
                    break
            if payload is None:
                return None
            if PROVIDER_REJECTION.search(content):
                self.log.error_once(action, "provider rejection")
                return fallback
            self.log.recovered(action)
            record_provider_status(pkey, "可用")
            custom_mult = _estimate_custom_multiplier(action, model_id) if is_custom else model.multiplier
            used_model = Model(id=f"{action}/{model_id}", multiplier=custom_mult) if is_custom else model
            usage = payload.get("usage")
            if usage is None:
                self.log.error_once("opendesign_usage", "response omitted token usage")
            else:
                try:
                    await asyncio.to_thread(
                        self.budget.record_usage, tier, task_type,
                        usage["prompt_tokens"], usage["completion_tokens"], model=used_model,
                        credits_per_1k=settings.budget.credits_per_1k_weighted_tokens,
                    )
                except (KeyError, TypeError, ValueError):
                    self.log.error_once("opendesign_usage", "invalid token usage")
                else:
                    self.log.recovered("opendesign_usage")
            current = next((message.get("content", "") for message in reversed(messages)
                            if message.get("role") == "user"), "")
            if isinstance(current, list):
                current = " ".join(part.get("text", "") for part in current
                                   if isinstance(part, dict) and part.get("type") == "text")
            context = current if isinstance(current, str) else ""
            if task_type == "chat":
                finished = datetime.now(resolve_timezone("Asia/Shanghai"))
                return correct_current_period(content.strip(), beijing_period(finished), context=context, now=finished)
            return content.strip()

        for index, target_tuple in enumerate(targets):
            reply = await _try_http_target(index, target_tuple, len(targets) + len(other_targets))
            if reply is not None:
                return reply
        if use_cli_priority:
            fb_model = settings.agent_bridge.codex_fallback_model or "gpt-6.3-astra"
            fb_effort = settings.agent_bridge.codex_fallback_effort or "low"
            codex_reply = await self._complete_via_codex_host(
                messages, fb_model, effort=fb_effort, timeout_sec=35.0,
            )
            if codex_reply and not PROVIDER_REJECTION.search(codex_reply):
                record_provider_status("codex", "可用")
                await asyncio.to_thread(
                    self.budget.record_usage, tier, task_type,
                    0, 0, model=Model(id=f"codex/{fb_model}", multiplier=1),
                    credits_per_1k=0,
                )
                current = next((message.get("content", "") for message in reversed(messages)
                                if message.get("role") == "user"), "")
                context = current if isinstance(current, str) else ""
                finished = datetime.now(resolve_timezone("Asia/Shanghai"))
                return correct_current_period(
                    codex_reply.strip(), beijing_period(finished), context=context, now=finished,
                )
            for index, target_tuple in enumerate(other_targets):
                reply = await _try_http_target(index, target_tuple, len(targets) + len(other_targets))
                if reply is not None:
                    return reply
        return fallback

    async def _complete_via_agy_host(self, messages: list[dict[str, Any]], model_id: str,
                                     *, timeout_sec: float = 30.0) -> str:
        """Delegate a fast stateless chat turn to Google Antigravity CLI (agy) via Host Agent."""
        if self.agent_bridge is None:
            return ""
        now = time.monotonic()
        if _HOST_COOLDOWNS.get("agy_host", 0.0) > now:
            return ""
        try:
            res = await self.agent_bridge._request(
                "POST",
                "/v1/chat",
                json={"provider": "agy", "model": model_id, "messages": messages, "timeout_sec": int(timeout_sec)},
                timeout=timeout_sec + 5.0,
            )
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("content"), str) and res["content"].strip():
                _HOST_COOLDOWNS.pop("agy_host", None)
                usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
                try:
                    in_tok = max(0, int(usage.get("input_tokens") or 0))
                    out_tok = max(0, int(usage.get("output_tokens") or 0))
                except (TypeError, ValueError):
                    in_tok, out_tok = 0, 0
                self._last_agy_usage = (in_tok, out_tok)
                self.log.recovered("agy_host")
                return res["content"].strip()
            err = str((res or {}).get("error") or "failed")
            record_provider_status("agy", "限额/不可用" if any(k in err.lower() for k in ("quota", "limit", "429")) else "暂不可用")
            _HOST_COOLDOWNS["agy_host"] = now + 90.0
        except Exception as exc:
            _HOST_COOLDOWNS["agy_host"] = now + 60.0
            self.log.error_once("agy_host", type(exc).__name__)
        return ""

    async def _complete_via_codex_host(self, messages: list[dict[str, Any]], model_id: str,
                                       *, effort: str = "low", timeout_sec: float = 40.0) -> str:
        """Delegate a fast stateless chat turn to local Windows ChatGPT Codex via Host Agent."""
        if self.agent_bridge is None:
            return ""
        now = time.monotonic()
        if _HOST_COOLDOWNS.get("codex_host", 0.0) > now:
            return ""
        try:
            res = await self.agent_bridge._request(
                "POST",
                "/v1/chat",
                json={
                    "provider": "codex",
                    "model": model_id,
                    "effort": effort,
                    "messages": messages,
                    "timeout_sec": int(timeout_sec),
                },
                timeout=timeout_sec + 5.0,
            )
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("content"), str) and res["content"].strip():
                _HOST_COOLDOWNS.pop("codex_host", None)
                self.log.recovered("codex_host")
                return res["content"].strip()
            _HOST_COOLDOWNS["codex_host"] = now + 60.0
        except Exception as exc:
            _HOST_COOLDOWNS["codex_host"] = now + 60.0
            self.log.error_once("codex_host", type(exc).__name__)
        return ""

    async def complete_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        custom_target: tuple[str, str, str] | None = None,
        max_tokens: int = 2048,
        timeout_sec: float = 35.0,
    ) -> dict[str, Any] | None:
        """Execute one OpenAI-compatible function-calling turn and return the assistant message dict."""
        snapshot = self.config.snapshot
        provider = snapshot.settings.opendesign
        trust_env = not provider.bypass_proxy
        if trust_env not in self._clients:
            self._clients[trust_env] = httpx.AsyncClient(
                trust_env=trust_env, transport=self._transport,
            )
        targets: list[tuple[str, str, str, bool]] = []
        if custom_target is not None:
            targets.append((custom_target[0], custom_target[1], custom_target[2], True))
        else:
            tool_endpoints = snapshot.route_providers.get("chat") or snapshot.text_providers
            for ep, secret in tool_endpoints:
                targets.append((ep.base_url, ep.model, secret.get_secret_value(), True))
            if snapshot.api_key.get_secret_value():
                targets.append((provider.base_url, provider.models["chat"].id, snapshot.api_key.get_secret_value(), False))

        for base_url, model_id, api_key, is_custom in targets:
            if not base_url or not api_key:
                continue
            action = urlsplit(base_url).hostname if is_custom else "opendesign"
            for attempt in range(2):
                try:
                    async with asyncio.timeout(timeout_sec):
                        response = await self._clients[trust_env].post(
                            base_url.rstrip("/") + "/chat/completions",
                            headers={"Authorization": f"Bearer {api_key}"},
                            json={
                                "model": model_id,
                                "messages": messages,
                                "tools": tools,
                                "tool_choice": "auto",
                                "max_tokens": max_tokens,
                            },
                            timeout=httpx.Timeout(timeout_sec, connect=min(5.0, timeout_sec)),
                        )
                    response.raise_for_status()
                    payload = response.json()
                    message = payload["choices"][0]["message"]
                    if not isinstance(message, dict):
                        raise ValueError("invalid assistant message")
                    has_tools = bool(message.get("tool_calls"))
                    content = message.get("content")
                    if not has_tools and (not isinstance(content, str) or not content.strip()):
                        raise ValueError("empty tool completion")
                    self.log.recovered(action)
                    return message
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if attempt == 0 and (status_code == 429 or status_code >= 500):
                        await asyncio.sleep(0.5)
                        continue
                    self.log.error_once(action, f"HTTP {status_code}")
                    break
                except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
                    if attempt == 0 and isinstance(exc, (httpx.TransportError, ValueError)):
                        await asyncio.sleep(0.4)
                        continue
                    self.log.error_once(action, type(exc).__name__)
                    break
        return None
