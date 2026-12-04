"""Compilation cache engine.

Cache identity
--------------
A cache key is derived from exactly what the preprocessor can observe:

  * the merged effective header setone record per surviving file name,
    tagged with its origin group (``board`` / ``common``), file name and
    full content; board headers override same-named common headers;
  * the fixed built-in target source;
  * the GCC binary name and flag vector.

Two submissions compile the same object iff all of the above are byte
identical. Adding a board header that shadows a common header changes the
record (group + content), so the stale common-only artifact can never hit.

Concurrency
-----------
Per-key asyncio locks coalesce equivalent concurrent misses into a single
GCC invocation; waiters observe ``cache_status=concurrent_dedup``. Different
keys use independent per-key locks and are built in parallel by a bounded
thread pool. Builds happen in private temp directories; artifacts are moved
into the content-addressed cache only after GCC exits successfully, so a
failed build never removes or corrupts existing artifacts.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from . import config
from .models import CompileRequest

logger = logging.getLogger("cc_cache")


@dataclass
class EffectiveHeader:
    group: str          # "board" | "common"
    name: str
    content: str

    def as_record(self) -> dict:
        return {"group": self.group, "name": self.name, "content": self.content}


@dataclass
class BuildOutcome:
    ok: bool
    cache_status: str                       # hit | miss | concurrent_dedup
    cache_key: str
    object_path: Optional[Path] = None
    diagnostics: Optional[str] = None
    gcc_command: List[str] = field(default_factory=list)
    effective: List[EffectiveHeader] = field(default_factory=list)


class CompileCache:
    def __init__(self) -> None:
        config.ensure_dirs()
        self._key_locks: Dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._pool = asyncio.BoundedSemaphore(config.MAX_PARALLEL_BUILDS)

    # ------------------------------------------------------------------ #
    # Header merge + cache key
    # ------------------------------------------------------------------ #
    @staticmethod
    def merge_headers(req: CompileRequest) -> List[EffectiveHeader]:
        """Common headers first, board headers overriding same names."""
        merged: Dict[str, EffectiveHeader] = {}
        for hdr in req.common_headers:
            merged[hdr.name] = EffectiveHeader("common", hdr.name, hdr.content)
        for hdr in req.board_headers:
            merged[hdr.name] = EffectiveHeader("board", hdr.name, hdr.content)
        return [merged[name] for name in sorted(merged)]

    @staticmethod
    def compute_cache_key(effective: List[EffectiveHeader]) -> str:
        h = hashlib.sha256()
        target_bytes = config.TARGET_SOURCE.read_bytes()
        h.update(b"target|")
        h.update(str(len(target_bytes)).encode())
        h.update(b"|")
        h.update(target_bytes)

        h.update(b"gcc|")
        gcc_vec = ([config.GCC_BIN] + config.GCC_FLAGS)
        gcc_blob = "\x00".join(gcc_vec).encode()
        h.update(str(len(gcc_blob)).encode())
        h.update(b"|")
        h.update(gcc_blob)

        h.update(b"headers|")
        h.update(str(len(effective)).encode())
        for eh in effective:
            record = eh.as_record()
            for field_name in ("group", "name", "content"):
                blob = record[field_name].encode()
                h.update(b"|f|")
                h.update(str(len(blob)).encode())
                h.update(b"|")
                h.update(blob)
        return h.hexdigest()

    def artifact_path(self, cache_key: str) -> Path:
        return self._artifact_paths(cache_key)[0]

    def _display_gcc_command(self) -> List[str]:
        """Command vector reported for cache hits (no invocation happens)."""
        return [config.GCC_BIN] + config.GCC_FLAGS + [
            "-I<include-dir>",
            "firmware_target.c",
            "-o",
            "firmware_target.o",
        ]

    def _artifact_paths(self, cache_key: str) -> Tuple[Path, Path]:
        entry = config.CACHE_ROOT / cache_key
        return entry / "firmware_target.o", entry / "meta.json"

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    async def get_or_build(
        self,
        req: CompileRequest,
        slot_acquired: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> BuildOutcome:
        effective = self.merge_headers(req)
        cache_key = self.compute_cache_key(effective)
        obj_path, _ = self._artifact_paths(cache_key)

        if obj_path.is_file():
            return BuildOutcome(
                ok=True,
                cache_status="hit",
                cache_key=cache_key,
                object_path=obj_path,
                gcc_command=self._display_gcc_command(),
                effective=effective,
            )

        lock = await self._lock_for(cache_key)
        # Remember whether another coroutine already held this key's lock:
        # that marks us as a concurrent equivalent request (dedup waiter).
        was_contended = lock.locked()
        async with lock:
            if obj_path.is_file():
                return BuildOutcome(
                    ok=True,
                    cache_status="concurrent_dedup" if was_contended else "miss",
                    cache_key=cache_key,
                    object_path=obj_path,
                    gcc_command=self._display_gcc_command(),
                    effective=effective,
                )
            # Leader failed before us: we retry the build, but serialized on
            # the same key lock so only one GCC invocation runs at a time.
            return await self._build_locked(
                cache_key,
                effective,
                "concurrent_dedup" if was_contended else "miss",
                slot_acquired=slot_acquired,
            )

    async def _lock_for(self, cache_key: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._key_locks.get(cache_key)
            if lock is None:
                lock = asyncio.Lock()
                self._key_locks[cache_key] = lock
            return lock

    async def _build_locked(
        self,
        cache_key: str,
        effective: List[EffectiveHeader],
        status: str,
        slot_acquired: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> BuildOutcome:
        async with self._pool:
            # A bounded-pool permit *is* the GCC parallel slot: only callers
            # that reach this point count as "running".
            if slot_acquired is not None:
                await slot_acquired()
            return await asyncio.to_thread(self._build_sync, cache_key, effective, status)

    # ------------------------------------------------------------------ #
    # Synchronous GCC invocation (runs in worker thread)
    # ------------------------------------------------------------------ #
    def _build_sync(
        self,
        cache_key: str,
        effective: List[EffectiveHeader],
        status: str,
    ) -> BuildOutcome:
        obj_cache_path, meta_path = self._artifact_paths(cache_key)
        gcc_cmd: List[str] = []

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"build-{cache_key[:12]}-", dir=config.WORK_ROOT))
        try:
            include_dir = tmp_dir / "include"
            include_dir.mkdir()
            shutil.copyfile(
                config.TARGET_DIR / "_cc_inttypes.h",
                include_dir / "_cc_inttypes.h",
            )
            for eh in effective:
                (include_dir / eh.name).write_text(eh.content)

            # One umbrella header pulling in every surviving file.
            umbrella = include_dir / "_effective_headers.h"
            umbrella.write_text(
                "#pragma once\n"
                '#include "_cc_inttypes.h"\n'
                + "".join(f'#include "{eh.name}"\n' for eh in effective)
            )

            # Force every macro into the translation unit as an external
            # rodata symbol. External linkage survives -O2, so each macro
            # *value* is emitted into the object: two submissions with
            # different macro values necessarily produce different bytes,
            # and a macro that fails to compile aborts the build here.
            macro_names: List[str] = []
            for eh in effective:
                for line in eh.content.splitlines():
                    s = line.strip()
                    if s.startswith("#define"):
                        parts = s.split()
                        if len(parts) >= 2:
                            macro_names.append(parts[1])
            uniq = list(dict.fromkeys(macro_names))
            lines = ["#pragma once"]
            for n in uniq:
                # No extra cast around the expansion: values may themselves
                # be cast expressions, and casting a cast expression breaks
                # GCC parsing. long long covers every allowed integer macro.
                lines += [
                    "#ifdef " + n,
                    "extern const long long _cc_used_" + n + ";",
                    "const long long _cc_used_" + n + " = (long long)(" + n + ");",
                    "#endif",
                ]
            refs = include_dir / "_cc_macro_refs.h"
            refs.write_text("\n".join(lines) + "\n")

            src_link = tmp_dir / "firmware_target.c"
            shutil.copyfile(config.TARGET_SOURCE, src_link)
            obj_out = tmp_dir / "firmware_target.o"

            gcc_cmd = (
                [config.GCC_BIN]
                + config.GCC_FLAGS
                + [
                    f"-I{include_dir}",
                    str(src_link),
                    "-o",
                    str(obj_out),
                ]
            )

            if config.BUILD_DELAY > 0:
                # Test hook: widen the race window for concurrent requests.
                import time
                time.sleep(config.BUILD_DELAY)

            proc = subprocess.run(
                gcc_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode != 0:
                diag = self._format_diagnostics(gcc_cmd, proc)
                logger.warning("build failed key=%s\n%s", cache_key, diag)
                return BuildOutcome(
                    ok=False,
                    cache_status=status,
                    cache_key=cache_key,
                    diagnostics=diag,
                    gcc_command=gcc_cmd,
                    effective=effective,
                )

            # Commit atomically: populate a temp entry dir, then rename into
            # the cache. Existing entries are left untouched on any failure.
            staging = config.CACHE_ROOT / f".tmp-{cache_key}-{os.getpid()}"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            shutil.copyfile(obj_out, staging / "firmware_target.o")
            (staging / "meta.json").write_text(
                json.dumps(
                    {
                        "cache_key": cache_key,
                        "gcc_command": gcc_cmd,
                        "effective_headers": [eh.as_record() for eh in effective],
                    },
                    indent=2,
                )
            )
            target_dir = obj_cache_path.parent
            try:
                os.replace(staging, target_dir)
            except OSError:
                # Another worker/process committed the same key first: keep
                # the existing artifact and discard our staging copy.
                shutil.rmtree(staging, ignore_errors=True)
                if not obj_cache_path.is_file():
                    raise

            return BuildOutcome(
                ok=True,
                cache_status=status,
                cache_key=cache_key,
                object_path=obj_cache_path,
                gcc_command=gcc_cmd,
                effective=effective,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _format_diagnostics(cmd: List[str], proc: subprocess.CompletedProcess) -> str:
        return (
            "$ " + " ".join(cmd) + "\n"
            f"[exit {proc.returncode}]\n"
            "--- gcc stdout ---\n"
            f"{proc.stdout or '(empty)'}\n"
            "--- gcc stderr ---\n"
            f"{proc.stderr or '(empty)'}"
        )
