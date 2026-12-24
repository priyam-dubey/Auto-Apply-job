import os
import stat

from db.tracker import ApplicationTracker
from utils import security


def test_cookie_roundtrip_and_no_plaintext(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "a-real-secret")
    enc = security.encrypt_cookies('[{"name":"li_at","value":"abc"}]')
    assert "li_at" not in enc
    assert security.decrypt_cookies(enc) == '[{"name":"li_at","value":"abc"}]'


def test_placeholder_secret_is_not_used_and_random_key_is_persisted(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "replace-this-with-a-long-random-string")
    key = security.get_secret_key()
    assert key not in ("replace-this-with-a-long-random-string", "change-me-in-production")
    assert key == security.get_secret_key()                      # stable across calls
    mode = stat.S_IMODE(os.stat(security.SECRET_FILE).st_mode)
    assert mode == 0o600


def test_wrong_key_does_not_leak_ciphertext(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "key-one")
    enc = security.encrypt_cookies("secret-cookie")
    monkeypatch.setenv("SECRET_KEY", "key-two")
    assert security.decrypt_cookies(enc) == ""


def test_tracker_dedupes_by_url_and_ignores_unknown_company():
    t = ApplicationTracker()
    t.log("Unknown", "Intern", "internshala", "https://x/1")
    assert t.already_applied("Unknown", "Intern", "internshala", "https://x/1")      # same URL
    assert not t.already_applied("Unknown", "Intern", "internshala", "https://x/2")  # different posting
    t.log("Acme", "Dev", "linkedin", "https://l/1")
    assert t.already_applied("Acme", "Dev", "linkedin", "https://l/other")           # same company+role
    assert not t.already_applied("Acme", "Dev", "unstop", "https://u/1")             # other platform


def test_tracker_status_validation():
    t = ApplicationTracker()
    i = t.log("Acme", "Dev", "linkedin")
    assert t.update_status(i, "Interview") is True
    assert t.update_status(i, "<script>") is False
    assert t.update_status(9999, "Interview") is False
