"""Tests for FastAPI endpoints, authentication, CrossPoint plugin bundle, download tracking, and path safety."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.suwayomi import run_sync_once


def _write_cbz(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("L", (400, 600), 255)
    dr = ImageDraw.Draw(im)
    dr.rectangle([30, 30, 370, 570], fill=160, outline=10, width=4)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("001.png", buf.getvalue())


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


def test_dashboard_auth_fail_closed_and_plugin_zip(tmp_path: Path):
    # Empty WEB_PASS fails closed with 503 unless DISABLE_WEB_AUTH=true
    app_unconfigured = create_app(_make_settings(tmp_path / "a", web_pass=""), enable_background_sync=False)
    with TestClient(app_unconfigured) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 503
        assert client.get("/plugin.zip").status_code == 503

    app = create_app(_make_settings(tmp_path / "b"), enable_background_sync=False)
    secret = app.state.api_secret
    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        assert client.get("/", auth=("admin", "wrong")).status_code == 401
        r_ok = client.get("/", auth=("admin", "testpass123"))
        assert r_ok.status_code == 200 and "CrossPoint Manga Sync" in r_ok.text

        r_zip = client.get("/plugin.zip", auth=("admin", "testpass123"))
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            names = set(zf.namelist())
            assert {"manga/manifest.json", "manga/device.json", "manga/plugin.js", "manga/README.md"} <= names
            man = json.loads(zf.read("manga/manifest.json"))
            assert man["version"] == "2.0.0"
            dev = json.loads(zf.read("manga/device.json"))
            assert dev["version"] == "2.0.0"
            assert f"https://sync.example.com/s/{secret}/updates" in dev["browse"]["url"]
            assert dev["download"]["bundle"]["subdir"] == "Manga"
            evs = dev["events"]
            assert evs["reader.session"]["connect"] is True
            assert evs["reader.session"]["require_meta"] == "manga_sync_id"
            assert evs["book.downloaded"]["connect"] is True
            assert evs["book.downloaded"]["require_meta"] == "progress_dest"
            assert "page={meta.target_page}&path={event.path}" in evs["book.downloaded"]["download"]["url"]
            pjs = zf.read("manga/plugin.js").decode("utf-8")
            assert "export default" not in pjs
            assert "window.CrossPoint.registerPlugin" in pjs
            assert "/progress-sync" in pjs and "/progress-ack" in pjs


def test_crosspoint_catalog_download_tracking_and_path_traversal_guard(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    _write_cbz(cfg.manual_dir / "Demo Comic" / "01.cbz")
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    token = app.state.api_secret

    with TestClient(app) as client:
        # Wrong secret returns 404
        assert client.get("/s/bad-token/lists").status_code == 404

        lists = client.get(f"/s/{token}/lists").json()["lists"]
        assert len(lists) == 1 and lists[0]["id"] == "Demo Comic"

        # Before downloading, series is not tracked so /updates is empty
        assert client.get(f"/s/{token}/updates").json()["items"] == []

        # Browse all series exposes Vol 01.xtc
        all_items = client.get(f"/s/{token}/all-series").json()["items"]
        assert len(all_items) == 1
        rel_file = all_items[0]["files"][0]
        assert rel_file == "Demo Comic/Vol 01.xtc"

        # Path traversal & escape blocked
        assert client.get(f"/s/{token}/files/..%2Fconfig%2Fsecret.txt").status_code in (400, 404)
        assert client.get(f"/s/{token}/files/Demo Comic/missing.xtc").status_code == 404

        # Download volume -> automatically tracks series and marks volume synced!
        dl = client.get(f"/s/{token}/files/{rel_file}")
        assert dl.status_code == 200 and dl.content[:4] == b"XTC\x00"
        assert "Demo Comic" in app.state.sync_state.tracked_series
        assert rel_file in app.state.sync_state.synced_volumes

        # Untracking via dashboard clears synced markers
        res_un = client.post("/toggle/Demo%20Comic/untrack", auth=("admin", "testpass123"), follow_redirects=False)
        assert res_un.status_code == 303
        assert "Demo Comic" not in app.state.sync_state.tracked_series
        assert rel_file not in app.state.sync_state.synced_volumes
