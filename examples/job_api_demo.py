#!/usr/bin/env python3
"""Runnable walkthrough for the background compilation job API.

CI pipelines can disconnect right after accepting a build: submit a job with
a self-assigned job id, then poll for the result later. Start the service
first (``docker compose up`` or ``python -m cc_cache``), then:

    python examples/job_api_demo.py [base_url]

Demonstrated end to end:
  1. submit a background job -> HTTP 202 before the build finishes;
  2. poll GET /jobs/{id} through queued/running into a terminal state, then
     download the object with the published key;
  3. idempotent resubmission of the *same bytes* under the same id
     (``status=resubmitted``, same job, no rebuild);
  4. a changed payload under the same id -> HTTP 409 conflict, including a
     case where the cache key is identical but the submission bytes differ;
  5. equivalent jobs (same cache key) submitted together share one build;
  6. a failing job finishes "failed" with full GCC diagnostics, and a later
     *new* job id is allowed to build the same key again.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def post(path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def get(path: str):
    try:
        with urllib.request.urlopen(BASE + path) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def show(title: str, status: int, payload) -> None:
    print(f"\n=== {title} (HTTP {status}) ===")
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, indent=2, ensure_ascii=False)[:1800])
    else:
        print(payload)


def poll(job_id: str, interval: float = 0.2, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        st, raw = get(f"/jobs/{job_id}")
        assert st == 200, raw
        view = json.loads(raw)
        if view["state"] != last:
            print(f"  job {job_id}: {last or 'submitted'} -> {view['state']}")
            last = view["state"]
        if view["state"] in {"succeeded", "failed"}:
            return view
        time.sleep(interval)
    raise TimeoutError(job_id)


def good_headers(v: int = 1000000) -> dict:
    return {
        "common_headers": [
            {"name": "platform.h", "content": f"#define PLATFORM_BASE_CLK {v}\n"}
        ],
        "board_headers": [
            {
                "name": "board.h",
                "content": (
                    "#define BOARD_ID (uint16_t)7\n"
                    "#define BOARD_CORE_CLK PLATFORM_BASE_CLK / 2\n"
                ),
            }
        ],
    }


def main() -> int:
    suffix = str(int(time.time()))

    # 1. Submit and poll a background job like a reconnecting CI client.
    job_id = f"ci-demo-{suffix}"
    st, ack = post("/jobs", {"job_id": job_id, **good_headers()})
    show("1. submit background job", st, ack)
    assert st == 202 and ack["status"] == "accepted" and ack["job_id"] == job_id

    view = poll(job_id)
    show("1b. terminal job view", 200, view)
    assert view["state"] == "succeeded"
    assert view["result"]["object_sha256"] and view["result"]["download_url"]

    st, blob = get(view["result"]["download_url"])
    print(f"\n=== 1c. download artifact (HTTP {st}) ===")
    print("magic:", blob[:4], "bytes:", len(blob))
    assert st == 200 and blob[:4] == b"\x7fELF"

    # 2. Same id, byte-identical payload: original job, no rebuild.
    st, again = post("/jobs", {"job_id": job_id, **good_headers()})
    show("2. identical resubmission reuses the job", st, again)
    assert st == 202 and again["status"] == "resubmitted"
    assert again["cache_key"] == view["cache_key"]

    # 3a. Same id, different content -> 409.
    st, conflict = post("/jobs", {"job_id": job_id, **good_headers(2000000)})
    show("3a. changed payload under same id -> conflict", st, conflict)
    assert st == 409 and conflict["detail"]["error"] == "job_conflict"

    # 3b. Same cache key but different wire bytes (reordered header list):
    #     still a conflict -- identity is the submission, not the cache key.
    ref_id = f"ci-demo-ref-{suffix}"
    ref_headers = {
        "common_headers": [
            {"name": "extra.h", "content": "#define EXTRA 1\n"},
            {"name": "platform.h",
             "content": "#define PLATFORM_BASE_CLK 1000000\n"},
        ],
        "board_headers": [],
    }
    st, ref_ack = post("/jobs", {"job_id": ref_id, **ref_headers})
    assert st == 202, ref_ack
    poll(ref_id)

    # Same two headers in reverse order: merged effective set and cache key
    # are identical, but the submitted bytes differ.
    reordered = {
        "common_headers": list(reversed(ref_headers["common_headers"])),
        "board_headers": [],
    }
    st, rev_ack = post("/jobs", {"job_id": f"ci-demo-rev-{suffix}", **reordered})
    assert st == 202 and rev_ack["cache_key"] == ref_ack["cache_key"]
    poll(f"ci-demo-rev-{suffix}")

    # Reusing the ORIGINAL id with the reordered bytes is a conflict.
    st3, conflict2 = post("/jobs", {"job_id": ref_id, **reordered})
    show("3b. same cache key, different submission bytes -> conflict", st3, conflict2)
    assert st3 == 409 and conflict2["detail"]["error"] == "job_conflict"

    # 4. Equivalent jobs submitted in one burst share a single build.
    share_bodies = [
        {"job_id": f"ci-share-{suffix}-{i}", **good_headers(777001)}
        for i in range(4)
    ]
    acks = [post("/jobs", b) for b in share_bodies]
    assert all(code == 202 for code, _ in acks)
    views = [poll(b["job_id"]) for b in share_bodies]
    keys = {v["cache_key"] for v in views}
    hashes = {v["result"]["object_sha256"] for v in views}
    print(f"\n=== 4. shared in-flight build: {len(keys)} key, "
          f"{len(hashes)} artifact for {len(views)} jobs ===")
    assert len(keys) == 1 and len(hashes) == 1
    assert all(v["state"] == "succeeded" for v in views)

    # 5. Failing job: full diagnostics; a new id may retry the same key.
    fail_id = f"ci-fail-{suffix}"
    fail_body = {
        "job_id": fail_id,
        "common_headers": [
            {"name": "platform.h", "content": "#define PLATFORM_BASE_CLK 0x1LLL\n"}
        ],
        "board_headers": [],
    }
    st, fail_ack = post("/jobs", fail_body)
    assert st == 202, fail_ack
    failed = poll(fail_id)
    show("5. failed job with full GCC diagnostics", 200, failed)
    assert failed["state"] == "failed" and "0x1LLL" in failed["result"]["diagnostics"]
    failed_key = failed["cache_key"]

    retry_id = f"ci-retry-{suffix}"
    st, retry_ack = post("/jobs", {
        "job_id": retry_id,
        "common_headers": fail_body["common_headers"],
        "board_headers": fail_body["board_headers"],
    })
    assert st == 202
    retried = poll(retry_id)
    print(f"\n=== 5b. new job id retries the failed key "
          f"({retried['state']}) ===")
    assert retried["cache_key"] == failed_key and retried["state"] == "failed"

    st, listing = get("/jobs")
    print(f"\n=== 6. job registry listing (HTTP {st}) ===")
    print("total jobs:", json.loads(listing)["count"])
    print("\nAll job API demo checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
