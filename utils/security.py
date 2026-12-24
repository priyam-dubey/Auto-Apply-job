"""
utils/security.py

Secure storage helpers for session cookies / credentials.
Uses Fernet symmetric encryption with a key derived from SECRET_KEY.

SECRET_KEY resolution order:
  1. SECRET_KEY environment variable (ignored if it is an obvious placeholder)
  2. A random key generated on first run and stored in ``.flask_secret``
     (git-ignored, file mode 0600)

There is deliberately NO hard-coded fallback key: a publicly known key would
make the "encrypted" cookies in ``user_data.json`` trivially decryptable.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path

SECRET_FILE = Path(".flask_secret")

# Values copied verbatim from .env.example / old defaults must not be trusted.
_PLACEHOLDERS = {
    "",
    "change-me-in-production",
    "default-insecure-key-change-me",
    "replace-this-with-a-long-random-string",
}


def get_secret_key() -> str:
    """Return a usable secret key (env var, else a persisted random key)."""
    env = os.environ.get("SECRET_KEY", "").strip()
    if env and env not in _PLACEHOLDERS:
        return env

    try:
        if SECRET_FILE.exists():
            stored = SECRET_FILE.read_text().strip()
            if stored:
                return stored
        generated = secrets.token_urlsafe(48)
        # Create with owner-only permissions from the start.
        fd = os.open(str(SECRET_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(generated)
        return generated
    except OSError:
        # Read-only filesystem etc.: fall back to a per-process random key.
        # Cookies encrypted in this process cannot be decrypted after restart,
        # which is the safe failure mode.
        return secrets.token_urlsafe(48)


def _get_fernet():
    """Lazily import and build a Fernet cipher from the secret key."""
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    key_bytes = hashlib.sha256(get_secret_key().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key_bytes))


def encrypt_cookies(raw: str) -> str:
    """
    Encrypt a cookie string.  Returns base64 ciphertext.
    Raises RuntimeError if the ``cryptography`` package is unavailable
    (storing session cookies in plaintext silently is not acceptable).
    """
    if not raw:
        return ""
    fernet = _get_fernet()
    if fernet is None:
        raise RuntimeError(
            "The 'cryptography' package is required to store session cookies "
            "securely. Install it with: pip install cryptography"
        )
    return fernet.encrypt(raw.encode()).decode()


def decrypt_cookies(encrypted: str) -> str:
    """
    Decrypt a cookie string produced by encrypt_cookies().
    Returns "" if it cannot be decrypted (wrong key / corrupted data) rather
    than passing ciphertext on to the browser.
    """
    if not encrypted:
        return ""
    fernet = _get_fernet()
    if fernet is None:
        return ""
    try:
        return fernet.decrypt(encrypted.encode()).decode()
    except Exception:
        return ""


def mask_cookies(cookie_str: str, keep_chars: int = 4) -> str:
    """Return a masked version safe for logging (shows only last N chars)."""
    if not cookie_str:
        return ""
    return "*" * max(0, len(cookie_str) - keep_chars) + cookie_str[-keep_chars:]
