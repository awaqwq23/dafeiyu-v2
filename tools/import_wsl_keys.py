"""Copy provider credentials and legacy platform accounts from WSL without displaying secret values."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import yaml


def mask_secret(secret):
    return "..." + secret[-4:] if len(secret) >= 8 else "..."


def _atomic_write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def write_secrets(target_data, keys, *, dry_run=False):
    path = Path(target_data) / "accounts" / "secrets.json"
    if dry_run:
        return path
    secrets = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(secrets, dict):
        raise ValueError("Invalid secrets file")
    for provider, key in keys.items():
        current = secrets.get(provider)
        secrets[provider] = {**(current if isinstance(current, dict) else {}), "api_key": key}
    return _atomic_write_json(path, secrets)


def write_cookies(target_data, cookies, *, dry_run=False):
    path = Path(target_data) / "accounts" / "cookies.json"
    if dry_run or not cookies:
        return path
    current = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(current, dict):
        current = {}
    for platform, header in cookies.items():
        existing = current.get(platform)
        current[platform] = {**(existing if isinstance(existing, dict) else {}), "cookie": header}
    return _atomic_write_json(path, current)


def update_owner_qq(target_data, owner_qq, *, dry_run=False):
    path = Path(target_data) / "config.yaml"
    if dry_run or not owner_qq or not path.exists():
        return False
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("owner", {})["qq_id"] = str(owner_qq).strip()
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return True


def _wsl_read_file(distro, remote_path):
    result = subprocess.run(
        ["wsl.exe", "--distribution", distro, "-u", "root", "--exec", "cat", "--", remote_path],
        capture_output=True, timeout=20, check=False,
    )
    if result.returncode:
        return ""
    return result.stdout.decode("utf-8-sig", errors="replace").strip()


def _read_key(distro, filename):
    for prefix in ("/opt/dafeiyu/private/", "/opt/dafeiyu/"):
        raw = _wsl_read_file(distro, prefix + filename)
        if raw and all(33 <= ord(char) <= 126 for char in raw):
            return raw
    return ""


def _read_wsl_accounts(distro):
    cookies = {}
    owner_qq = ""

    bili_raw = _wsl_read_file(distro, "/opt/dafeiyu/AstrBot/data/config/astrbot_plugin_bilibili_ai_bot_config.json")
    if bili_raw:
        try:
            bili = json.loads(bili_raw)
            parts = []
            mapping = (("SESSDATA", "SESSDATA"), ("BILI_JCT", "bili_jct"), ("DEDE_USER_ID", "DedeUserID"))
            for src_key, cookie_name in mapping:
                val = str(bili.get(src_key) or "").strip()
                if val:
                    parts.append(f"{cookie_name}={val}")
            if parts:
                cookies["bilibili"] = "; ".join(parts)
        except ValueError:
            pass

    xhh_raw = _wsl_read_file(distro, "/opt/dafeiyu/accounts/xhh-posting/session.json")
    if xhh_raw:
        try:
            xhh = json.loads(xhh_raw)
            raw_c = xhh.get("cookies")
            parts = []
            if isinstance(raw_c, dict):
                parts = [f"{k}={v}" for k, v in raw_c.items() if k and v is not None]
            elif isinstance(raw_c, list):
                for item in raw_c:
                    if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                        parts.append(f"{item['name']}={item['value']}")
            elif isinstance(raw_c, str) and "=" in raw_c:
                parts = [raw_c.strip()]
            if parts:
                cookies["xiaoheihe"] = "; ".join(parts)
        except ValueError:
            pass

    bridge_raw = _wsl_read_file(distro, "/opt/dafeiyu/AstrBot/data/config/astrbot_plugin_fish_bridge_config.json")
    if bridge_raw:
        try:
            bridge = json.loads(bridge_raw)
            qq = str(bridge.get("owner_qq") or "").strip()
            if qq:
                owner_qq = qq
        except ValueError:
            pass

    return cookies, owner_qq


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-data", required=True, type=Path)
    parser.add_argument("--wsl-distro", default="Dafeiyu")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keys-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        primary = _read_key(args.wsl_distro, "amr-link.key")
        if not primary:
            print("Could not read a valid amr-link.key from WSL.")
            return 1
        keys = {"opendesign": primary}
        optional = {
            "opencode_go": ("opencode-go.key",),
            "fish_deepseek": ("fish-deepseek.key", "fish-deepseek"),
        }
        for provider, filenames in optional.items():
            for filename in filenames:
                key = _read_key(args.wsl_distro, filename)
                if key:
                    keys[provider] = key
                    break
        write_secrets(args.target_data, keys, dry_run=args.dry_run)

        cookies, owner_qq = ({}, "") if args.keys_only else _read_wsl_accounts(args.wsl_distro)
        write_cookies(args.target_data, cookies, dry_run=args.dry_run)
        update_owner_qq(args.target_data, owner_qq, dry_run=args.dry_run)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Key import failed while reading WSL or saving secrets.json.")
        return 1

    verb = "Would import" if args.dry_run else "Imported"
    for provider, key in keys.items():
        print(f"{verb} {provider} {mask_secret(key)}")
    for platform, header in cookies.items():
        print(f"{verb} {platform} cookie ({len(header)} chars)")
    if owner_qq:
        print(f"{verb} owner.qq_id {mask_secret(owner_qq)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
