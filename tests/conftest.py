"""Tests never read config/profile.yaml (it is the user's own). They use fictional profiles in tests/fixtures/:
the default is profile_dev_remote.yaml; `use_profile("accountant_lyon")` switches for one test."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
os.environ["JOBSEARCH_PROFILE"] = str(FIXTURES / "profile_dev_remote.yaml")   # before test modules import config

from src import config  # noqa: E402

config.profile.cache_clear()


@pytest.fixture
def use_profile(monkeypatch):
    def _use(name: str) -> dict:
        monkeypatch.setenv("JOBSEARCH_PROFILE", str(FIXTURES / f"profile_{name}.yaml"))
        config.profile.cache_clear()
        return config.profile()

    yield _use
    config.profile.cache_clear()


@pytest.fixture(autouse=True, scope="session")
def _placeholder_cv():
    """Drafts need assets/cv.pdf. A fresh template has none: create a placeholder for the test run, then remove it
    (a real CV, if present, is never touched)."""
    cv = config.ROOT / "assets" / "cv.pdf"
    created = not cv.exists()
    if created:
        cv.parent.mkdir(exist_ok=True)
        cv.write_bytes(b"%PDF-1.4\n% placeholder CV for tests\n%%EOF\n")
    yield
    if created:
        cv.unlink(missing_ok=True)
