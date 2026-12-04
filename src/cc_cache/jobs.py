"""Background job registry and per-key build sharing.

A :class:`JobManager` sits on top of the same :class:`~cc_cache.cache.CompileCache`
that serves ``POST /compile``. Background jobs therefore share:

  * the content-addressed artifact cache (a finished build is reused via the
    normal cache-hit path);
  * the per-key asyncio locks (a background build and a ``/compile`` call for
    the same key never run GCC twice at once);
  * the bounded GCC parallelism pool (a job only becomes ``running`` once a
    pool permit -- the GCC slot -- has actually been acquired).

Persistence model (single service process)
------------------------------------------
Every job is one JSON document under ``config.JOB_ROOT``, written atomically
(temp file + ``os.replace``) on each state transition *before* the build is
scheduled or its result is published. On startup the manager reloads the
registry and resumes whatever did not reach a terminal state:

  * ``succeeded`` / ``failed`` records are returned unchanged; their artifacts
    live on the cache volume and are served directly;
  * ``queued`` / ``running`` records are re-queued and rebuilt (a ``running``
    job only meant the old process held a slot that died with it).

Same-key sharing
----------------
While a build for a cache key is in flight, every later submission hashing to
that key attaches to the same asyncio task and receives the same outcome.
Once the shared build finishes *failed*, the attachment is dropped: the next
new job id for the same key is free to attempt the build again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import config
from .cache import BuildOutcome, CompileCache
from .models import CompileRequest

logger = logging.getLogger("cc_cache")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

# Job lifecycle states.
QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
TERMINAL_STATES = frozenset({SUCCEEDED, FAILED})


def submission_checksum(req: CompileRequest) -> str:
    """Deterministic fingerprint of exactly what the client submitted.

    Covers both header groups with their original grouping and ordering, so
    any byte-level change to a resubmission changes the checksum even when
    the merged effective set -- and therefore the cache key -- is identical.
    """
    payload = {
        "board_headers": [h.model_dump() for h in req.board_headers],
        "common_headers": [h.model_dump() for h in req.common_headers],
    }
    blob = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class JobConflictError(ValueError):
    """Same job id resubmitted with different content."""


class RegistrationError(RuntimeError):
    """The durable job record could not be written; no build may start."""


@dataclass
class _InFlight:
    """One shared build for a cache key plus the jobs attached to it."""

    task: Optional[asyncio.Task]
    attached: Set[str]
    slot_held: bool = False


class JobManager:
    def __init__(self, comp_cache: CompileCache) -> None:
        config.ensure_dirs()
        self._cache = comp_cache
        self._guard = asyncio.Lock()
        self._started = False
        # cache_key -> the single in-flight build task for that key
        self._inflight: Dict[str, _InFlight] = {}

    # ------------------------------------------------------------------ #
    # Durable record I/O
    # ------------------------------------------------------------------ #
    @staticmethod
    def _path(job_id: str) -> Path:
        return config.JOB_ROOT / f"{job_id}.json"

    @staticmethod
    def _read(job_id: str) -> Optional[dict]:
        path = JobManager._path(job_id)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _write(record: dict) -> None:
        """Atomic durable write; raises RegistrationError on failure."""
        try:
            JobManager._persist(record)
        except OSError as exc:  # pragma: no cover - disk failure injection
            raise RegistrationError(f"could not persist job record: {exc}") from exc

    @staticmethod
    def _persist(record: dict) -> None:
        """Temp file + fsync + atomic replace. Raises OSError on I/O failure."""
        path = JobManager._path(record["job_id"])
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{record['job_id']}.", suffix=".tmp", dir=config.JOB_ROOT
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ #
    # Startup: reload the registry and resume unfinished jobs
    # ------------------------------------------------------------------ #
    async def ensure_started(self) -> None:
        async with self._guard:
            if self._started:
                return
            records: List[dict] = []
            for child in sorted(config.JOB_ROOT.iterdir()):
                if child.suffix != ".json" or child.name.startswith("."):
                    continue
                try:
                    records.append(json.loads(child.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    logger.exception("skipping unreadable job record %s", child)

            for rec in records:
                state = rec.get("state")
                if state in TERMINAL_STATES:
                    # Finished work is immutable after restart. A succeeded
                    # job whose artifact vanished is self-healed on the next
                    # submission/query; here we simply keep the record.
                    continue
                job_id = rec["job_id"]
                logger.info("resuming unfinished job %s (was %s)", job_id, state)
                # A "running" slot died with the previous process.
                rec["state"] = QUEUED
                rec.pop("started_at", None)
                self._write(rec)
                req = self._record_to_request(rec)
                self._spawn_or_attach(job_id, req, rec["cache_key"])
            self._started = True

    # ------------------------------------------------------------------ #
    # Submission
    # ------------------------------------------------------------------ #
    async def submit(
        self, job_id: str, req: CompileRequest
    ) -> Tuple[dict, bool]:
        """Register (or idempotently re-register) a job.

        Returns ``(record, accepted)`` where ``accepted`` is False for an
        unchanged resubmission of an existing job. Raises
        :class:`JobConflictError` when the same id carries new content, and
        :class:`RegistrationError` when the durable write fails -- in which
        case nothing is scheduled.
        """
        await self.ensure_started()
        effective = self._cache.merge_headers(req)
        cache_key = self._cache.compute_cache_key(effective)
        checksum = submission_checksum(req)

        async with self._guard:
            existing = self._read(job_id)
            if existing is not None:
                if existing["submission_checksum"] != checksum:
                    # Different payload under the same id is always a
                    # conflict, cache-key equality notwithstanding.
                    raise JobConflictError(
                        f"job_id {job_id!r} already registered with different "
                        "submitted content"
                    )
                return existing, False

            record = {
                "job_id": job_id,
                "state": QUEUED,
                "submission_checksum": checksum,
                "cache_key": cache_key,
                "submitted_at": _utc_now_iso(),
                "started_at": None,
                "finished_at": None,
                "request": self._request_to_record(req),
                "result": None,
            }
            # Durable registration must succeed before any build starts.
            self._write(record)
            self._spawn_or_attach(job_id, req, cache_key)
            return record, True

    # ------------------------------------------------------------------ #
    # Query
    # ------------------------------------------------------------------ #
    async def get(self, job_id: str) -> Optional[dict]:
        await self.ensure_started()
        return self._read(job_id)

    async def list_jobs(self) -> List[dict]:
        await self.ensure_started()
        out: List[dict] = []
        for child in sorted(config.JOB_ROOT.iterdir()):
            if child.suffix != ".json" or child.name.startswith("."):
                continue
            try:
                out.append(json.loads(child.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                logger.exception("skipping unreadable job record %s", child)
        return out

    # ------------------------------------------------------------------ #
    # Build sharing
    # ------------------------------------------------------------------ #
    def _mark_running(self, job_id: str) -> None:
        """Caller must hold ``self._guard``."""
        rec = self._read(job_id)
        if rec is not None and rec["state"] == QUEUED:
            rec["state"] = RUNNING
            rec["started_at"] = _utc_now_iso()
            self._write(rec)

    def _spawn_or_attach(
        self, job_id: str, req: CompileRequest, cache_key: str
    ) -> None:
        """Caller must hold ``self._guard``."""
        inflight = self._inflight.get(cache_key)
        if inflight is not None:
            inflight.attached.add(job_id)
            if inflight.task is not None and inflight.task.done():
                # Defensive: the finalize step should have removed it.
                self._inflight.pop(cache_key, None)
            else:
                logger.info(
                    "job %s shares in-flight build of key %s", job_id, cache_key[:12]
                )
                if inflight.slot_held:
                    # The shared build already owns a GCC slot: this job is
                    # running from the moment it attaches.
                    self._mark_running(job_id)
                return

        obj_path = self._cache.artifact_path(cache_key)
        if obj_path.is_file():
            # Another build already published this key: finish immediately.
            self._finish_from_artifact(job_id, req, cache_key)
            return

        inflight = _InFlight(task=None, attached={job_id})
        task = asyncio.create_task(self._run_build(job_id, req, cache_key, inflight))
        inflight.task = task
        self._inflight[cache_key] = inflight

    async def _run_build(
        self,
        leader_id: str,
        req: CompileRequest,
        cache_key: str,
        inflight: _InFlight,
    ) -> None:
        async def slot_acquired() -> None:
            # Fires inside the GCC pool permit: from here on the build really
            # is "running". Every job attached to this build flips together.
            async with self._guard:
                inflight.slot_held = True
                for jid in inflight.attached:
                    try:
                        self._mark_running(jid)
                    except RegistrationError:
                        # A failed state-flip write must not abort the build:
                        # the terminal write retries the same record at the end.
                        logger.exception("could not mark job %s running", jid)

        try:
            outcome = await self._cache.get_or_build(req, slot_acquired=slot_acquired)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive
            logger.exception("background build crashed for key %s", cache_key[:12])
            outcome = None

        async with self._guard:
            attached = set(inflight.attached)
            self._inflight.pop(cache_key, None)
            for jid in attached:
                try:
                    self._finalize_job(jid, cache_key, outcome)
                except RegistrationError:
                    # Disk trouble while publishing the result: the in-flight
                    # entry is still dropped; the record stays non-terminal
                    # and is resumed (or self-healed) on the next startup.
                    logger.exception("could not finalize job %s", jid)

    def _finalize_job(
        self, job_id: str, cache_key: str, outcome: Optional[BuildOutcome]
    ) -> None:
        """Caller must hold ``self._guard``."""
        rec = self._read(job_id)
        if rec is None or rec["state"] in TERMINAL_STATES:
            return

        # A cache hit (e.g. artifact published by a concurrent /compile call)
        # takes precedence even if the shared attempt itself reported trouble.
        if outcome is None or not outcome.ok:
            obj_path = self._cache.artifact_path(cache_key)
            if obj_path.is_file():
                self._finish_from_artifact(job_id, self._record_to_request(rec), cache_key)
                return

        rec["finished_at"] = _utc_now_iso()
        if outcome is not None and outcome.ok:
            assert outcome.object_path is not None
            blob = outcome.object_path.read_bytes()
            rec["state"] = SUCCEEDED
            rec["result"] = {
                "download_url": f"/objects/{cache_key}/download",
                "cache_key": cache_key,
                "object_name": outcome.object_path.name,
                "object_size": len(blob),
                "object_sha256": hashlib.sha256(blob).hexdigest(),
                "effective_headers": [eh.as_record() for eh in outcome.effective],
                "gcc_command": outcome.gcc_command,
                "diagnostics": None,
            }
        else:
            rec["state"] = FAILED
            rec["result"] = {
                "cache_key": cache_key,
                "diagnostics": outcome.diagnostics if outcome is not None else "build crashed",
                "gcc_command": outcome.gcc_command if outcome is not None else [],
            }
        self._write(rec)

    def _finish_from_artifact(
        self, job_id: str, req: CompileRequest, cache_key: str
    ) -> None:
        """Caller must hold ``self._guard``."""
        obj_path = self._cache.artifact_path(cache_key)
        if not obj_path.is_file():
            return
        blob = obj_path.read_bytes()
        effective = self._cache.merge_headers(req)
        rec = self._read(job_id)
        now = _utc_now_iso()
        if rec is None:
            return
        if rec["state"] not in TERMINAL_STATES:
            rec["state"] = SUCCEEDED
            rec["started_at"] = rec.get("started_at") or now
            rec["finished_at"] = now
        rec["result"] = {
            "download_url": f"/objects/{cache_key}/download",
            "cache_key": cache_key,
            "object_name": obj_path.name,
            "object_size": len(blob),
            "object_sha256": hashlib.sha256(blob).hexdigest(),
            "effective_headers": [eh.as_record() for eh in effective],
            "gcc_command": self._cache._display_gcc_command(),
            "diagnostics": None,
        }
        self._write(rec)

    # ------------------------------------------------------------------ #
    # Serialization helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _request_to_record(req: CompileRequest) -> dict:
        return {
            "board_headers": [h.model_dump() for h in req.board_headers],
            "common_headers": [h.model_dump() for h in req.common_headers],
        }

    @staticmethod
    def _record_to_request(rec: dict) -> CompileRequest:
        payload = dict(rec["request"])
        return CompileRequest(
            request_id=rec["job_id"],
            board_headers=payload.get("board_headers", []),
            common_headers=payload.get("common_headers", []),
        )
