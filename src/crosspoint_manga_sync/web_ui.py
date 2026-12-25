"""Web Dashboard UI, Session/Basic Auth, CSRF protection, and Plugin ZIP download routes."""

from __future__ import annotations

import asyncio
import html
import secrets
import time
import urllib.parse
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from crosspoint_manga_sync.auth import (
    MAX_LOGIN_BODY_BYTES,
    SESSION_COOKIE,
    create_session_token,
    is_same_origin_header,
    parse_basic_auth_utf8,
    parse_login_form,
    render_login_html,
    safe_next_path,
    verify_session_token,
)
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.device_api import fmt_mb, read_bounded_body, vol_owns_reset
from crosspoint_manga_sync.plugin import build_plugin_zip
from crosspoint_manga_sync.state import SyncState
from crosspoint_manga_sync.suwayomi import run_sync_once

_AUTH_HEADERS = {"WWW-Authenticate": 'Basic realm="CrossPoint Manga Sync", charset="UTF-8"'}


class LoginRedirect(Exception):
    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


def _is_https_request(request: Request, cfg: Settings | None = None) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https" or request.url.scheme == "https":
        return True
    return bool(cfg is not None and cfg.public_url.strip().lower().startswith("https://"))


def require_web_auth(request: Request) -> str:
    cfg: Settings = request.app.state.settings
    if cfg.disable_web_auth:
        return "anonymous"
    if not cfg.web_pass:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard disabled: set WEB_PASS (or DISABLE_WEB_AUTH=true behind reverse-proxy auth).",
        )
    cookie_tok = request.cookies.get(SESSION_COOKIE)
    if verify_session_token(cookie_tok, request.app.state.api_secret, cfg):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            exp_scheme = "https" if _is_https_request(request, cfg) else "http"
            if not is_same_origin_header(
                request.headers.get("origin"),
                request.headers.get("host"),
                expected_scheme=exp_scheme,
                sec_fetch_site=request.headers.get("sec-fetch-site"),
                require_signal=True,
            ):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-origin request rejected")
        return cfg.web_user
    auth_hdr = request.headers.get("Authorization")
    parsed = parse_basic_auth_utf8(auth_hdr)
    if parsed is None:
        accept = request.headers.get("accept", "").lower()
        if request.method == "GET" and "text/html" in accept and not auth_hdr:
            nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise LoginRedirect(safe_next_path(nxt))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers=_AUTH_HEADERS,
        )
    username, password = parsed
    ok_u = secrets.compare_digest(username.encode("utf-8"), cfg.web_user.encode("utf-8"))
    ok_p = secrets.compare_digest(password.encode("utf-8"), cfg.web_pass.encode("utf-8"))
    if not (ok_u and ok_p):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers=_AUTH_HEADERS,
        )
    return username


def _render_dashboard_html(cfg: Settings, state: SyncState) -> str:
    rows = []
    for series in state.list_series():
        tracked = state.is_tracked(series)
        pending = state.pending_volumes_for_series(series) if tracked else []
        vol_parts = []
        prog_parts = []
        for v in series.volumes:
            vol_parts.append(f"{v.filename} (Ch {v.chapter_start_label}-{v.chapter_end_label}, {fmt_mb(v.size_bytes)})")
            prog = state.get_reading_progress(v.rel_path)
            owns_reset, tgt_page, tgt_ch = vol_owns_reset(state, series, v)
            if prog is not None:
                ch_lbl = prog.chapter_name or f"Ch {prog.chapter_label or prog.chapter_index + 1}"
                status_note = (
                    f" &rarr; <b>reverts to {html.escape(tgt_ch or ch_lbl)} p.{tgt_page + 1}</b>"
                    if owns_reset and tgt_page is not None
                    else ""
                )
                prog_parts.append(
                    f"{html.escape(v.filename)}: {html.escape(ch_lbl)} (p.{prog.page_in_volume + 1}/{max(1, prog.total_pages)}){status_note}"
                )
        vol_list = ", ".join(vol_parts)
        prog_html = f"<br><small>Reading: {'; '.join(prog_parts)}</small>" if prog_parts else ""
        btn_label = f"Untrack from {cfg.device_name}" if tracked else f"Track on {cfg.device_name}"
        action = "untrack" if tracked else "track"
        badge = (
            f'<span class="badge warn">{len(pending)} update(s)</span>'
            if pending
            else ('<span class="badge ok">Synced</span>' if tracked else '<span class="badge muted">Library only</span>')
        )
        rows.append(
            f"<tr>"
            f"<td><b>{html.escape(series.title)}</b><br>"
            f"<small>{html.escape(series.author or series.source_kind)} &middot; {series.total_chapters} ch</small>{prog_html}</td>"
            f"<td>{badge}</td>"
            f"<td><small>{html.escape(vol_list)}</small></td>"
            f"<td><form method='post' action='/toggle/{urllib.parse.quote(series.slug)}/{action}' style='margin:0'>"
            f"<button type='submit'>{html.escape(btn_label)}</button></form></td>"
            f"</tr>"
        )
    empty_msg = (
        "<tr><td colspan='4'>No downloaded chapters yet. Subscribe and download chapters in Suwayomi, "
        f"or drop CBZ/EPUB folders into <code>{html.escape(str(cfg.manual_dir))}/&lt;Series&gt;/</code>.</td></tr>"
    )
    table_body = "\n".join(rows) if rows else empty_msg
    err_html = f'<div class="err">Last error: {html.escape(state.last_error)}</div>' if state.last_error else ""
    last_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.last_sync_at)) if state.last_sync_at else "Never"
    suwayomi_btn = (
        f'<a class="btn" href="{html.escape(cfg.suwayomi_public_url)}" target="_blank" rel="noopener">Open Suwayomi</a>'
        if cfg.suwayomi_public_url
        else ""
    )
    logout_btn = (
        '<form method="post" action="/logout" style="margin:0 0 0 auto"><button type="submit">Sign Out</button></form>'
        if not cfg.disable_web_auth
        else ""
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%23c97a16'/%3E%3Ctext x='16' y='22' font-size='18' text-anchor='middle' fill='%23fff' font-family='sans-serif'%3EM%3C/text%3E%3C/svg%3E">
<title>CrossPoint Manga Sync ({html.escape(cfg.device_name)})</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;background:#121417;color:#e8eaed;margin:0;padding:24px;max-width:980px}}
a{{color:#8ab4f8}} h1{{margin:0 0 8px}} .bar{{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:16px 0}}
button,.btn{{background:#2b313a;color:#fff;border:1px solid #444c56;border-radius:8px;padding:8px 14px;cursor:pointer;text-decoration:none;font-size:14px}}
button:hover,.btn:hover{{background:#3a424e}} .primary{{background:#c97a16;border-color:#c97a16}}
table{{width:100%;border-collapse:collapse;margin-top:16px}} th,td{{text-align:left;padding:12px 10px;border-bottom:1px solid #262b33;vertical-align:top}}
.badge{{display:inline-block;padding:3px 8px;border-radius:99px;font-size:12px;font-weight:600}}
.ok{{background:#1b4332;color:#95d5b2}} .warn{{background:#5c3d00;color:#ffd166}} .muted{{background:#262b33;color:#9aa0a6}}
.err{{background:#4a1515;color:#ffb4a2;padding:10px 14px;border-radius:8px;margin:12px 0}}
small{{color:#9aa0a6}}
</style></head><body>
<h1>CrossPoint Manga Sync ({html.escape(cfg.device_name)})</h1>
<small>{cfg.xtc_width}&times;{cfg.xtc_height} {html.escape(cfg.format_label)} &middot; {cfg.chapters_per_volume} ch/vol &middot; Last scan: {last_ts} {"(syncing...)" if state.syncing else ""}</small>
{err_html}
<div class="bar">
  <form method="post" action="/sync-now" style="margin:0"><button class="primary" type="submit">Scan &amp; Convert Now</button></form>
  <a class="btn" href="/plugin.zip">Download CrossPoint Plugin (.zip)</a>
  {suwayomi_btn}
  {logout_btn}
</div>
<table>
  <thead><tr><th>Series</th><th>Device Status</th><th>Volumes ({html.escape(cfg.vol_ext.upper().lstrip('.'))})</th><th>Action</th></tr></thead>
  <tbody>{table_body}</tbody>
</table>
</body></html>"""


def build_web_router(
    cfg: Settings,
    state: SyncState,
    api_secret: str,
    sync_lock: asyncio.Lock,
) -> APIRouter:
    """Construct the authenticated web dashboard, login/logout, and plugin download router."""
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def dashboard(_: Annotated[str, Depends(require_web_auth)], response: Response):
        response.headers["Cache-Control"] = "no-store"
        return _render_dashboard_html(cfg, state)

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = "/"):
        if cfg.disable_web_auth:
            return RedirectResponse("/", status_code=303)
        if not cfg.web_pass:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Dashboard disabled: set WEB_PASS (or DISABLE_WEB_AUTH=true behind reverse-proxy auth).",
            )
        nxt = safe_next_path(next)
        if verify_session_token(request.cookies.get(SESSION_COOKIE), api_secret, cfg):
            return RedirectResponse(nxt, status_code=303)
        return HTMLResponse(
            render_login_html(cfg.device_name, nxt, ttl_days=cfg.session_ttl_days),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/login")
    async def login_submit(request: Request):
        if cfg.disable_web_auth:
            return RedirectResponse("/", status_code=303)
        if not cfg.web_pass:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Dashboard disabled")
        raw = await read_bounded_body(request, MAX_LOGIN_BODY_BYTES, "Login payload")
        username, password, nxt = parse_login_form(raw)
        ok_u = secrets.compare_digest(username.encode("utf-8"), cfg.web_user.encode("utf-8"))
        ok_p = secrets.compare_digest(password.encode("utf-8"), cfg.web_pass.encode("utf-8"))
        if not (ok_u and ok_p):
            return HTMLResponse(
                render_login_html(cfg.device_name, nxt, error="Invalid username or password.", ttl_days=cfg.session_ttl_days),
                status_code=status.HTTP_401_UNAUTHORIZED,
                headers={"Cache-Control": "no-store"},
            )
        resp = RedirectResponse(nxt, status_code=303)
        resp.set_cookie(
            SESSION_COOKIE,
            create_session_token(api_secret, cfg),
            max_age=max(1, cfg.session_ttl_days) * 86_400,
            httponly=True,
            secure=_is_https_request(request, cfg),
            samesite="lax",
            path="/",
        )
        return resp

    @router.post("/logout")
    async def logout_submit(request: Request):
        exp_scheme = "https" if _is_https_request(request, cfg) else "http"
        if not is_same_origin_header(
            request.headers.get("origin"),
            request.headers.get("host"),
            expected_scheme=exp_scheme,
            sec_fetch_site=request.headers.get("sec-fetch-site"),
            require_signal=True,
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-origin request rejected")
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(
            SESSION_COOKIE, path="/", httponly=True, secure=_is_https_request(request, cfg), samesite="lax"
        )
        return resp

    @router.post("/sync-now")
    async def web_sync_now(_: Annotated[str, Depends(require_web_auth)]):
        await run_sync_once(cfg, state, sync_lock)
        return RedirectResponse("/", status_code=303)

    @router.post("/toggle/{slug}/{action}")
    async def web_toggle(slug: str, action: str, _: Annotated[str, Depends(require_web_auth)]):
        if action not in ("track", "untrack"):
            raise HTTPException(status_code=400, detail="Invalid action")
        await asyncio.to_thread(state.set_tracked, slug, action == "track")
        return RedirectResponse("/", status_code=303)

    @router.get("/plugin.zip")
    async def download_plugin_zip(_: Annotated[str, Depends(require_web_auth)]):
        return Response(
            content=build_plugin_zip(cfg, api_secret),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="crosspoint-manga-plugin.zip"'},
        )

    return router
