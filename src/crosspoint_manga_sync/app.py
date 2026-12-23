"""FastAPI application factory: CrossPoint Plugin API + authenticated Web Dashboard."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import secrets
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.plugin import build_plugin_zip
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo, load_or_create_secret
from crosspoint_manga_sync.suwayomi import run_sync_once

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("crosspoint-manga-sync")
_HTTP_BASIC = HTTPBasic(auto_error=False)


def _require_web_auth(
    request: Request,
    creds: Annotated[HTTPBasicCredentials | None, Depends(_HTTP_BASIC)],
) -> str:
    cfg: Settings = request.app.state.settings
    if cfg.disable_web_auth:
        return "anonymous"
    if not cfg.web_pass:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard disabled: set WEB_PASS (or DISABLE_WEB_AUTH=true behind reverse-proxy auth).",
        )
    if creds is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="CrossPoint Manga Sync"'},
        )
    ok_u = secrets.compare_digest(creds.username, cfg.web_user)
    ok_p = secrets.compare_digest(creds.password, cfg.web_pass)
    if not (ok_u and ok_p):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": 'Basic realm="CrossPoint Manga Sync"'},
        )
    return creds.username


def _fmt_mb(size_bytes: int) -> str:
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 1 else f"{size_bytes // 1024} KB"


def _paginate(items: list[dict[str, Any]], page: int, limit: int) -> dict[str, Any]:
    page = max(1, page)
    limit = max(1, min(16, limit))
    start = (page - 1) * limit
    return {"items": items[start : start + limit]}


def create_app(
    settings: Settings | None = None,
    *,
    enable_background_sync: bool = True,
) -> FastAPI:
    """Create a configured FastAPI instance for CrossPoint Manga Sync."""
    cfg = settings if settings is not None else Settings.from_env()
    api_secret = load_or_create_secret(cfg.secret_path)
    state = SyncState(cfg.state_path)
    sync_lock = asyncio.Lock()

    async def background_sync_loop() -> None:
        while True:
            await run_sync_once(cfg, state, sync_lock)
            await asyncio.sleep(cfg.sync_interval_sec)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        cfg.manual_dir.mkdir(parents=True, exist_ok=True)
        task = asyncio.create_task(background_sync_loop()) if enable_background_sync else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()

    app = FastAPI(title=f"CrossPoint Manga Sync ({cfg.device_name})", lifespan=lifespan)
    app.state.settings = cfg
    app.state.sync_state = state
    app.state.api_secret = api_secret
    app.state.sync_lock = sync_lock

    def check_secret(token: str) -> None:
        if not secrets.compare_digest(token, api_secret):
            raise HTTPException(status_code=404, detail="Not found")

    def files_base_url(token: str) -> str:
        return f"{cfg.public_url}/s/{token}/files/"

    def series_bundle_item(
        token: str,
        series: SeriesInfo,
        vols: list[VolumeInfo],
        title_override: str | None = None,
    ) -> dict[str, Any]:
        total_sz = sum(v.size_bytes for v in vols)
        total_ch = sum(v.chapter_count for v in vols)
        desc_lines = [
            f"Series: {series.title}",
            f"Author: {series.author or 'Unknown'}",
            f"Status: {series.status}",
            f"Included: {len(vols)} vol ({total_ch} chapters, {_fmt_mb(total_sz)})",
            "",
            "Files:",
        ] + [
            f"- {v.filename}: Ch {v.chapter_start_label}-{v.chapter_end_label} ({v.page_count}p, {_fmt_mb(v.size_bytes)})"
            for v in vols
        ]
        return {
            "id": series.slug,
            "title": title_override or series.title,
            "author": f"{len(vols)} vol, {total_ch} ch ({_fmt_mb(total_sz)})",
            "description": "\n".join(desc_lines),
            "base": files_base_url(token),
            "files": [v.rel_path for v in vols],
        }

    def volume_bundle_item(token: str, series: SeriesInfo, vol: VolumeInfo, synced: bool) -> dict[str, Any]:
        badge = " [Synced]" if synced else " [New]"
        return {
            "id": f"{series.slug}_v{vol.vol_num:02d}",
            "title": f"Vol {vol.vol_num:02d} (Ch {vol.chapter_start_label}-{vol.chapter_end_label}){badge}",
            "author": f"{vol.chapter_count} ch, {vol.page_count}p ({_fmt_mb(vol.size_bytes)})",
            "description": (
                f"{series.title} - Vol {vol.vol_num:02d}\n"
                f"Chapters {vol.chapter_start_label} to {vol.chapter_end_label} ({vol.chapter_count} chapters)\n"
                f"Pages: {vol.page_count} ({cfg.xtc_width}x{cfg.xtc_height} {cfg.format_label})\n"
                f"Size: {_fmt_mb(vol.size_bytes)}\n"
                f"Saved to: /Manga/{vol.rel_path}"
            ),
            "base": files_base_url(token),
            "files": [vol.rel_path],
        }

    @app.get("/health")
    async def health():
        return {"ok": True, "series_count": len(state.series_map), "syncing": state.syncing}

    @app.get("/s/{token}/lists")
    async def cp_dynamic_lists(token: str):
        check_secret(token)
        lists = []
        for series in sorted(state.series_map.values(), key=lambda x: x.title.lower()):
            pending = len(state.pending_volumes_for_series(series)) if state.is_tracked(series) else 0
            tag = f" ({pending} new)" if pending else (" [On Device]" if state.is_tracked(series) else "")
            lists.append(
                {
                    "id": series.slug,
                    "title": f"{series.title}{tag}",
                    "url": f"{cfg.public_url}/s/{token}/series/{urllib.parse.quote(series.slug)}?page={{page}}&limit={{limit}}",
                }
            )
        return {"lists": lists}

    @app.get("/s/{token}/updates")
    async def cp_updates(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        tracked = [
            s for s in sorted(state.series_map.values(), key=lambda x: x.title.lower()) if state.is_tracked(s)
        ]
        all_pending_files: list[str] = []
        all_pending_bytes = 0
        all_pending_desc: list[str] = []
        per_series_items: list[dict[str, Any]] = []

        for series in tracked:
            pending = state.pending_volumes_for_series(series)
            if not pending:
                continue
            for vol in pending:
                all_pending_files.append(vol.rel_path)
                all_pending_bytes += vol.size_bytes
                all_pending_desc.append(
                    f"- {series.title} / {vol.filename} "
                    f"(Ch {vol.chapter_start_label}-{vol.chapter_end_label}, {_fmt_mb(vol.size_bytes)})"
                )
            per_series_items.append(series_bundle_item(token, series, pending, title_override=f"Update: {series.title}"))

        items: list[dict[str, Any]] = []
        if all_pending_files:
            items.append(
                {
                    "id": "sync-all-updates",
                    "title": f"Sync All Updates ({len(all_pending_files)} vol)",
                    "author": f"{len(per_series_items)} series, {_fmt_mb(all_pending_bytes)}",
                    "description": (
                        "Downloads only new or updated volumes for your on-device series.\n"
                        "Existing reading progress is preserved.\n\n"
                        + "\n".join(all_pending_desc)
                    ),
                    "base": files_base_url(token),
                    "files": all_pending_files,
                }
            )
            items.extend(per_series_items)

        return _paginate(items, page, limit)

    @app.get("/s/{token}/on-device")
    async def cp_on_device(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        items = []
        for series in sorted(state.series_map.values(), key=lambda x: x.title.lower()):
            if not state.is_tracked(series):
                continue
            pending = state.pending_volumes_for_series(series)
            label = f"{series.title} ({len(pending)} new)" if pending else series.title
            items.append(series_bundle_item(token, series, series.volumes, title_override=label))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/all-series")
    async def cp_all_series(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        items = []
        for series in sorted(state.series_map.values(), key=lambda x: x.title.lower()):
            if not series.volumes:
                continue
            pending = state.pending_volumes_for_series(series)
            pick = pending[0] if pending else series.volumes[0]
            suffix = f" ({Path(pick.filename).stem})" if len(series.volumes) > 1 else ""
            items.append(series_bundle_item(token, series, [pick], title_override=f"{series.title}{suffix}"))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/series/{slug}")
    async def cp_series_detail(token: str, slug: str, page: int = 1, limit: int = 8):
        check_secret(token)
        series = state.series_map.get(slug)
        if not series:
            return {"items": []}

        items: list[dict[str, Any]] = []
        pending = state.pending_volumes_for_series(series)
        if state.is_tracked(series) and pending and len(pending) < len(series.volumes):
            items.append(
                series_bundle_item(token, series, pending, title_override=f"Sync New Only ({len(pending)} vol)")
            )
        if len(series.volumes) > 1:
            total_mb = _fmt_mb(sum(v.size_bytes for v in series.volumes))
            items.append(
                series_bundle_item(
                    token,
                    series,
                    series.volumes,
                    title_override=f"Download All ({len(series.volumes)} vol, {total_mb})",
                )
            )
        for vol in series.volumes:
            synced = state.synced_volumes.get(vol.rel_path) == vol.signature
            items.append(volume_bundle_item(token, series, vol, synced))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/search")
    async def cp_search(token: str, q: Annotated[str, Query()] = "", page: int = 1, limit: int = 8):
        check_secret(token)
        ql = q.strip().lower()
        items = []
        for series in sorted(state.series_map.values(), key=lambda x: x.title.lower()):
            if not ql or ql in series.title.lower() or ql in series.author.lower():
                items.append(series_bundle_item(token, series, series.volumes))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/files/{rel_path:path}")
    async def cp_download_file(token: str, rel_path: str):
        check_secret(token)
        rel_clean = rel_path.lstrip("/")
        if ".." in rel_clean or "\\" in rel_clean or "\x00" in rel_clean:
            raise HTTPException(status_code=400, detail="Invalid path")
        root = cfg.output_dir.resolve()
        disk = (root / rel_clean).resolve()
        if not disk.is_relative_to(root) or not disk.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        file_size = disk.stat().st_size
        # Snapshot the signature before streaming so concurrent rebuilds cannot mis-mark a newer build as synced
        sent_sig: str | None = None
        parts = rel_clean.split("/", 1)
        if len(parts) == 2 and parts[0] in state.series_map:
            for vol in state.series_map[parts[0]].volumes:
                if vol.filename == parts[1]:
                    sent_sig = vol.signature
                    break

        async def file_stream():
            sent = 0
            with disk.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    sent += len(chunk)
                    yield chunk
            if sent == file_size:
                state.mark_downloaded(rel_clean, signature=sent_sig)

        safe_disp_name = disk.name.replace('"', "").replace("\r", "").replace("\n", "")
        return StreamingResponse(
            file_stream(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(file_size),
                "Content-Disposition": f'attachment; filename="{safe_disp_name}"',
            },
        )

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(_: Annotated[str, Depends(_require_web_auth)]):
        rows = []
        for series in sorted(state.series_map.values(), key=lambda x: x.title.lower()):
            tracked = state.is_tracked(series)
            pending = state.pending_volumes_for_series(series) if tracked else []
            vol_list = ", ".join(
                f"{v.filename} (Ch {v.chapter_start_label}-{v.chapter_end_label}, {_fmt_mb(v.size_bytes)})"
                for v in series.volumes
            )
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
                f"<small>{html.escape(series.author or series.source_kind)} &middot; {series.total_chapters} ch</small></td>"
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

        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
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
</div>
<table>
  <thead><tr><th>Series</th><th>Device Status</th><th>Volumes ({html.escape(cfg.vol_ext.upper().lstrip('.'))})</th><th>Action</th></tr></thead>
  <tbody>{table_body}</tbody>
</table>
</body></html>"""

    @app.post("/sync-now")
    async def web_sync_now(_: Annotated[str, Depends(_require_web_auth)]):
        await run_sync_once(cfg, state, sync_lock)
        return RedirectResponse("/", status_code=303)

    @app.post("/toggle/{slug}/{action}")
    async def web_toggle(slug: str, action: str, _: Annotated[str, Depends(_require_web_auth)]):
        if action not in ("track", "untrack"):
            raise HTTPException(status_code=400, detail="Invalid action")
        state.set_tracked(slug, tracked=(action == "track"))
        return RedirectResponse("/", status_code=303)

    @app.get("/plugin.zip")
    async def download_plugin_zip(_: Annotated[str, Depends(_require_web_auth)]):
        return Response(
            content=build_plugin_zip(cfg, api_secret),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="crosspoint-manga-plugin.zip"'},
        )

    return app


def _default_app() -> FastAPI:
    return create_app()


def run_cli() -> None:
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("crosspoint_manga_sync.app:app", host=host, port=port)


app = _default_app()
