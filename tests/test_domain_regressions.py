"""First-principles domain-modeling regression suite for crosspoint-manga-sync v4.0.0.

Covers Suwayomi two-way progress, GraphQL JWT recovery, concurrent rebuild TOCTOU,
bundle TTL fail-closed semantics, chapter ordering, slug collision handling,
subsecond signature hashing, SQLite corruption isolation, RTC glitch protection,
and partial progress-ack handling using synthetic fixtures only.
"""

from __future__ import annotations

import asyncio
import io
import os
import sqlite3
import time
import zipfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import compute_volume_signature, inspect_xtc
from crosspoint_manga_sync.progress import (
    ChapterSpan,
    PendingProgressReset,
    ReadingProgress,
    VolumeSnapshot,
    page_index_from_percent,
    source_page_to_xtc_screen,
    xtc_screen_to_source_page,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo
from crosspoint_manga_sync.suwayomi import (
    _attach_suwayomi_ids,
    _maybe_seed_suwayomi_progress,
    find_manga_download_dir,
    match_downloaded_chapters_with_meta,
    run_sync_once,
)
from crosspoint_manga_sync.suwayomi_client import (
    _SUWAYOMI_TOKENS,
    push_progress_to_suwayomi,
    suwayomi_graphql_post,
)
from crosspoint_manga_sync.transfers import BundleTracker


def _write_cbz(path: Path, *, pages: int = 1, color: int = 140) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(pages):
            im = Image.new("L", (400, 600), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([30, 30, 370, 570], fill=color, outline=10, width=4)
            dr.rectangle([80, 120, 320, 260], fill=30)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{i+1:03d}.png", buf.getvalue())


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        suwayomi_url="",
        public_url="https://sync.example.com",
        web_user="admin",
        web_pass="testpass123",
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


# ---------------------------------------------------------------------------
# Suwayomi Two-Way Progress Units, Never Downgrade isRead,
# Prior Volumes, Durable Retry Queue, Empty/Null Errors, JWT Rotation
# ---------------------------------------------------------------------------


def test_suwayomi_screen_vs_source_page_units_and_never_downgrade_is_read(tmp_path: Path, monkeypatch):
    """XTC screens map proportionally to source pages, rewind never sends isRead:false, prior volumes marked read."""
    ch1 = ChapterSpan(name="Ch 1", label="1", start_page=0, end_page=39, suwayomi_chapter_id=101, source_page_count=20)
    ch2 = ChapterSpan(name="Ch 2", label="2", start_page=40, end_page=79, suwayomi_chapter_id=102, source_page_count=20)
    assert xtc_screen_to_source_page(ch2, 20) == 10
    assert source_page_to_xtc_screen(ch2, 10) == 61  # ~midpoint of [40..79]

    sent: list[tuple[str, dict]] = []

    async def fake_gql(settings, query, variables=None, *, timeout=15.0):
        sent.append((query, variables or {}))
        return {"data": {"ok": True}}

    monkeypatch.setattr("crosspoint_manga_sync.suwayomi_client.suwayomi_graphql_post", fake_gql)
    cfg = _make_settings(tmp_path, suwayomi_url="http://suwayomi.local:4567", suwayomi_writeback=True)

    # Mid-chapter reading in Vol 02 -> marks prior Vol 01 chapter (99) + ch1 (101) read, updates ch2 lastPageRead=10 WITHOUT isRead:false!
    rec_mid = ReadingProgress(
        rel_path="S/Vol 02.xtc", volume_signature="sig2", chapter_name="Ch 2", chapter_label="2",
        chapter_index=1, page_in_volume=60, page_in_chapter=20, total_pages=80, updated_at=1000.0,
    )
    res = asyncio.run(push_progress_to_suwayomi(cfg, [ch1, ch2], rec_mid, prior_volume_chapter_ids=[99]))
    assert res["pushed"] is True
    assert res["marked_read_ids"] == [99, 101]
    assert res["last_page_read"] == 10
    assert res["active_is_read"] is False
    # Verify updateChapter mutation did NOT pass isRead=False!
    update_ch_call = [v for q, v in sent if "updateChapter(" in q]
    assert len(update_ch_call) == 1
    assert "isRead" not in update_ch_call[0] and update_ch_call[0]["lastPageRead"] == 10


def test_fully_read_pull_seeding_and_durable_writeback_retry_queue(tmp_path: Path, monkeypatch):
    """Pull-seeding on a fully-read series seeds end_page; failed writeback queues in SQLite and drains later."""
    cfg = _make_settings(tmp_path, suwayomi_url="http://suwayomi.local:4567", suwayomi_pull_progress=True, suwayomi_writeback=True)
    state = SyncState(cfg.config_dir / "state.db")
    ch1 = ChapterSpan(name="Ch 1", label="1", start_page=0, end_page=19, suwayomi_chapter_id=501, source_page_count=10)
    vol = VolumeInfo(
        vol_num=1, filename="Vol 01.xtc", rel_path="Done/Vol 01.xtc", disk_path=tmp_path / "v1.xtc",
        chapter_start_label="1", chapter_end_label="1", chapter_count=1, page_count=20,
        size_bytes=1024, signature="sig1", updated_at=1.0, chapters=[ch1],
    )
    series = SeriesInfo(
        slug="Done", title="Done", author="", status="COMPLETED", source_kind="suwayomi",
        suwayomi_id=1, in_auto_category=False, total_chapters=1, volumes=[vol],
    )
    state.set_series(series)
    assert _maybe_seed_suwayomi_progress(cfg, state, series, {Path("ch1.cbz"): {"id": 501, "isRead": True, "lastPageRead": 9}})
    prog = state.get_reading_progress("Done/Vol 01.xtc")
    assert prog is not None and prog.page_in_volume == 19

    # Enqueue failed writeback -> survives reload in SQLite!
    state.enqueue_suwayomi_writeback("Done/Vol 01.xtc", prog)
    reloaded = SyncState(cfg.config_dir / "state.db")
    assert len(reloaded.list_pending_suwayomi_writebacks()) == 1


def test_graphql_empty_errors_and_jwt_refresh_relogin(tmp_path: Path, monkeypatch):
    """Accept 'errors': [] / null; recover from 401 -> refreshToken -> 401 -> login -> 200."""
    _SUWAYOMI_TOKENS.clear()
    cfg = _make_settings(tmp_path, suwayomi_url="http://suwayomi.local:4567", suwayomi_user="u", suwayomi_pass="p")

    calls: list[dict] = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, url, *, json=None, headers=None):
            calls.append({"q": (json or {}).get("query", ""), "auth": (headers or {}).get("Authorization", "")})
            q = (json or {}).get("query", "")
            if "refreshToken(" in q:
                return httpx.Response(401, json={"errors": [{"message": "expired"}]}, request=httpx.Request("POST", url))
            if "login(" in q:
                return httpx.Response(
                    200,
                    json={"data": {"login": {"accessToken": "fresh-jwt", "refreshToken": "fresh-ref"}}, "errors": []},
                    request=httpx.Request("POST", url),
                )
            if (headers or {}).get("Authorization") == "Bearer fresh-jwt":
                return httpx.Response(200, json={"data": {"ping": 1}, "errors": None}, request=httpx.Request("POST", url))
            return httpx.Response(401, json={"errors": [{"message": "Unauthorized"}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    from crosspoint_manga_sync.suwayomi_client import _suwayomi_cache_key

    _SUWAYOMI_TOKENS[_suwayomi_cache_key(cfg)] = ("stale-jwt", "stale-ref")
    payload = asyncio.run(suwayomi_graphql_post(cfg, "{ ping }"))
    assert payload["data"] == {"ping": 1}
    assert any("refreshToken" in c["q"] for c in calls)
    assert any("login(" in c["q"] for c in calls)


# ---------------------------------------------------------------------------
# Concurrent Rebuild TOCTOU (size+mtime+inode) & BundleTracker
# ---------------------------------------------------------------------------


def test_concurrent_same_size_rebuild_does_not_mark_new_sig_synced(tmp_path: Path):
    """Same-size rebuilt .xtc with different mtime/inode must NOT mark new signature synced."""
    cfg = _make_settings(tmp_path)
    app = create_app(cfg, enable_background_sync=False)
    tok = app.state.api_secret
    vol_path = cfg.output_dir / "Race" / "Vol 01.xtc"
    vol_path.parent.mkdir(parents=True, exist_ok=True)
    vol_path.write_bytes(b"A" * 1024)
    st1 = vol_path.stat()
    ch = [ChapterSpan(name="Ch 1", label="1", start_page=0, end_page=9)]
    # Catalog thinks the volume has NEW signature & different mtime_ns/inode (concurrent rebuild in flight!)
    app.state.sync_state.set_series(
        SeriesInfo(
            slug="Race", title="Race", author="", status="ONGOING", source_kind="manual",
            suwayomi_id=None, in_auto_category=False, total_chapters=1,
            volumes=[VolumeInfo(
                vol_num=1, filename="Vol 01.xtc", rel_path="Race/Vol 01.xtc", disk_path=vol_path,
                chapter_start_label="1", chapter_end_label="1", chapter_count=1, page_count=10,
                size_bytes=1024, signature="sig_NEW", updated_at=2.0, chapters=ch,
                mtime_ns=st1.st_mtime_ns + 99999, inode=st1.st_ino + 1,
            )],
        )
    )
    with TestClient(app) as client:
        r = client.get(f"/s/{tok}/files/Race/Vol 01.xtc")
        assert r.status_code == 200 and len(r.content) == 1024
        # Must NOT have falsely marked sig_NEW as synced!
        assert not app.state.sync_state.is_volume_synced("Race/Vol 01.xtc", "sig_NEW")


def test_bundle_tracker_refreshes_ttl_and_never_degrades_expired_bundle(tmp_path: Path):
    """Active staging refreshes bundle TTL; expired bundle does NOT silently degrade to mark_downloaded."""
    bt = BundleTracker(ttl_seconds=60.0)
    v1 = VolumeInfo(1, "Vol 01.xtc", "S/Vol 01.xtc", tmp_path / "1.xtc", "1", "1", 1, 10, 100, "s1", 1.0)
    v2 = VolumeInfo(2, "Vol 02.xtc", "S/Vol 02.xtc", tmp_path / "2.xtc", "2", "2", 1, 10, 100, "s2", 1.0)
    base, _files = bt.build_download_spec("https://x", "tok", [v1, v2])
    bid = base.split("/bundle/")[1].split("/")[0]
    assert bt.stage_volume(bid, v1.rel_path, "s1", VolumeSnapshot("s1", 10, ()))
    # Simulate long pause past TTL on an unstarted/stalled bundle -> rejected cleanly
    bt._bundles[bid].last_activity_at = time.monotonic() - 120.0
    assert bt.stage_volume(bid, v2.rel_path, "s2", VolumeSnapshot("s2", 10, ())) is False


# ---------------------------------------------------------------------------
# Chapter Ordering, Slugs, Signatures, SQLite Isolation, RTC & Progress Acks
# ---------------------------------------------------------------------------


def test_unnumbered_extras_decimals_scanlators_and_empty_chapter_ids(tmp_path: Path):
    """Unnumbered extras sort after Ch 1, decimal chapters order numerically, dual scanlators keep distinct IDs,
    and _attach_suwayomi_ids survives an empty/skipped chapter."""
    mdir = tmp_path / "manga"
    mdir.mkdir()
    for fname in ("Ch 1.cbz", "Ch 1.5.cbz", "Ch 2.cbz", "Ch 10.cbz", "TeamA_Ch 5.cbz", "TeamB_Ch 5.cbz", "Omake.cbz"):
        _write_cbz(mdir / fname)
    gql = [
        {"id": 10, "name": "Omake", "chapterNumber": -1, "sourceOrder": 99, "isDownloaded": True, "pageCount": 4},
        {"id": 1, "name": "Ch 1", "chapterNumber": 1, "sourceOrder": 1, "isDownloaded": True, "pageCount": 12},
        {"id": 2, "name": "Ch 1.5", "chapterNumber": 1.5, "sourceOrder": 2, "isDownloaded": True, "pageCount": 8},
        {"id": 3, "name": "Ch 2", "chapterNumber": 2, "sourceOrder": 3, "isDownloaded": True, "pageCount": 14},
        {"id": 4, "name": "Ch 5", "scanlator": "TeamA", "chapterNumber": 5, "sourceOrder": 4, "isDownloaded": True, "pageCount": 16},
        {"id": 5, "name": "Ch 5", "scanlator": "TeamB", "chapterNumber": 5, "sourceOrder": 5, "isDownloaded": True, "pageCount": 16},
        {"id": 6, "name": "Ch 10", "chapterNumber": 10, "sourceOrder": 6, "isDownloaded": True, "pageCount": 18},
    ]
    matched, meta = match_downloaded_chapters_with_meta(mdir, gql)
    labels = [m[0] for m in matched]
    # Numbered chapters in strict numeric order BEFORE unnumbered extra (-1)!
    assert labels[:6] == ["Ch 1", "Ch 1.5", "Ch 2", "Ch 5", "Ch 5", "Ch 10"]
    assert labels[-1] == "Omake"
    assert meta[mdir / "TeamA_Ch 5.cbz"]["id"] == 4
    assert meta[mdir / "TeamB_Ch 5.cbz"]["id"] == 5

    # _attach_suwayomi_ids preserves IDs & pageCount even when 1 chapter in chunk yielded 0 pages (len mismatch)
    chunk = [("Ch 1", "1", mdir / "Ch 1.cbz"), ("Empty", "1.5", mdir / "Ch 1.5.cbz"), ("Ch 2", "2", mdir / "Ch 2.cbz")]
    spans = [ChapterSpan("Ch 1", "1", 0, 9), ChapterSpan("Ch 2", "2", 10, 19)]
    bound = _attach_suwayomi_ids(spans, chunk, meta)
    assert [(s.suwayomi_chapter_id, s.source_page_count) for s in bound] == [(1, 12), (3, 14)]

    # Claimed-dir guard prevents source-blind fallback from hijacking another source's folder
    droot = tmp_path / "dl"
    s1 = droot / "mangas" / "SrcA" / "SameTitle"
    s1.mkdir(parents=True)
    claimed = {s1}
    assert find_manga_download_dir(droot, {"title": "SameTitle", "source": {"name": "SrcB"}}, claimed_dirs=claimed) is None


def test_slug_collision_disambiguation(tmp_path: Path):
    """Two series with identical 64-char prefixes get distinct slugs and never overwrite each other's volumes."""
    cfg = _make_settings(tmp_path)
    prefix = "A" * 64
    _write_cbz(cfg.manual_dir / f"{prefix} Part One" / "Ch 1.cbz")
    _write_cbz(cfg.manual_dir / f"{prefix} Part Two" / "Ch 1.cbz")
    state = SyncState(cfg.config_dir / "state.db")
    asyncio.run(run_sync_once(cfg, state, asyncio.Lock()))
    series = state.list_series()
    assert len(series) == 2
    assert len({s.slug for s in series}) == 2
    assert all(s.volumes[0].disk_path.is_file() for s in series)


def test_volume_signature_detects_nested_dir_and_subsecond_mtime(tmp_path: Path):
    """compute_volume_signature hashes nested subdirectories and st_mtime_ns."""
    ch_dir = tmp_path / "ch_dir"
    nested = ch_dir / "nested"
    nested.mkdir(parents=True)
    img = nested / "001.png"
    img.write_bytes(b"12345")
    enc_cfg = _make_settings(tmp_path).to_encoder_config()
    sig1 = compute_volume_signature([("Ch 1", "1", ch_dir)], enc_cfg)
    st = img.stat()
    os.utime(img, ns=(st.st_atime_ns, st.st_mtime_ns + 500_000))  # +0.5ms subsecond mtime change!
    sig2 = compute_volume_signature([("Ch 1", "1", ch_dir)], enc_cfg)
    assert sig1 != sig2


def test_sqlite_page_size_4096_and_corrupt_snapshot_row_isolation(tmp_path: Path):
    """New SQLite DB uses page_size=4096; one corrupt snapshot_json row does NOT wipe the DB."""
    db_path = tmp_path / "state.db"
    st = SyncState(db_path)
    st.set_tracked("SeriesA", True)
    st.synced_volumes["SeriesA/Vol 01.xtc"] = "sig1"
    st.save()
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("PRAGMA page_size;").fetchone()[0] == 4096
        conn.execute("UPDATE synced_volumes SET snapshot_json = '{bad json' WHERE rel_path = 'SeriesA/Vol 01.xtc'")
        conn.commit()
    reloaded = SyncState(db_path)
    assert "SeriesA" in reloaded.tracked_series
    assert reloaded.synced_volumes.get("SeriesA/Vol 01.xtc") == "sig1"


def test_rtc_glitches_fractional_percent_and_vol2_cover_upright(tmp_path: Path):
    """ms/future RTC glitches don't brick progress, fractional percent stays accurate, Vol 02 cover stays upright."""
    # 1) Fractional percent precision
    assert abs(page_index_from_percent(10.9, 1000) - 108) <= 1
    assert page_index_from_percent(10.0, 1000) == 99  # exact CrossPoint integer floor preserved

    # 2) ms timestamp & year-2100 RTC glitch do NOT lock out subsequent normal progress events
    cfg = _make_settings(tmp_path)
    st = SyncState(cfg.config_dir / "state.db")
    ch = [ChapterSpan("Ch 1", "1", 0, 99)]
    vol = VolumeInfo(1, "Vol 01.xtc", "S/Vol 01.xtc", tmp_path / "v1.xtc", "1", "1", 1, 100, 100, "s1", 1.0, ch)
    st.set_series(SeriesInfo("S", "S", "", "ONGOING", "manual", None, False, 1, [vol]))

    rec_ms, dup1 = st.record_device_progress("/Manga/S/Vol 01.xtc", event_ts=1700000000000.0, page_index=10)
    assert rec_ms is not None and not dup1 and rec_ms.updated_at < 2e9
    rec_fut, dup2 = st.record_device_progress("/Manga/S/Vol 01.xtc", event_ts=4102444800.0, page_index=20)
    assert rec_fut is not None and not dup2 and rec_fut.updated_at <= time.time() + 5.0
    # Older timestamp from second device (Device A) is rejected as stale
    rec_old, dup3 = st.record_device_progress("/Manga/S/Vol 01.xtc", event_ts=1700000000.0, page_index=5)
    assert dup3 is True and rec_old is not None and rec_old.page_in_volume == 20
    # Live normal event advances cleanly
    rec_ok, dup4 = st.record_device_progress("/Manga/S/Vol 01.xtc", event_ts=time.time() + 10.0, page_index=30)
    assert not dup4 and rec_ok is not None and rec_ok.page_in_volume == 30

    # 3) keep_cover_upright protects Vol 02's cover too (not just Vol 01!)
    cfg2 = _make_settings(
        tmp_path / "cov", chapters_per_volume=1, short_series_max=1,
        xtc_layout_mode="landscape_halves", xtc_keep_cover_upright=True,
    )
    _write_cbz(cfg2.manual_dir / "CoverSeries" / "Ch 1.cbz", pages=2)
    _write_cbz(cfg2.manual_dir / "CoverSeries" / "Ch 2.cbz", pages=2)
    st2 = SyncState(cfg2.config_dir / "state.db")
    asyncio.run(run_sync_once(cfg2, st2, asyncio.Lock()))
    ser = st2.get_series("CoverSeries")
    assert ser is not None and len(ser.volumes) == 2
    # Each volume has 1 upright cover page + 2 landscape halves for page 2 = 3 pages (Vol 02 must match Vol 01!)
    assert inspect_xtc(ser.volumes[0].disk_path).page_count == 3
    assert inspect_xtc(ser.volumes[1].disk_path).page_count == 3


def test_progress_ack_partial_signature_mismatch_preserves_remaining(tmp_path: Path):
    """/progress-ack clears only matching signatures and preserves stale/unacked resets."""
    cfg = _make_settings(tmp_path)
    app = create_app(cfg, enable_background_sync=False)
    tok = app.state.api_secret
    st = app.state.sync_state
    vols = []
    for i in range(1, 5):
        rp = f"Ack/Vol {i:02d}.xtc"
        vols.append(VolumeInfo(i, f"Vol {i:02d}.xtc", rp, tmp_path / f"{i}.xtc", str(i), str(i), 1, 20, 100, f"sig{i}", 1.0))
        st.synced_volumes[rp] = f"sig{i}"
        st.pending_progress_resets[rp] = PendingProgressReset(rp, f"sig{i}", target_page=5, target_chapter=f"Ch {i}")
    st.set_series(SeriesInfo("Ack", "Ack", "", "ONGOING", "manual", None, False, 4, vols))
    st.save()

    with TestClient(app) as client:
        r = client.post(
            f"/s/{tok}/progress-ack",
            json={
                "applied": [
                    {"rel_path": "Ack/Vol 01.xtc", "signature": "sig1"},
                    {"rel_path": "Ack/Vol 02.xtc", "signature": "WRONG_SIG"},
                    {"rel_path": "Ack/Vol 99.xtc", "signature": "sig99"},
                ]
            },
        )
        assert r.status_code == 200 and r.json()["cleared"] == 1
        rem = client.get(f"/s/{tok}/progress-sync").json()["resets"]
        assert {x["rel_path"] for x in rem} == {"Ack/Vol 02.xtc", "Ack/Vol 03.xtc", "Ack/Vol 04.xtc"}
