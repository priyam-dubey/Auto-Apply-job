"""Shared fixtures: every test runs in its own temp working directory (the app uses
relative paths such as db/ and resumes/) with a clean AI-related environment."""

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "AI_PROVIDER",
                "GEMINI_MODEL", "OPENAI_MODEL", "SECRET_KEY", "HEADLESS", "DRY_RUN",
                "MAX_APPLY_PER_RUN"):
        monkeypatch.delenv(var, raising=False)
    from utils import ai_client
    ai_client.reset()
    yield
    ai_client.reset()
