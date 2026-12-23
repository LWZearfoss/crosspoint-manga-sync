"""FastAPI application factory: CrossPoint Plugin API, Chapter-Progress Sync, & Web Dashboard."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import json
import logging
import math
import os
import secrets
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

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
from crosspoint_manga_sync.plugin import build_plugin_zip
from crosspoint_manga_sync.progress import (
    VolumeSnapshot,
    encode_progress_bin,
    rel_path_from_book_path,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo, load_or_create_secret
from crosspoint_manga_sync.suwayomi import run_sync_once

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("crosspoint-manga-sync")
_AUTH_HEADERS = {"WWW-Authenticate": 'Basic realm="CrossPoint Manga Sync", charset="UTF-8"'}


class _LoginRedirect(Exception):
    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _require_web_auth(request: Request) -> str:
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
        if request.method not in ("GET", "HEAD", "OPTIONS") and not is_same_origin_header(
            request.headers.get("origin"), request.headers.get("host")
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-origin request rejected")
        return cfg.web_user
    auth_hdr = request.headers.get("Authorization")
    parsed = parse_basic_auth_utf8(auth_hdr)
    if parsed is None:
        accept = request.headers.get("accept", "").lower()
        if request.method == "GET" and "text/html" in accept and not auth_hdr:
            nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise _LoginRedirect(safe_next_path(nxt))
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


def _fmt_mb(size_bytes: int) -> str:
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 1 else f"{size_bytes // 1024} KB"


def _paginate(items: list[dict[str, Any]], page: int, limit: int) -> dict[str, Any]:
    page = max(1, page)
    limit = max(1, min(16, limit))
    start = (page - 1) * limit
    return {"items": items[start : start + limit]}


_MAX_EVENT_BODY_BYTES = 16_384
_SERVABLE_VOLUME_EXTS = (".xtc", ".xtch")


def _parse_optional_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _parse_optional_int(val: Any) -> int | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return int(f)


def _is_safe_rel_path(rel_clean: str) -> bool:
    if not rel_clean or ".." in rel_clean or "\\" in rel_clean or "\x00" in rel_clean:
        return False
    if any(ord(ch) < 32 for ch in rel_clean):
        return False
    parts = rel_clean.split("/")
    return len(parts) == 2 and all(p and p not in (".", "..") and not p.startswith(".") for p in parts)


async def _read_bounded_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_EVENT_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Event payload too large")
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object")
    return body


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

    @app.exception_handler(_LoginRedirect)
    async def _handle_login_redirect(_request: Request, exc: _LoginRedirect):
        q = urllib.parse.quote(exc.next_path, safe="/")
        return RedirectResponse(f"/login?next={q}" if exc.next_path != "/" else "/login", status_code=303)

    def check_secret(token: str) -> None:
        if not secrets.compare_digest(token.encode("utf-8"), api_secret.encode("utf-8")):
            raise HTTPException(status_code=404, detail="Not found")

    public_base = cfg.public_url.rstrip("/")

    def files_base_url(token: str) -> str:
        return f"{public_base}/s/{token}/files/"

    def _vol_owns_reset(series: SeriesInfo, vol: VolumeInfo) -> tuple[bool, int | None, str]:
        pending = state.get_pending_progress_reset(vol.rel_path, signature=vol.signature)
        if pending is not None:
            return True, pending.target_page, pending.target_chapter
        remap = state.remap_for_volume(series, vol)
        if remap.needs_reset and remap.target_rel_path == vol.rel_path and remap.target_page is not None:
            return True, remap.target_page, remap.target_chapter
        return False, None, ""

    def _vol_reset_priority(series: SeriesInfo, vol: VolumeInfo) -> int:
        """Bundle sort priority: 0=emits progress_dest reset, 1=brand-new page-0 migration, 2=no reset."""
        owns, target_page, _ = _vol_owns_reset(series, vol)
        if not owns or target_page is None:
            return 2
        if target_page == 0 and state.get_pending_progress_reset(vol.rel_path, signature=vol.signature) is None and not state.has_synced_volume(vol.rel_path):
            return 1
        return 0

    def bundle_files_for_volumes(series_vol_pairs: list[tuple[SeriesInfo, VolumeInfo]]) -> list[str]:
        """Build CrossPoint bundle `files` list including `.meta.json` sidecars, placing any volume
        that directly owns a chapter-start progress reset FIRST so `book.downloaded` fires on it."""
        prioritized = sorted(
            series_vol_pairs,
            key=lambda sv: _vol_reset_priority(sv[0], sv[1]),
        )
        out: list[str] = []
        for _, vol in prioritized:
            out.append(vol.rel_path)
            out.append(f"{vol.rel_path}.meta.json")
        return out

    def _cp_clean(text: Any) -> str:
        """Sanitize single-line CrossPoint UI strings (strips ASCII controls & collapses whitespace)."""
        safe = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(text or ""))
        return " ".join(safe.split())

    def _cp_join(parts: list[str]) -> str:
        """Join CrossPoint plain-text details cleanly without newlines (which render as replacement boxes)."""
        cleaned = [_cp_clean(p) for p in parts if p and _cp_clean(p)]
        return " | ".join(cleaned)

    def series_bundle_item(
        token: str,
        series: SeriesInfo,
        vols: list[VolumeInfo],
        title_override: str | None = None,
    ) -> dict[str, Any]:
        total_sz = sum(v.size_bytes for v in vols)
        total_ch = sum(v.chapter_count for v in vols)
        file_parts: list[str] = []
        for v in vols:
            owns_reset, tgt_page, tgt_ch = _vol_owns_reset(series, v)
            note = (
                f" [Progress -> start of {tgt_ch or 'chapter'} p.{tgt_page + 1}]"
                if owns_reset and tgt_page is not None
                else ""
            )
            file_parts.append(
                f"{v.filename}: Ch {v.chapter_start_label}-{v.chapter_end_label} "
                f"({v.page_count}p, {_fmt_mb(v.size_bytes)}){note}"
            )
        desc_parts = [
            f"Series: {series.title}",
            f"Author: {series.author or 'Unknown'}",
            f"Status: {series.status}",
            f"Included: {len(vols)} vol ({total_ch} ch, {_fmt_mb(total_sz)})",
            "Files: " + "; ".join(file_parts) if file_parts else "",
        ]
        default_title = f"{series.title} ({len(vols)} vol, {_fmt_mb(total_sz)})"
        return {
            "id": series.slug,
            "title": _cp_clean(title_override or default_title),
            "author": _cp_clean(f"{len(vols)} vol, {total_ch} ch ({_fmt_mb(total_sz)})"),
            "description": _cp_join(desc_parts),
            "base": files_base_url(token),
            "files": bundle_files_for_volumes([(series, v) for v in vols]),
        }

    def volume_bundle_item(token: str, series: SeriesInfo, vol: VolumeInfo, synced: bool) -> dict[str, Any]:
        badge = " [Synced]" if synced else " [New]"
        owns_reset, tgt_page, tgt_ch = _vol_owns_reset(series, vol)
        remap_part = (
            f"Progress: reverts to first page of {tgt_ch or 'chapter'} (p.{tgt_page + 1})"
            if owns_reset and tgt_page is not None
            else ""
        )
        sz_label = _fmt_mb(vol.size_bytes)
        return {
            "id": f"{series.slug}_v{vol.vol_num:02d}",
            "title": _cp_clean(f"Vol {vol.vol_num:02d} (Ch {vol.chapter_start_label}-{vol.chapter_end_label}, {sz_label}){badge}"),
            "author": _cp_clean(f"{vol.chapter_count} ch, {vol.page_count}p ({sz_label})"),
            "description": _cp_join(
                [
                    f"{series.title} - Vol {vol.vol_num:02d}",
                    f"Chapters {vol.chapter_start_label} to {vol.chapter_end_label} ({vol.chapter_count} ch)",
                    f"Pages: {vol.page_count} ({cfg.xtc_width}x{cfg.xtc_height} {cfg.format_label})",
                    f"Size: {sz_label}",
                    f"Saved to: /Manga/{vol.rel_path}",
                    remap_part,
                ]
            ),
            "base": files_base_url(token),
            "files": bundle_files_for_volumes([(series, vol)]),
        }

    @app.get("/health")
    async def health():
        return {"ok": True, "series_count": len(state.list_series()), "syncing": state.syncing}

    @app.get("/s/{token}/lists")
    async def cp_dynamic_lists(token: str):
        check_secret(token)
        lists = []
        for series in state.list_series():
            pending = len(state.pending_volumes_for_series(series)) if state.is_tracked(series) else 0
            tag = f" ({pending} new)" if pending else (" [On Device]" if state.is_tracked(series) else "")
            lists.append(
                {
                    "id": series.slug,
                    "title": _cp_clean(f"{series.title}{tag}"),
                    "url": f"{public_base}/s/{token}/series/{urllib.parse.quote(series.slug)}?page={{page}}&limit={{limit}}",
                }
            )
        return {"lists": lists}

    @app.get("/s/{token}/updates")
    async def cp_updates(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        tracked = [s for s in state.list_series() if state.is_tracked(s)]
        all_pending_pairs: list[tuple[SeriesInfo, VolumeInfo]] = []
        all_pending_bytes = 0
        all_pending_desc: list[str] = []
        per_series_items: list[dict[str, Any]] = []

        for series in tracked:
            pending = state.pending_volumes_for_series(series)
            if not pending:
                continue
            for vol in pending:
                all_pending_pairs.append((series, vol))
                all_pending_bytes += vol.size_bytes
                owns_reset, tgt_page, tgt_ch = _vol_owns_reset(series, vol)
                note = (
                    f" [-> start of {tgt_ch or 'ch'} p.{tgt_page + 1}]"
                    if owns_reset and tgt_page is not None
                    else ""
                )
                all_pending_desc.append(
                    f"{series.title} / {vol.filename} "
                    f"(Ch {vol.chapter_start_label}-{vol.chapter_end_label}, {_fmt_mb(vol.size_bytes)}){note}"
                )
            pend_mb = _fmt_mb(sum(v.size_bytes for v in pending))
            per_series_items.append(
                series_bundle_item(
                    token,
                    series,
                    pending,
                    title_override=f"Update: {series.title} ({len(pending)} vol, {pend_mb})",
                )
            )

        items: list[dict[str, Any]] = []
        if all_pending_pairs:
            items.append(
                {
                    "id": "sync-all-updates",
                    "title": _cp_clean(f"Sync All Updates ({len(all_pending_pairs)} vol, {_fmt_mb(all_pending_bytes)})"),
                    "author": _cp_clean(f"{len(per_series_items)} series, {_fmt_mb(all_pending_bytes)}"),
                    "description": _cp_join(
                        [
                            "Downloads new or updated volumes for your on-device series.",
                            "Append-only growth keeps your exact page; changed volumes revert to your active chapter's first page.",
                            "Files: " + "; ".join(all_pending_desc),
                        ]
                    ),
                    "base": files_base_url(token),
                    "files": bundle_files_for_volumes(all_pending_pairs),
                }
            )
            items.extend(per_series_items)

        return _paginate(items, page, limit)

    @app.get("/s/{token}/on-device")
    async def cp_on_device(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        items = []
        for series in state.list_series():
            if not state.is_tracked(series):
                continue
            pending = state.pending_volumes_for_series(series)
            tot_mb = _fmt_mb(sum(v.size_bytes for v in series.volumes))
            label = (
                f"{series.title} ({len(pending)} new, {tot_mb})"
                if pending
                else f"{series.title} ({len(series.volumes)} vol, {tot_mb})"
            )
            items.append(series_bundle_item(token, series, series.volumes, title_override=label))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/all-series")
    async def cp_all_series(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        items = []
        for series in state.list_series():
            if not series.volumes:
                continue
            pending = state.pending_volumes_for_series(series)
            pick = pending[0] if pending else series.volumes[0]
            pick_mb = _fmt_mb(pick.size_bytes)
            suffix = f" ({Path(pick.filename).stem}, {pick_mb})" if len(series.volumes) > 1 else f" ({pick_mb})"
            items.append(series_bundle_item(token, series, [pick], title_override=f"{series.title}{suffix}"))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/series/{slug}")
    async def cp_series_detail(token: str, slug: str, page: int = 1, limit: int = 8):
        check_secret(token)
        series = state.get_series(slug)
        if not series:
            return {"items": []}

        items: list[dict[str, Any]] = []
        pending = state.pending_volumes_for_series(series)
        if state.is_tracked(series) and pending and len(pending) < len(series.volumes):
            pend_mb = _fmt_mb(sum(v.size_bytes for v in pending))
            items.append(
                series_bundle_item(
                    token,
                    series,
                    pending,
                    title_override=f"Sync New Only ({len(pending)} vol, {pend_mb})",
                )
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
            synced = state.is_volume_synced(vol.rel_path, vol.signature)
            items.append(volume_bundle_item(token, series, vol, synced))
        return _paginate(items, page, limit)

    @app.get("/s/{token}/search")
    async def cp_search(token: str, q: Annotated[str, Query()] = "", page: int = 1, limit: int = 8):
        check_secret(token)
        ql = q.strip().lower()
        items = []
        for series in state.list_series():
            if not ql or ql in series.title.lower() or ql in series.author.lower():
                items.append(series_bundle_item(token, series, series.volumes))
        return _paginate(items, page, limit)

    @app.post("/s/{token}/events/session")
    async def cp_event_session(token: str, request: Request):
        check_secret(token)
        body = await _read_bounded_json_dict(request)
        book = str(body.get("book") or "")
        event_id = str(body.get("id") or "")
        raw_ts = body.get("ts")
        if raw_ts not in (None, ""):
            ts_val = _parse_optional_float(raw_ts)
            if ts_val is None or ts_val < 0.0:
                return {"ok": True, "ignored": True}
            event_ts = ts_val
        else:
            event_ts = 0.0
        end_bp = _parse_optional_int(body.get("end_progress_bp"))
        if not book or end_bp is None or end_bp < 0 or end_bp > 10000:
            return {"ok": True, "ignored": True}
        rec, dup = await asyncio.to_thread(
            state.record_device_progress,
            book,
            event_id=event_id,
            event_ts=event_ts,
            progress_bp=end_bp,
            source_event="reader.session",
        )
        return {"ok": True, "duplicate": dup, "recorded": rec.to_dict() if rec else None}

    @app.post("/s/{token}/events/progress")
    async def cp_event_progress(token: str, request: Request):
        check_secret(token)
        body = await _read_bounded_json_dict(request)
        book = str(body.get("book") or "")
        event_id = str(body.get("id") or "")
        raw_ts = body.get("ts")
        if raw_ts not in (None, ""):
            ts_val = _parse_optional_float(raw_ts)
            if ts_val is None or ts_val < 0.0:
                return {"ok": True, "ignored": True}
            event_ts = ts_val
        else:
            event_ts = 0.0
        pct = _parse_optional_float(body.get("percent"))
        if pct is None:
            pct = _parse_optional_float(body.get("end_percent"))
        page_idx = _parse_optional_int(body.get("page"))
        if pct is not None and (pct < 0.0 or pct > 100.0):
            pct = None
        if page_idx is not None and page_idx < 0:
            page_idx = None
        source = str(body.get("source") or "reader.exit")
        if not book or (pct is None and page_idx is None):
            return {"ok": True, "ignored": True}
        rec, dup = await asyncio.to_thread(
            state.record_device_progress,
            book,
            event_id=event_id,
            event_ts=event_ts,
            percent=pct,
            page_index=page_idx,
            source_event=source,
        )
        return {"ok": True, "duplicate": dup, "recorded": rec.to_dict() if rec else None}

    @app.get("/s/{token}/progress-bin")
    async def cp_progress_bin(
        token: str,
        path: Annotated[str, Query()] = "",
        page: Annotated[str | None, Query()] = None,
    ):
        """Return exact 4-byte little-endian CrossPoint `progress.bin` for a volume."""
        check_secret(token)
        rel = rel_path_from_book_path(path) if path else None
        parsed_page = _parse_optional_int(page)
        if parsed_page is not None and (parsed_page < 0 or parsed_page > 1_000_000):
            parsed_page = None
        target_page = parsed_page
        matched_sig: str | None = None
        if rel is not None:
            series, vol = state.get_volume(rel)
            vol_sig = vol.signature if vol else None
            pending = state.get_pending_progress_reset(rel, signature=vol_sig)
            if pending is not None:
                target_page = pending.target_page
                matched_sig = pending.volume_signature
            elif series and vol:
                remap = state.remap_for_volume(series, vol)
                if remap.needs_reset and remap.target_rel_path == rel and remap.target_page is not None:
                    target_page = remap.target_page
                elif target_page is not None:
                    target_page = max(0, min(max(0, vol.page_count - 1), target_page))
        if target_page is None:
            raise HTTPException(status_code=404, detail="No progress target available")
        if rel is not None and matched_sig is not None:
            await asyncio.to_thread(state.ack_progress_reset, rel, matched_sig)
        payload = encode_progress_bin(target_page)
        return Response(
            content=payload,
            media_type="application/octet-stream",
            headers={"Content-Length": str(len(payload)), "Cache-Control": "no-store"},
        )

    @app.get("/s/{token}/progress-sync")
    async def cp_progress_sync_manifest(token: str):
        """Return all pending volume-change chapter-start progress resets for companion `plugin.js`."""
        check_secret(token)
        resets = []
        for item in state.all_pending_progress_resets():
            b64 = base64.b64encode(encode_progress_bin(item["target_page"])).decode("ascii")
            resets.append({**item, "progress_b64": b64})
        return {"resets": resets}

    @app.post("/s/{token}/progress-ack")
    async def cp_progress_ack(token: str, request: Request):
        """Acknowledge applied progress resets from companion `plugin.js`."""
        check_secret(token)
        body = await _read_bounded_json_dict(request)
        applied = body.get("applied")
        cleared = 0
        if isinstance(applied, list):
            for entry in applied[:128]:
                if isinstance(entry, dict):
                    rp = str(entry.get("rel_path") or "")
                    sig = str(entry.get("signature") or "") or None
                    if rp and await asyncio.to_thread(state.ack_progress_reset, rp, sig):
                        cleared += 1
        return {"ok": True, "cleared": cleared}

    @app.get("/s/{token}/files/{rel_path:path}")
    async def cp_download_file(token: str, rel_path: str):
        check_secret(token)
        rel_clean = rel_path.lstrip("/")
        if not _is_safe_rel_path(rel_clean):
            raise HTTPException(status_code=400, detail="Invalid path")

        # Serve dynamic CrossPoint `<book>.meta.json` sidecar files directly from live volume + progress state
        if rel_clean.endswith(".meta.json"):
            vol_rel = rel_clean[: -len(".meta.json")]
            if not _is_safe_rel_path(vol_rel) or not vol_rel.lower().endswith(_SERVABLE_VOLUME_EXTS):
                raise HTTPException(status_code=400, detail="Invalid path")
            series, vol = state.get_volume(vol_rel)
            if series is None or vol is None:
                raise HTTPException(status_code=404, detail="Volume metadata not found")
            sidecar_bytes = (json.dumps(state.build_sidecar_payload(series, vol), indent=2) + "\n").encode("utf-8")
            return Response(
                content=sidecar_bytes,
                media_type="application/json",
                headers={"Content-Length": str(len(sidecar_bytes)), "Cache-Control": "no-store"},
            )

        if not rel_clean.lower().endswith(_SERVABLE_VOLUME_EXTS):
            raise HTTPException(status_code=404, detail="File not found")

        root = cfg.output_dir.resolve()
        disk = (root / rel_clean).resolve()
        if (
            not disk.is_relative_to(root)
            or not disk.is_file()
            or disk.name.startswith(".")
            or not disk.name.lower().endswith(_SERVABLE_VOLUME_EXTS)
        ):
            raise HTTPException(status_code=404, detail="File not found")

        # Snapshot volume metadata & pin the exact file inode BEFORE returning StreamingResponse!
        _, snap_vol = state.get_volume(rel_clean)
        sent_sig = snap_vol.signature if snap_vol is not None else None
        sent_snap = (
            VolumeSnapshot(
                signature=snap_vol.signature,
                page_count=snap_vol.page_count,
                chapters=tuple(snap_vol.chapters),
            )
            if snap_vol is not None
            else None
        )
        try:
            fh = disk.open("rb")
            file_size = os.fstat(fh.fileno()).st_size
        except OSError:
            raise HTTPException(status_code=404, detail="File not found") from None

        async def file_stream():
            sent = 0
            try:
                while True:
                    chunk = await asyncio.to_thread(fh.read, 65536)
                    if not chunk:
                        break
                    sent += len(chunk)
                    yield chunk
            finally:
                with contextlib.suppress(OSError):
                    fh.close()
            if file_size > 0 and sent == file_size:
                await asyncio.to_thread(state.mark_downloaded, rel_clean, sent_sig, sent_snap)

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
    async def dashboard(_: Annotated[str, Depends(_require_web_auth)], response: Response):
        response.headers["Cache-Control"] = "no-store"
        rows = []
        for series in state.list_series():
            tracked = state.is_tracked(series)
            pending = state.pending_volumes_for_series(series) if tracked else []
            vol_parts = []
            prog_parts = []
            for v in series.volumes:
                vol_parts.append(f"{v.filename} (Ch {v.chapter_start_label}-{v.chapter_end_label}, {_fmt_mb(v.size_bytes)})")
                prog = state.get_reading_progress(v.rel_path)
                owns_reset, tgt_page, tgt_ch = _vol_owns_reset(series, v)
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

    @app.get("/login", response_class=HTMLResponse)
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

    @app.post("/login")
    async def login_submit(request: Request):
        if cfg.disable_web_auth:
            return RedirectResponse("/", status_code=303)
        if not cfg.web_pass:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Dashboard disabled")
        cl_hdr = request.headers.get("content-length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > MAX_LOGIN_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Login payload too large")
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_LOGIN_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Login payload too large")
        username, password, nxt = parse_login_form(bytes(buf))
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
            secure=_is_https_request(request),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/logout")
    async def logout_submit(request: Request):
        if not is_same_origin_header(request.headers.get("origin"), request.headers.get("host")):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-origin request rejected")
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(
            SESSION_COOKIE, path="/", httponly=True, secure=_is_https_request(request), samesite="lax"
        )
        return resp

    @app.post("/sync-now")
    async def web_sync_now(_: Annotated[str, Depends(_require_web_auth)]):
        await run_sync_once(cfg, state, sync_lock)
        return RedirectResponse("/", status_code=303)

    @app.post("/toggle/{slug}/{action}")
    async def web_toggle(slug: str, action: str, _: Annotated[str, Depends(_require_web_auth)]):
        if action not in ("track", "untrack"):
            raise HTTPException(status_code=400, detail="Invalid action")
        await asyncio.to_thread(state.set_tracked, slug, action == "track")
        return RedirectResponse("/", status_code=303)

    @app.get("/plugin.zip")
    async def download_plugin_zip(_: Annotated[str, Depends(_require_web_auth)]):
        return Response(
            content=build_plugin_zip(cfg, api_secret),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="crosspoint-manga-plugin.zip"'},
        )

    return app


def run_cli() -> None:
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("crosspoint_manga_sync.app:create_app", factory=True, host=host, port=port)
