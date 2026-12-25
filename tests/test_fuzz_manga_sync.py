"""Adversarial edge-case, security, GCC MurmurHash2, and deterministic fuzz tests for crosspoint-manga-sync v2.0.0.

Tests are organized into:
1. Verification, security, resilience, and deterministic fuzz suites.
2. Verified regression tests (`test_bug01_*` .. `test_bug10_*`) guarding fixed protocol, matching, and state bugs.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import random
import urllib.parse
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import _is_safe_rel_path, create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import (
    ChapterSpan,
    ReadingProgress,
    VolumeSnapshot,
    crosspoint_book_path,
    crosspoint_progress_path,
    decode_progress_bin,
    encode_progress_bin,
    is_prefix_append_compatible,
    libstdcxx_hash_bytes_32,
    locate_chapter_for_page,
    page_index_from_bp,
    page_index_from_percent,
    rel_path_from_book_path,
    resolve_volume_change_progress,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo, safe_folder_name
from crosspoint_manga_sync.suwayomi import (
    chunk_chapters,
    find_manga_download_dir,
    match_downloaded_chapters,
    process_series_sync,
    run_sync_once,
)


def _make_cbz(path: Path, n_pages: int = 2, *, fill: int = 175) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(n_pages):
            im = Image.new("L", (400, 600), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([30, 30, 370, 570], fill=fill, outline=10, width=4)
            dr.rectangle([90, 120, 310, 480], fill=30)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{i + 1:03d}.png", buf.getvalue())
    return path


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base: dict = dict(
        suwayomi_url="",
        web_pass="testpw",
        public_url="https://sync.example.com",
        downloads_dir=tmp_path / "downloads",
        manual_dir=tmp_path / "manual",
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        xtc_width=200,
        xtc_height=300,
        encode_workers=1,
    )
    base.update(overrides)
    return Settings(**base)


# =============================================================================
# 1. VERIFICATION, SECURITY, RESILIENCE & DETERMINISTIC FUZZ TESTS (PASSING)
# =============================================================================


def test_gcc_libstdcxx_murmurhash2_exact_vectors() -> None:
    """Verify bit-exact match against GCC libstdc++ 32-bit `_Hash_bytes` (MurmurHash2, seed=0xC70F6907).

    Golden values verified directly by compiling GCC `libstdc++-v3/libsupc++/hash_bytes.cc` 32-bit
    `_Hash_bytes` with `gcc -O2` across lengths 0..5, high-bit bytes, ASCII paths, and 35-byte UTF-8 paths.
    """
    golden: list[tuple[bytes, int]] = [
        (b"", 3990065800),
        (b"a", 2167009006),
        (b"ab", 2805137849),
        (b"abc", 3350977461),
        (b"abcd", 804720481),
        (b"abcde", 730143326),
        (b"/Manga/Sky Pirates/Vol 01.xtc", 1884089576),
        (b"/Manga/Test Series/Vol 01.xtc", 453349517),
        ("/Manga/星屑の旅人/Vol 01.xtc".encode("utf-8"), 1393676541),
        (b"/Manga/Iron Runner/Vol 12.xtch", 2705839028),
        (b"/Manga/01234567890123456789012345/V.xtc", 2977925753),
        # Exact 35-byte UTF-8 CrossPoint paths
        ("/Manga/星屑の旅人!/Vol 01.xtch".encode("utf-8"), 3905743785),
        ("/Manga/星屑の旅人/Vol 001.xtch".encode("utf-8"), 1753344098),
        # High-bit bytes (verify unsigned char tail promotion, no sign extension!)
        (b"\xff", 913576891),
        (b"\xfe\xff", 1311195702),
        (b"\xfd\xfe\xff", 2463835437),
        (b"\xfc\xfd\xfe\xff", 848855571),
        (b"\xfb\xfc\xfd\xfe\xff", 561808647),
    ]
    assert len("/Manga/星屑の旅人!/Vol 01.xtch".encode("utf-8")) == 35
    assert len("/Manga/星屑の旅人/Vol 001.xtch".encode("utf-8")) == 35

    for data, expected in golden:
        assert libstdcxx_hash_bytes_32(data) == expected, f"Hash mismatch for {data!r}"

    assert crosspoint_book_path("星屑の旅人/Vol 001.xtch") == "/Manga/星屑の旅人/Vol 001.xtch"
    assert crosspoint_progress_path("星屑の旅人/Vol 001.xtch") == "/.crosspoint/xtc_1753344098/progress.bin"


def test_aborted_download_stream_does_not_mark_downloaded(tmp_path: Path) -> None:
    """A client disconnecting mid-stream must NOT trigger `mark_downloaded`."""

    async def _run() -> None:
        cfg = _make_settings(tmp_path)
        vol_path = cfg.output_dir / "BigSeries" / "Vol 01.xtc"
        vol_path.parent.mkdir(parents=True, exist_ok=True)
        # 256 KB (> 64 KB chunk size -> 4 chunks)
        vol_path.write_bytes(b"XTC\x00" + b"\xab" * (256 * 1024 - 4))

        small_path = cfg.output_dir / "SmallSeries" / "Vol 01.xtc"
        small_path.parent.mkdir(parents=True, exist_ok=True)
        small_path.write_bytes(b"XTC\x00" + b"\xcd" * 1020)

        app = create_app(cfg, enable_background_sync=False)
        st: SyncState = app.state.sync_state
        tok: str = app.state.api_secret

        v_big = VolumeInfo(
            1, "Vol 01.xtc", "BigSeries/Vol 01.xtc", vol_path, "1", "1", 1, 10, vol_path.stat().st_size, "sig_big", 1.0
        )
        v_sm = VolumeInfo(
            1, "Vol 01.xtc", "SmallSeries/Vol 01.xtc", small_path, "1", "1", 1, 10, small_path.stat().st_size, "sig_sm", 1.0
        )
        st.series_map["BigSeries"] = SeriesInfo("BigSeries", "BigSeries", "A", "ONGOING", "manual", None, False, 1, [v_big])
        st.series_map["SmallSeries"] = SeriesInfo("SmallSeries", "SmallSeries", "A", "ONGOING", "manual", None, False, 1, [v_sm])

        # Case 1: Multi-chunk client disconnect after first 64 KB chunk
        chunks: list[int] = []
        disconnected = asyncio.Event()

        async def receive() -> dict:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body":
                chunks.append(len(message.get("body", b"")))
                if len(chunks) == 1:
                    disconnected.set()
                    await asyncio.sleep(0.01)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/s/{tok}/files/BigSeries/Vol 01.xtc",
            "raw_path": f"/s/{tok}/files/BigSeries/Vol%2001.xtc".encode(),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        }
        await app(scope, receive, send)
        assert chunks == [65536]
        assert "BigSeries/Vol 01.xtc" not in st.synced_volumes
        assert "BigSeries" not in st.tracked_series

        # Case 2: Small file (<64 KB) socket reset while sending first chunk
        disc2 = asyncio.Event()

        async def receive2() -> dict:
            await disc2.wait()
            return {"type": "http.disconnect"}

        async def send2(message: dict) -> None:
            if message["type"] == "http.response.body":
                disc2.set()
                raise ConnectionResetError("peer reset")

        scope2 = dict(
            scope,
            path=f"/s/{tok}/files/SmallSeries/Vol 01.xtc",
            raw_path=f"/s/{tok}/files/SmallSeries/Vol%2001.xtc".encode(),
        )
        with pytest.raises(ConnectionResetError):
            await app(scope2, receive2, send2)
        assert "SmallSeries/Vol 01.xtc" not in st.synced_volumes
        assert "SmallSeries" not in st.tracked_series

    asyncio.run(_run())


def test_security_url_encoded_traversal_and_symlink_escape_blocked(tmp_path: Path) -> None:
    """Block URL-encoded/double-encoded traversal, NUL/control bytes, and external symlinks in output_dir."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Demo Comic" / "01.cbz", 2)

    # Broken symlink in manual_dir must be ignored gracefully during sync
    (cfg.manual_dir / "Demo Comic" / "broken.cbz").symlink_to(tmp_path / "does_not_exist.cbz")

    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    tok = app.state.api_secret

    # External secret file & symlink inside output_dir pointing outside output_dir
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_DATA", encoding="utf-8")
    escape_link = cfg.output_dir / "Demo Comic" / "Vol 99.xtc"
    escape_link.symlink_to(outside_secret)

    client = TestClient(app)

    # External symlink MUST be rejected (never read outside output_dir)
    r_sym = client.get(f"/s/{tok}/files/Demo%20Comic/Vol%2099.xtc")
    assert r_sym.status_code in (400, 404)
    assert b"TOP_SECRET_DATA" not in r_sym.content

    # Encoded traversal, double-encoding, NUL bytes, control chars, malformed sidecars
    attack_paths = [
        "%2e%2e%2fconfig%2fsecret.txt",
        "%252e%252e%252fconfig%252fsecret.txt",
        "Demo%20Comic/%2e%2e%2f%2e%2e%2foutside_secret.txt",
        "Demo%20Comic/Vol%2001.xtc%00.meta.json",
        "Demo%20Comic/Vol%2001.xtc%0a.meta.json",
        "Demo%20Comic/Vol%2001.xtc%0d",
        "Demo%20Comic/.meta.json",
        "Demo%20Comic/%5cVol%2001.xtc",
        "Demo%20Comic/%2e/Vol%2001.xtc",
        "%2e/Vol%2001.xtc",
    ]
    for payload in attack_paths:
        resp = client.get(f"/s/{tok}/files/{payload}")
        assert resp.status_code in (400, 404), f"Expected 400/404 for {payload!r}, got {resp.status_code}"
        assert b"TOP_SECRET_DATA" not in resp.content


def test_unicode_series_download_and_progress_roundtrip(tmp_path: Path) -> None:
    """Unicode series titles work end-to-end across sync, download, progress events, and MurmurHash2."""
    cfg = _make_settings(tmp_path)
    title = "Café Manga — 星屑"
    _make_cbz(cfg.manual_dir / title / "ch01.cbz", 3)
    _make_cbz(cfg.manual_dir / title / "ch02.cbz", 3)

    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    tok = app.state.api_secret
    st: SyncState = app.state.sync_state

    slug = safe_folder_name(title)
    assert slug in st.series_map
    vol = st.series_map[slug].volumes[0]

    client = TestClient(app)
    encoded_rel = "/".join(urllib.parse.quote(p) for p in vol.rel_path.split("/"))
    r_dl = client.get(f"/s/{tok}/files/{encoded_rel}")
    assert r_dl.status_code == 200 and r_dl.content[:4] == b"XTC\x00"

    # Record progress via reader.exit with Unicode path
    r_ev = client.post(
        f"/s/{tok}/events/progress",
        json={"id": "u-1", "ts": 1700000010, "book": f"/Manga/{vol.rel_path}", "percent": 75, "source": "reader.exit"},
    )
    assert r_ev.status_code == 200
    assert r_ev.json()["recorded"]["chapter_name"] == "ch02"


def test_progress_event_boundary_values_zero_hundred_and_malformed(tmp_path: Path) -> None:
    """Boundary values (0, 100, 10000, NaN, empty/non-numeric strings) behave cleanly without 500s."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Bounds" / "ch01.cbz", 4)
    _make_cbz(cfg.manual_dir / "Bounds" / "ch02.cbz", 4)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    tok = app.state.api_secret
    book = "/Manga/Bounds/Vol 01.xtc"

    client = TestClient(app)
    client.get(f"/s/{tok}/files/Bounds/Vol%2001.xtc")

    # percent=0 and end_progress_bp=0 MUST NOT be ignored as falsy
    r0 = client.post(f"/s/{tok}/events/progress", json={"id": "b0", "ts": 100, "book": book, "percent": 0})
    assert r0.status_code == 200 and r0.json()["recorded"]["page_in_volume"] == 0

    r100 = client.post(f"/s/{tok}/events/progress", json={"id": "b1", "ts": 101, "book": book, "percent": 100})
    assert r100.status_code == 200 and r100.json()["recorded"]["page_in_volume"] == 7

    rbp0 = client.post(f"/s/{tok}/events/session", json={"id": "b2", "ts": 102, "book": book, "end_progress_bp": 0})
    assert rbp0.status_code == 200 and rbp0.json()["recorded"]["page_in_volume"] == 0

    rbp10k = client.post(f"/s/{tok}/events/session", json={"id": "b3", "ts": 103, "book": book, "end_progress_bp": 10000})
    assert rbp10k.status_code == 200 and rbp10k.json()["recorded"]["page_in_volume"] == 7

    # String "NaN" and non-numeric strings cleanly ignored (no 500)
    for bad in ("NaN", "nan", "abc", "", None):
        r_bad_p = client.post(f"/s/{tok}/events/progress", json={"book": book, "percent": bad})
        assert r_bad_p.status_code == 200 and r_bad_p.json().get("ignored") is True
        r_bad_s = client.post(f"/s/{tok}/events/session", json={"book": book, "end_progress_bp": bad})
        assert r_bad_s.status_code == 200 and r_bad_s.json().get("ignored") is True


def test_duplicate_chapter_names_across_volumes_do_not_clobber_active_vol2(tmp_path: Path) -> None:
    """If both Vol 01 and Vol 02 have an 'Extra' chapter, Vol 02's own progress is never overwritten by Vol 01."""
    st = SyncState(tmp_path / "state.json")
    v1_old = VolumeSnapshot(
        "s1_old",
        20,
        (ChapterSpan("Chapter 1", "1", 0, 9), ChapterSpan("Extra", "ex1", 10, 19)),
    )
    v2_cur = VolumeSnapshot(
        "s2_cur",
        30,
        (ChapterSpan("Chapter 2", "2", 0, 19), ChapterSpan("Extra", "ex2", 20, 29)),
    )
    st.synced_volume_snapshots["Dup/Vol 01.xtc"] = v1_old
    st.synced_volume_snapshots["Dup/Vol 02.xtc"] = v2_cur
    st.reading_progress["Dup/Vol 01.xtc"] = ReadingProgress("Dup/Vol 01.xtc", "s1_old", "Extra", "ex1", 1, 14, 4, 20, 100.0)
    st.reading_progress["Dup/Vol 02.xtc"] = ReadingProgress("Dup/Vol 02.xtc", "s2_cur", "Chapter 2", "2", 0, 12, 12, 30, 200.0)

    vol1_new = VolumeInfo(
        1, "Vol 01.xtc", "Dup/Vol 01.xtc", tmp_path / "v1.xtc", "1", "1", 1, 10, 100, "s1_new", 1.0,
        [ChapterSpan("Chapter 1", "1", 0, 9)],
    )
    vol2_live = VolumeInfo(
        2, "Vol 02.xtc", "Dup/Vol 02.xtc", tmp_path / "v2.xtc", "2", "ex2", 2, 30, 100, "s2_cur", 1.0,
        list(v2_cur.chapters),
    )
    series = SeriesInfo("Dup", "Dup", "A", "ONGOING", "manual", None, False, 3, [vol1_new, vol2_live])

    # Vol 02 is unchanged -> its own progress MUST stay untouched!
    remap_v2 = st.remap_for_volume(series, vol2_live)
    assert remap_v2.action == "unchanged" and not remap_v2.needs_reset
    assert remap_v2.target_page == 12


def test_deterministic_fuzz_progress_and_remap_invariants() -> None:
    """Seeded deterministic fuzzing of percent/bp inversion, progress.bin codec, and volume-change remapping."""
    rng = random.Random(0xC70F6907)

    # 1) Exhaustive + randomized percent and bp bounds & monotonicity
    for pc in (1, 2, 3, 7, 13, 50, 99, 100, 101, 250, 350, 1000):
        prev_p = -1
        for pct in range(0, 101):
            p = page_index_from_percent(pct, pc)
            assert 0 <= p < pc
            assert p >= prev_p
            prev_p = p

        for _ in range(25):
            page = rng.randrange(pc)
            bp_round = round(((page + 1) * 10000) / pc)
            bp_floor = ((page + 1) * 10000) // pc
            inv_r = page_index_from_bp(bp_round, pc)
            inv_f = page_index_from_bp(bp_floor, pc)
            assert 0 <= inv_r < pc and abs(inv_r - page) <= 1
            assert 0 <= inv_f < pc and abs(inv_f - page) <= 1

    # 2) progress.bin codec clamping & exact roundtrip
    for _ in range(100):
        val = rng.randint(0, 0xFFFFFFFF)
        raw = encode_progress_bin(val)
        assert len(raw) == 4
        assert decode_progress_bin(raw) == val
    assert decode_progress_bin(encode_progress_bin(-999)) == 0
    assert decode_progress_bin(encode_progress_bin(0x1_0000_0005)) == 0xFFFFFFFF

    # 3) Randomized volume-change remapping invariants (200 trials)
    for trial in range(200):
        n_ch = rng.randint(1, 12)
        old_chaps: list[ChapterSpan] = []
        cursor = 0
        for c in range(1, n_ch + 1):
            length = rng.randint(1, 30)
            old_chaps.append(ChapterSpan(f"Chapter {c}", str(c), cursor, cursor + length - 1))
            cursor += length
        old_total = cursor
        old_snap = VolumeSnapshot(f"sig_old_{trial}", old_total, tuple(old_chaps))

        active_page = rng.randrange(old_total)
        loc = locate_chapter_for_page(old_chaps, active_page)
        assert loc is not None
        active_idx, active_ch = loc
        prog = ReadingProgress(
            rel_path="Fuzz/Vol 01.xtc",
            volume_signature=old_snap.signature,
            chapter_name=active_ch.name,
            chapter_label=active_ch.label,
            chapter_index=active_idx,
            page_in_volume=active_page,
            page_in_chapter=active_page - active_ch.start_page,
            total_pages=old_total,
            updated_at=1000.0 + trial,
        )

        # Invariant A: unchanged signature -> unchanged
        res_same = resolve_volume_change_progress(prog, old_snap, "Fuzz/Vol 01.xtc", old_snap.signature, old_chaps, old_total)
        assert res_same.action == "unchanged" and not res_same.needs_reset and res_same.target_page == active_page

        # Invariant B: append-only growth -> append_preserved, exact page kept
        extra_len = rng.randint(1, 20)
        appended = old_chaps + [ChapterSpan(f"Chapter {n_ch + 1}", str(n_ch + 1), old_total, old_total + extra_len - 1)]
        res_app = resolve_volume_change_progress(
            prog, old_snap, "Fuzz/Vol 01.xtc", f"sig_app_{trial}", appended, old_total + extra_len
        )
        assert res_app.action == "append_preserved" and not res_app.needs_reset and res_app.target_page == active_page

        # Invariant C: mutate page count of a chapter <= active_idx -> MUST revert to active chapter start_page
        mut_idx = rng.randint(0, active_idx)
        rebuilt: list[ChapterSpan] = []
        rc = 0
        for idx, ch in enumerate(old_chaps):
            old_len = ch.end_page - ch.start_page + 1
            new_len = (old_len + rng.choice([-1, 1, 2, 3])) if idx == mut_idx else old_len
            if new_len == old_len or new_len < 1:
                new_len = old_len + 1
            rebuilt.append(ChapterSpan(ch.name, ch.label, rc, rc + new_len - 1))
            rc += new_len
        res_mut = resolve_volume_change_progress(prog, old_snap, "Fuzz/Vol 01.xtc", f"sig_mut_{trial}", rebuilt, rc)
        assert res_mut.action == "revert_chapter_start"
        assert res_mut.needs_reset is True
        assert res_mut.target_page == rebuilt[active_idx].start_page
        assert 0 <= res_mut.target_page < rc


def test_deterministic_fuzz_path_traversal_rejection() -> None:
    """Randomized traversal, control-char, and backslash payloads are always rejected by `_is_safe_rel_path`."""
    rng = random.Random(42)
    bad_tokens = ["..", "\\", "\x00", "\n", "\r", "\x1f", "\t"]
    for _ in range(150):
        a = "".join(rng.choices("abcXYZ0123 _-", k=rng.randint(1, 12)))
        b = "".join(rng.choices("abcXYZ0123 _-.", k=rng.randint(1, 12)))
        tok = rng.choice(bad_tokens)
        candidate = f"{a}{tok}/{b}" if rng.random() < 0.5 else f"{a}/{b}{tok}"
        assert _is_safe_rel_path(candidate) is False


# =============================================================================
# 2. VERIFIED REGRESSION TESTS (FIXED PROTOCOL, MATCHING & STATE BUGS)
# =============================================================================


def test_bug01_bundle_download_order_preserves_meta_progress_dest_and_multi_vol_resets(tmp_path: Path) -> None:
    """Regression guard: CrossPoint downloads `files` in exact bundle order (`Vol 01.xtc` before `.meta.json`).

    Ensures:
    1) `Vol 01.xtc.meta.json` still carries `progress_dest` and `target_page` after `Vol 01.xtc` streams.
    2) Multi-volume bundles preserve unapplied sibling resets in `GET /progress-sync` for companion `plugin.js`.
    """
    cfg = _make_settings(tmp_path, chapters_per_volume=2)
    app = create_app(cfg, enable_background_sync=False)
    st: SyncState = app.state.sync_state
    tok: str = app.state.api_secret
    client = TestClient(app)

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 3)
    ch2 = _make_cbz(tmp_path / "src/ch2.cbz", 4)
    ch3 = _make_cbz(tmp_path / "src/ch3.cbz", 3)
    ch4 = _make_cbz(tmp_path / "src/ch4.cbz", 4)

    series = process_series_sync(
        cfg, st, "MultiVol", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", ch1), ("Chapter 2", "2", ch2), ("Chapter 3", "3", ch3), ("Chapter 4", "4", ch4)],
    )
    assert series is not None and len(series.volumes) == 2
    v1, v2 = series.volumes

    # Initial download of both volumes
    assert client.get(f"/s/{tok}/files/{v1.rel_path}").status_code == 200
    assert client.get(f"/s/{tok}/files/{v2.rel_path}").status_code == 200

    # Reader reads mid-Chapter 2 in Vol 01 (page 5/7) AND mid-Chapter 4 in Vol 02 (page 5/7)
    bp = round((6 * 10000) / 7)
    assert client.post(
        f"/s/{tok}/events/session", json={"id": "m1", "ts": 1000, "book": f"/Manga/{v1.rel_path}", "end_progress_bp": bp}
    ).status_code == 200
    assert client.post(
        f"/s/{tok}/events/session", json={"id": "m2", "ts": 1001, "book": f"/Manga/{v2.rel_path}", "end_progress_bp": bp}
    ).status_code == 200

    # Rebuild BOTH volumes with layout changes (Ch 1 grows 3->5p, Ch 3 grows 3->6p)
    ch1_v2 = _make_cbz(tmp_path / "src/ch1_v2.cbz", 5)
    ch3_v2 = _make_cbz(tmp_path / "src/ch3_v2.cbz", 6)
    series_v2 = process_series_sync(
        cfg, st, "MultiVol", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", ch1_v2), ("Chapter 2", "2", ch2), ("Chapter 3", "3", ch3_v2), ("Chapter 4", "4", ch4)],
    )
    assert series_v2 is not None

    # Fetch the real CrossPoint Sync All Updates bundle and download EVERY file in EXACT `files` order!
    updates = client.get(f"/s/{tok}/updates").json()["items"]
    sync_all = updates[0]
    sidecars: dict[str, dict] = {}
    for rel in sync_all["files"]:
        resp = client.get(f"/s/{tok}/files/{rel}")
        assert resp.status_code == 200
        if rel.endswith(".meta.json"):
            sidecars[rel] = resp.json()

    # BOTH sidecars fetched in exact bundle order MUST carry `progress_dest` and the exact chapter-start page!
    assert sidecars[f"{v1.rel_path}.meta.json"].get("progress_dest") == crosspoint_progress_path(v1.rel_path)
    assert sidecars[f"{v1.rel_path}.meta.json"].get("target_page") == "5"
    assert sidecars[f"{v2.rel_path}.meta.json"].get("progress_dest") == crosspoint_progress_path(v2.rel_path)
    assert sidecars[f"{v2.rel_path}.meta.json"].get("target_page") == "6"

    # CrossPoint `book.downloaded` only fires on the FIRST volume (Vol 01), calling `/progress-bin`.
    pb1 = client.get(f"/s/{tok}/progress-bin", params={"path": f"/Manga/{v1.rel_path}", "page": "5"})
    assert pb1.status_code == 200 and decode_progress_bin(pb1.content) == 5

    # Companion `plugin.js` (`GET /progress-sync`) MUST still expose Vol 02's unapplied reset!
    ps = client.get(f"/s/{tok}/progress-sync").json()["resets"]
    v2_resets = [r for r in ps if r["rel_path"] == v2.rel_path]
    assert len(v2_resets) == 1 and v2_resets[0]["target_page"] == 6


def test_bug02_rechunk_cross_volume_priority_and_no_stale_vol1_reset(tmp_path: Path) -> None:
    """Regression guard: re-chunking active chapter from Vol 01 -> Vol 02 orders bundle correctly and clears stale Vol 01 reset.

    1) `bundle_files_for_volumes` puts Vol 02 ahead of Vol 01 when Vol 02 owns the reset.
    2) `mark_downloaded` clears stale `reading_progress['Rechunk/Vol 01.xtc']` once both volumes are synced.
    """
    cfg_v1 = _make_settings(tmp_path, chapters_per_volume=3)
    app = create_app(cfg_v1, enable_background_sync=False)
    st: SyncState = app.state.sync_state
    tok: str = app.state.api_secret
    client = TestClient(app)

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 3)
    ch2 = _make_cbz(tmp_path / "src/ch2.cbz", 3)
    ch3 = _make_cbz(tmp_path / "src/ch3.cbz", 4)
    ch4 = _make_cbz(tmp_path / "src/ch4.cbz", 3)

    s1 = process_series_sync(
        cfg_v1, st, "Rechunk", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", ch1), ("Chapter 2", "2", ch2), ("Chapter 3", "3", ch3)],
    )
    assert s1 is not None and len(s1.volumes) == 1
    assert client.get(f"/s/{tok}/files/Rechunk/Vol 01.xtc").status_code == 200

    # Reader is mid-Chapter 3 (page 8 of 10)
    bp = round((9 * 10000) / 10)
    assert client.post(
        f"/s/{tok}/events/session", json={"id": "r1", "ts": 1000, "book": "/Manga/Rechunk/Vol 01.xtc", "end_progress_bp": bp}
    ).status_code == 200

    # Re-chunk with chapters_per_volume=2 -> Ch 3 moves into Vol 02!
    cfg_v2 = _make_settings(tmp_path, chapters_per_volume=2)
    s2 = process_series_sync(
        cfg_v2, st, "Rechunk", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", ch1), ("Chapter 2", "2", ch2), ("Chapter 3", "3", ch3), ("Chapter 4", "4", ch4)],
    )
    assert s2 is not None and len(s2.volumes) == 2

    updates = client.get(f"/s/{tok}/updates").json()["items"]
    bundle_files = updates[0]["files"]

    # Vol 02 owns the progress reset -> Vol 02 MUST be placed BEFORE Vol 01 in `files`!
    first_xtc = next(f for f in bundle_files if f.endswith(".xtc"))
    assert first_xtc == "Rechunk/Vol 02.xtc", f"Expected Vol 02 first, got {bundle_files}"

    # Download entire bundle
    for rel in bundle_files:
        assert client.get(f"/s/{tok}/files/{rel}").status_code == 200

    # After both volumes are downloaded, Vol 01 MUST NOT stay permanently stuck with `needs_reset=True`!
    v1_after = s2.volumes[0]
    assert st.remap_for_volume(s2, v1_after).needs_reset is False


def test_bug03_event_non_finite_booleans_and_negative_values(tmp_path: Path) -> None:
    """Regression guard: non-finite floats (`inf`, `-inf`, `1e309`), booleans, and negatives never crash (500) or poison state."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "FuzzEv" / "ch01.cbz", 5)
    _make_cbz(cfg.manual_dir / "FuzzEv" / "ch02.cbz", 5)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    st: SyncState = app.state.sync_state
    tok: str = app.state.api_secret
    book = "/Manga/FuzzEv/Vol 01.xtc"

    client = TestClient(app, raise_server_exceptions=False)
    assert client.get(f"/s/{tok}/files/FuzzEv/Vol%2001.xtc").status_code == 200

    # Establish valid progress at page 6 (mid-Ch 2)
    ok = client.post(f"/s/{tok}/events/progress", json={"id": "ok1", "ts": 1000, "book": book, "page": 6})
    assert ok.status_code == 200 and st.reading_progress["FuzzEv/Vol 01.xtc"].page_in_volume == 6

    # 1) `_parse_optional_int("inf")` / `"-inf"` / `"1e309"` MUST NOT crash with 500 OverflowError
    for bad_int in ("inf", "-inf", "1e309"):
        r_s = client.post(f"/s/{tok}/events/session", json={"book": book, "end_progress_bp": bad_int})
        assert r_s.status_code in (200, 400), f"500 crash on end_progress_bp={bad_int!r}"
        r_p = client.post(f"/s/{tok}/events/progress", json={"book": book, "page": bad_int})
        assert r_p.status_code in (200, 400), f"500 crash on page={bad_int!r}"

    # 2) `ts="inf"` MUST NOT crash with 500, MUST NOT persist non-finite floats, and MUST NOT DoS later events
    r_inf_ts = client.post(f"/s/{tok}/events/session", json={"book": book, "ts": "inf", "end_progress_bp": 5000})
    assert r_inf_ts.status_code in (200, 400)
    reloaded = SyncState(cfg.state_path)
    assert all(math.isfinite(p.updated_at) for p in reloaded.reading_progress.values())
    # Subsequent legitimate finite timestamp must still update progress!
    r_after = client.post(f"/s/{tok}/events/progress", json={"id": "ok2", "ts": 2000, "book": book, "page": 7})
    assert r_after.status_code == 200 and r_after.json().get("duplicate") is False
    assert st.reading_progress["FuzzEv/Vol 01.xtc"].page_in_volume == 7

    # 3) Negative / non-finite / boolean values MUST NOT overwrite legitimate progress!
    for bad_payload in (
        {"book": book, "percent": -50, "ts": 2001},
        {"book": book, "percent": "inf", "ts": 2002},
        {"book": book, "percent": False, "ts": 2003},
        {"book": book, "page": -5, "ts": 2004},
        {"book": book, "page": False, "ts": 2005},
    ):
        r = client.post(f"/s/{tok}/events/progress", json=bad_payload)
        assert r.status_code in (200, 400)
        assert st.reading_progress["FuzzEv/Vol 01.xtc"].page_in_volume == 7, f"Corrupted by {bad_payload!r}"

    for bad_sess in (
        {"book": book, "end_progress_bp": -500, "ts": 2006},
        {"book": book, "end_progress_bp": False, "ts": 2007},
    ):
        r = client.post(f"/s/{tok}/events/session", json=bad_sess)
        assert r.status_code in (200, 400)
        assert st.reading_progress["FuzzEv/Vol 01.xtc"].page_in_volume == 7, f"Corrupted by {bad_sess!r}"

    # 4) Direct `page_index_from_percent(nan, 100)` must NOT jump to last page (99)
    try:
        nan_res = page_index_from_percent(float("nan"), 100)
        assert nan_res == 0
    except ValueError:
        pass


def test_bug04_event_progress_accepts_end_percent_fallback(tmp_path: Path) -> None:
    """Regression guard: `/events/progress` honors `end_percent` fallback sent by `reader.exit`/`sleep.enter`."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "EndPct" / "ch01.cbz", 4)
    _make_cbz(cfg.manual_dir / "EndPct" / "ch02.cbz", 4)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    tok = app.state.api_secret

    client = TestClient(app)
    client.get(f"/s/{tok}/files/EndPct/Vol%2001.xtc")

    # CrossPoint sends empty/unexpanded `percent` alongside populated `end_percent`
    resp = client.post(
        f"/s/{tok}/events/progress",
        json={
            "id": "ep-1",
            "ts": "1700000200",
            "book": "/Manga/EndPct/Vol 01.xtc",
            "percent": "",
            "end_percent": "75",
            "source": "reader.exit",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("recorded") is not None, f"end_percent was ignored: {data}"
    assert data["recorded"]["chapter_name"] == "ch02"


def test_bug05_download_endpoint_blocks_internal_dotfiles_like_volumes_json(tmp_path: Path) -> None:
    """Regression guard: `GET /s/{token}/files/<slug>/.volumes.json` is blocked and never tracks the series."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Leaky" / "01.cbz", 2)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    st: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    assert (cfg.output_dir / "Leaky" / ".volumes.json").is_file()
    client = TestClient(app)

    resp = client.get(f"/s/{tok}/files/Leaky/.volumes.json")
    assert resp.status_code in (400, 403, 404), f"Leaked .volumes.json with status {resp.status_code}"
    assert "Leaky" not in st.tracked_series


def test_bug06_chapter_matching_cjk_normalization_and_subtle_renames(tmp_path: Path) -> None:
    """Regression guard: CJK normalization prevents collisions, blocks label-only false matches, and resolves subtle renames."""
    # 1) Two completely different CJK chapters MUST NOT match as identical in `_chapters_match`!
    old_cjk = (ChapterSpan("プロローグ", "1", 0, 9),)
    new_cjk = (ChapterSpan("エピローグ", "2", 0, 9),)
    assert is_prefix_append_compatible(old_cjk, new_cjk, 0) is False

    # 2) Two chapters with distinct non-empty names sharing positional label "1" MUST NOT match!
    old_pos = (ChapterSpan("ch01", "1", 0, 9),)
    new_pos = (ChapterSpan("ch00_bonus", "1", 0, 9),)
    assert is_prefix_append_compatible(old_pos, new_pos, 0) is False

    # 3) Subtle chapter renames ("Ch. 3" -> "Chapter 3", "Chapter 03" -> "Chapter 3") MUST match!
    old_snap = VolumeSnapshot(
        "s_old",
        30,
        (ChapterSpan("Ch. 1", "", 0, 9), ChapterSpan("Ch. 2", "", 10, 19), ChapterSpan("Ch. 3", "", 20, 29)),
    )
    prog_ch = ReadingProgress("Ren/Vol 01.xtc", "s_old", "Ch. 3", "", 2, 24, 4, 30, 100.0)
    # Chapter 0 inserted before Chapter 1 -> Chapter 3 moves to index 3 (start_page=36)!
    rebuilt = (
        ChapterSpan("Prologue", "", 0, 11),
        ChapterSpan("Chapter 1", "", 12, 23),
        ChapterSpan("Chapter 2", "", 24, 35),
        ChapterSpan("Chapter 3", "", 36, 47),
    )
    res_ren = resolve_volume_change_progress(prog_ch, old_snap, "Ren/Vol 01.xtc", "s_new", rebuilt, 48)
    assert res_ren.needs_reset and res_ren.target_page == 36, f"Failed Ch. 3 -> Chapter 3 match: {res_ren}"

    prog_pad = ReadingProgress("Ren/Vol 01.xtc", "s_old", "Chapter 03", "", 2, 24, 4, 30, 100.0)
    res_pad = resolve_volume_change_progress(prog_pad, old_snap, "Ren/Vol 01.xtc", "s_new", rebuilt, 48)
    assert res_pad.needs_reset and res_pad.target_page == 36, f"Failed Chapter 03 -> Chapter 3 match: {res_pad}"

    # 4) Suwayomi `find_manga_download_dir` MUST NOT collide distinct CJK titles on empty `norm_key`!
    d1 = tmp_path / "downloads/mangas/Src/星屑の旅人"
    d2 = tmp_path / "downloads/mangas/Src/鉄腕テスト"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)
    found = find_manga_download_dir(tmp_path / "downloads", {"title": "鉄腕テスト", "source": {"name": "Src"}})
    assert found == d2, f"Matched wrong CJK manga dir: {found}"

    # 5) `match_downloaded_chapters` MUST NOT steal unrelated CJK files (`"" in nk`) or `Chapter 10` for `Chapter 1`!
    ch_dir = tmp_path / "cjk_chaps"
    p_cjk = _make_cbz(ch_dir / "プロローグ.cbz", 1)
    p_ch10 = _make_cbz(ch_dir / "TeamX_Chapter 10.cbz", 1)
    gql = [
        {"name": "Chapter 1", "chapterNumber": 1.0, "sourceOrder": 1, "isDownloaded": True, "scanlator": ""},
        {"name": "Chapter 10", "chapterNumber": 10.0, "sourceOrder": 2, "isDownloaded": True, "scanlator": "TeamX"},
    ]
    matched = match_downloaded_chapters(ch_dir, gql)
    by_label = {lbl: path for lbl, _, path in matched}
    assert by_label.get("Chapter 1") != p_cjk, "Chapter 1 stole unrelated CJK file via empty norm_key!"
    assert by_label.get("Chapter 1") != p_ch10, "Chapter 1 stole Chapter 10 via substring match!"


def test_bug07_safe_folder_name_ellipsis_and_rel_path_validation(tmp_path: Path) -> None:
    """Regression guard: `safe_folder_name` rejects empty dot names, preserves ellipsis titles, and validates `rel_path`."""
    # 1) Dots + spaces MUST NOT produce empty folder name ""
    assert safe_folder_name(". .") != ""
    assert safe_folder_name(".. / ..") != ""

    # 2) Series titles with interior ellipsis ("Wait... What?!") MUST be downloadable and trackable!
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Wait... What?!" / "01.cbz", 2)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    st: SyncState = app.state.sync_state
    tok: str = app.state.api_secret
    client = TestClient(app)

    assert len(st.series_map) == 1
    vol = next(iter(st.series_map.values())).volumes[0]
    encoded_rel = "/".join(urllib.parse.quote(p) for p in vol.rel_path.split("/"))
    assert client.get(f"/s/{tok}/files/{encoded_rel}").status_code == 200
    assert rel_path_from_book_path(f"/Manga/{vol.rel_path}") == vol.rel_path

    # 3) `rel_path_from_book_path` MUST reject "." segments and ASCII control chars
    assert rel_path_from_book_path("/Manga/./Vol 01.xtc") is None
    assert rel_path_from_book_path("/Manga/Series/.") is None
    assert rel_path_from_book_path("/Manga/Series/Vol\n01.xtc") is None


def test_bug08_corrupt_volumes_json_and_isolated_per_series_sync(tmp_path: Path) -> None:
    """Regression guard: corrupt/non-dict `.volumes.json` is tolerated and never aborts sibling series."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Alpha Corrupt" / "01.cbz", 2)
    _make_cbz(cfg.manual_dir / "Beta Healthy" / "01.cbz", 2)

    # Pre-seed valid JSON that is NOT a dict (`[]`) into Alpha Corrupt's `.volumes.json`
    bad_meta = cfg.output_dir / "Alpha Corrupt" / ".volumes.json"
    bad_meta.parent.mkdir(parents=True, exist_ok=True)
    bad_meta.write_text("[]", encoding="utf-8")

    st = SyncState(cfg.state_path)
    asyncio.run(run_sync_once(cfg, st, asyncio.Lock()))

    assert "Alpha Corrupt" in st.series_map, f"Non-dict .volumes.json crashed series sync: {st.last_error}"
    assert "Beta Healthy" in st.series_map, f"Corrupt sibling series aborted run_sync_once: {st.last_error}"

    # Also test dict `.volumes.json` with matching signature + corrupt field types ("page_count": "oops")
    sig = st.series_map["Alpha Corrupt"].volumes[0].signature
    bad_meta.write_text(json.dumps({"Vol 01.xtc": {"signature": sig, "page_count": "oops", "updated_at": None}}), encoding="utf-8")
    st2 = SyncState(cfg.state_path)
    asyncio.run(run_sync_once(cfg, st2, asyncio.Lock()))
    assert "Alpha Corrupt" in st2.series_map and st2.series_map["Alpha Corrupt"].volumes[0].page_count > 0


def test_bug09_chunk_chapters_does_not_split_vol_ch_titles_into_singletons() -> None:
    """Regression guard: chapters named 'Vol. 1 Ch. 1', 'Vol. 1 Ch. 2', ... are chunked rather than split into singletons."""
    chaps = [(f"Vol. 1 Ch. {i}", str(i), Path(f"v1c{i}.cbz")) for i in range(1, 13)]
    chunks = chunk_chapters(chaps, "ONGOING", 12, chapters_per_volume=10, short_series_max=16)
    assert [len(c) for c in chunks] == [10, 2], f"Misclassified 'Vol. 1 Ch. N' chapters as omnibuses: {[len(c) for c in chunks]}"


def test_bug10_event_payload_and_id_size_bounded(tmp_path: Path) -> None:
    """Regression guard: huge event IDs / payloads remain bounded and never bloat `state.json`."""
    cfg = _make_settings(tmp_path)
    _make_cbz(cfg.manual_dir / "Bounded" / "01.cbz", 2)
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    tok = app.state.api_secret
    client = TestClient(app)

    huge_id = "X" * 120_000
    resp = client.post(
        f"/s/{tok}/events/session",
        json={"id": huge_id, "ts": 1000, "book": "/Manga/Bounded/Vol 01.xtc", "end_progress_bp": 5000},
    )
    assert resp.status_code in (200, 400, 413)
    if cfg.state_path.exists():
        assert cfg.state_path.stat().st_size < 96_000, "Oversized event_id bloated SQLite state.db!"
    assert all(len(eid) <= 128 for eid in app.state.sync_state._seen_event_ids)
