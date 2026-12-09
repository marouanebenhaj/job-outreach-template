"""Paths, YAML config loading and environment access. Secrets are read from env only, never logged."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
EXPORTS_DIR = ROOT / "exports"
DB_PATH = DATA_DIR / "jobs.db"

_dotenv_loaded = False


def _load_dotenv_once() -> None:
    global _dotenv_loaded
    if _dotenv_loaded:
        return
    _dotenv_loaded = True
    env_file = ROOT / ".env"
    if env_file.is_file():
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)  # real env vars (GitHub Actions) win


def env(name: str, default: str | None = None) -> str | None:
    _load_dotenv_once()
    return os.environ.get(name, default)


def env_flag(name: str, default: bool) -> bool:
    val = env(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _load_yaml(name: str) -> dict[str, Any]:
    with open(CONFIG_DIR / name, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@lru_cache(maxsize=None)
def settings() -> dict[str, Any]:
    return _load_yaml("settings.yaml")


@lru_cache(maxsize=None)
def profile() -> dict[str, Any]:
    """config/profile.yaml (filled by the onboarding skill). JOBSEARCH_PROFILE=<path> overrides it (tests)."""
    override = os.environ.get("JOBSEARCH_PROFILE")
    if override:
        with open(override, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    return _load_yaml("profile.yaml")


def home() -> dict[str, Any]:
    """The user's home: city, country, country_code, timezone (IANA), utc_offset, regions (see profile.yaml)."""
    return profile().get("home") or {}


def local_tz() -> tzinfo:
    """The user's time zone (profile home.timezone, IANA name). Sending days, 'today' and dates use it.
    Falls back to a fixed offset (home.utc_offset), then UTC."""
    h = home()
    name = (h.get("timezone") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone(timedelta(hours=float(h.get("utc_offset") or 0)))


@lru_cache(maxsize=None)
def sources() -> dict[str, Any]:
    return _load_yaml("sources.yaml")
