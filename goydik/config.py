"""Construct configured adapters at the process boundary."""
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from goydik.adapters.database import DEFAULT_DB, JokeStore
from goydik.adapters.gemini import DEFAULT_FALLBACK, Gemini

log = logging.getLogger(__name__)


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def read_env():
    env = dict(os.environ)
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                env.setdefault(key.strip(), value.strip().strip("\"'"))
    return env


def model_from_env(env, *, metrics=None):
    keys = list(dict.fromkeys(key for name in ("GEMINI_API_KEY", "GEMINI_API_KEYS")
                              for key in re.split(r"[,;\s]+", env.get(name, "")) if key))
    if not keys:
        return None
    return Gemini(keys[0], env.get("GEMINI_MODEL", ""), env.get("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK),
                  extra_keys=keys[1:],
                  metrics=metrics, learning_model=env.get("GEMINI_LEARNING_MODEL", ""))


def store_from_env(env):
    url = env.get("TURSO_DATABASE_URL", "").strip()
    token = env.get("TURSO_AUTH_TOKEN", "").strip()
    if url or token:
        if not url or not token:
            raise ValueError("Set both TURSO_DATABASE_URL and TURSO_AUTH_TOKEN to enable Turso.")
        address = urlsplit(url)
        if (address.scheme not in ("libsql", "https") or not address.hostname
                or address.username is not None or address.query or address.fragment
                or address.path not in ("", "/")):
            raise ValueError("TURSO_DATABASE_URL must be a libSQL database URL without embedded credentials.")
        return JokeStore(None, turso_url=url, turso_token=token)
    return JokeStore(env.get("GOYDIK_DB_PATH") or DEFAULT_DB)


def roster_from_env(token, env):
    api_id = env.get("TELEGRAM_API_ID", "").strip()
    api_hash = env.get("TELEGRAM_API_HASH", "").strip()
    if not api_id and not api_hash:
        return None
    if not (api_id.isascii() and api_id.isdecimal() and len(api_id) <= 10
            and 0 < int(api_id) < 2**31 and api_hash):
        log.warning("Group mentions are disabled because the Telegram API credentials are incomplete or invalid")
        return None
    from goydik.adapters.mtproto import TelegramGroupRoster

    return TelegramGroupRoster(token, int(api_id), api_hash)
