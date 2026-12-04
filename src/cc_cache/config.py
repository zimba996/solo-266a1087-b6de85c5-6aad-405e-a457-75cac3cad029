"""Runtime configuration sourced from environment variables."""
from __future__ import annotations

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, value)


CACHE_ROOT = Path(os.environ.get("CC_CACHE_ROOT", "/data/cache")).resolve()
WORK_ROOT = Path(os.environ.get("CC_WORK_ROOT", "/data/work")).resolve()
# Persistent background-job registry. Lives on its own volume so job records
# survive container restarts independently of build work directories.
JOB_ROOT = Path(os.environ.get("CC_JOB_ROOT", "/data/jobs")).resolve()

# Target sources shipped inside the image / package.
TARGET_DIR = Path(__file__).resolve().parent / "target"
TARGET_SOURCE = TARGET_DIR / "firmware_target.c"

# GCC tuning. -fno-* flags make the produced object byte-stable across
# otherwise identical inputs so object identity follows the cache key.
GCC_BIN = os.environ.get("CC_GCC_BIN", "gcc")
GCC_FLAGS = [
    "-std=c11",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-c",
    "-O2",
    "-ffreestanding",
    "-fno-ident",
    "-fno-asynchronous-unwind-tables",
    "-frecord-gcc-switches",
]

# Thread pool size: different cache keys may build in parallel.
MAX_PARALLEL_BUILDS = _int("CC_MAX_PARALLEL_BUILDS", 4)

# Artificial per-build delay (seconds) used by the concurrency tests.
# 0 (default) disables it.
BUILD_DELAY = float(os.environ.get("CC_BUILD_DELAY", "0") or 0)


def ensure_dirs() -> None:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    JOB_ROOT.mkdir(parents=True, exist_ok=True)
