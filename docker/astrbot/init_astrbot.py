"""Idempotently prepare ./data/astrbot config for NeroNet OneBot reverse-WS + Dafeiyu Core bridge plugin."""

import argparse
import json
import os
import subprocess
from pathlib import Path


def main(compose: bool = False) -> int:
    data_dir = Path("data" if compose else os.getenv("DAFEIYU_DATA_DIR", "data")).resolve()
    core_env = sidecar_env = os.environ
    if compose:
        services = json.loads(subprocess.check_output(["docker", "compose", "config", "--format", "json"]))["services"]
        core_env = services["dafeiyu-core"]["environment"]
        sidecar_env = services["neronet"]["environment"]
    auth_token = core_env.get("DAFEIYU_AUTH_TOKEN")
    core_config = data_dir / "config.yaml"
    if auth_token is None and core_config.is_file():
        import yaml

        settings = yaml.safe_load(core_config.read_text(encoding="utf-8-sig")) or {}
        auth_token = (settings.get("server") or {}).get("auth_token")

    astrbot_dir = data_dir / "astrbot"
    astrbot_cfg_dir = astrbot_dir / "config"
    astrbot_cfg_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "neronet").mkdir(parents=True, exist_ok=True)
    (data_dir / "neronet-qq-config").mkdir(parents=True, exist_ok=True)

    ws_token = sidecar_env.get("ONEBOT_WS_TOKEN", "dafeiyu_neronet_ws_token_2026")
    bot_qq = sidecar_env.get("DAFEIYU_BOT_QQ", "849697616")

    cmd_cfg_path = astrbot_dir / "cmd_config.json"
    if cmd_cfg_path.exists():
        cmd_cfg = json.loads(cmd_cfg_path.read_text(encoding="utf-8-sig"))
    else:
        cmd_cfg = {}

    platforms = cmd_cfg.get("platform")
    if not isinstance(platforms, list):
        platforms = []
    platforms = [p for p in platforms if not (isinstance(p, dict) and p.get("id") == "neronet")]
    platforms.append({
        "id": "neronet",
        "type": "aiocqhttp",
        "enable": True,
        "ws_reverse_host": "0.0.0.0",
        "ws_reverse_port": 16199,
        "ws_reverse_token": ws_token,
    })
    cmd_cfg["platform"] = platforms
    # Keep messages sent from another client of the QQ account so Core can archive them as its own replies.
    cmd_cfg.setdefault("platform_settings", {})["ignore_bot_self_message"] = False
    cmd_cfg.setdefault("dashboard", {})
    cmd_cfg["dashboard"]["host"] = "0.0.0.0"
    cmd_cfg["dashboard"]["port"] = 6185
    cmd_cfg_path.write_text(json.dumps(cmd_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    plugin_cfg_path = astrbot_cfg_dir / "astrbot_plugin_dafeiyu_core_config.json"
    plugin_cfg = json.loads(plugin_cfg_path.read_text(encoding="utf-8-sig")) if plugin_cfg_path.exists() else {}
    plugin_cfg.update({
        "core_url": "http://dafeiyu-core:8765",
        "auth_token": auth_token or "",
        "platform_id": "neronet",
        "bot_qq": bot_qq,
        "sticker_dir": "/app/data/stickers",
    })
    for key, value in {
        "private_debounce_sec": 2.5,
        "group_debounce_sec": 6.0,
        "min_global_interval_sec": plugin_cfg.get("min_global_send_interval_sec", 10.0),
        "jitter_max_sec": 4.0,
    }.items():
        plugin_cfg.setdefault(key, value)
    plugin_cfg_path.write_text(json.dumps(plugin_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Prepared AstrBot config at {cmd_cfg_path} and plugin config at {plugin_cfg_path}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", action="store_true", help="Use the resolved Docker Compose environment")
    raise SystemExit(main(compose=parser.parse_args().compose))
