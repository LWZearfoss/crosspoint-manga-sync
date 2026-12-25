"""Tests for SQLite WAL persistence, legacy state.json migration, and two-way Suwayomi GraphQL sync."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import compute_volume_signature
from crosspoint_manga_sync.progress import ChapterSpan, PendingProgressReset, ReadingProgress, VolumeSnapshot
from crosspoint_manga_sync.state import SyncState
from crosspoint_manga_sync.suwayomi import _SUWAYOMI_TOKENS, process_series_sync, run_sync_once


def _make_cbz(path: Path, n_pages: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(n_pages):
            im = Image.new("L", (300, 420), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 280, 400], fill=170, outline=12, width=4)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{i + 1:03d}.png", buf.getvalue())
    return path


def _make_cfg(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        suwayomi_url="",
        web_pass="pw",
        public_url="https://sync.example.com",
        downloads_dir=tmp_path / "downloads",
        manual_dir=tmp_path / "manual",
        output_dir=tmp_path / "xtc",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        chapters_per_volume=4,
        short_series_max=2,
        xtc_width=240,
        xtc_height=320,
        encode_workers=1,
    )
    base.update(overrides)
    return Settings(**base)


def test_sqlite_wal_pragma_normalized_tables_and_corrupt_db_quarantine(tmp_path: Path) -> None:
    """SyncState persists in SQLite WAL mode with normalized tables and quarantines corrupt DBs cleanly."""
    db_path = tmp_path / "config" / "state.db"
    st = SyncState(db_path)
    assert st.db_path == db_path
    assert st._store.get_journal_mode() == "wal"

    st.tracked_series.add("Alpha")
    st.untracked_overrides.add("Beta")
    st.synced_volumes["Alpha/Vol 01.xtc"] = "sig-1"
    st.synced_volume_snapshots["Alpha/Vol 01.xtc"] = VolumeSnapshot(
        signature="sig-1",
        page_count=10,
        chapters=(ChapterSpan("Chapter 1", "1", 0, 9, suwayomi_chapter_id=42),),
    )
    st.reading_progress["Alpha/Vol 01.xtc"] = ReadingProgress(
        rel_path="Alpha/Vol 01.xtc",
        volume_signature="sig-1",
        chapter_name="Chapter 1",
        chapter_label="1",
        chapter_index=0,
        page_in_volume=4,
        page_in_chapter=4,
        total_pages=10,
        updated_at=1700000100.0,
        source_event="reader.session",
    )
    st.pending_progress_resets["Alpha/Vol 01.xtc"] = PendingProgressReset(
        rel_path="Alpha/Vol 01.xtc",
        volume_signature="sig-1",
        target_page=0,
        target_chapter="Chapter 1",
        target_chapter_label="1",
        reason="test",
        created_at=1700000101.0,
        is_new_volume=False,
    )
    st._remember_event_id("ev-1")
    st.save()

    # Verify normalized SQL tables directly via sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT slug FROM tracked_series").fetchall() == [("Alpha",)]
        assert conn.execute("SELECT page_in_volume FROM reading_progress WHERE rel_path='Alpha/Vol 01.xtc'").fetchone() == (4,)
        assert conn.execute("SELECT event_id FROM seen_event_ids").fetchall() == [("ev-1",)]
    finally:
        conn.close()

    # Reload into fresh SyncState and verify full fidelity (including suwayomi_chapter_id!)
    reloaded = SyncState(db_path)
    assert reloaded.tracked_series == {"Alpha"}
    assert reloaded.untracked_overrides == {"Beta"}
    assert reloaded.synced_volumes == {"Alpha/Vol 01.xtc": "sig-1"}
    assert reloaded.synced_volume_snapshots["Alpha/Vol 01.xtc"].chapters[0].suwayomi_chapter_id == 42
    assert reloaded.reading_progress["Alpha/Vol 01.xtc"].page_in_volume == 4
    assert "Alpha/Vol 01.xtc" in reloaded.pending_progress_resets

    # Corrupt the SQLite DB header -> quarantines cleanly and boots fresh WAL DB
    db_path.write_bytes(b"NOT A VALID SQLITE DATABASE HEADER" * 64)
    recovered = SyncState(db_path)
    assert recovered.tracked_series == set()
    assert recovered._store.get_journal_mode() == "wal"
    assert len(list(db_path.parent.glob("state.corrupt.*"))) == 1


def test_legacy_state_json_one_shot_auto_migration_to_sqlite_wal(tmp_path: Path) -> None:
    """Existing v2.3.0 state.json automatically migrates into SQLite WAL without losing progress."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    legacy_json = cfg_dir / "state.json"
    legacy_payload = {
        "tracked_series": ["LegacySeries"],
        "untracked_overrides": ["MutedSeries"],
        "synced_volumes": {"LegacySeries/Vol 01.xtc": "sig-legacy"},
        "synced_volume_snapshots": {
            "LegacySeries/Vol 01.xtc": {
                "signature": "sig-legacy",
                "page_count": 20,
                "chapters": [
                    {"name": "Chapter 1", "label": "1", "start_page": 0, "end_page": 9},
                    {"name": "Chapter 2", "label": "2", "start_page": 10, "end_page": 19},
                ],
            }
        },
        "reading_progress": {
            "LegacySeries/Vol 01.xtc": {
                "rel_path": "LegacySeries/Vol 01.xtc",
                "volume_signature": "sig-legacy",
                "chapter_name": "Chapter 2",
                "chapter_label": "2",
                "chapter_index": 1,
                "page_in_volume": 14,
                "page_in_chapter": 4,
                "total_pages": 20,
                "updated_at": 1700000500.0,
                "source_event": "reader.exit",
            }
        },
        "pending_progress_resets": {},
        "seen_event_ids": ["old-ev-1", "old-ev-2"],
    }
    legacy_json.write_text(json.dumps(legacy_payload), encoding="utf-8")

    # Boot with Settings.state_path (`state.db`) -> auto-migrates sibling `state.json`
    st = SyncState(cfg_dir / "state.db")
    assert st.tracked_series == {"LegacySeries"}
    assert st.untracked_overrides == {"MutedSeries"}
    assert st.reading_progress["LegacySeries/Vol 01.xtc"].chapter_name == "Chapter 2"
    assert st.reading_progress["LegacySeries/Vol 01.xtc"].page_in_volume == 14
    assert (cfg_dir / "state.json.migrated").exists()
    assert not legacy_json.exists()

    # Mutate in SQLite and verify reloading does NOT re-import legacy data
    st.set_tracked("LegacySeries", False)
    st2 = SyncState(cfg_dir / "state.db")
    assert "LegacySeries" not in st2.tracked_series


def test_offline_ts_zero_monotonic_receipt_ordering_during_3_to_2_consolidation(tmp_path: Path) -> None:
    """Offline CrossPoint events with ts=0 preserve receipt order across volumes during 3->2 consolidation."""
    cfg = _make_cfg(tmp_path, chapters_per_volume=2, short_series_max=1)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    chaps = [(f"Chapter {i}", str(i), _make_cbz(tmp_path / f"src/c{i}.cbz", 2)) for i in range(1, 7)]
    process_series_sync(cfg, state, "OfflineManga", "Auth", "ONGOING", "manual", None, False, chaps)

    with TestClient(app) as client:
        for v in ("Vol 01.xtc", "Vol 02.xtc", "Vol 03.xtc"):
            assert client.get(f"/s/{tok}/files/OfflineManga/{v}").status_code == 200

        # Offline ESP32 sends ts=0 sequentially as user reads Vol 01 -> Vol 02 -> Vol 03
        assert client.post(
            f"/s/{tok}/events/progress",
            json={"id": "off-1", "ts": 0, "book": "/Manga/OfflineManga/Vol 01.xtc", "page": 3, "source": "reader.exit"},
        ).status_code == 200
        assert client.post(
            f"/s/{tok}/events/progress",
            json={"id": "off-2", "ts": 0, "book": "/Manga/OfflineManga/Vol 02.xtc", "page": 3, "source": "reader.exit"},
        ).status_code == 200
        assert client.post(
            f"/s/{tok}/events/progress",
            json={"id": "off-3", "ts": 0, "book": "/Manga/OfflineManga/Vol 03.xtc", "page": 2, "source": "reader.exit"},
        ).status_code == 200

        t1 = state.reading_progress["OfflineManga/Vol 01.xtc"].updated_at
        t2 = state.reading_progress["OfflineManga/Vol 02.xtc"].updated_at
        t3 = state.reading_progress["OfflineManga/Vol 03.xtc"].updated_at
        assert 0.0 < t1 < t2 < t3

        # Consolidate 3 volumes (2 ch/vol) -> 2 volumes (3 ch/vol): Chapter 6 (from Vol 03) moves into Vol 02!
        cfg2 = _make_cfg(tmp_path, chapters_per_volume=3, short_series_max=1)
        process_series_sync(cfg2, state, "OfflineManga", "Auth", "ONGOING", "manual", None, False, chaps)
        series = state.get_series("OfflineManga")
        assert series is not None and len(series.volumes) == 2

        # Remapping Vol 02 MUST pick Vol 03's Chapter 6 (newest offline event), NOT Vol 02's older Chapter 4!
        remap = state.remap_for_volume(series, series.volumes[1])
        assert remap.needs_reset is True
        assert remap.target_chapter == "Chapter 6"


def test_suwayomi_two_way_pull_preseed_and_push_writeback(tmp_path: Path, monkeypatch) -> None:
    """Two-way Suwayomi GraphQL sync pulls initial read state and pushes CrossPoint progress back."""
    _SUWAYOMI_TOKENS.clear()
    manga_dir = tmp_path / "downloads" / "mangas" / "DemoSrc" / "TwoWay Saga"
    for i in range(1, 5):
        _make_cbz(manga_dir / f"Chapter {i}.cbz", n_pages=2)

    mutations_seen: list[tuple[str, dict]] = []
    fail_mutations = {"down": False}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        q = body.get("query", "")
        vars_ = body.get("variables") or {}
        if "mangas(condition:" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "mangas": {
                            "nodes": [
                                {
                                    "id": 77,
                                    "title": "TwoWay Saga",
                                    "author": "Author",
                                    "status": "ONGOING",
                                    "source": {"id": "1", "name": "DemoSrc", "displayName": "DemoSrc"},
                                    "categories": {"nodes": [{"id": 1, "name": "crosspoint"}]},
                                    "chapters": {
                                        "nodes": [
                                            {"id": 101, "name": "Chapter 1", "chapterNumber": 1.0, "sourceOrder": 1, "isDownloaded": True, "isRead": True, "lastPageRead": 1, "scanlator": ""},
                                            {"id": 102, "name": "Chapter 2", "chapterNumber": 2.0, "sourceOrder": 2, "isDownloaded": True, "isRead": True, "lastPageRead": 1, "scanlator": ""},
                                            {"id": 103, "name": "Chapter 3", "chapterNumber": 3.0, "sourceOrder": 3, "isDownloaded": True, "isRead": False, "lastPageRead": 0, "scanlator": ""},
                                            {"id": 104, "name": "Chapter 4", "chapterNumber": 4.0, "sourceOrder": 4, "isDownloaded": True, "isRead": False, "lastPageRead": 0, "scanlator": ""},
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                },
            )
        if fail_mutations["down"]:
            return httpx.Response(503, text="Suwayomi restarting")
        if "updateChapters(" in q:
            mutations_seen.append(("updateChapters", vars_))
            return httpx.Response(200, json={"data": {"updateChapters": {"chapters": []}}})
        if "updateChapter(" in q:
            mutations_seen.append(("updateChapter", vars_))
            return httpx.Response(200, json={"data": {"updateChapter": {"chapter": {"id": vars_.get("id")}}}})
        return httpx.Response(400, json={"errors": [{"message": "unexpected query"}]})

    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    cfg = _make_cfg(
        tmp_path,
        suwayomi_url="http://suwayomi.test",
        suwayomi_user="admin",
        suwayomi_pass="pw",
        suwayomi_writeback=True,
        suwayomi_pull_progress=True,
        chapters_per_volume=4,
    )
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    # 1) Pull sync builds volume with suwayomi_chapter_id AND pre-seeds progress to Chapter 3 (first unread!)
    asyncio.run(run_sync_once(cfg, state, app.state.sync_lock))
    series = state.get_series("TwoWay Saga")
    assert series is not None and len(series.volumes) == 1
    vol = series.volumes[0]
    assert [c.suwayomi_chapter_id for c in vol.chapters] == [101, 102, 103, 104]

    seeded = state.get_reading_progress(vol.rel_path)
    assert seeded is not None
    assert seeded.chapter_name == "Chapter 3"
    assert seeded.page_in_volume == vol.chapters[2].start_page
    assert seeded.source_event == "suwayomi.pull"

    with TestClient(app) as client:
        # Sidecar emits progress_dest targeting Chapter 3 so CrossPoint resumes right where Suwayomi left off!
        sc = client.get(f"/s/{tok}/files/{vol.rel_path}.meta.json").json()
        assert sc["target_chapter"] == "Chapter 3"
        assert sc["target_page"] == str(vol.chapters[2].start_page)
        assert "progress_dest" in sc

        # Download volume onto device
        assert client.get(f"/s/{tok}/files/{vol.rel_path}").status_code == 200

        # 2) Device advances into Chapter 4 (first page of Ch 4) -> pushes updateChapters([101,102,103]) + updateChapter(104, isRead=False)
        ch4_start = vol.chapters[3].start_page
        r_ev1 = client.post(
            f"/s/{tok}/events/progress",
            json={"id": "wb-1", "ts": 1700000100, "book": f"/Manga/{vol.rel_path}", "page": ch4_start},
        )
        assert r_ev1.status_code == 200
        body1 = r_ev1.json()
        assert body1["suwayomi_writeback"]["pushed"] is True
        assert ("updateChapters", {"ids": [101, 102, 103], "isRead": True}) in mutations_seen
        assert ("updateChapter", {"id": 104, "lastPageRead": 0}) in mutations_seen

        # Duplicate event ID MUST NOT fire redundant Suwayomi mutations!
        n_before = len(mutations_seen)
        r_dup = client.post(
            f"/s/{tok}/events/progress",
            json={"id": "wb-1", "ts": 1700000100, "book": f"/Manga/{vol.rel_path}", "page": ch4_start},
        )
        assert r_dup.status_code == 200 and r_dup.json()["duplicate"] is True
        assert len(mutations_seen) == n_before

        # Reaching final page of Chapter 4 marks Chapter 4 `isRead: True` too!
        ch4_end = vol.chapters[3].end_page
        r_ev2 = client.post(
            f"/s/{tok}/events/progress",
            json={"id": "wb-2", "ts": 1700000200, "book": f"/Manga/{vol.rel_path}", "page": ch4_end},
        )
        assert r_ev2.status_code == 200 and r_ev2.json()["suwayomi_writeback"]["active_is_read"] is True
        assert mutations_seen[-1] == ("updateChapter", {"id": 104, "lastPageRead": ch4_end - ch4_start, "isRead": True})

        # 3) Suwayomi outage NEVER breaks CrossPoint device progress recording!
        fail_mutations["down"] = True
        r_outage = client.post(
            f"/s/{tok}/events/progress",
            json={"id": "wb-3", "ts": 1700000300, "book": f"/Manga/{vol.rel_path}", "page": ch4_end},
        )
        assert r_outage.status_code == 200
        assert r_outage.json()["recorded"]["chapter_name"] == "Chapter 4"
        assert r_outage.json()["suwayomi_writeback"]["pushed"] is False

        # Re-running pull sync NEVER overwrites local CrossPoint progress!
        fail_mutations["down"] = False
        asyncio.run(run_sync_once(cfg, state, app.state.sync_lock))
        cur = state.get_reading_progress(vol.rel_path)
        assert cur is not None and cur.chapter_name == "Chapter 4" and cur.source_event == "reader.exit"
    _SUWAYOMI_TOKENS.clear()


def test_v24_encoder_env_vars_and_skip_cover_signature(tmp_path: Path) -> None:
    """All komapress v2.4.0 env vars parse into EncoderConfig and progress_bar_skip_cover affects signature."""
    s = Settings.from_env(
        {
            "SUWAYOMI_WRITEBACK": "true",
            "SUWAYOMI_PULL_PROGRESS": "true",
            "XTC_DESCREEN_HALFTONES": "false",
            "XTC_FLAT_FIELD": "false",
            "XTC_CONTRAST_COLOR": "false",
            "XTC_TYPOGRAPHY_PACK": "true",
            "XTC_STATUS_BAR_TOP": "16",
            "XTC_STATUS_BAR_BOTTOM": "20",
            "XTC_KEEP_COVER_UPRIGHT": "true",
            "XTC_SPREAD_MODE": "auto_rotate",
            "XTC_XTH_LEVELS": "0,70,180,255",
            "XTC_DETECTOR": "custom_plugin",
        }
    )
    assert s.suwayomi_writeback is True
    assert s.suwayomi_pull_progress is True
    enc = s.to_encoder_config()
    assert enc.descreen_halftones is False
    assert enc.flat_field_illumination is False
    assert enc.contrast_preserving_color is False
    assert enc.typography_aware_pack is True
    assert enc.status_bar_reserve_top == 16
    assert enc.status_bar_reserve_bottom == 20
    assert enc.keep_cover_upright is True
    assert enc.spread_mode == "auto_rotate"
    assert enc.xth_levels == (0.0, 70.0, 180.0, 255.0)
    assert enc.detector == "custom_plugin"

    ch1 = _make_cbz(tmp_path / "c1.cbz", 1)
    sig_skip = compute_volume_signature([("Chapter 1", "1", ch1)], enc.with_overrides(progress_bar=True, progress_bar_skip_cover=True))
    sig_noskip = compute_volume_signature([("Chapter 1", "1", ch1)], enc.with_overrides(progress_bar=True, progress_bar_skip_cover=False))
    assert sig_skip != sig_noskip
