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
            assert man["version"] == "4.0.0"
            dev = json.loads(zf.read("manga/device.json"))
            assert dev["version"] == "4.0.0"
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


def test_crosspoint_catalog_glyph_hygiene_and_download_size_context(tmp_path: Path):
    """CrossPoint plain-text UI renders control chars as replacement diamonds; verify all 6 endpoints."""
    cfg = _make_settings(tmp_path, chapters_per_volume=1, short_series_max=1)
    _write_cbz(cfg.manual_dir / "Demo Comic" / "Ch 01.cbz")
    _write_cbz(cfg.manual_dir / "Demo Comic" / "Ch 02.cbz")
    app = create_app(cfg, enable_background_sync=False)
    asyncio.run(run_sync_once(cfg, app.state.sync_state, app.state.sync_lock))
    # Inject dirty upstream control characters into title, author, and chapter labels!
    s = app.state.sync_state.get_series("Demo Comic")
    assert s is not None
    s.title = "Demo\nComic\tTitle\x0bRaw"
    s.author = "Auth\r\nName"
    s.volumes[0].chapter_start_label = "1\n2"
    s.volumes[0].chapter_end_label = "1\t3"
    token = app.state.api_secret

    with TestClient(app) as client:
        assert client.get(f"/s/{token}/files/Demo Comic/Vol 01.xtc").status_code == 200

        r_lists = client.get(f"/s/{token}/lists")
        assert r_lists.status_code == 200
        assert len(r_lists.json()["lists"]) == 1
        for entry in r_lists.json()["lists"]:
            t = entry["title"]
            assert all(ord(c) >= 32 and ord(c) != 127 for c in t), f"/lists dirty title: {t!r}"

        endpoints = [
            f"/s/{token}/updates",
            f"/s/{token}/on-device",
            f"/s/{token}/all-series",
            f"/s/{token}/series/Demo Comic",
            f"/s/{token}/search?q=demo",
        ]
        checked = 0
        for ep in endpoints:
            resp = client.get(ep)
            assert resp.status_code == 200
            for item in resp.json()["items"]:
                checked += 1
                for field in ("title", "author", "description"):
                    val = str(item.get(field, ""))
                    assert all(ord(c) >= 32 and ord(c) != 127 for c in val), f"{ep} {field} dirty: {val!r}"
                assert ("MB" in item["title"]) or ("KB" in item["title"]), f"{ep} title missing size: {item['title']!r}"
                assert ("MB" not in item["author"]) and ("KB" not in item["author"]), (
                    f"{ep} author duplicates file size under title: {item['author']!r}"
                )
        assert checked >= 6


def test_hardware_bezel_insets_auto_resolution_and_env_overrides():
    """Settings.from_env auto-resolves FreeInk hardware bezel insets and honors explicit overrides."""
    s_a4 = Settings.from_env({"DEVICE_NAME": "EEGO A4", "XTC_WIDTH": "552", "XTC_HEIGHT": "768"})
    assert s_a4.xtc_bezel_insets == (24, 8, 16, 8)
    assert s_a4.xtc_footer_corner_pad == 40
    enc_a4 = s_a4.to_encoder_config()
    assert enc_a4.bezel_insets == (24, 8, 16, 8)
    assert enc_a4.footer_corner_pad == 40

    # Explicit zero override disables bezel insets & footer corner pad even on EEGO A4
    s_off = Settings.from_env(
        {"DEVICE_NAME": "EEGO A4", "XTC_WIDTH": "552", "XTC_HEIGHT": "768", "XTC_BEZEL_INSETS": "0,0,0,0"}
    )
    assert s_off.xtc_bezel_insets == (0, 0, 0, 0)
    assert s_off.xtc_footer_corner_pad == 0

    # Xteink X4 & X4 Pro auto-resolve exact FreeInk SDK hardware insets
    s_x4 = Settings.from_env({"DEVICE_NAME": "Xteink X4", "XTC_WIDTH": "480", "XTC_HEIGHT": "800"})
    assert s_x4.xtc_bezel_insets == (9, 3, 3, 3)
    s_x4p = Settings.from_env({"DEVICE_NAME": "Xteink X4 Pro", "XTC_WIDTH": "480", "XTC_HEIGHT": "800"})
    assert s_x4p.xtc_bezel_insets == (9, 7, 3, 7)
    # XTC_DEVICE_PRESET alone inherits both native screen dimensions AND bezel insets
    s_preset_only = Settings.from_env({"XTC_DEVICE_PRESET": "xteink-x4-pro"})
    assert (s_preset_only.xtc_width, s_preset_only.xtc_height) == (480, 800)
    assert s_preset_only.xtc_bezel_insets == (9, 7, 3, 7)
    s_onepage = Settings.from_env({"XTC_DEVICE_PRESET": "onepage"})
    assert s_onepage.xtc_bezel_insets == (0, 0, 0, 0)

    # Invalid bezel/corner/preset env vars MUST fail fast with ValueError at startup
    import pytest

    for bad_env in (
        {"XTC_BEZEL_INSETS": "-5,0,0,0"},
        {"XTC_BEZEL_INSETS": "300,300,0,0"},
        {"XTC_FOOTER_CORNER_PAD": "-10"},
        {"XTC_FOOTER_CORNER_PAD": "500"},
        {"XTC_DEVICE_PRESET": "nonexistent-device"},
    ):
        with pytest.raises(ValueError):
            Settings.from_env(bad_env)


def test_persistent_session_cookie_login_and_suwayomi_jwt_fallback(tmp_path: Path, monkeypatch):
    """Browser visits use persistent 30-day HttpOnly session cookies instead of repeated Basic Auth popups."""
    import httpx

    from crosspoint_manga_sync.auth import SESSION_COOKIE, create_session_token, verify_session_token
    from crosspoint_manga_sync.suwayomi import _SUWAYOMI_TOKENS, fetch_suwayomi_mangas

    cfg = _make_settings(tmp_path, session_ttl_days=30)
    app = create_app(cfg, enable_background_sync=False)
    with TestClient(app) as client:
        # Interactive browser GET redirects to /login (no HTTP Basic Auth modal!)
        r_browser = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"}, follow_redirects=False)
        assert r_browser.status_code == 303
        assert r_browser.headers["location"] == "/login"

        # Non-HTML API/curl GET still returns 401 Basic Auth
        assert client.get("/", headers={"Accept": "application/json"}).status_code == 401

        # GET /login renders dark-mode form
        r_form = client.get("/login")
        assert r_form.status_code == 200 and 'name="password"' in r_form.text

        # Bad password returns 401 inline error (no WWW-Authenticate popup)
        r_bad = client.post("/login", content="username=admin&password=wrong&next=/", headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r_bad.status_code == 401 and "www-authenticate" not in {k.lower() for k in r_bad.headers}

        # Valid login sets persistent HttpOnly SameSite=Lax cookie & neutralizes open redirect
        r_ok = client.post(
            "/login",
            content="username=admin&password=testpass123&next=//evil.example/phish",
            headers={"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-Proto": "https"},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303 and r_ok.headers["location"] == "/"
        sc = r_ok.headers.get("set-cookie", "")
        assert f"{SESSION_COOKIE}=" in sc and "HttpOnly" in sc and "samesite=lax" in sc.lower() and "Secure" in sc
        assert "Max-Age=2592000" in sc

        # Subsequent dashboard loads & form posts succeed with cookie only (no re-login on refresh!)
        cookie_val = r_ok.cookies[SESSION_COOKIE]
        client.cookies.set(SESSION_COOKIE, cookie_val)
        r_dash = client.get("/")
        assert r_dash.status_code == 200 and "Sign Out" in r_dash.text
        assert r_dash.headers.get("cache-control") == "no-store"

        # Cross-origin sibling subdomain POST is rejected (Origin != Host)
        r_csrf = client.post("/logout", headers={"Origin": "https://other.example.com", "Host": "manga-sync.example.com"})
        assert r_csrf.status_code == 403

        # Crafted oversized / non-ASCII / Unicode-digit cookies NEVER crash with HTTP 500
        for bad_ck in ("9" * 5000 + "." + "a" * 64, "\u0669" * 10 + "." + "a" * 64, "1999999999." + "\u00e9" * 64):
            assert verify_session_token(bad_ck, app.state.api_secret, cfg) is False
        client.cookies.set(SESSION_COOKIE, "9" * 5000 + "." + "a" * 64)
        assert client.get("/login").status_code == 200
        assert client.get("/", headers={"Accept": "application/json"}).status_code == 401

        # Oversized login POST is rejected with 413 before buffering
        assert client.post("/login", content="a" * 5000, headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 413

        # Password rotation or expiry immediately revokes old tokens
        assert verify_session_token(cookie_val, app.state.api_secret, cfg) is True
        rotated_cfg = _make_settings(tmp_path, web_pass="newpass456")
        assert verify_session_token(cookie_val, app.state.api_secret, rotated_cfg) is False
        expired_tok = create_session_token(app.state.api_secret, cfg, now=1.0)
        assert verify_session_token(expired_tok, app.state.api_secret, cfg) is False

        # Logout rejects headerless cross-site POST (require_signal=True) and clears session cookie on same-origin POST
        client.cookies.set(SESSION_COOKIE, cookie_val)
        assert client.post("/logout", follow_redirects=False).status_code == 403
        r_out = client.post("/logout", headers={"Origin": "https://testserver"}, follow_redirects=False)
        assert r_out.status_code == 303 and r_out.headers["location"] == "/login"

    # Suwayomi UI_LOGIN JWT fallback, null refreshToken, HTML 200 error, pass rotation & Basic fallback
    _SUWAYOMI_TOKENS.clear()
    state_mode = {"mode": "ui_ok", "login_n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        q = body.get("query", "")
        auth = req.headers.get("authorization", "")
        mode = state_mode["mode"]
        if mode == "basic_only":
            if auth.startswith("Basic "):
                return httpx.Response(200, json={"data": {"mangas": {"nodes": [{"id": 9, "title": "Basic Manga"}]}}})
            return httpx.Response(401, text="Basic auth required")
        if "refreshToken(" in q:
            if mode == "ref_null":
                return httpx.Response(200, json={"data": {"refreshToken": None}, "errors": [{"message": "expired"}]})
            if mode == "ref_html":
                return httpx.Response(200, text="<html>502 Bad Gateway</html>")
            return httpx.Response(200, json={"data": {"refreshToken": {"accessToken": "tok-ref"}}})
        if "login(" in q:
            state_mode["login_n"] += 1
            return httpx.Response(
                200,
                json={"data": {"login": {"accessToken": f"tok-{state_mode['login_n']}", "refreshToken": "ref-1"}}},
            )
        if auth in ("Bearer tok-1", "Bearer tok-2", "Bearer tok-3", "Bearer tok-ref"):
            if mode in ("ref_null", "ref_html") and auth == "Bearer tok-1":
                return httpx.Response(200, json={"errors": [{"message": "Exception while fetching data (/mangas) : Unauthorized"}]})
            return httpx.Response(200, json={"data": {"mangas": {"nodes": [{"id": 1, "title": auth}]}}})
        # Mirror Suwayomi UI_LOGIN real behavior: HTTP 200 with GraphQL Unauthorized error!
        return httpx.Response(200, json={"errors": [{"message": "UnauthorizedException: Unauthorized"}]})

    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    s_cfg = _make_settings(tmp_path, suwayomi_url="http://suwayomi.test", suwayomi_user="admin", suwayomi_pass="pw1")
    # 1) Initial UI_LOGIN fallback acquires tok-1
    assert asyncio.run(fetch_suwayomi_mangas(s_cfg)) == [{"id": 1, "title": "Bearer tok-1"}]
    # 2) Expired refreshToken returning {"data": {"refreshToken": null}} cleanly falls through to login -> tok-2!
    state_mode["mode"] = "ref_null"
    assert asyncio.run(fetch_suwayomi_mangas(s_cfg)) == [{"id": 1, "title": "Bearer tok-2"}]
    # 3) HTML 200 error on refresh cleanly falls through to login -> tok-3!
    _SUWAYOMI_TOKENS[next(iter(_SUWAYOMI_TOKENS))] = ("tok-1", "ref-1")
    state_mode["mode"] = "ref_html"
    assert asyncio.run(fetch_suwayomi_mangas(s_cfg)) == [{"id": 1, "title": "Bearer tok-3"}]
    # 4) Password rotation uses a distinct cache key (never sends stale Bearer token!)
    s_cfg2 = _make_settings(tmp_path, suwayomi_url="http://suwayomi.test", suwayomi_user="admin", suwayomi_pass="pw2")
    state_mode["mode"] = "basic_only"
    assert asyncio.run(fetch_suwayomi_mangas(s_cfg2)) == [{"id": 9, "title": "Basic Manga"}]
    # 5) Stale cached JWT evicts and falls back cleanly to Basic Auth if server switched back to BASIC_AUTH!
    assert asyncio.run(fetch_suwayomi_mangas(s_cfg)) == [{"id": 9, "title": "Basic Manga"}]
    _SUWAYOMI_TOKENS.clear()
