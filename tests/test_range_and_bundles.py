"""Tests for RFC 9110 resumable byte-range downloads, transactional multi-volume bundles, and sleep-drain hygiene."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.plugin import build_plugin_files
from crosspoint_manga_sync.progress import decode_progress_bin
from crosspoint_manga_sync.state import SyncState
from crosspoint_manga_sync.suwayomi import process_series_sync


def _make_cbz(path: Path, n_pages: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(n_pages):
            im = Image.new("L", (320, 480), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 300, 460], fill=170, outline=10, width=4)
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
        chapters_per_volume=2,
        short_series_max=2,
        xtc_width=240,
        xtc_height=320,
        encode_workers=1,
    )
    base.update(overrides)
    return Settings(**base)


def test_http_range_206_416_if_range_and_commit_only_on_eof(tmp_path: Path) -> None:
    """RFC 9110 Range downloads: partial chunks do NOT mark synced; final chunk to EOF commits & matches bit-for-bit."""
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 3)
    series = process_series_sync(cfg, state, "RangeManga", "Auth", "ONGOING", "manual", None, False, [("Chapter 1", "1", ch1)])
    assert series is not None
    vol = series.volumes[0]
    raw_disk = vol.disk_path.read_bytes()
    total_sz = len(raw_disk)
    assert total_sz > 2000

    with TestClient(app) as client:
        url = f"/s/{tok}/files/{vol.rel_path}"

        # 1) First partial Range request (bytes=0-999) returns 206 + ETag + Accept-Ranges, does NOT mark synced!
        r1 = client.get(url, headers={"Range": "bytes=0-999"})
        assert r1.status_code == 206
        assert r1.headers["accept-ranges"] == "bytes"
        assert r1.headers["content-range"] == f"bytes 0-999/{total_sz}"
        assert r1.headers["content-length"] == "1000"
        etag = r1.headers["etag"]
        assert etag.startswith('"') and etag.endswith('"')
        assert r1.content == raw_disk[:1000]
        assert vol.rel_path not in state.synced_volumes
        assert "RangeManga" not in state.tracked_series

        # 2) Unsatisfiable & malformed ranges return 416 with `Content-Range: bytes */<size>`
        for bad_rng in (f"bytes={total_sz}-", "bytes=99999999-", "bytes=500-100", "bytes=-0", "bytes=abc-def"):
            r_bad = client.get(url, headers={"Range": bad_rng})
            assert r_bad.status_code == 416, f"Expected 416 for {bad_rng}, got {r_bad.status_code}"
            assert r_bad.headers["content-range"] == f"bytes */{total_sz}"
            assert vol.rel_path not in state.synced_volumes

        # 3) Stale or weak If-Range falls back to full 200 OK instead of splicing corrupt bytes!
        r_stale = client.get(url, headers={"Range": "bytes=1000-1999", "If-Range": '"stale-old-etag"'})
        assert r_stale.status_code == 200 and r_stale.content == raw_disk
        # Reset tracked/synced to test clean resume path
        state.set_tracked("RangeManga", False)
        r_weak = client.get(url, headers={"Range": "bytes=1000-1999", "If-Range": f"W/{etag}"})
        assert r_weak.status_code == 200 and len(r_weak.content) == total_sz
        state.set_tracked("RangeManga", False)

        # 4) Matching strong If-Range resumes cleanly from offset 1000 -> EOF (206) and commits mark_downloaded!
        r2 = client.get(url, headers={"Range": "bytes=1000-", "If-Range": etag})
        assert r2.status_code == 206
        assert r2.headers["content-range"] == f"bytes 1000-{total_sz - 1}/{total_sz}"
        assert r1.content + r2.content == raw_disk
        assert state.synced_volumes.get(vol.rel_path) == vol.signature
        assert "RangeManga" in state.tracked_series

        # 5) Suffix byte range (`bytes=-128`) returns exact last 128 bytes
        r_suf = client.get(url, headers={"Range": "bytes=-128"})
        assert r_suf.status_code == 206
        assert r_suf.headers["content-range"] == f"bytes {total_sz - 128}-{total_sz - 1}/{total_sz}"
        assert r_suf.content == raw_disk[-128:]


def test_transactional_multivolume_bundle_rollback_and_atomic_commit(tmp_path: Path) -> None:
    """Mid-bundle Wi-Fi drop must NOT mark earlier volumes synced; full bundle commits atomically on final .meta.json."""
    cfg = _make_cfg(tmp_path, chapters_per_volume=1, short_series_max=1)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 2)
    ch2 = _make_cbz(tmp_path / "src/ch2.cbz", 2)
    series = process_series_sync(
        cfg, state, "BundleManga", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", ch1), ("Chapter 2", "2", ch2)],
    )
    assert series is not None and len(series.volumes) == 2
    state.set_tracked("BundleManga", True)

    with TestClient(app) as client:
        upd = client.get(f"/s/{tok}/updates").json()["items"]
        sync_all = upd[0]
        assert sync_all["id"] == "sync-all-updates"
        base = sync_all["base"]
        files = sync_all["files"]

        # Multi-volume bundle uses transactional `/bundle/<id>/files/` and orders ALL .xtc BEFORE ALL .meta.json!
        assert f"/s/{tok}/bundle/" in base and base.endswith("/files/")
        assert files == [
            "BundleManga/Vol 01.xtc",
            "BundleManga/Vol 02.xtc",
            "BundleManga/Vol 01.xtc.meta.json",
            "BundleManga/Vol 02.xtc.meta.json",
        ]
        path_prefix = base.removeprefix("https://sync.example.com")

        # 1) Simulate Wi-Fi drop mid-bundle: Vol 01 finishes 100%, Vol 02 aborts after 400 bytes -> ZERO volumes committed!
        r_v1 = client.get(f"{path_prefix}{files[0]}")
        assert r_v1.status_code == 200
        r_v2_part = client.get(f"{path_prefix}{files[1]}", headers={"Range": "bytes=0-399"})
        assert r_v2_part.status_code == 206
        assert state.synced_volumes == {}, "Vol 01 was falsely marked synced before bundle completed!"

        # Even if a buggy client jumped to the sentinel without finishing Vol 02.xtc, fail closed with 410 Gone!
        assert client.get(f"{path_prefix}{files[3]}").status_code == 410
        assert state.synced_volumes == {}

        # /updates MUST STILL offer BOTH volumes after rollback!
        upd_retry = client.get(f"/s/{tok}/updates").json()["items"][0]
        assert len(upd_retry["files"]) == 4

        # 2) Complete retry cleanly (including Range resume on Vol 02) -> final .meta.json atomically commits BOTH!
        p2 = upd_retry["base"].removeprefix("https://sync.example.com")
        f2 = upd_retry["files"]
        assert client.get(f"{p2}{f2[0]}").status_code == 200
        assert client.get(f"{p2}{f2[1]}", headers={"Range": "bytes=0-511"}).status_code == 206
        assert client.get(f"{p2}{f2[1]}", headers={"Range": "bytes=512-"}).status_code == 206
        assert state.synced_volumes == {}, "Must wait until commit sentinel (.meta.json) finishes!"
        assert client.get(f"{p2}{f2[2]}").status_code == 200
        assert state.synced_volumes == {}, "First .meta.json must not prematurely commit bundle!"
        assert client.get(f"{p2}{f2[3]}").status_code == 200

        # Both volumes atomically synced & /updates is now empty!
        assert set(state.synced_volumes.keys()) == {"BundleManga/Vol 01.xtc", "BundleManga/Vol 02.xtc"}
        assert client.get(f"/s/{tok}/updates").json()["items"] == []

        # 3) Unknown/expired bundle_id after server restart fails closed with HTTP 410 Gone
        r_exp = client.get(f"/s/{tok}/bundle/expired-bundle-id/files/BundleManga/Vol 01.xtc")
        assert r_exp.status_code == 410


def test_multivolume_reset_priority_puts_reset_volume_first_in_bundle(tmp_path: Path) -> None:
    """When Vol 02 owns a chapter-start layout reset and Vol 01 does not, Vol 02 MUST be files[0] (staged.front())."""
    cfg = _make_cfg(tmp_path, chapters_per_volume=2, short_series_max=2)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    c1 = _make_cbz(tmp_path / "src/c1.cbz", 2)
    c2 = _make_cbz(tmp_path / "src/c2.cbz", 2)
    c3 = _make_cbz(tmp_path / "src/c3.cbz", 2)
    c4 = _make_cbz(tmp_path / "src/c4.cbz", 3)
    process_series_sync(
        cfg, state, "PrioManga", "Auth", "ONGOING", "manual", None, False,
        [("Chapter 1", "1", c1), ("Chapter 2", "2", c2), ("Chapter 3", "3", c3), ("Chapter 4", "4", c4)],
    )

    with TestClient(app) as client:
        assert client.get(f"/s/{tok}/files/PrioManga/Vol 01.xtc").status_code == 200
        assert client.get(f"/s/{tok}/files/PrioManga/Vol 02.xtc").status_code == 200
        # Reader is actively mid-Chapter 4 in Vol 02!
        assert client.post(
            f"/s/{tok}/events/session",
            json={"id": "p1", "ts": 1000, "book": "/Manga/PrioManga/Vol 02.xtc", "end_progress_bp": 8000},
        ).status_code == 200

        # Both volumes rebuild: Vol 01 gets slightly edited (no progress), Vol 02 shifts Ch 4 start 2 -> 4!
        c1_new = _make_cbz(tmp_path / "src/c1_new.cbz", 3)
        c3_big = _make_cbz(tmp_path / "src/c3_big.cbz", 4)
        process_series_sync(
            cfg, state, "PrioManga", "Auth", "ONGOING", "manual", None, False,
            [("Chapter 1", "1", c1_new), ("Chapter 2", "2", c2), ("Chapter 3", "3", c3_big), ("Chapter 4", "4", c4)],
        )

        item = client.get(f"/s/{tok}/updates").json()["items"][0]
        files = item["files"]
        # Vol 02 MUST be files[0] (`staged.front()`) AND all .xtc precede all .meta.json!
        assert files == [
            "PrioManga/Vol 02.xtc",
            "PrioManga/Vol 01.xtc",
            "PrioManga/Vol 02.xtc.meta.json",
            "PrioManga/Vol 01.xtc.meta.json",
        ]
        prefix = item["base"].removeprefix("https://sync.example.com")
        for f in files[:2]:
            assert client.get(f"{prefix}{f}").status_code == 200
        sc_v2 = client.get(f"{prefix}{files[2]}").json()
        assert sc_v2["target_chapter"] == "Chapter 4" and sc_v2["target_page"] == "4"
        assert "progress_dest" in sc_v2
        assert client.get(f"{prefix}{files[3]}").status_code == 200

        # Committed PendingProgressReset is ready for CrossPoint's immediate `book.downloaded` -> `/progress-bin`!
        pb = client.get(f"/s/{tok}/progress-bin", params={"page": "4", "path": "/Manga/PrioManga/Vol 02.xtc"})
        assert pb.status_code == 200 and decode_progress_bin(pb.content) == 4
        assert client.get(f"/s/{tok}/progress-sync").json()["resets"] == []


def test_crosspoint_device_json_sleep_drain_budget_hygiene() -> None:
    """Generated device.json keeps deferrable `reader.exit` (no `connect: true`), <=2 connect handlers, and <8 KB."""
    files = build_plugin_files(Settings(public_url="https://sync.example.com"), "tok123")
    raw = files["device.json"]
    assert len(raw.encode("utf-8")) < 8192
    dev = json.loads(raw)
    events = dev["events"]
    assert set(events.keys()) == {"reader.session", "reader.exit", "sleep.enter", "book.downloaded"}
    assert events["reader.exit"].get("connect") is not True
    assert events["sleep.enter"].get("connect") is not True
    connect_handlers = [k for k, v in events.items() if v.get("connect") is True]
    assert set(connect_handlers) == {"reader.session", "book.downloaded"}


def test_browse_storm_never_evicts_active_bundle_and_replay_safe(tmp_path: Path) -> None:
    """Paginated browsing across 300 series does NOT evict an active in-flight bundle, and commit removes bundle_id."""
    from crosspoint_manga_sync.state import SeriesInfo, VolumeInfo

    cfg = _make_cfg(tmp_path, chapters_per_volume=1, short_series_max=1)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 2)
    ch2 = _make_cbz(tmp_path / "src/ch2.cbz", 2)
    target = process_series_sync(
        cfg, state, "ActiveManga", "Auth", "ONGOING", "manual", None, True,
        [("Chapter 1", "1", ch1), ("Chapter 2", "2", ch2)],
    )
    assert target is not None
    # Populate 300 additional multi-volume series in catalog
    big_map = {target.slug: target}
    for i in range(300):
        slug = f"Catalog_{i:03d}"
        vols = [
            VolumeInfo(
                vol_num=v,
                filename=f"Vol {v:02d}.xtc",
                rel_path=f"{slug}/Vol {v:02d}.xtc",
                disk_path=tmp_path / "xtc" / slug / f"Vol {v:02d}.xtc",
                chapter_start_label=str(v),
                chapter_end_label=str(v),
                chapter_count=1,
                page_count=10,
                size_bytes=4096,
                signature=f"sig-{i}-{v}",
                updated_at=100.0,
            )
            for v in (1, 2)
        ]
        big_map[slug] = SeriesInfo(slug, f"Catalog {i:03d}", "Auth", "ONGOING", "manual", None, True, 2, vols)
    state.replace_series_map(big_map)

    with TestClient(app) as client:
        # Start downloading ActiveManga's 2-volume bundle
        detail = client.get(f"/s/{tok}/series/ActiveManga").json()["items"]
        dl_all = next(it for it in detail if it["title"].startswith("Download All"))
        prefix = dl_all["base"].removeprefix("https://sync.example.com")
        bid = dl_all["base"].split("/bundle/")[1].split("/files/")[0]
        files = dl_all["files"]
        assert client.get(f"{prefix}{files[0]}").status_code == 200  # Stages Vol 01

        # Trigger heavy catalog browse storm across 35 pages (>256 series)
        for pg in range(1, 36):
            assert client.get(f"/s/{tok}/on-device?page={pg}&limit=8").status_code == 200
            assert client.get(f"/s/{tok}/search?q=Catalog&page={pg}&limit=8").status_code == 200

        # Active in-flight bundle MUST still exist & commit BOTH volumes atomically!
        assert app.state.bundle_tracker.has_bundle(bid) is True
        assert client.get(f"{prefix}{files[1]}").status_code == 200
        assert client.get(f"{prefix}{files[2]}").status_code == 200
        assert client.get(f"{prefix}{files[3]}").status_code == 200
        assert set(state.synced_volumes.keys()) == {"ActiveManga/Vol 01.xtc", "ActiveManga/Vol 02.xtc"}
        # Committed bundle is removed immediately (zero stale replay swallowing!)
        assert app.state.bundle_tracker.has_bundle(bid) is False


def test_head_etag_toctou_range_edge_cases_unicode_disp_and_413_stream(tmp_path: Path) -> None:
    """HEAD requests, ETag size/mtime TOCTOU guard, non-ASCII ranges, Unicode Content-Disposition, and 413 bound."""
    import os

    from crosspoint_manga_sync.state import safe_folder_name

    # URL-reserved characters `#%&+?` are stripped by safe_folder_name
    slug = safe_folder_name("日本語 #1 & +2% ?Manga")
    assert all(ch not in slug for ch in "#%&+?")

    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 2)
    series = process_series_sync(cfg, state, slug, "Auth", "ONGOING", "manual", None, False, [("Chapter 1", "1", ch1)])
    assert series is not None
    vol = series.volumes[0]
    raw_disk = vol.disk_path.read_bytes()

    with TestClient(app) as client:
        url = f"/s/{tok}/files/{vol.rel_path}"

        # 1) HEAD returns exact headers + empty body and NEVER marks volume synced
        r_head = client.head(url)
        assert r_head.status_code == 200
        assert r_head.content == b""
        assert r_head.headers["content-length"] == str(len(raw_disk))
        assert r_head.headers["accept-ranges"] == "bytes"
        etag1 = r_head.headers["etag"]
        assert vol.rel_path not in state.synced_volumes
        # Content-Disposition is strictly ASCII-safe
        r_head.headers["content-disposition"].encode("ascii")

        # HEAD on .meta.json works without committing
        r_mhead = client.head(f"{url}.meta.json")
        assert r_mhead.status_code == 200 and r_mhead.content == b"" and int(r_mhead.headers["content-length"]) > 10

        # 2) Multi-range falls back cleanly to 200 OK; non-ASCII/sign/underscore ranges return 416
        from crosspoint_manga_sync.transfers import parse_single_byte_range

        r_multi = client.get(url, headers={"Range": "bytes=0-10, 20-30"})
        assert r_multi.status_code == 200 and r_multi.content == raw_disk
        state.set_tracked(slug, False)
        for bad_rng in ("bytes=+0-10", "bytes=1_00-200", "bytes=-+5"):
            assert client.get(url, headers={"Range": bad_rng}).status_code == 416
        assert parse_single_byte_range("bytes=\u0660-\u0661\u0660", len(raw_disk)) == ("invalid", 0, 0)

        # 3) ETag binds size & mtime_ns: touching file mtime invalidates stale If-Range -> 200 OK (no splice!)
        st_old = vol.disk_path.stat()
        os.utime(vol.disk_path, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 5_000_000_000))
        r_toctou = client.get(url, headers={"Range": "bytes=100-199", "If-Range": etag1})
        assert r_toctou.status_code == 200 and r_toctou.content == raw_disk
        assert r_toctou.headers["etag"] != etag1

        # 4) Oversized >16 KB JSON event body rejected with HTTP 413 cleanly
        r_big = client.post(
            f"/s/{tok}/events/progress",
            content=("{" + '"pad":"' + ("A" * 20_000) + '"}').encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert r_big.status_code == 413


def test_expired_or_unknown_bundle_returns_410_gone(tmp_path: Path) -> None:
    """Expired, evicted, or already-committed bundle URLs must fail closed with HTTP 410 Gone."""
    cfg = _make_cfg(tmp_path, chapters_per_volume=1, short_series_max=1)
    app = create_app(cfg, enable_background_sync=False)
    state: SyncState = app.state.sync_state
    tok: str = app.state.api_secret

    ch1 = _make_cbz(tmp_path / "src/ch1.cbz", 2)
    ch2 = _make_cbz(tmp_path / "src/ch2.cbz", 2)
    series = process_series_sync(
        cfg, state, "ExpiredTest", "Auth", "ONGOING", "manual", None, False,
        [("Ch 1", "1", ch1), ("Ch 2", "2", ch2)],
    )
    assert series is not None and len(series.volumes) == 2
    state.set_series(series)
    vol = series.volumes[0]

    with TestClient(app) as client:
        # Unknown/evicted bundle ID -> HTTP 410 Gone (never silently falls through to 200 OK!)
        r_xtc = client.get(f"/s/{tok}/bundle/expired000000/files/{vol.rel_path}")
        assert r_xtc.status_code == 410
        r_meta = client.get(f"/s/{tok}/bundle/expired000000/files/{vol.rel_path}.meta.json")
        assert r_meta.status_code == 410
        assert vol.rel_path not in state.synced_volumes

        # Real bundle commits once, then replay on the same bundle ID returns HTTP 410 Gone
        detail = client.get(f"/s/{tok}/series/ExpiredTest").json()["items"]
        dl_all = next(it for it in detail if it["title"].startswith("Download All"))
        prefix = dl_all["base"].removeprefix("https://sync.example.com")
        for fname in dl_all["files"]:
            assert client.get(f"{prefix}{fname}").status_code == 200
        assert set(state.synced_volumes.keys()) == {"ExpiredTest/Vol 01.xtc", "ExpiredTest/Vol 02.xtc"}
        assert client.get(f"{prefix}{dl_all['files'][0]}").status_code == 410

        # Concurrent disk rebuild mid-bundle (size/mtime change -> sent_sig is None) MUST fail closed with 410 Gone!
        state.set_tracked("ExpiredTest", False)
        state.synced_volumes.clear()
        detail2 = client.get(f"/s/{tok}/series/ExpiredTest").json()["items"]
        dl_all2 = next(it for it in detail2 if it["title"].startswith("Download All"))
        prefix2 = dl_all2["base"].removeprefix("https://sync.example.com")
        vol.disk_path.write_bytes(vol.disk_path.read_bytes() + b"\x00\x00")
        assert client.get(f"{prefix2}{dl_all2['files'][0]}").status_code == 410
        assert client.get(f"{prefix2}{dl_all2['files'][-1]}").status_code == 410
        assert state.synced_volumes == {}
