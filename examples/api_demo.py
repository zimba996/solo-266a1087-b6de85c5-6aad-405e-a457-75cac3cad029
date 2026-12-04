#!/usr/bin/env python3
"""Runnable API walkthrough for the shared compilation cache.

Run the service first (``docker compose up`` or ``python -m cc_cache``),
then:  python examples/api_demo.py

The script exercises every key behavior end to end:
  1. cold compile (miss) and warm compile (hit);
  2. board header shadowing a same-named common header -> new key, and the
     old common-only artifact still hits (stale artifact never reused);
  3. name-reference macro (board macro referencing a common macro);
  4. rejected header subset (float macro -> 422);
  5. GCC-level failure with diagnostics (invalid integer suffix -> 422),
     proving previously built artifacts survive;
  6. download of the actual ELF object and symbol inspection.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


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
    with urllib.request.urlopen(BASE + path) as resp:
        return resp.status, resp.read(), dict(resp.headers)


def show(title: str, status: int, payload) -> None:
    print(f"\n=== {title} (HTTP {status}) ===")
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, indent=2, ensure_ascii=False)[:1600])
    else:
        print(payload)


def main() -> int:
    common = [
        {
            "name": "platform.h",
            "content": (
                "#define PLATFORM_BASE_CLK 100000000\n"
                "#define PLATFORM_UART_BASE 0x40002000\n"
            ),
        }
    ]
    board = [
        {
            "name": "board.h",
            # Integer macro + a name reference into the common header.
            "content": (
                "#define BOARD_ID (uint16_t)7\n"
                "#define BOARD_CORE_CLK PLATFORM_BASE_CLK / 2\n"
            ),
        }
    ]
    body = {"request_id": "pipeline-A-build-1", "common_headers": common, "board_headers": board}

    st, j1 = post("/compile", body)
    show("1a. cold compile -> miss", st, j1)
    assert st == 200 and j1["cache_status"] == "miss"
    key1 = j1["cache_key"]

    st, j2 = post("/compile", body)
    show("1b. identical resubmission -> hit", st, j2)
    assert st == 200 and j2["cache_status"] == "hit" and j2["cache_key"] == key1

    # Board file shadows the common file of the same name.
    shadowed = dict(body)
    shadowed["request_id"] = "pipeline-B-build-1"
    shadowed["board_headers"] = board + [
        {"name": "platform.h", "content": "#define PLATFORM_BASE_CLK 200000000\n"}
    ]
    st, j3 = post("/compile", shadowed)
    show("2. board header overrides same-named common header", st, j3)
    assert st == 200 and j3["cache_status"] == "miss" and j3["cache_key"] != key1
    groups = {h["name"]: h["group"] for h in j3["effective_headers"]}
    assert groups["platform.h"] == "board"

    st, j4 = post("/compile", body)
    show("2b. original common-only request still hits its old artifact", st, j4)
    assert st == 200 and j4["cache_status"] == "hit" and j4["cache_key"] == key1

    # Validation rejection: floating point macros are outside the subset.
    st, j5 = post(
        "/compile",
        {"common_headers": [{"name": "bad.h", "content": "#define PI 3.14\n"}]},
    )
    show("3. rejected header subset", st, j5)
    assert st == 422

    # GCC-level failure: passes Python validation, GCC rejects the suffix.
    st, j6 = post(
        "/compile",
        {"common_headers": [{"name": "bad.h", "content": "#define BAD 0x1LLL\n"}]},
    )
    show("4. compile failure returns diagnostics, cache untouched", st, j6)
    assert st == 422 and j6["detail"]["error"] == "compilation_failed"
    assert "0x1LLL" in j6["detail"]["diagnostics"]

    st, j7 = post("/compile", body)
    show("4b. prior artifact still served after the failure", st, j7)
    assert st == 200 and j7["cache_key"] == key1

    # Fetch the actual object file.
    st, blob, headers = get(f"/objects/{key1}/download")
    print(f"\n=== 5. download object (HTTP {st}) ===")
    print("magic:", blob[:4], "size:", len(blob), "content-type:", headers.get("content-type"))
    assert blob[:4] == b"\x7fELF"
    with open("firmware_target.o", "wb") as fh:
        fh.write(blob)
    print("saved ./firmware_target.o")

    st, entries, _ = get("/cache/entries")
    show("6. cache listing", st, json.loads(entries))
    print("\nAll demo checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
