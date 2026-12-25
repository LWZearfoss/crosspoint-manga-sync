"""Tests for Suwayomi chapter matching, volume chunking, signature invalidation, and manual CBZ encoding."""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

from komapress import inspect_xtc
from PIL import Image, ImageDraw

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import compute_volume_signature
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
    assert par_bytes == seq_bytes, "Multi-worker single-chapter volume differed from sequential build!"
