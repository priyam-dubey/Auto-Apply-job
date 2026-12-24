"""
utils/config.py — environment / .env helpers shared by app.py and the scrapers.
"""

from __future__ import annotations

import os

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def load_env() -> None:
    """Load variables from a local .env file (if python-dotenv and the file exist)."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    # usecwd=True: look for .env in the directory the app is started from
    # (the app's db/, resumes/ paths are relative to it as well).
    # override=False: real environment variables win over the file.
    load_dotenv(find_dotenv(usecwd=True), override=False)


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default
