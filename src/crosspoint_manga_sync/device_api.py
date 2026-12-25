"""CrossPoint e-reader JSON catalog, progress telemetry webhooks, and volume/bundle endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import secrets
import urllib.parse
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import encode_progress_bin, rel_path_from_book_path
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo
from crosspoint_manga_sync.suwayomi import push_progress_to_suwayomi
from crosspoint_manga_sync.transfers import BundleTracker, serve_volume_or_sidecar

MAX_EVENT_BODY_BYTES = 16_384


def fmt_mb(size_bytes: int) -> str:
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 1 else f"{size_bytes // 1024} KB"


def _slice_window(page: int, limit: int) -> tuple[int, int]:
    p = max(1, page)
    lim = max(1, min(16, limit))
    start = (p - 1) * lim
    return start, start + lim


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


def parse_event_timestamp(raw_ts: Any) -> tuple[float, bool]:
    """Parse optional webhook `ts`; returns `(event_ts, is_valid)`."""
    if raw_ts in (None, ""):
        return 0.0, True
    ts_val = _parse_optional_float(raw_ts)
    if ts_val is None or ts_val < 0.0:
        return 0.0, False
    return ts_val, True


async def read_bounded_body(request: Request, max_bytes: int, label: str = "Payload") -> bytes:
    """Stream a request body with strict byte cap (rejects oversized bodies with HTTP 413)."""
    cl_hdr = request.headers.get("content-length")
    if cl_hdr and cl_hdr.isascii() and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
        raise HTTPException(status_code=413, detail=f"{label} too large")
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HTTPException(status_code=413, detail=f"{label} too large")
    return bytes(buf)


async def _read_bounded_json_dict(request: Request) -> dict[str, Any]:
    raw = await read_bounded_body(request, MAX_EVENT_BODY_BYTES, "Event payload")
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object")
    return body


def vol_owns_reset(state: SyncState, series: SeriesInfo, vol: VolumeInfo) -> tuple[bool, int | None, str]:
    """Return `(owns_reset, target_page, target_chapter)` for `vol`."""
    pending = state.effective_pending_reset(series, vol)
    if pending is not None:
        return True, pending.target_page, pending.target_chapter
    remap = state.remap_for_volume(series, vol)
    if remap.needs_reset and remap.target_rel_path == vol.rel_path and remap.target_page is not None:
        return True, remap.target_page, remap.target_chapter
    return False, None, ""


def _cp_clean(text: Any) -> str:
    """Sanitize single-line CrossPoint UI strings (strips ASCII controls & collapses whitespace)."""
    safe = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(text or ""))
    return " ".join(safe.split())


def _cp_join(parts: list[str]) -> str:
    """Join CrossPoint plain-text details cleanly without newlines (which render as replacement boxes)."""
    cleaned = [_cp_clean(p) for p in parts if p and _cp_clean(p)]
    return " | ".join(cleaned)


def build_device_router(
    cfg: Settings,
    state: SyncState,
    api_secret: str,
    bundle_tracker: BundleTracker,
) -> APIRouter:
    """Construct the `/s/{token}/*` CrossPoint device API router."""
    router = APIRouter()
    public_base = cfg.public_url.rstrip("/")

    def check_secret(token: str) -> None:
        if not secrets.compare_digest(token.encode("utf-8"), api_secret.encode("utf-8")):
            raise HTTPException(status_code=404, detail="Not found")

    def _vol_reset_priority(series: SeriesInfo, vol: VolumeInfo) -> int:
        owns, target_page, _ = vol_owns_reset(state, series, vol)
        if not owns or target_page is None:
            return 2
        if target_page == 0 and state.effective_pending_reset(series, vol) is None and not state.has_synced_volume(vol.rel_path):
            return 1
        return 0

    def bundle_spec_for_volumes(
        token: str, series_vol_pairs: list[tuple[SeriesInfo, VolumeInfo]]
    ) -> tuple[str, list[str]]:
        prioritized = [
            vol for _, vol in sorted(series_vol_pairs, key=lambda sv: _vol_reset_priority(sv[0], sv[1]))
        ]
        return bundle_tracker.build_download_spec(public_base, token, prioritized)

    def series_bundle_item(
        token: str, series: SeriesInfo, vols: list[VolumeInfo], title_override: str | None = None
    ) -> dict[str, Any]:
        total_sz = sum(v.size_bytes for v in vols)
        total_ch = sum(v.chapter_count for v in vols)
        file_parts: list[str] = []
        for v in vols:
            owns_reset, tgt_page, tgt_ch = vol_owns_reset(state, series, v)
            note = (
                f" [Progress -> start of {tgt_ch or 'chapter'} p.{tgt_page + 1}]"
                if owns_reset and tgt_page is not None
                else ""
            )
            file_parts.append(
                f"{v.filename}: Ch {v.chapter_start_label}-{v.chapter_end_label} "
                f"({v.page_count}p, {fmt_mb(v.size_bytes)}){note}"
            )
        desc_parts = [
            f"Series: {series.title}",
            f"Author: {series.author or 'Unknown'}",
            f"Status: {series.status}",
            f"Included: {len(vols)} vol ({total_ch} ch, {fmt_mb(total_sz)})",
            "Files: " + "; ".join(file_parts) if file_parts else "",
        ]
        default_title = f"{series.title} ({len(vols)} vol, {fmt_mb(total_sz)})"
        dl_base, dl_files = bundle_spec_for_volumes(token, [(series, v) for v in vols])
        return {
            "id": series.slug,
            "title": _cp_clean(title_override or default_title),
            "author": _cp_clean(f"{len(vols)} vol, {total_ch} ch"),
            "description": _cp_join(desc_parts),
            "base": dl_base,
            "files": dl_files,
        }

    def volume_bundle_item(token: str, series: SeriesInfo, vol: VolumeInfo, synced: bool) -> dict[str, Any]:
        badge = " [Synced]" if synced else " [New]"
        owns_reset, tgt_page, tgt_ch = vol_owns_reset(state, series, vol)
        remap_part = (
            f"Progress: reverts to first page of {tgt_ch or 'chapter'} (p.{tgt_page + 1})"
            if owns_reset and tgt_page is not None
            else ""
        )
        sz_label = fmt_mb(vol.size_bytes)
        dl_base, dl_files = bundle_spec_for_volumes(token, [(series, vol)])
        return {
            "id": f"{series.slug}_v{vol.vol_num:02d}",
            "title": _cp_clean(f"Vol {vol.vol_num:02d} (Ch {vol.chapter_start_label}-{vol.chapter_end_label}, {sz_label}){badge}"),
            "author": _cp_clean(f"{vol.chapter_count} ch, {vol.page_count}p"),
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
            "base": dl_base,
            "files": dl_files,
        }

    async def _maybe_writeback_suwayomi(rec: Any, dup: bool) -> dict[str, Any] | None:
        if rec is None or dup or not cfg.suwayomi_writeback or not cfg.suwayomi_url:
            return None
        slug = rec.rel_path.split("/", 1)[0] if "/" in rec.rel_path else ""
        # On cold start / Suwayomi outage `series_map` may not be populated yet: leave durable SQLite outbox intact
        # for `_drain_pending_suwayomi_writebacks(..., allow_gc=clean_sync)` rather than clearing here!
        if not slug or state.get_series(slug) is None:
            return None
        chaps = state.get_chapters_for_volume(rec.rel_path)
        prior_ids = state.get_prior_volume_chapter_ids(rec.rel_path)
        if not chaps or (not any(c.suwayomi_chapter_id for c in chaps) and not prior_ids):
            await asyncio.to_thread(
                state.clear_suwayomi_writeback,
                rec.rel_path,
                expected_updated_at=rec.updated_at,
                expected_page=rec.page_in_volume,
                expected_chapter_index=rec.chapter_index,
            )
            return None
        res = await push_progress_to_suwayomi(
            cfg, chaps, rec, prior_volume_chapter_ids=prior_ids,
        )
        if res.get("pushed") or "error" not in res:
            await asyncio.to_thread(
                state.clear_suwayomi_writeback,
                rec.rel_path,
                expected_updated_at=rec.updated_at,
                expected_page=rec.page_in_volume,
                expected_chapter_index=rec.chapter_index,
            )
        return res

    @router.get("/s/{token}/lists")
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

    @router.get("/s/{token}/updates")
    async def cp_updates(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        start, end = _slice_window(page, limit)
        tracked = [s for s in state.list_series() if state.is_tracked(s)]
        pending_entries: list[tuple[SeriesInfo, list[VolumeInfo]]] = []
        all_pending_pairs: list[tuple[SeriesInfo, VolumeInfo]] = []
        all_pending_bytes = 0
        all_pending_desc: list[str] = []

        for series in tracked:
            pending = state.pending_volumes_for_series(series)
            if not pending:
                continue
            pending_entries.append((series, pending))
            for vol in pending:
                all_pending_pairs.append((series, vol))
                all_pending_bytes += vol.size_bytes
                if start == 0:
                    owns_reset, tgt_page, tgt_ch = vol_owns_reset(state, series, vol)
                    note = (
                        f" [-> start of {tgt_ch or 'ch'} p.{tgt_page + 1}]"
                        if owns_reset and tgt_page is not None
                        else ""
                    )
                    all_pending_desc.append(
                        f"{series.title} / {vol.filename} "
                        f"(Ch {vol.chapter_start_label}-{vol.chapter_end_label}, {fmt_mb(vol.size_bytes)}){note}"
                    )

        if not all_pending_pairs:
            return {"items": []}

        # Slice BEFORE calling `series_bundle_item`/`bundle_spec_for_volumes` so browsing never churns BundleTracker!
        items: list[dict[str, Any]] = []
        if start == 0 and end > 0:
            all_base, all_files = bundle_spec_for_volumes(token, all_pending_pairs)
            items.append(
                {
                    "id": "sync-all-updates",
                    "title": _cp_clean(f"Sync All Updates ({len(all_pending_pairs)} vol, {fmt_mb(all_pending_bytes)})"),
                    "author": _cp_clean(f"{len(pending_entries)} series"),
                    "description": _cp_join(
                        [
                            "Downloads new or updated volumes for your on-device series.",
                            "Append-only growth keeps your exact page; changed volumes revert to your active chapter's first page.",
                            "Files: " + "; ".join(all_pending_desc),
                        ]
                    ),
                    "base": all_base,
                    "files": all_files,
                }
            )

        ent_start = max(0, start - 1)
        ent_end = max(0, end - 1)
        for series, pending in pending_entries[ent_start:ent_end]:
            pend_mb = fmt_mb(sum(v.size_bytes for v in pending))
            items.append(
                series_bundle_item(
                    token,
                    series,
                    pending,
                    title_override=f"Update: {series.title} ({len(pending)} vol, {pend_mb})",
                )
            )
        return {"items": items}

    @router.get("/s/{token}/on-device")
    async def cp_on_device(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        start, end = _slice_window(page, limit)
        tracked = [s for s in state.list_series() if state.is_tracked(s)]
        items = []
        for series in tracked[start:end]:
            pending = state.pending_volumes_for_series(series)
            tot_mb = fmt_mb(sum(v.size_bytes for v in series.volumes))
            label = (
                f"{series.title} ({len(pending)} new, {tot_mb})"
                if pending
                else f"{series.title} ({len(series.volumes)} vol, {tot_mb})"
            )
            items.append(series_bundle_item(token, series, series.volumes, title_override=label))
        return {"items": items}

    @router.get("/s/{token}/all-series")
    async def cp_all_series(token: str, page: int = 1, limit: int = 8):
        check_secret(token)
        start, end = _slice_window(page, limit)
        available = [s for s in state.list_series() if s.volumes]
        items = []
        for series in available[start:end]:
            pending = state.pending_volumes_for_series(series)
            pick = pending[0] if pending else series.volumes[0]
            pick_mb = fmt_mb(pick.size_bytes)
            suffix = f" ({Path(pick.filename).stem}, {pick_mb})" if len(series.volumes) > 1 else f" ({pick_mb})"
            items.append(series_bundle_item(token, series, [pick], title_override=f"{series.title}{suffix}"))
        return {"items": items}

    @router.get("/s/{token}/series/{slug}")
    async def cp_series_detail(token: str, slug: str, page: int = 1, limit: int = 8):
        check_secret(token)
        series = state.get_series(slug)
        if not series:
            return {"items": []}

        start, end = _slice_window(page, limit)
        pending = state.pending_volumes_for_series(series)
        entries: list[tuple[str, Any]] = []
        if state.is_tracked(series) and pending and len(pending) < len(series.volumes):
            entries.append(("sync_new", pending))
        if len(series.volumes) > 1:
            entries.append(("download_all", series.volumes))
        for vol in series.volumes:
            entries.append(("vol", vol))

        items: list[dict[str, Any]] = []
        for kind, payload in entries[start:end]:
            if kind == "sync_new":
                pend_mb = fmt_mb(sum(v.size_bytes for v in payload))
                items.append(
                    series_bundle_item(
                        token,
                        series,
                        payload,
                        title_override=f"Sync New Only ({len(payload)} vol, {pend_mb})",
                    )
                )
            elif kind == "download_all":
                total_mb = fmt_mb(sum(v.size_bytes for v in payload))
                items.append(
                    series_bundle_item(
                        token,
                        series,
                        payload,
                        title_override=f"Download All ({len(payload)} vol, {total_mb})",
                    )
                )
            else:
                synced = state.is_volume_synced(payload.rel_path, payload.signature)
                items.append(volume_bundle_item(token, series, payload, synced))
        return {"items": items}

    @router.get("/s/{token}/search")
    async def cp_search(token: str, q: Annotated[str, Query()] = "", page: int = 1, limit: int = 8):
        check_secret(token)
        start, end = _slice_window(page, limit)
        ql = q.strip().lower()
        matches = [
            s for s in state.list_series() if not ql or ql in s.title.lower() or ql in s.author.lower()
        ]
        items = [series_bundle_item(token, series, series.volumes) for series in matches[start:end]]
        return {"items": items}

    @router.post("/s/{token}/events/session")
    async def cp_event_session(token: str, request: Request):
        check_secret(token)
        body = await _read_bounded_json_dict(request)
        book = str(body.get("book") or "")
        event_id = str(body.get("id") or "")
        event_ts, ts_ok = parse_event_timestamp(body.get("ts"))
        end_bp = _parse_optional_int(body.get("end_progress_bp"))
        if not ts_ok or not book or end_bp is None or end_bp < 0 or end_bp > 10000:
            return {"ok": True, "ignored": True}
        event_sig = str(body.get("signature") or "").strip()
        rec, dup = await asyncio.to_thread(
            state.record_device_progress,
            book,
            event_id=event_id,
            event_ts=event_ts,
            progress_bp=end_bp,
            source_event="reader.session",
            enqueue_writeback=bool(cfg.suwayomi_writeback and cfg.suwayomi_url),
            event_signature=event_sig,
        )
        wb = await _maybe_writeback_suwayomi(rec, dup)
        out: dict[str, Any] = {"ok": True, "duplicate": dup, "recorded": rec.to_dict() if rec else None}
        if wb is not None:
            out["suwayomi_writeback"] = wb
        return out

    @router.post("/s/{token}/events/progress")
    async def cp_event_progress(token: str, request: Request):
        check_secret(token)
        body = await _read_bounded_json_dict(request)
        book = str(body.get("book") or "")
        event_id = str(body.get("id") or "")
        event_ts, ts_ok = parse_event_timestamp(body.get("ts"))
        if not ts_ok:
            return {"ok": True, "ignored": True}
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
        event_sig = str(body.get("signature") or "").strip()
        rec, dup = await asyncio.to_thread(
            state.record_device_progress,
            book,
            event_id=event_id,
            event_ts=event_ts,
            percent=pct,
            page_index=page_idx,
            source_event=source,
            enqueue_writeback=bool(cfg.suwayomi_writeback and cfg.suwayomi_url),
            event_signature=event_sig,
        )
        wb = await _maybe_writeback_suwayomi(rec, dup)
        out: dict[str, Any] = {"ok": True, "duplicate": dup, "recorded": rec.to_dict() if rec else None}
        if wb is not None:
            out["suwayomi_writeback"] = wb
        return out

    @router.get("/s/{token}/progress-bin")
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
            target_page, matched_sig = state.resolve_progress_bin_target(rel, parsed_page)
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

    @router.get("/s/{token}/progress-sync")
    async def cp_progress_sync_manifest(token: str):
        """Return all pending volume-change chapter-start progress resets for companion `plugin.js`."""
        check_secret(token)
        resets = []
        for item in state.all_pending_progress_resets():
            b64 = base64.b64encode(encode_progress_bin(item["target_page"])).decode("ascii")
            resets.append({**item, "progress_b64": b64})
        return {"resets": resets}

    @router.post("/s/{token}/progress-ack")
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
                    if rp:
                        if await asyncio.to_thread(state.ack_progress_reset, rp, sig):
                            cleared += 1
        return {"ok": True, "cleared": cleared}

    @router.api_route("/s/{token}/files/{rel_path:path}", methods=["GET", "HEAD"])
    async def cp_download_file(token: str, rel_path: str, request: Request):
        check_secret(token)
        return await serve_volume_or_sidecar(cfg, state, request, rel_path, bundle_tracker=bundle_tracker)

    @router.api_route("/s/{token}/bundle/{bundle_id}/files/{rel_path:path}", methods=["GET", "HEAD"])
    async def cp_download_bundle_file(token: str, bundle_id: str, rel_path: str, request: Request):
        check_secret(token)
        return await serve_volume_or_sidecar(
            cfg, state, request, rel_path, bundle_tracker=bundle_tracker, bundle_id=bundle_id
        )

    return router
