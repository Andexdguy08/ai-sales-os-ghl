"""Configuration: paths, environment and YAML business rules.

Secrets are only ever read from the environment or from files; they are never logged or rendered.
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_NAMES = ("rubric", "grading", "allocation", "dispositions", "attribution", "dialer")


def config_dir() -> Path:
    return Path(os.environ.get("OS_CONFIG_DIR", ROOT / "config"))


def db_path() -> str:
    return os.environ.get("OS_DB_PATH", str(ROOT / "data" / "app.db"))


_cache: dict[str, tuple[float, dict]] = {}


def load(name: str) -> dict:
    """Load config/<name>.yaml, re-reading it when the file changes (no restart needed)."""
    path = config_dir() / f"{name}.yaml"
    mtime = path.stat().st_mtime
    key = str(path)
    hit = _cache.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    data = yaml.safe_load(path.read_text())
    _cache[key] = (mtime, data)
    return data


def raw_text(name: str) -> str:
    return (config_dir() / f"{name}.yaml").read_text()


def _read_file(path: str) -> str | None:
    p = Path(os.path.expanduser(path))
    try:
        return p.read_text().strip() or None
    except OSError:
        return None


def ghl_token() -> str | None:
    return _read_file(os.environ.get("GHL_TOKEN_FILE", "~/.ghl/test.token"))


def ghl_location_id() -> str | None:
    return os.environ.get("GHL_LOCATION_ID") or _read_file("~/.ghl/location_id")


def ghl_mode() -> str:
    """mock | live. GHL_MODE=auto (default) picks live only when a token and a location id exist."""
    mode = os.environ.get("GHL_MODE", "auto").lower()
    if mode == "mock":
        return "mock"
    has_credentials = bool(ghl_token() and ghl_location_id())
    if mode == "live":
        return "live" if has_credentials else "mock"
    return "live" if has_credentials else "mock"


def ghl_label() -> str:
    """Honest data label for records that came from the GHL adapter."""
    if ghl_mode() == "mock":
        return "MOCKED"
    return "LIVE" if os.environ.get("GHL_ENV", "sandbox").lower() == "live" else "SANDBOX"


def webhook_secret() -> str | None:
    """Shared secret for GHL workflow webhooks: env OS_WEBHOOK_SECRET, else the file ~/.ghl/os_webhook_secret."""
    return os.environ.get("OS_WEBHOOK_SECRET") or _read_file(
        os.environ.get("OS_WEBHOOK_SECRET_FILE", "~/.ghl/os_webhook_secret"))


def ghl_webhook_public_key() -> str | None:
    return os.environ.get("GHL_WEBHOOK_PUBLIC_KEY") or _read_file(
        os.environ.get("GHL_WEBHOOK_PUBLIC_KEY_FILE", "~/.ghl/webhook_public_key.pem"))


def gemini_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or None


def _retell_dir() -> str:
    return os.environ.get("RETELL_DIR", "~/.retell")


def retell_key() -> str | None:
    if os.environ.get("VOICE_MODE", "auto").lower() == "simulator":
        return None
    return os.environ.get("RETELL_API_KEY") or _read_file(os.environ.get("RETELL_KEY_FILE", f"{_retell_dir()}/key"))


def retell_agent_id() -> str | None:
    return os.environ.get("RETELL_AGENT_ID") or _read_file(f"{_retell_dir()}/agent_id")


def retell_from_number() -> str | None:
    return os.environ.get("RETELL_FROM_NUMBER") or _read_file(f"{_retell_dir()}/from_number")


def test_call_number() -> str | None:
    """The ONLY number the real voice adapter may dial."""
    return os.environ.get("TEST_CALL_NUMBER") or _read_file(f"{_retell_dir()}/test_number")


def _env_file_value(path: str, name: str) -> str | None:
    """Read ONE named variable from a dotenv-style file. Nothing else in the file is kept or exposed."""
    try:
        for line in Path(os.path.expanduser(path)).read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def elevenlabs_key() -> str | None:
    if os.environ.get("VOICE_MODE", "auto").lower() == "simulator":
        return None
    return os.environ.get("ELEVENLABS_API_KEY") or _env_file_value(
        os.environ.get("ELEVENLABS_ENV_FILE", "~/agent/.env"), "ELEVENLABS_API_KEY")


def elevenlabs_agent_id() -> str | None:
    if os.environ.get("VOICE_MODE", "auto").lower() == "simulator":
        return None
    return os.environ.get("ELEVENLABS_AGENT_ID") or _read_file(
        os.environ.get("ELEVENLABS_AGENT_ID_FILE", "~/.elevenlabs/agent_id"))


def ghl_mapping() -> dict:
    """Optional map of closers to GHL users/calendars and the pipeline, written by the provisioning scripts."""
    path = Path(os.environ.get("GHL_MAPPING_FILE", ROOT / "config" / "ghl_mapping.json"))
    try:
        import json
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
