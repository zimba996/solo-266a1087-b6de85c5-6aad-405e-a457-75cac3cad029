"""Engine-level tests: cache keys, board override, dedup, parallelism, failures."""
from __future__ import annotations

import asyncio

from cc_cache import config
from cc_cache.cache import CompileCache
from cc_cache.models import CompileRequest, HeaderFile


def hdr(name: str, content: str) -> HeaderFile:
    return HeaderFile(name=name, content=content)


def req(common=None, board=None) -> CompileRequest:
    return CompileRequest(common_headers=common or [], board_headers=board or [])


# --------------------------------------------------------------------------- #
# Merge semantics
# --------------------------------------------------------------------------- #
def test_board_header_overrides_same_named_common():
    r = req(
        common=[hdr("platform.h", "#define CLK 100\n#define COMMON_ONLY 1\n")],
        board=[hdr("platform.h", "#define CLK 200\n")],
    )
    effective = CompileCache.merge_headers(r)
    # Exactly one surviving platform.h and it is the board variant.
    platform = [e for e in effective if e.name == "platform.h"]
    assert len(platform) == 1
    assert platform[0].group == "board"
    assert "CLK 200" in platform[0].content
    assert {e.name for e in effective} == {"platform.h"}


def test_key_changes_when_board_shadows_common(cache_env):
    common_only = req(common=[hdr("platform.h", "#define CLK 100\n")])
    shadowed = req(
        common=[hdr("platform.h", "#define CLK 100\n")],
        board=[hdr("platform.h", "#define CLK 200\n")],
    )
    k1 = CompileCache.compute_cache_key(CompileCache.merge_headers(common_only))
    k2 = CompileCache.compute_cache_key(CompileCache.merge_headers(shadowed))
    assert k1 != k2


def test_key_stable_for_equivalent_submissions_regardless_of_grouping(cache_env):
    # Same effective set, submitted differently, must hash identically.
    a = req(
        common=[hdr("a.h", "#define X 1\n")],
        board=[hdr("b.h", "#define Y 2\n")],
    )
    b = req(
        common=[hdr("a.h", "#define X 1\n"), hdr("b.h", "#define Y 2\n")],
    )
    # b.h comes from common in request b: effective group differs, so keys
    # intentionally differ (group is part of identity) ... but contents
    # identical + same group must be stable:
    c = req(
        board=[hdr("b.h", "#define Y 2\n")],
        common=[hdr("a.h", "#define X 1\n")],
    )
    ka = CompileCache.compute_cache_key(CompileCache.merge_headers(a))
    kc = CompileCache.compute_cache_key(CompileCache.merge_headers(c))
    assert ka == kc
    kb = CompileCache.compute_cache_key(CompileCache.merge_headers(b))
    assert kb != ka  # group tag matters


def test_key_changes_with_content_tiny_edits(cache_env):
    base = req(common=[hdr("h.h", "#define X 1\n")])
    edited = req(common=[hdr("h.h", "#define X 2\n")])
    k1 = CompileCache.compute_cache_key(CompileCache.merge_headers(base))
    k2 = CompileCache.compute_cache_key(CompileCache.merge_headers(edited))
    assert k1 != k2


# --------------------------------------------------------------------------- #
# Build / hit / miss
# --------------------------------------------------------------------------- #
async def test_miss_then_hit_returns_same_artifact(comp_cache):
    r = req(
        common=[hdr("platform.h", "#define BASE_CLK 1000000\n")],
        board=[hdr("board.h", "#define BOARD_ID 7\n#define DCLK BASE_CLK / 2\n")],
    )
    first = await comp_cache.get_or_build(r)
    assert first.ok and first.cache_status == "miss"
    assert first.object_path.is_file()

    second = await comp_cache.get_or_build(r)
    assert second.ok and second.cache_status == "hit"
    assert second.cache_key == first.cache_key
    assert second.object_path.read_bytes() == first.object_path.read_bytes()


async def test_distinct_versions_get_distinct_artifacts(comp_cache):
    r1 = req(common=[hdr("h.h", "#define V 1\n")])
    r2 = req(common=[hdr("h.h", "#define V 2\n")])
    o1 = await comp_cache.get_or_build(r1)
    o2 = await comp_cache.get_or_build(r2)
    assert o1.cache_key != o2.cache_key
    assert o1.object_path.read_bytes() != o2.object_path.read_bytes()


async def test_object_embeds_macro_values(comp_cache):
    r1 = req(common=[hdr("h.h", "#define MAGIC 0x11111111\n")])
    r2 = req(common=[hdr("h.h", "#define MAGIC 0x22222222\n")])
    o1 = await comp_cache.get_or_build(r1)
    o2 = await comp_cache.get_or_build(r2)
    b1, b2 = o1.object_path.read_bytes(), o2.object_path.read_bytes()
    assert b1 != b2


# --------------------------------------------------------------------------- #
# Concurrent dedup + parallel builds
# --------------------------------------------------------------------------- #
async def test_concurrent_equivalent_misses_compile_once(comp_cache):
    r = req(common=[hdr("h.h", "#define X 42\n")])
    results = await asyncio.gather(*[comp_cache.get_or_build(r) for _ in range(8)])
    statuses = sorted(o.cache_status for o in results)
    assert statuses.count("miss") == 1
    assert statuses.count("concurrent_dedup") == 7
    keys = {o.cache_key for o in results}
    assert len(keys) == 1
    blobs = {o.object_path.read_bytes() for o in results}
    assert len(blobs) == 1


async def test_different_versions_build_in_parallel(comp_cache):
    # With BUILD_DELAY=0.3 (conftest), sequential builds of 4 keys take
    # >= 1.2s; parallel builds stay well under that.
    requests = [req(common=[hdr("h.h", f"#define V {i}\n")]) for i in range(4)]
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    outcomes = await asyncio.gather(*[comp_cache.get_or_build(r) for r in requests])
    elapsed = loop.time() - t0
    assert all(o.ok and o.cache_status == "miss" for o in outcomes)
    assert len({o.cache_key for o in outcomes}) == 4
    assert elapsed < 1.0, f"builds did not run in parallel: {elapsed:.2f}s"


async def test_failed_build_keeps_existing_artifact(comp_cache, monkeypatch):
    good = req(common=[hdr("h.h", "#define V 1\n")])
    ok = await comp_cache.get_or_build(good)
    good_blob = ok.object_path.read_bytes()

    # An existing artifact keeps serving even while the toolchain is broken.
    monkeypatch.setattr(config, "GCC_BIN", "false")
    other = req(common=[hdr("h.h", "#define V 2\n")])
    failed = await comp_cache.get_or_build(other)
    assert not failed.ok
    assert "exit 1" in failed.diagnostics
    assert not comp_cache.artifact_path(failed.cache_key).exists()
    # The previously cached key is untouched on disk.
    assert ok.object_path.read_bytes() == good_blob

    # Restore toolchain: old artifact intact, previously failed key now builds.
    monkeypatch.setattr(config, "GCC_BIN", "gcc")
    retry = await comp_cache.get_or_build(other)
    assert retry.ok and retry.cache_status == "miss"
    assert ok.object_path.read_bytes() == good_blob


async def test_gcc_rejects_bad_integer_and_diagnostics_returned(comp_cache):
    # Passes the Python subset (hex digits + L/U suffix) but GCC rejects
    # the triple-L suffix.
    r = req(common=[hdr("h.h", "#define BAD 0x1LLL\n")])
    out = await comp_cache.get_or_build(r)
    assert not out.ok
    assert out.diagnostics and "gcc stderr" in out.diagnostics
    assert "0x1LLL" in out.diagnostics
    assert not comp_cache.artifact_path(out.cache_key).exists()


async def test_cache_persists_across_cache_instances(cache_env):
    r = req(common=[hdr("h.h", "#define V 9\n")])
    c1 = CompileCache()
    out1 = await c1.get_or_build(r)
    assert out1.cache_status == "miss"

    c2 = CompileCache()  # fresh locks, same on-disk roots
    out2 = await c2.get_or_build(r)
    assert out2.cache_status == "hit"
    assert out2.cache_key == out1.cache_key
