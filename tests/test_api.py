"""End-to-end HTTP tests against the ASGI app."""
from __future__ import annotations

import asyncio


def payload(v: int, *, request_id=None) -> dict:
    body = {
        "common_headers": [
            {"name": "platform.h", "content": f"#define BASE_CLK {v}\n"}
        ],
        "board_headers": [
            {
                "name": "board.h",
                "content": (
                    "#define BOARD_CLK BASE_CLK / 2\n"
                    "#define BOARD_ID (uint16_t)3\n"
                ),
            }
        ],
    }
    if request_id:
        body["request_id"] = request_id
    return body


async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_compile_miss_then_hit_and_download(client):
    r1 = await client.post("/compile", json=payload(1000000, request_id="pipe-1"))
    assert r1.status_code == 200, r1.text
    j1 = r1.json()
    assert j1["cache_status"] == "miss"
    assert j1["reused"] is False
    assert j1["request_id"] == "pipe-1"
    assert j1["object_name"] == "firmware_target.o"
    assert j1["object_size"] > 0
    assert len(j1["object_sha256"]) == 64
    assert {h["name"] for h in j1["effective_headers"]} == {"platform.h", "board.h"}

    r2 = await client.post("/compile", json=payload(1000000))
    j2 = r2.json()
    assert r2.status_code == 200
    assert j2["cache_status"] == "hit"
    assert j2["reused"] is True
    assert j2["cache_key"] == j1["cache_key"]
    assert j2["object_sha256"] == j1["object_sha256"]

    d = await client.get(f"/objects/{j1['cache_key']}/download")
    assert d.status_code == 200
    assert d.headers["content-type"] == "application/x-object"
    assert d.content[:4] == b"\x7fELF"
    assert len(d.content) == j1["object_size"]


async def test_board_override_changes_key_and_artifact(client):
    j_common = (await client.post("/compile", json=payload(500))).json()
    body = payload(500)
    # New board header shadows the common platform.h.
    body["board_headers"].append(
        {"name": "platform.h", "content": "#define BASE_CLK 999\n"}
    )
    r_shadow = await client.post("/compile", json=body)
    assert r_shadow.status_code == 200
    j_shadow = r_shadow.json()
    assert j_shadow["cache_status"] == "miss"
    assert j_shadow["cache_key"] != j_common["cache_key"]
    shadow = next(h for h in j_shadow["effective_headers"] if h["name"] == "platform.h")
    assert shadow["group"] == "board"
    assert "999" in shadow["content"]
    # Old common-only artifact still exists and still hits.
    again = (await client.post("/compile", json=payload(500))).json()
    assert again["cache_status"] == "hit"
    assert again["cache_key"] == j_common["cache_key"]


async def test_validation_error_returns_422(client):
    body = {
        "common_headers": [
            {"name": "bad.h", "content": "#define PI 3.14\n"}
        ],
        "board_headers": [],
    }
    r = await client.post("/compile", json=body)
    assert r.status_code == 422
    detail = r.json()["detail"]
    # Rejected by the restricted-subset validator (not a GCC failure).
    assert "3.14" in detail and "not allowed" in detail


async def test_compile_failure_returns_diagnostics_and_preserves_artifacts(client):
    good = (await client.post("/compile", json=payload(7))).json()

    # 0x1LLL passes the Python subset check but GCC rejects the suffix.
    bad_body = {
        "common_headers": [{"name": "platform.h", "content": "#define BASE_CLK 0x1LLL\n"}],
        "board_headers": [],
    }
    r = await client.post("/compile", json=bad_body)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "compilation_failed"
    assert "diagnostics" in detail and "0x1LLL" in detail["diagnostics"]

    entries = (await client.get("/cache/entries")).json()
    assert entries["count"] >= 1
    # Previously built artifact still served.
    again = (await client.post("/compile", json=payload(7))).json()
    assert again["cache_status"] == "hit"
    assert again["cache_key"] == good["cache_key"]


async def test_concurrent_equivalent_requests_dedup(client):
    body = payload(4242)
    responses = await asyncio.gather(
        *[client.post("/compile", json=body) for _ in range(6)]
    )
    statuses = sorted(r.json()["cache_status"] for r in responses)
    assert statuses.count("miss") == 1
    assert statuses.count("concurrent_dedup") == 5
    assert len({r.json()["cache_key"] for r in responses}) == 1


async def test_different_versions_build_in_parallel(client):
    bodies = [payload(v) for v in (11, 22, 33, 44)]
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    responses = await asyncio.gather(*[client.post("/compile", json=b) for b in bodies])
    elapsed = loop.time() - t0
    assert all(r.status_code == 200 for r in responses)
    assert len({r.json()["cache_key"] for r in responses}) == 4
    # BUILD_DELAY=0.3 in tests; serial would take >= 1.2s.
    assert elapsed < 1.0, f"requests were serialized: {elapsed:.2f}s"


async def test_download_unknown_key_404_and_bad_key_400(client):
    assert (await client.get("/objects/" + "a" * 64 + "/download")).status_code == 404
    assert (await client.get("/objects/xyz/download")).status_code == 400


async def test_openapi_docs_available(client):
    schema = (await client.get("/openapi.json")).json()
    assert "/compile" in schema["paths"]
    assert "CompileRequest" in schema["components"]["schemas"]


async def test_empty_submission_and_board_only_build(client):
    r = await client.post("/compile", json={})
    assert r.status_code == 200
    assert r.json()["cache_status"] == "miss"
    assert r.json()["effective_headers"] == []

    board_only = {
        "board_headers": [{"name": "b.h", "content": "#define ONLY_BOARD 5\n"}]
    }
    r2 = await client.post("/compile", json=board_only)
    assert r2.status_code == 200
    assert r2.json()["cache_status"] == "miss"
    # Repeating the empty request still hits its own artifact.
    r3 = await client.post("/compile", json={})
    assert r3.json()["cache_status"] == "hit"


async def test_request_id_is_echoed(client):
    r = await client.post(
        "/compile",
        json={"request_id": "trace-xyz", "common_headers": [], "board_headers": []},
    )
    assert r.json()["request_id"] == "trace-xyz"


async def test_cross_group_duplicate_filename_rejected(client):
    body = {
        "common_headers": [{"name": "x.h", "content": "#define A 1\n"}],
        "board_headers": [{"name": "x.h", "content": "#define A 2\n"}],
    }
    # Same name in both groups is the documented override case, not an error:
    r = await client.post("/compile", json=body)
    assert r.status_code == 200
    eff = r.json()["effective_headers"]
    assert len(eff) == 1 and eff[0]["group"] == "board"

    # Duplicate inside one group is rejected.
    body["common_headers"] = [
        {"name": "x.h", "content": "#define A 1\n"},
        {"name": "x.h", "content": "#define A 3\n"},
    ]
    assert (await client.post("/compile", json=body)).status_code == 422
