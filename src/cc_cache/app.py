"""FastAPI application exposing the shared compilation cache."""
from __future__ import annotations

import hashlib
import logging
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response

from . import config
from .cache import CompileCache
from .jobs import JobConflictError, JobManager, RegistrationError
from .models import (
    CompileRequest,
    CompileResponse,
    HeaderValidationError,
    JobSubmitRequest,
    validate_job_id,
    validate_request,
)

logger = logging.getLogger("cc_cache")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(comp_cache: Optional[CompileCache] = None) -> FastAPI:
    """Application factory so tests can inject isolated cache roots."""
    app = FastAPI(
        title="Shared Firmware Compilation Cache",
        version="1.0.0",
        description=(
            "Compile a fixed in-tree C target against per-submission board and "
            "common headers. Board headers override same-named common headers. "
            "Artifacts are reused by the exact effective header group, file name "
            "and content; equivalent concurrent misses compile only once."
        ),
    )
    comp_cache = comp_cache or CompileCache()
    job_manager = JobManager(comp_cache)
    # Exposed for diagnostics/tests; the routes close over the same objects.
    app.state.comp_cache = comp_cache
    app.state.job_manager = job_manager

    def _validate_job_headers(req: JobSubmitRequest) -> None:
        # Reuse the exact restricted-subset checks as /compile by adapting
        # the job payload to the shared request model.
        validate_request(
            CompileRequest(
                request_id=req.job_id,
                board_headers=req.board_headers,
                common_headers=req.common_headers,
            )
        )
        validate_job_id(req.job_id)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/compile", response_model=CompileResponse)
    async def compile(req: CompileRequest) -> CompileResponse:
        try:
            validate_request(req)
        except HeaderValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        outcome = await comp_cache.get_or_build(req)

        if not outcome.ok:
            # Header semantics that GCC rejects come back with full diagnostics;
            # nothing is written into the cache for the failed key.
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "compilation_failed",
                    "cache_key": outcome.cache_key,
                    "cache_status": outcome.cache_status,
                    "diagnostics": outcome.diagnostics,
                    "gcc_command": outcome.gcc_command,
                },
            )

        assert outcome.object_path is not None
        blob = outcome.object_path.read_bytes()
        return CompileResponse(
            status="ok",
            cache_status=outcome.cache_status,
            request_id=req.request_id,
            cache_key=outcome.cache_key,
            object_name=outcome.object_path.name,
            object_size=len(blob),
            object_sha256=hashlib.sha256(blob).hexdigest(),
            reused=outcome.cache_status in ("hit", "concurrent_dedup"),
            effective_headers=[eh.as_record() for eh in outcome.effective],
            gcc_command=outcome.gcc_command,
        )

    @app.get("/objects/{cache_key}/download")
    async def download_object(cache_key: str) -> Response:
        """Return the actual compiled object file (ELF relocatable)."""
        if len(cache_key) != 64 or any(c not in "0123456789abcdef" for c in cache_key):
            raise HTTPException(status_code=400, detail="cache_key must be a 64-char hex sha256")
        obj_path = comp_cache.artifact_path(cache_key)
        if not obj_path.is_file():
            raise HTTPException(status_code=404, detail="object not found for cache_key")
        return Response(
            content=obj_path.read_bytes(),
            media_type="application/x-object",
            headers={"Content-Disposition": f'attachment; filename="{obj_path.name}"'},
        )

    @app.get("/cache/entries")
    async def cache_entries() -> dict:
        entries = []
        for child in sorted(config.CACHE_ROOT.iterdir()):
            obj = child / "firmware_target.o"
            if child.is_dir() and obj.is_file():
                entries.append(
                    {
                        "cache_key": child.name,
                        "object_size": obj.stat().st_size,
                        "object_sha256": hashlib.sha256(obj.read_bytes()).hexdigest(),
                    }
                )
        return {"count": len(entries), "entries": entries}

    # ---------------------------------------------------------------- #
    # Background compilation jobs
    # ---------------------------------------------------------------- #
    @app.post("/jobs", status_code=202)
    async def submit_job(req: JobSubmitRequest) -> Response:
        try:
            _validate_job_headers(req)
        except HeaderValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        compile_req = CompileRequest(
            request_id=req.job_id,
            board_headers=req.board_headers,
            common_headers=req.common_headers,
        )
        try:
            record, accepted = await job_manager.submit(req.job_id, compile_req)
        except JobConflictError as exc:
            # Same job id, different submitted content -- even when the new
            # payload hashes to the same cache key.
            raise HTTPException(status_code=409, detail={"error": "job_conflict", "message": str(exc)}) from exc
        except RegistrationError as exc:
            # Durable registration failed: the build must not have started.
            raise HTTPException(status_code=500, detail={"error": "registration_failed", "message": str(exc)}) from exc

        return JSONResponse(
            status_code=202,
            content={
                "status": "accepted" if accepted else "resubmitted",
                "job_id": record["job_id"],
                "state": record["state"],
                "cache_key": record["cache_key"],
                "submission_checksum": record["submission_checksum"],
            },
        )

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict:
        try:
            validate_job_id(job_id)
        except HeaderValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        record = await job_manager.get(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail={"error": "job_not_found", "job_id": job_id})
        return _job_view(record)

    @app.get("/jobs")
    async def list_jobs() -> dict:
        records = await job_manager.list_jobs()
        return {"count": len(records), "jobs": [_job_view(r) for r in records]}

    return app


def _job_view(record: dict) -> dict:
    """Strip internal bookkeeping, expose the documented query shape."""
    view = {
        "job_id": record["job_id"],
        "state": record["state"],
        "cache_key": record["cache_key"],
        "submission_checksum": record["submission_checksum"],
        "submitted_at": record.get("submitted_at"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
    }
    result = record.get("result")
    if result is not None:
        view["result"] = result
    return view


app = create_app()
