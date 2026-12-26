"""Validated configuration and atomic persistence of YAML runtime settings."""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

Tier = Literal["t1_eco", "t2_chat", "t2_rich", "t3_vision", "t3_review"]
Route = Literal["sticker_vision", "chat", "vision", "background"]
ModelRoute = Route | Tier
LEGACY_ROUTES = {
    "t1_eco": "background", "t2_chat": "chat", "t2_rich": "chat",
    "t3_vision": "vision", "t3_review": "sticker_vision",
}


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True, allow_inf_nan=False)


class Server(SettingsModel):
    host: str
    port: int = Field(ge=1, le=65535)
    auth_token: SecretStr = SecretStr("")


class Owner(SettingsModel):
    qq_id: str = Field(default="", coerce_numbers_to_str=True)
    name: str


class Model(SettingsModel):
    id: str = Field(min_length=1)
    multiplier: float = Field(gt=0)


class ProviderFallback(SettingsModel):
    enabled: bool = False
    base_url: str
    api_key_env: str
    model: str


class OpenDesign(SettingsModel):
    base_url: str
    api_key_env: str = "OPENDESIGN_API_KEY"
    bypass_proxy: bool
    timeout_sec: float = Field(gt=0)
    models: dict[ModelRoute, Model]
    text_primary: ProviderFallback | None = None
    fallbacks: dict[str, ProviderFallback] = Field(default_factory=dict)
    route_providers: dict[Route, list[ProviderFallback]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_models(self):
        for tier, route in LEGACY_ROUTES.items():
            if tier in self.models:
                self.models.setdefault(route, self.models[tier])
        if not set(LEGACY_ROUTES.values()).issubset(self.models):
            raise ValueError("all four OpenDesign routes must be configured")
        for tier, route in LEGACY_ROUTES.items():
            self.models.setdefault(tier, self.models[route])
        return self


class Budget(SettingsModel):
    enforce_limits: bool = True
    weekly_quota_credits: float = Field(gt=0)
    weekly_soft_limit_credits: float = Field(ge=0)
    weekly_hard_limit_credits: float = Field(gt=0)
    daily_soft_limit_credits: float = Field(ge=0)
    daily_hard_limit_credits: float = Field(gt=0)
    credits_per_1k_weighted_tokens: float = Field(gt=0)

    @model_validator(mode="after")
    def check_limits(self):
        if (self.daily_soft_limit_credits > self.daily_hard_limit_credits
                or not self.weekly_soft_limit_credits <= self.weekly_hard_limit_credits <= self.weekly_quota_credits):
            raise ValueError("budget limits must be ordered")
        return self


class Greetings(SettingsModel):
    enabled: bool = False
    morning_window: tuple[time, time] = (time(7, 30), time(9))
    night_window: tuple[time, time] = (time(22, 30), time(23, 30))
    sample_friend_count: int = Field(default=3, ge=0)
    min_friend_affinity: float = Field(default=0.45, ge=0, le=1)


class LifeSettings(SettingsModel):
    enabled: bool
    tick_seconds: float = Field(gt=0)
    timezone: str
    wake_window: tuple[time, time]
    sleep_window: tuple[time, time]
    browse_interval_minutes: float = Field(gt=0)
    social_write_interval_hours: float = Field(default=0, ge=0)
    proactive_share_min_interval_minutes: float = Field(ge=0)
    proactive_friend_enabled: bool = False
    nightly_reflection_hour: int = Field(ge=0, le=23)
    backup_interval_hours: float = Field(gt=0)
    greetings: Greetings = Field(default_factory=Greetings)

    @model_validator(mode="after")
    def check_timezone(self):
        resolve_timezone(self.timezone)
        return self


class Chat(SettingsModel):
    group_require_at: bool = False
    group_base_reply_rate: float = Field(ge=0, le=1)
    always_reply_when_mentioned: bool
    group_unmentioned_max_bubbles_per_30m: int = Field(default=3, ge=0)
    group_unmentioned_cooldown_sec: int = Field(default=180, ge=0)
    group_context_window_minutes: int = Field(default=15, ge=1)
    group_context_max_messages: int = Field(default=8, ge=1)
    max_bubbles_group_unmentioned: int = Field(default=1, ge=1)
    max_bubbles_normal: int = Field(gt=0)
    max_context_messages: int = Field(gt=0)
    typing_delay_ms_per_char: int = Field(gt=0)
    typing_delay_min_ms: int = Field(ge=0)
    typing_delay_max_ms: int = Field(ge=0)
    min_bubble_gap_ms: int = Field(default=10000, ge=10000)
    max_bubble_gap_ms: int = Field(default=14000, ge=10000)
    use_llm_classifier: bool = False

    @model_validator(mode="after")
    def check_delays(self):
        if self.typing_delay_min_ms > self.typing_delay_max_ms:
            raise ValueError("typing delay limits must be ordered")
        if self.min_bubble_gap_ms > self.max_bubble_gap_ms:
            raise ValueError("bubble gap limits must be ordered")
        return self


class OutboundPacing(SettingsModel):
    min_global_interval_sec: float = Field(default=10.0, ge=10.0)
    jitter_max_sec: float = Field(default=4.0, ge=0)


class Platform(SettingsModel):
    mode: Literal["off", "read_only", "draft_only", "auto"]
    comment_cooldown_minutes: float = Field(default=0, ge=0)
    post_cooldown_minutes: float = Field(default=0, ge=0)


    health_url: str = ""
    webui_url: str = ""
    bot_qq: str = ""


class SupervisorService(SettingsModel):
    enabled: bool = False
    cmd: list[str] = Field(default_factory=list)
    cwd: str = ""
    health_url: str = ""
    webui_url: str = ""
    bot_qq: str = ""


class Supervisor(SettingsModel):
    poll_interval_sec: float = Field(default=3, gt=0)
    max_backoff_sec: float = Field(default=30, gt=0)
    stable_reset_sec: float = Field(default=60, gt=0)
    normal_memory_limit_mb: int = Field(default=2048, gt=0)
    allow_login_memory_override: bool = True
    services: dict[str, SupervisorService] = Field(default_factory=dict)


class GitHubSearch(SettingsModel):
    enabled: bool = False
    api_url: str = "https://api.github.com"


class AgentBridgeSettings(SettingsModel):
    enabled: bool = True
    base_url: str = ""
    token: SecretStr = SecretStr("")
    default_backend: Literal["codex", "antigravity"] = "codex"
    orchestrator_brain: Literal["deepseek", "gpt"] = "deepseek"
    google_cli_first: bool = False
    google_cli_model: str = "Gemini Hydrogen (Low)"
    codex_fallback_model: str = "gpt-6.3-astra"
    codex_fallback_effort: Literal["low", "medium", "high"] = "low"
    gpt_base_url: str = ""
    gpt_api_key_env: str = "OPENAI_API_KEY"
    gpt_model: str = "gpt-6-luna"
    default_workdir: str = ""
    group_private_results: bool = True
    job_timeout_sec: int = Field(default=600, ge=30, le=3600)
    poll_interval_sec: float = Field(default=2.5, ge=0.2, le=30.0)


class Extensions(SettingsModel):
    model_config = ConfigDict(extra="ignore")
    github_search: GitHubSearch = Field(default_factory=GitHubSearch)


class Settings(SettingsModel):
    server: Server
    owner: Owner
    opendesign: OpenDesign
    budget: Budget
    outbound_pacing: OutboundPacing = Field(default_factory=OutboundPacing)
    life_loop: LifeSettings
    chat: Chat
    platforms: dict[str, Platform]
    extensions: Extensions = Field(default_factory=Extensions)
    agent_bridge: AgentBridgeSettings = Field(default_factory=AgentBridgeSettings)
    supervisor: Supervisor = Field(default_factory=Supervisor)


class SoulIdentity(SettingsModel):
    name: str = Field(min_length=1)
    aliases: list[str]
    archetype: str
    relationship_with_owner: dict[str, str]


class Facet(SettingsModel):
    style: str


class SpeechRules(SettingsModel):
    do: list[str]
    dont: list[str]


class Soul(SettingsModel):
    identity: SoulIdentity
    personality: dict[str, list[str]]
    facets: dict[str, Facet]
    speech_rules: SpeechRules

    @model_validator(mode="after")
    def check_facets(self):
        if not {"troll_banter", "sharp_weird", "genuine_comfort", "lazy_daily",
                "reliable_partner"}.issubset(self.facets):
            raise ValueError("all five soul facets must be configured")
        return self


def resolve_timezone(name: str):
    from datetime import timedelta, timezone
    from zoneinfo import ZoneInfoNotFoundError

    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        # Windows may lack IANA data. The default zone uses UTC+8 year-round.
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name)
        if name == "UTC":
            return timezone.utc
        raise ValueError(f"unavailable timezone: {name}") from exc


def _read_yaml(path: Path) -> dict:
    value = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a YAML mapping in {path.name}")
    return value


def read_account_file(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except ValueError:
        raise ValueError(f"invalid account file: {path.name}") from None
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {path.name}")
    return value


def _dotenv(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            continue
        value = value.strip()
        if value.startswith(("'", '"')):
            quote = value[0]
            end = re.search(r"(?<!\\)" + quote, value[1:])
            if end is None:
                raise ValueError(f"unterminated .env value for {key}")
            value = value[1:1 + end.start()]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
            if value.startswith("#"):
                value = ""
        values[key] = value
    return values


def _merge(base: dict, update: dict) -> dict:
    merged = base.copy()
    for key, value in update.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


@dataclass(frozen=True)
class ConfigSnapshot:
    data_dir: Path
    settings: Settings
    soul: Soul
    api_key: SecretStr
    text_providers: tuple[tuple[ProviderFallback, SecretStr], ...] = ()
    route_providers: dict[str, tuple[tuple[ProviderFallback, SecretStr], ...]] = field(default_factory=dict)


class Config:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or Path(__file__).resolve().parents[1]).resolve()
        self._lock = RLock()
        self.reload()

    @property
    def snapshot(self) -> ConfigSnapshot:
        return self._snapshot

    @property
    def data_dir(self) -> Path:
        return self._snapshot.data_dir

    @property
    def settings(self) -> Settings:
        return self._snapshot.settings

    @property
    def soul(self) -> Soul:
        return self._snapshot.soul

    @property
    def api_key(self) -> str:
        return self._snapshot.api_key.get_secret_value()

    def _build(self, data_dir: Path, raw: dict, env: dict[str, str]) -> ConfigSnapshot:
        overrides: dict[str, dict] = {}
        secrets = read_account_file(data_dir / "accounts" / "secrets.json")
        qq = secrets.get("qq")
        if isinstance(qq, dict) and qq.get("owner_qq"):
            overrides["owner"] = {"qq_id": qq["owner_qq"]}
        for key, section, field in (
            ("DAFEIYU_OWNER_QQ", "owner", "qq_id"),
            ("DAFEIYU_AUTH_TOKEN", "server", "auth_token"),
            ("OPENDESIGN_BYPASS_PROXY", "opendesign", "bypass_proxy"),
            ("DAFEIYU_HOST_AGENT_URL", "agent_bridge", "base_url"),
            ("DAFEIYU_HOST_AGENT_TOKEN", "agent_bridge", "token"),
            ("DAFEIYU_AGENT_BRAIN", "agent_bridge", "orchestrator_brain"),
            ("DAFEIYU_AGENT_GPT_BASE_URL", "agent_bridge", "gpt_base_url"),
            ("DAFEIYU_AGENT_GPT_MODEL", "agent_bridge", "gpt_model"),
        ):
            if key in env and (field != "bypass_proxy" or env[key].strip()):
                overrides.setdefault(section, {})[field] = env[key]
        try:
            settings = Settings.model_validate(_merge(raw, overrides))
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, error["loc"])) or "settings"
                               for error in exc.errors(include_input=False))
            raise ValueError(f"invalid runtime configuration: {fields}") from None
        soul = Soul.model_validate(_read_yaml(data_dir / "soul.yaml"))
        provider = secrets.get("opendesign")
        stored_key = provider.get("api_key") if isinstance(provider, dict) else provider
        stored_key = stored_key or secrets.get("OPENDESIGN_API_KEY")
        api_key = (env.get("OPENDESIGN_API_KEY", "").strip()
                   or env.get(settings.opendesign.api_key_env, "").strip()
                   or (stored_key.strip() if isinstance(stored_key, str) else ""))
        def _resolve_provider_key(endpoint: ProviderFallback) -> str:
            name = endpoint.api_key_env
            key = env.get(name, "").strip() or secrets.get(name, "")
            return key.strip() if isinstance(key, str) else ""

        text_providers = []
        primary = settings.opendesign.text_primary
        if primary and primary.enabled:
            for endpoint in (primary, *settings.opendesign.fallbacks.values()):
                if not endpoint.enabled:
                    continue
                if key := _resolve_provider_key(endpoint):
                    text_providers.append((endpoint, SecretStr(key)))
        route_providers: dict[str, tuple[tuple[ProviderFallback, SecretStr], ...]] = {}
        for route_name, chain in settings.opendesign.route_providers.items():
            resolved = []
            for endpoint in chain:
                if not endpoint.enabled:
                    continue
                if key := _resolve_provider_key(endpoint):
                    resolved.append((endpoint, SecretStr(key)))
            if resolved:
                route_providers[route_name] = tuple(resolved)
        return ConfigSnapshot(data_dir, settings, soul, SecretStr(api_key), tuple(text_providers), route_providers)

    def reload(self) -> ConfigSnapshot:
        with self._lock:
            env = {**_dotenv(self.root / ".env"), **os.environ}
            data_dir = (self.root / (env.get("DAFEIYU_DATA_DIR") or "data")).resolve()
            self._snapshot = self._build(data_dir, _read_yaml(data_dir / "config.yaml"), env)
            return self._snapshot

    def save_config(self, updates: dict) -> ConfigSnapshot:
        """Merge a partial update into the YAML and keep environment precedence."""
        with self._lock:
            env = {**_dotenv(self.root / ".env"), **os.environ}
            data_dir = (self.root / (env.get("DAFEIYU_DATA_DIR") or "data")).resolve()
            path = data_dir / "config.yaml"
            raw = _merge(_read_yaml(path), updates)
            candidate = self._build(path.parent, raw, env)
            # Validate the persisted values independently of current environment overrides.
            self._build(path.parent, raw, {})
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
                temporary = Path(file.name)
                try:
                    yaml.safe_dump(raw, file, allow_unicode=True, sort_keys=False)
                    file.flush()
                    os.fsync(file.fileno())
                    file.close()
                    temporary.replace(path)
                finally:
                    file.close()
                    temporary.unlink(missing_ok=True)
            self._snapshot = candidate
            return candidate
