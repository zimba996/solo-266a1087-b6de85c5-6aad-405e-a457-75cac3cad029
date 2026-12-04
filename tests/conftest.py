"""Test fixtures: isolated cache/work roots and an in-process ASGI client."""
from __future__ import annotations

import os
import sys

import pytest

# Point the service at throwaway roots BEFORE importing application modules.
_TMP_ROOT = os.environ.get("CC_TEST_ROOT", "/tmp/cc-cache-tests")
os.environ.setdefault("CC_CACHE_ROOT", f"{_TMP_ROOT}/cache")
os.environ.setdefault("CC_WORK_ROOT", f"{_TMP_ROOT}/work")
os.environ.setdefault("CC_JOB_ROOT", f"{_TMP_ROOT}/jobs")
os.environ.setdefault("CC_BUILD_DELAY", "0.3")  # widen race windows
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from cc_cache import config  # noqa: E402
from cc_cache.app import create_app  # noqa: E402
from cc_cache.cache import CompileCache  # noqa: E402

import httpx  # noqa: E402
import pytest_asyncio  # noqa: E402


@pytest.fixture
def cache_env(tmp_path, monkeypatch):
    cache_root = tmp_path / "cache"
    work_root = tmp_path / "work"
    job_root = tmp_path / "jobs"
    monkeypatch.setattr(config, "CACHE_ROOT", cache_root)
    monkeypatch.setattr(config, "WORK_ROOT", work_root)
    monkeypatch.setattr(config, "JOB_ROOT", job_root)
    cache_root.mkdir()
    work_root.mkdir()
    job_root.mkdir()
    yield cache_root, work_root


@pytest.fixture
def comp_cache(cache_env):
    return CompileCache()


@pytest_asyncio.fixture
async def app(comp_cache):
    application = create_app(comp_cache)
    yield application


@pytest_asyncio.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cc-cache") as c:
        yield c
