"""Tests for Suwayomi chapter matching, volume chunking, signature invalidation, and manual CBZ encoding."""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import compute_volume_signature, inspect_xtc
from crosspoint_manga_sync.state import SyncState, safe_folder_name
from crosspoint_manga_sync.suwayomi import (
    chunk_chapters,
    find_manga_download_dir,
    match_downloaded_chapters,
    run_sync_once,
)


def _make_cbz(path: Path, n_pages: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(n_pages):
            im = Image.new("L", (400, 600), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([30, 30, 370, 280], fill=170, outline=10, width=4)
            dr.rectangle([30, 310, 370, 570], fill=130, outline=10, width=4)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{i + 1:03d}.png", buf.getvalue())
    return path


def test_safe_folder_name_and_chunking():
    assert safe_folder_name('My: "Best" / Manga?  ') == "My Best Manga"
    assert safe_folder_name("...") == "Untitled"

    chaps = [(f"Chapter {i}", str(i), Path(f"ch{i}.cbz")) for i in range(1, 26)]
    assert [len(c) for c in chunk_chapters(chaps, "ONGOING", 25, 10, 16)] == [10, 10, 5]
    assert len(chunk_chapters(chaps[:12], "COMPLETED", 12, 10, 16)) == 1

    vols = [(f"Vol. {i}", str(i), Path(f"v{i}.cbz")) for i in range(1, 5)]
    assert [len(c) for c in chunk_chapters(vols, "ONGOING", 4, 10, 16)] == [1, 1, 1, 1]


def test_suwayomi_dir_and_chapter_matching(tmp_path: Path):
    manga_dir = tmp_path / "downloads" / "mangas" / "MangaDex (EN)" / "Starlight Saga"
    ch1 = _make_cbz(manga_dir / "TeamA_Chapter 1.cbz", 1)
    ch2 = _make_cbz(manga_dir / "Chapter 2.cbz", 1)
    extra = _make_cbz(manga_dir / "Extra 3.cbz", 1)
    (manga_dir / ".hidden.cbz").write_bytes(b"ignored")

    manga = {
        "title": "Starlight Saga",
        "source": {"displayName": "MangaDex (EN)", "name": "MangaDex"},
    }
    assert find_manga_download_dir(tmp_path / "downloads", manga) == manga_dir

    gql = [
        {"name": "Chapter 2", "chapterNumber": 2.0, "sourceOrder": 2, "isDownloaded": True, "scanlator": ""},
        {"name": "Chapter 1", "chapterNumber": 1.0, "sourceOrder": 1, "isDownloaded": True, "scanlator": "TeamA"},
        {"name": "Chapter 3", "chapterNumber": 3.0, "sourceOrder": 3, "isDownloaded": False, "scanlator": ""},
    ]
    matched = match_downloaded_chapters(manga_dir, gql)
    assert [m[2] for m in matched] == [ch1, ch2, extra]
    assert [m[1] for m in matched[:2]] == ["1", "2"]


def test_manual_sync_builds_valid_xtc_and_signature_tracks_encoder_changes(tmp_path: Path):
    manual = tmp_path / "manual"
    ch1 = _make_cbz(manual / "Alpine Demo" / "ch01.cbz", 1)
    ch2 = _make_cbz(manual / "Alpine Demo" / "ch02.cbz", 1)

    settings = Settings(
        suwayomi_url="",
        web_pass="secret",
        downloads_dir=tmp_path / "downloads",
        manual_dir=manual,
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        config_dir=tmp_path / "config",
        xtc_width=240,
        xtc_height=360,
        xtc_dither_mode="hybrid_ostro",
        encode_workers=1,
    )
    state = SyncState(settings.state_path)
    asyncio.run(run_sync_once(settings, state, asyncio.Lock()))

    assert "Alpine Demo" in state.series_map
    series = state.series_map["Alpine Demo"]
    assert len(series.volumes) == 1
    vol = series.volumes[0]
    assert vol.disk_path.exists()

    meta = inspect_xtc(vol.disk_path)
    assert meta.width == 240 and meta.height == 360 and len(meta.chapters) == 2

    # Changing encoder settings changes signature automatically
    sig1 = compute_volume_signature([("ch01", "1", ch1), ("ch02", "2", ch2)], settings.to_encoder_config())
    settings_pb = Settings(
        suwayomi_url="",
        output_dir=tmp_path / "out",
        xtc_width=240,
        xtc_height=360,
        xtc_dither_mode="hybrid_ostro",
        xtc_progress_bar=True,
    )
    sig2 = compute_volume_signature([("ch01", "1", ch1), ("ch02", "2", ch2)], settings_pb.to_encoder_config())
    assert sig1 != sig2


def test_auto_encode_workers_and_page_parallel_distribution(tmp_path: Path, monkeypatch):
    """Auto CPU worker scaling stays in [4, 12], respects env overrides, and delegates page parallelism cleanly."""
    s_auto = Settings.from_env({})
    assert 4 <= s_auto.encode_workers <= 12
    assert Settings.from_env({"ENCODE_WORKERS": "6"}).encode_workers == 6

    manual = tmp_path / "manual"
    _make_cbz(manual / "Single Chap" / "ch01.cbz", 4)
    seen_workers: list[int] = []
    import crosspoint_manga_sync.suwayomi as suw

    orig_enc = suw.encode_chapter_cached

    def _spy(source_path, cache_dir, config, *, workers=1, is_first_chapter=True):
        seen_workers.append(workers)
        return orig_enc(source_path, cache_dir, config, workers=workers, is_first_chapter=is_first_chapter)

    monkeypatch.setattr(suw, "encode_chapter_cached", _spy)
    s_par = Settings(
        suwayomi_url="",
        web_pass="secret",
        downloads_dir=tmp_path / "dl",
        manual_dir=manual,
        output_dir=tmp_path / "out_par",
        cache_dir=tmp_path / "cache_par",
        config_dir=tmp_path / "cfg_par",
        xtc_width=240,
        xtc_height=360,
        encode_workers=4,
    )
    st_par = SyncState(s_par.state_path)
    asyncio.run(run_sync_once(s_par, st_par, asyncio.Lock()))
    assert seen_workers == [4], f"Expected single chapter to receive all 4 page workers, got {seen_workers}"

    s_seq = Settings(
        suwayomi_url="",
        web_pass="secret",
        downloads_dir=tmp_path / "dl",
        manual_dir=manual,
        output_dir=tmp_path / "out_seq",
        cache_dir=tmp_path / "cache_seq",
        config_dir=tmp_path / "cfg_seq",
        xtc_width=240,
        xtc_height=360,
        encode_workers=1,
    )
    st_seq = SyncState(s_seq.state_path)
    asyncio.run(run_sync_once(s_seq, st_seq, asyncio.Lock()))
    par_bytes = st_par.series_map["Single Chap"].volumes[0].disk_path.read_bytes()
    seq_bytes = st_seq.series_map["Single Chap"].volumes[0].disk_path.read_bytes()
    # Mask XTC header `created_ts` uint32 at offset 296..300 so wall-clock second boundaries stay deterministic
    assert len(par_bytes) == len(seq_bytes) and len(par_bytes) > 300
    assert par_bytes[:296] + par_bytes[300:] == seq_bytes[:296] + seq_bytes[300:], (
        "Multi-worker single-chapter volume differed from sequential build!"
    )


def test_ov_cache_preserved_cbr_pdf_ignored_and_footer_pad_signature(tmp_path: Path, monkeypatch):
    """OpenVINO cache dirs survive pruning, unsupported .cbr/.pdf files are skipped cleanly, and footer_corner_pad hashes."""
    manual = tmp_path / "manual"
    ch1 = _make_cbz(manual / "Mixed Formats" / "ch01.cbz", 1)
    (manual / "Mixed Formats" / "ch02.cbr").write_bytes(b"Rar!\x1a\x07\x00dummy")
    (manual / "Mixed Formats" / "ch03.pdf").write_bytes(b"%PDF-1.4 dummy")

    cache_dir = tmp_path / "cache"
    (cache_dir / "StaleSeries").mkdir(parents=True)
    (cache_dir / "StaleSeries" / "old.kp9").write_bytes(b"stale")
    for ov_name in (".ov_cache", "ov_cache", "custom_ov_cache"):
        d = cache_dir / ov_name
        d.mkdir(parents=True)
        (d / "compiled.blob").write_bytes(b"npu-blob")
    nested_ov = cache_dir / "openvino" / "nested_blobs"
    nested_ov.mkdir(parents=True)
    (nested_ov / "compiled.blob").write_bytes(b"nested-npu")
    monkeypatch.setenv("KOMAPRESS_OV_CACHE_DIR", str(nested_ov))

    settings = Settings(
        suwayomi_url="",
        web_pass="secret",
        downloads_dir=tmp_path / "dl",
        manual_dir=manual,
        output_dir=tmp_path / "out",
        cache_dir=cache_dir,
        config_dir=tmp_path / "cfg",
        xtc_width=240,
        xtc_height=360,
        encode_workers=1,
    )
    state = SyncState(settings.state_path)
    asyncio.run(run_sync_once(settings, state, asyncio.Lock()))

    assert "Mixed Formats" in state.series_map
    assert state.series_map["Mixed Formats"].total_chapters == 1
    assert not (cache_dir / "StaleSeries").exists()
    for ov_name in (".ov_cache", "ov_cache"):
        assert (cache_dir / ov_name / "compiled.blob").exists()
    assert (nested_ov / "compiled.blob").exists()

    # EncoderConfig startup validation rejects out-of-range progress_bar_height, status bar overflow, NaN floats
    import pytest

    from crosspoint_manga_sync.komapress_native import EncoderConfig

    for bad_kw in (
        {"progress_bar_height": 30},
        {"status_bar_reserve_top": 300, "status_bar_reserve_bottom": 300},
        {"gamma": float("nan")},
        {"dither_strength": 1.5},
        {"margin_pad": -4},
        {"threshold": float("inf")},
        {"threshold": float("-inf")},
        {"threshold": -0.5},
        {"threshold": 255.99},
    ):
        with pytest.raises(ValueError):
            EncoderConfig(**bad_kw)

    # Nested layout protection: _prune_removed_series_dirs must NEVER delete config/manual/cache/downloads
    from crosspoint_manga_sync.suwayomi import _prune_removed_series_dirs

    nested_base = tmp_path / "nested_root"
    for sub in ("config", "manual", "cache", "downloads", "stale_series"):
        (nested_base / sub).mkdir(parents=True, exist_ok=True)
        (nested_base / sub / "marker.txt").write_text("keep", encoding="utf-8")
    nested_settings = Settings(
        suwayomi_url="",
        output_dir=nested_base,
        config_dir=nested_base / "config",
        manual_dir=nested_base / "manual",
        cache_dir=nested_base / "cache",
        downloads_dir=nested_base / "downloads",
    )
    _prune_removed_series_dirs(nested_settings, set())
    for sub in ("config", "manual", "cache", "downloads"):
        assert (nested_base / sub / "marker.txt").exists()
    assert not (nested_base / "stale_series").exists()

    cfg_a = settings.to_encoder_config()
    cfg_b = Settings(
        suwayomi_url="",
        output_dir=tmp_path / "out",
        xtc_width=240,
        xtc_height=360,
        xtc_footer_corner_pad=28,
    ).to_encoder_config()
    assert compute_volume_signature([("ch01", "1", ch1)], cfg_a) != compute_volume_signature([("ch01", "1", ch1)], cfg_b)


def test_unmounted_downloads_dir_never_prunes_or_drops_writebacks(tmp_path: Path, monkeypatch) -> None:
    """If Suwayomi reports downloaded chapters while downloads_dir is unmounted/missing,
    sync must fail closed (clean_sync=False): preserve volumes, caches, state, and pending writebacks."""
    import asyncio

    from crosspoint_manga_sync import suwayomi
    from crosspoint_manga_sync.progress import ReadingProgress
    from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo

    out_dir = tmp_path / "out"
    cache_dir = tmp_path / "cache"
    cfg_dir = tmp_path / "config"
    missing_dl = tmp_path / "unmounted_downloads"
    (out_dir / "sampleseries").mkdir(parents=True, exist_ok=True)
    vol_file = out_dir / "sampleseries" / "SampleSeries_Vol01.xtc"
    vol_file.write_bytes(b"XTC\x00dummy")
    (cache_dir / "sampleseries").mkdir(parents=True, exist_ok=True)
    (cache_dir / "sampleseries" / "ch1.kp9").write_bytes(b"cache")

    settings = Settings(
        suwayomi_url="http://127.0.0.1:4567",
        downloads_dir=missing_dl,
        output_dir=out_dir,
        cache_dir=cache_dir,
        config_dir=cfg_dir,
        manual_dir=tmp_path / "manual",
        suwayomi_writeback=True,
    )
    state = SyncState(settings.state_path)
    state.replace_series_map(
        {
            "sampleseries": SeriesInfo(
                slug="sampleseries",
                title="SampleSeries",
                author="",
                status="ONGOING",
                source_kind="suwayomi",
                suwayomi_id=7,
                in_auto_category=False,
                total_chapters=1,
                volumes=[
                    VolumeInfo(
                        vol_num=1,
                        filename="SampleSeries_Vol01.xtc",
                        rel_path="sampleseries/SampleSeries_Vol01.xtc",
                        disk_path=vol_file,
                        chapter_start_label="Ch 1",
                        chapter_end_label="Ch 1",
                        chapter_count=1,
                        page_count=10,
                        size_bytes=9,
                        signature="abc",
                        updated_at=1.0,
                    )
                ],
            )
        }
    )
    state.mark_downloaded("sampleseries/SampleSeries_Vol01.xtc", "abc")
    state.enqueue_suwayomi_writeback(
        "sampleseries/SampleSeries_Vol01.xtc",
        ReadingProgress(
            rel_path="sampleseries/SampleSeries_Vol01.xtc",
            volume_signature="abc",
            chapter_name="Ch 1",
            chapter_label="1",
            chapter_index=0,
            page_in_volume=9,
            page_in_chapter=9,
            total_pages=10,
            updated_at=100.0,
            suwayomi_chapter_id=101,
        ),
    )

    async def fake_fetch(_settings: Settings):
        return [
            {
                "id": 7,
                "title": "SampleSeries",
                "author": "",
                "status": "ONGOING",
                "categories": {"nodes": []},
                "chapters": {"nodes": [{"id": 101, "name": "Ch 1", "chapterNumber": 1, "isDownloaded": True}]},
            }
        ]

    monkeypatch.setattr(suwayomi, "fetch_suwayomi_mangas", fake_fetch)
    asyncio.run(suwayomi._sync_one_pass(settings, state))

    assert state.last_error != ""
    assert vol_file.exists()
    assert (cache_dir / "sampleseries" / "ch1.kp9").exists()
    assert state.get_series("sampleseries") is not None
    assert state.is_volume_synced("sampleseries/SampleSeries_Vol01.xtc", "abc")
    assert len(state.list_pending_suwayomi_writebacks()) == 1


def test_unmounted_manual_dir_never_prunes_manual_series(tmp_path: Path) -> None:
    """Missing/unmounted manual_dir MUST preserve existing manual outputs, cache, and SQLite sync state."""
    from crosspoint_manga_sync import suwayomi
    from crosspoint_manga_sync.state import SeriesInfo, VolumeInfo

    out_dir = tmp_path / "output"
    cache_dir = tmp_path / "cache"
    (out_dir / "manualbook").mkdir(parents=True)
    vol_file = out_dir / "manualbook" / "ManualBook_Vol01.xtc"
    vol_file.write_bytes(b"XTC_VALID")
    (cache_dir / "manualbook").mkdir(parents=True)
    (cache_dir / "manualbook" / "ch1.kp9").write_bytes(b"CACHE")

    settings = Settings(
        suwayomi_url="",
        downloads_dir=tmp_path / "downloads",
        manual_dir=tmp_path / "unmounted_manual_share",
        output_dir=out_dir,
        cache_dir=cache_dir,
        config_dir=tmp_path / "config",
    )
    state = SyncState(settings.state_path)
    state.replace_series_map(
        {
            "manualbook": SeriesInfo(
                slug="manualbook",
                title="ManualBook",
                author="",
                status="COMPLETED",
                source_kind="manual",
                suwayomi_id=None,
                in_auto_category=False,
                total_chapters=1,
                volumes=[
                    VolumeInfo(
                        vol_num=1,
                        filename="ManualBook_Vol01.xtc",
                        rel_path="manualbook/ManualBook_Vol01.xtc",
                        disk_path=vol_file,
                        chapter_start_label="Ch 1",
                        chapter_end_label="Ch 1",
                        chapter_count=1,
                        page_count=10,
                        size_bytes=9,
                        signature="sig1",
                        updated_at=1.0,
                    )
                ],
            )
        }
    )
    state.mark_downloaded("manualbook/ManualBook_Vol01.xtc", "sig1")

    asyncio.run(suwayomi._sync_one_pass(settings, state))

    assert "Manual manga directory inaccessible" in state.last_error
    assert vol_file.exists()
    assert (cache_dir / "manualbook" / "ch1.kp9").exists()
    assert state.get_series("manualbook") is not None
    assert state.is_volume_synced("manualbook/ManualBook_Vol01.xtc", "sig1")


def test_empty_downloads_subdir_stub_never_prunes_or_drops_writebacks(tmp_path: Path, monkeypatch) -> None:
    """An empty stale manga stub directory under downloads_dir must NOT bypass the unmounted-downloads guard."""
    from crosspoint_manga_sync import suwayomi
    from crosspoint_manga_sync.progress import ReadingProgress
    from crosspoint_manga_sync.state import SeriesInfo, VolumeInfo

    out_dir = tmp_path / "output"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    (dl_dir / "mangas" / "Src" / "Alpha").mkdir(parents=True)  # Empty stub dir, zero chapters on disk!
    for slug, title in (("alpha", "Alpha"), ("beta", "Beta")):
        (out_dir / slug).mkdir(parents=True)
        (out_dir / slug / f"{title}_Vol01.xtc").write_bytes(b"XTC_VALID")

    settings = Settings(
        suwayomi_url="http://127.0.0.1:4567",
        downloads_dir=dl_dir,
        manual_dir=tmp_path / "manual",
        output_dir=out_dir,
        cache_dir=cache_dir,
        config_dir=tmp_path / "config",
        suwayomi_writeback=True,
    )
    state = SyncState(settings.state_path)
    state.replace_series_map(
        {
            slug: SeriesInfo(
                slug=slug,
                title=title,
                author="",
                status="ONGOING",
                source_kind="suwayomi",
                suwayomi_id=sid,
                in_auto_category=False,
                total_chapters=1,
                volumes=[
                    VolumeInfo(
                        vol_num=1,
                        filename=f"{title}_Vol01.xtc",
                        rel_path=f"{slug}/{title}_Vol01.xtc",
                        disk_path=out_dir / slug / f"{title}_Vol01.xtc",
                        chapter_start_label="Ch 1",
                        chapter_end_label="Ch 1",
                        chapter_count=1,
                        page_count=10,
                        size_bytes=9,
                        signature=f"sig_{slug}",
                        updated_at=1.0,
                    )
                ],
            )
            for sid, slug, title in ((1, "alpha", "Alpha"), (2, "beta", "Beta"))
        }
    )
    state.mark_downloaded("beta/Beta_Vol01.xtc", "sig_beta")
    state.enqueue_suwayomi_writeback(
        "beta/Beta_Vol01.xtc",
        ReadingProgress(
            rel_path="beta/Beta_Vol01.xtc",
            volume_signature="sig_beta",
            chapter_name="Ch 1",
            chapter_label="1",
            chapter_index=0,
            page_in_volume=9,
            page_in_chapter=9,
            total_pages=10,
            updated_at=100.0,
            suwayomi_chapter_id=202,
        ),
    )

    async def fake_fetch(_settings: Settings):
        return [
            {"id": 1, "title": "Alpha", "author": "", "status": "ONGOING", "categories": {"nodes": []},
             "chapters": {"nodes": [{"id": 101, "name": "Ch 1", "chapterNumber": 1, "isDownloaded": True}]}},
            {"id": 2, "title": "Beta", "author": "", "status": "ONGOING", "categories": {"nodes": []},
             "chapters": {"nodes": [{"id": 202, "name": "Ch 1", "chapterNumber": 1, "isDownloaded": True}]}},
        ]

    monkeypatch.setattr(suwayomi, "fetch_suwayomi_mangas", fake_fetch)
    asyncio.run(suwayomi._sync_one_pass(settings, state))

    assert "downloads directory inaccessible" in state.last_error
    assert (out_dir / "alpha" / "Alpha_Vol01.xtc").exists()
    assert (out_dir / "beta" / "Beta_Vol01.xtc").exists()
    assert state.get_series("alpha") is not None
    assert state.get_series("beta") is not None
    assert state.is_volume_synced("beta/Beta_Vol01.xtc", "sig_beta")
    assert len(state.list_pending_suwayomi_writebacks()) == 1


def test_transient_sqlite_error_during_legacy_migration_never_quarantines_state_json(tmp_path: Path, monkeypatch) -> None:
    """A transient sqlite3.OperationalError during legacy migration must preserve state.json and retry cleanly."""
    import json
    import sqlite3

    from crosspoint_manga_sync.storage import SQLiteStateStore

    legacy = tmp_path / "state.json"
    legacy.write_text(json.dumps({"tracked_series": ["series-alpha-vol1"], "synced_volumes": {"a/b.xtc": "sig"}}), encoding="utf-8")

    store = SQLiteStateStore(legacy)
    orig_save = store.save_payload

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "save_payload", boom)
    try:
        store.load_payload()
        raise AssertionError("Expected sqlite3.OperationalError to propagate")
    except sqlite3.OperationalError:
        pass

    assert legacy.exists(), "Valid state.json was wrongly quarantined on transient SQLite error!"
    assert not list(tmp_path.glob("state.corrupt.*")), "No corrupt quarantine file should exist!"

    # Subsequent retry after lock clears MUST migrate all legacy state cleanly
    monkeypatch.setattr(store, "save_payload", orig_save)
    migrated = store.load_payload()
    assert migrated["tracked_series"] == ["series-alpha-vol1"]
    assert migrated["synced_volumes"] == {"a/b.xtc": "sig"}


def test_encoder_config_xth_levels_rejects_float32_narrowing_ties() -> None:
    """EncoderConfig must reject xth_levels that appear distinct in float64 but collapse in C11 float32."""
    import pytest

    from crosspoint_manga_sync.komapress_native import EncoderConfig

    for bad in [(100.0, 100.00000001, 200.0, 255.0), (0.0, 1e-50, 128.0, 255.0)]:
        with pytest.raises(ValueError, match="float32"):
            EncoderConfig(xth_levels=bad)
    with pytest.raises(ValueError, match="float32"):
        EncoderConfig(target_zoom=1e-50)
    with pytest.raises(ValueError, match="1e30"):
        EncoderConfig(target_zoom=1e31)
    with pytest.raises(ValueError, match="1e30"):
        EncoderConfig(max_zoom=1e31)
    with pytest.raises(ValueError, match="1e30"):
        EncoderConfig(max_zoom=1e40)
    with pytest.raises(ValueError, match="float32"):
        EncoderConfig(min_solo_ratio=1e-50)
    ok = EncoderConfig(xth_levels=(0.0, 85.0, 170.0, 255.0))
    assert ok.xth_levels == (0.0, 85.0, 170.0, 255.0)
