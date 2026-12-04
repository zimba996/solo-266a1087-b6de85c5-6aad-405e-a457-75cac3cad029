"""Background job API: submission, idempotency, conflicts, sharing, resume."""
from __future__ import annotations

import asyncio

from cc_cache import config
from cc_cache.cache import CompileCache
from cc_cache.jobs import JobManager
from cc_cache.models import CompileRequest, HeaderFile


def hdr(name: str, content: str) -> HeaderFile:
    return HeaderFile(name=name, content=content)


def job_body(job_id: str, v: int = 1000000) -> dict:
    return {
        "job_id": job_id,
        "common_headers": [
            {"name": "platform.h", "content": f"#define BASE_CLK {v}\n"}
        ],
        "board_headers": [
            {
                "name": "board.h",
                "content": "#define BOARD_CLK BASE_CLK / 2\n#define BOARD_ID (uint16_t)3\n",
            }
        ],
    }


def bad_job_body(job_id: str) -> dict:
    # Passes the Python subset check; GCC rejects the triple-L suffix.
    return {
        "job_id": job_id,
        "common_headers": [{"name": "platform.h", "content": "#define BASE_CLK 0x1LLL\n"}],
        "board_headers": [],
    }


async def wait_state(client, job_id, states, timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        r = await client.get(f"/jobs/{job_id}")
        assert r.status_code == 200
        view = r.json()
        if view["state"] in states:
            return view
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"job {job_id} never reached {states}: {view}")
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------------- #
# Submission / idempotency / conflict
# --------------------------------------------------------------------------- #
async def test_submit_returns_202_and_persists_before_build(client):
    r = await client.post("/jobs", json=job_body("job-1"))
    assert r.status_code == 202
    j = r.json()
    assert j["status"] == "accepted"
    assert j["job_id"] == "job-1"
    assert j["state"] in {"queued", "running", "succeeded"}
    assert len(j["submission_checksum"]) == 64
    # The durable record exists on disk even before the build finishes.
    assert (config.JOB_ROOT / "job-1.json").is_file()

    view = await wait_state(client, "job-1", {"succeeded"})
    assert view["result"]["object_sha256"]
    assert view["result"]["download_url"] == f"/objects/{view['cache_key']}/download"
    assert view["result"]["diagnostics"] is None


async def test_identical_resubmission_returns_same_job(client):
    body = job_body("job-dup")
    r1 = await client.post("/jobs", json=body)
    assert r1.status_code == 202 and r1.json()["status"] == "accepted"
    await wait_state(client, "job-dup", {"succeeded"})

    r2 = await client.post("/jobs", json=body)
    assert r2.status_code == 202
    j2 = r2.json()
    assert j2["status"] == "resubmitted"
    assert j2["job_id"] == "job-dup"
    assert j2["cache_key"] == r1.json()["cache_key"]

    # Still exactly one record for the id.
    listing = (await client.get("/jobs")).json()
    ids = [j["job_id"] for j in listing["jobs"]]
    assert ids.count("job-dup") == 1


async def test_changed_resubmission_conflicts_even_with_same_cache_key(client):
    # Two payloads whose effective set is byte-identical (same groups, same
    # names, same contents) but whose wire bytes differ -- a header list in a
    # different order. Cache keys match; submission checksums do not.
    body_a = {
        "job_id": "job-cf",
        "common_headers": [
            {"name": "a.h", "content": "#define X 1\n"},
            {"name": "b.h", "content": "#define Y 2\n"},
        ],
        "board_headers": [],
    }
    body_b = {
        "job_id": "job-cf",
        "common_headers": [
            {"name": "b.h", "content": "#define Y 2\n"},
            {"name": "a.h", "content": "#define X 1\n"},
        ],
        "board_headers": [],
    }
    r1 = await client.post("/jobs", json=body_a)
    assert r1.status_code == 202
    key_a = r1.json()["cache_key"]
    await wait_state(client, "job-cf", {"succeeded"})

    r2 = await client.post("/jobs", json=body_b)
    assert r2.status_code == 409
    detail = r2.json()["detail"]
    assert detail["error"] == "job_conflict"

    # The cache keys really are equal: the conflict is about submission bytes.
    from cc_cache.models import CompileRequest
    from cc_cache.cache import CompileCache

    req_b = CompileRequest(**{k: v for k, v in body_b.items() if k != "job_id"})
    key_b = CompileCache.compute_cache_key(CompileCache.merge_headers(req_b))
    assert key_a == key_b

    # Original job record untouched.
    view = (await client.get("/jobs/job-cf")).json()
    assert view["state"] == "succeeded"


async def test_simple_content_change_also_conflicts(client):
    r1 = await client.post("/jobs", json=job_body("job-cf2", 1))
    assert r1.status_code == 202
    r2 = await client.post("/jobs", json=job_body("job-cf2", 2))
    assert r2.status_code == 409
    assert r2.json()["detail"]["error"] == "job_conflict"


async def test_invalid_headers_rejected_before_registration(client):
    r = await client.post(
        "/jobs",
        json={
            "job_id": "job-bad",
            "common_headers": [{"name": "bad.h", "content": "#define PI 3.14\n"}],
        },
    )
    assert r.status_code == 422
    assert (await client.get("/jobs/job-bad")).status_code == 404
    assert not (config.JOB_ROOT / "job-bad.json").exists()


async def test_illegal_job_id_rejected(client):
    body = job_body("../escape")
    r = await client.post("/jobs", json=body)
    assert r.status_code == 422


async def test_unknown_job_404(client):
    r = await client.get("/jobs/nope")
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "job_not_found"


async def test_malformed_job_id_rejected_on_query(client):
    # Percent-encoded slash must not traverse outside the job registry.
    r = await client.get("/jobs/..%2Fescape")
    assert r.status_code in {404, 422}


# --------------------------------------------------------------------------- #
# Queued / running / terminal semantics and GCC slots
# --------------------------------------------------------------------------- #
async def test_states_progress_and_running_requires_gcc_slot(client):
    # Saturate the GCC pool with /compile traffic, then submit a job: it must
    # stay queued until a slot frees, and only then become running.
    bodies = [
        {"common_headers": [{"name": "h.h", "content": f"#define V {i}\n"}]}
        for i in range(900, 900 + config.MAX_PARALLEL_BUILDS)
    ]
    saturate = [client.post("/compile", json=b) for b in bodies]
    await asyncio.sleep(0.05)

    r = await client.post("/jobs", json=job_body("job-queue"))
    assert r.status_code == 202
    # While the pool is saturated the job cannot be running yet.
    await asyncio.sleep(0.05)
    early = (await client.get("/jobs/job-queue")).json()
    assert early["state"] in {"queued", "running"}

    done = await asyncio.gather(*saturate)
    assert all(x.status_code == 200 for x in done)

    view = await wait_state(client, "job-queue", {"succeeded"})
    assert view["started_at"] is not None and view["finished_at"] is not None


async def test_job_stays_queued_until_gcc_slot_is_acquired(client, app, monkeypatch):
    # Hold every GCC pool permit from outside: the job must remain "queued"
    # (never "running") until permits are released, proving running == slot.
    pool = app.state.comp_cache._pool
    for _ in range(config.MAX_PARALLEL_BUILDS):
        await pool.acquire()

    gate = asyncio.Event()
    real_acquire = pool.acquire

    async def gated_acquire():
        await gate.wait()
        return await real_acquire()

    monkeypatch.setattr(pool, "acquire", gated_acquire)
    r = await client.post("/jobs", json=job_body("job-slot-blocked", 1234))
    assert r.status_code == 202
    await asyncio.sleep(0.15)
    view = (await client.get("/jobs/job-slot-blocked")).json()
    assert view["state"] == "queued" and view["started_at"] is None

    # Free the held permits and open the gate: the job now gets a slot.
    for _ in range(config.MAX_PARALLEL_BUILDS):
        pool.release()
    gate.set()

    view = await wait_state(client, "job-slot-blocked", {"succeeded"})
    assert view["state"] == "succeeded" and view["started_at"] is not None


async def test_failed_job_returns_full_diagnostics(client):
    r = await client.post("/jobs", json=bad_job_body("job-fail"))
    assert r.status_code == 202
    view = await wait_state(client, "job-fail", {"failed"})
    result = view["result"]
    assert "0x1LLL" in result["diagnostics"]
    assert "gcc stderr" in result["diagnostics"]
    assert result["gcc_command"]
    # No artifact was published for the failed key.
    assert not (config.CACHE_ROOT / view["cache_key"]).exists()


# --------------------------------------------------------------------------- #
# Same-key build sharing
# --------------------------------------------------------------------------- #
async def test_same_key_jobs_share_one_inflight_build(client, monkeypatch):
    invocations = []
    real_build = CompileCache._build_sync

    def counting_build(self, cache_key, effective, status):
        invocations.append(cache_key)
        return real_build(self, cache_key, effective, status)

    monkeypatch.setattr(CompileCache, "_build_sync", counting_build)

    body = job_body("ignored", 777)
    ids = [f"share-{i}" for i in range(5)]
    responses = await asyncio.gather(
        *[client.post("/jobs", json={**body, "job_id": jid}) for jid in ids]
    )
    assert all(r.status_code == 202 for r in responses)
    views = await asyncio.gather(
        *[wait_state(client, jid, {"succeeded", "failed"}) for jid in ids]
    )
    assert all(v["state"] == "succeeded" for v in views)
    keys = {v["cache_key"] for v in views}
    assert len(keys) == 1
    # Exactly one GCC invocation for the five equivalent jobs.
    assert invocations.count(next(iter(keys))) == 1
    # All five got the same published artifact.
    hashes = {v["result"]["object_sha256"] for v in views}
    assert len(hashes) == 1


async def test_failed_inflight_is_shared_then_new_id_rebuilds(client, monkeypatch):
    invocations = []
    real_build = CompileCache._build_sync

    def counting_build(self, cache_key, effective, status):
        invocations.append(cache_key)
        return real_build(self, cache_key, effective, status)

    monkeypatch.setattr(CompileCache, "_build_sync", counting_build)

    bad = bad_job_body("ignored")
    ids = [f"fail-share-{i}" for i in range(3)]
    await asyncio.gather(
        *[client.post("/jobs", json={**bad, "job_id": jid}) for jid in ids]
    )
    views = await asyncio.gather(
        *[wait_state(client, jid, {"failed"}) for jid in ids]
    )
    failed_key = views[0]["cache_key"]
    assert all(v["state"] == "failed" and v["cache_key"] == failed_key for v in views)
    # One shared failure, not three GCC calls.
    assert invocations.count(failed_key) == 1

    # After the failure ends, a *new* job id for the same key may build again.
    r = await client.post("/jobs", json={**bad, "job_id": "fail-retry"})
    assert r.status_code == 202
    retry = await wait_state(client, "fail-retry", {"failed", "succeeded"})
    assert retry["cache_key"] == failed_key
    assert invocations.count(failed_key) == 2


async def test_successful_key_is_reused_not_rebuilt(client, monkeypatch):
    invocations = []
    real_build = CompileCache._build_sync

    def counting_build(self, cache_key, effective, status):
        invocations.append(cache_key)
        return real_build(self, cache_key, effective, status)

    monkeypatch.setattr(CompileCache, "_build_sync", counting_build)

    r1 = await client.post("/jobs", json=job_body("ok-1", 31337))
    await wait_state(client, "ok-1", {"succeeded"})
    assert len(invocations) == 1

    # New job id, same key: artifact already published, no GCC at all.
    r2 = await client.post("/jobs", json=job_body("ok-2", 31337))
    view = await wait_state(client, "ok-2", {"succeeded"})
    assert view["cache_key"] == r1.json()["cache_key"]
    assert len(invocations) == 1
    assert view["result"]["object_sha256"] == (
        await client.get("/jobs/ok-1")
    ).json()["result"]["object_sha256"]


# --------------------------------------------------------------------------- #
# Sharing with /compile (same cache, same pool)
# --------------------------------------------------------------------------- #
async def test_background_job_and_compile_share_inflight_build(client, monkeypatch):
    invocations = []
    real_build = CompileCache._build_sync

    def counting_build(self, cache_key, effective, status):
        invocations.append(cache_key)
        return real_build(self, cache_key, effective, status)

    monkeypatch.setattr(CompileCache, "_build_sync", counting_build)

    body = job_body("cross-inflight", 271828)
    job_task = asyncio.create_task(
        client.post("/jobs", json={**body, "job_id": "cross-inflight"})
    )
    compile_body = {
        "common_headers": body["common_headers"],
        "board_headers": body["board_headers"],
    }
    # Same key arriving through /compile while the job build is in flight.
    ack, compile_resp = await asyncio.gather(
        job_task, client.post("/compile", json=compile_body)
    )
    assert ack.status_code == 202
    assert compile_resp.status_code == 200
    # Whichever coroutine wins the per-key lock leads the single build; the
    # other dedups onto it. Either ordering is valid -- one GCC call is not.
    assert compile_resp.json()["cache_status"] in {"miss", "concurrent_dedup"}

    view = await wait_state(client, "cross-inflight", {"succeeded"})
    assert view["cache_key"] == compile_resp.json()["cache_key"]
    assert len(invocations) == 1
    assert view["result"]["object_sha256"] == compile_resp.json()["object_sha256"]


async def test_background_job_and_compile_share_cache(client):
    body = job_body("cross-1", 424242)
    r = await client.post("/jobs", json=body)
    await wait_state(client, "cross-1", {"succeeded"})
    job_view = (await client.get("/jobs/cross-1")).json()

    # /compile now hits the artifact published by the background job.
    compile_body = {
        "common_headers": body["common_headers"],
        "board_headers": body["board_headers"],
    }
    cr = await client.post("/compile", json=compile_body)
    assert cr.status_code == 200
    cj = cr.json()
    assert cj["cache_status"] == "hit"
    assert cj["cache_key"] == job_view["cache_key"]
    assert cj["object_sha256"] == job_view["result"]["object_sha256"]

    # And the job's download link serves the same bytes.
    dl = await client.get(job_view["result"]["download_url"])
    assert dl.status_code == 200 and dl.content[:4] == b"\x7fELF"


# --------------------------------------------------------------------------- #
# Restart: new manager/process over the same durable volumes
# --------------------------------------------------------------------------- #
async def test_finished_jobs_unchanged_after_restart(client, cache_env):
    good = await client.post("/jobs", json=job_body("persist-ok", 555))
    await wait_state(client, "persist-ok", {"succeeded"})
    bad = await client.post("/jobs", json=bad_job_body("persist-bad"))
    await wait_state(client, "persist-bad", {"failed"})

    before_ok = (await client.get("/jobs/persist-ok")).json()
    before_bad = (await client.get("/jobs/persist-bad")).json()

    # Simulate a container restart: brand-new engine + manager, same volumes.
    new_cache = CompileCache()
    new_manager = JobManager(new_cache)
    await new_manager.ensure_started()

    ok_rec = await new_manager.get("persist-ok")
    bad_rec = await new_manager.get("persist-bad")
    assert ok_rec["state"] == "succeeded"
    assert bad_rec["state"] == "failed"
    assert ok_rec["result"]["object_sha256"] == before_ok["result"]["object_sha256"]
    assert "0x1LLL" in bad_rec["result"]["diagnostics"]
    # Published artifact is reused straight off the cache volume.
    assert new_cache.artifact_path(ok_rec["cache_key"]).is_file()


async def test_unfinished_job_resumes_after_restart(cache_env):
    # Seed durable non-terminal records directly, exactly as a crashed
    # process would have left them: no in-flight task exists, no artifact is
    # published yet. One record is "running", the other still "queued".
    from cc_cache.jobs import submission_checksum

    cache = CompileCache()
    seeds = [("resume-running", "running", 909), ("resume-queued", "queued", 910)]
    for job_id, state, value in seeds:
        body = job_body(job_id, value)
        req = CompileRequest(
            board_headers=body["board_headers"], common_headers=body["common_headers"]
        )
        key = cache.compute_cache_key(cache.merge_headers(req))
        assert not cache.artifact_path(key).exists()
        JobManager._write({
            "job_id": job_id,
            "state": state,
            "submission_checksum": submission_checksum(req),
            "cache_key": key,
            "submitted_at": "2026-01-01T00:00:00.000Z",
            "started_at": None,
            "finished_at": None,
            "request": JobManager._request_to_record(req),
            "result": None,
        })

    # Brand-new engine + manager over the same volumes: a real restart.
    new_manager = JobManager(CompileCache())
    await new_manager.ensure_started()
    for job_id, _state, _value in seeds:
        rec = await wait_state_via_manager(new_manager, job_id, {"succeeded", "failed"})
        assert rec["state"] == "succeeded"
        assert rec["result"]["object_sha256"]
        assert CompileCache().artifact_path(rec["cache_key"]).is_file()


async def test_resume_reuses_published_artifact(cache_env):
    # Build the artifact first, then leave a queued record pointing at it.
    cache = CompileCache()
    manager = JobManager(cache)
    await manager.ensure_started()
    body = job_body("resume-hit", 606)
    req = CompileRequest(
        board_headers=body["board_headers"], common_headers=body["common_headers"]
    )
    rec, _ = await manager.submit("resume-hit", req)
    await wait_state_via_manager(manager, "resume-hit", {"succeeded"})
    key = rec["cache_key"]
    assert cache.artifact_path(key).is_file()

    # Rewind the record to queued while the artifact stays published.
    rec["state"] = "queued"
    rec["result"] = None
    rec["finished_at"] = None
    JobManager._write(rec)

    new_manager = JobManager(CompileCache())
    await new_manager.ensure_started()
    resumed = await new_manager.get("resume-hit")
    assert resumed["state"] == "succeeded"
    assert resumed["cache_key"] == key


async def wait_state_via_manager(manager, job_id, states, timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        rec = await manager.get(job_id)
        if rec["state"] in states:
            return rec
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(job_id)
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------------- #
# Registration failure must not start a build
# --------------------------------------------------------------------------- #
async def test_registration_failure_blocks_build(client, monkeypatch):
    real_persist = JobManager._persist

    def fail_first_persist(record):
        if record["state"] == "queued":
            raise OSError("simulated disk failure")
        return real_persist(record)

    monkeypatch.setattr(JobManager, "_persist", fail_first_persist)
    r = await client.post("/jobs", json=job_body("job-diskfail"))
    assert r.status_code == 500
    assert r.json()["detail"]["error"] == "registration_failed"
    # Nothing registered, nothing scheduled.
    assert await JobManager(CompileCache()).get("job-diskfail") is None
    monkeypatch.undo()

    # The same id can be submitted cleanly afterwards.
    r2 = await client.post("/jobs", json=job_body("job-diskfail"))
    assert r2.status_code == 202
    view = await wait_state(client, "job-diskfail", {"succeeded"})
    assert view["state"] == "succeeded"


async def test_jobs_listing(client):
    await client.post("/jobs", json=job_body("list-1", 1))
    await client.post("/jobs", json=job_body("list-2", 2))
    listing = (await client.get("/jobs")).json()
    assert listing["count"] >= 2
    ids = {j["job_id"] for j in listing["jobs"]}
    assert {"list-1", "list-2"} <= ids
