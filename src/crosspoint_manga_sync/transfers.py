"""RFC 9110 resumable byte-range streaming and transactional multi-volume bundle staging."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import VolumeSnapshot
from crosspoint_manga_sync.state import SyncState, VolumeInfo

SERVABLE_VOLUME_EXTS = (".xtc", ".xtch")
_CHUNK_BYTES = 65536


def is_safe_rel_path(rel_clean: str) -> bool:
    """Validate strict `<Series>/<Filename>` relative path with zero traversal or control bytes."""
    if not rel_clean or ".." in rel_clean or "\\" in rel_clean or "\x00" in rel_clean or any(ord(ch) < 32 for ch in rel_clean):
        return False
    parts = rel_clean.split("/")
    return len(parts) == 2 and all(p and p not in (".", "..") and not p.startswith(".") for p in parts)


def make_strong_etag(signature: str | None, file_size: int, mtime_ns: int) -> str:
    """Build a deterministic strong RFC 9110 ETag bound to BOTH logical signature and exact file bytes."""
    clean = "".join(ch for ch in (signature or "") if ch.isalnum() or ch in ("-", "_", "."))
    return f'"{clean}-sz{file_size}-{mtime_ns}"' if clean else f'"sz{file_size}-{mtime_ns}"'


def if_range_matches(if_range_hdr: str | None, etag: str) -> bool:
    """RFC 9110 Section 13.1.5 strong validator match for `If-Range`."""
    if not if_range_hdr:
        return True
    val = if_range_hdr.strip()
    return bool(val) and not val.startswith("W/") and val == etag


def _is_ascii_digits(s: str) -> bool:
    return bool(s) and s.isascii() and s.isdigit()


def parse_single_byte_range(range_hdr: str | None, file_size: int) -> tuple[str, int, int]:
    """Parse an HTTP `Range` header for a single byte range.

    Returns:
      - `("full", 0, file_size - 1)` when absent or multi-range (falls back safely to 200 OK)
      - `("partial", start, end)` for a valid satisfiable single byte range (inclusive bounds)
      - `("invalid", 0, 0)` for unsatisfiable or malformed `bytes=` ranges (caller returns 416)
    """
    if not range_hdr or not range_hdr.strip().lower().startswith("bytes="):
        return ("full", 0, max(0, file_size - 1))
    spec = range_hdr.strip()[6:].strip()
    if "," in spec:
        return ("full", 0, max(0, file_size - 1))
    if not spec or "-" not in spec or file_size <= 0:
        return ("invalid", 0, 0)
    start_s, end_s = (s.strip() for s in spec.split("-", 1))
    if not start_s and not end_s:
        return ("invalid", 0, 0)
    if not start_s:
        if not _is_ascii_digits(end_s) or int(end_s) <= 0:
            return ("invalid", 0, 0)
        return ("partial", max(0, file_size - int(end_s)), file_size - 1)
    if not _is_ascii_digits(start_s) or int(start_s) >= file_size:
        return ("invalid", 0, 0)
    start = int(start_s)
    if not end_s:
        return ("partial", start, file_size - 1)
    if not _is_ascii_digits(end_s) or int(end_s) < start:
        return ("invalid", 0, 0)
    return ("partial", start, min(int(end_s), file_size - 1))


def _ascii_disposition_filename(name: str) -> str:
    cleaned = "".join(ch for ch in name if 32 <= ord(ch) < 127 and ch not in ('"', "\\", ";"))
    return cleaned.strip() or "volume.xtc"


def _open_and_stat_volume(output_dir: Path, rel_clean: str) -> tuple[BinaryIO, str, int, int, int] | None:
    root = output_dir.resolve()
    disk = (root / rel_clean).resolve()
    if (
        not disk.is_relative_to(root)
        or not disk.is_file()
        or disk.name.startswith(".")
        or not disk.name.lower().endswith(SERVABLE_VOLUME_EXTS)
    ):
        return None
    try:
        fh = disk.open("rb")
        st = os.fstat(fh.fileno())
    except OSError:
        return None
    return fh, disk.name, st.st_size, st.st_mtime_ns, st.st_ino


@dataclass
class _StagedVolume:
    rel_path: str
    signature: str | None
    snapshot: VolumeSnapshot | None


@dataclass
class _PendingBundle:
    bundle_id: str
    expected_vols: tuple[str, ...]
    commit_sentinel: str
    created_at: float
    last_activity_at: float = 0.0
    staged: dict[str, _StagedVolume] = field(default_factory=dict)
    committed: bool = False
    in_flight: int = 0


class BundleTracker:
    """Bounded TTL LRU tracker for transactional multi-volume CrossPoint `downloadBundle` sessions."""

    def __init__(self, *, max_entries: int = 256, ttl_seconds: float = 3600.0) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(16, int(max_entries))
        self._ttl_seconds = max(60.0, float(ttl_seconds))
        self._bundles: OrderedDict[str, _PendingBundle] = OrderedDict()
        self._recent_direct: OrderedDict[str, tuple[VolumeSnapshot, float]] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        expired = [bid for bid, b in self._bundles.items() if b.in_flight <= 0 and (now - (b.last_activity_at or b.created_at)) > self._ttl_seconds]
        for bid in expired:
            self._bundles.pop(bid, None)
        while len(self._bundles) > self._max_entries:
            # Prefer evicting oldest unstarted & idle bundles so active in-flight transfers survive browse storms
            victim = next((bid for bid, b in self._bundles.items() if not b.staged and b.in_flight <= 0), None)
            if victim is not None:
                self._bundles.pop(victim, None)
            else:
                idle_victim = next((bid for bid, b in self._bundles.items() if b.in_flight <= 0), None)
                if idle_victim is None:
                    break
                self._bundles.pop(idle_victim, None)
        while self._recent_direct and (len(self._recent_direct) > 128 or (now - next(iter(self._recent_direct.values()))[1]) > 120.0):
            self._recent_direct.popitem(last=False)

    def record_direct_snapshot(self, rel_path: str, snapshot: VolumeSnapshot) -> None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._recent_direct[rel_path] = (snapshot, now)
            self._recent_direct.move_to_end(rel_path)

    def get_recent_direct_snapshot(self, rel_path: str) -> VolumeSnapshot | None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            item = self._recent_direct.get(rel_path)
            return item[0] if item is not None else None

    def begin_transfer(self, bundle_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            b = self._bundles.get(bundle_id)
            if b is None or b.committed:
                return False
            b.in_flight += 1
            b.last_activity_at = now
            self._bundles.move_to_end(bundle_id)
            return True

    def end_transfer(self, bundle_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            b = self._bundles.get(bundle_id)
            if b is not None:
                b.in_flight = max(0, b.in_flight - 1)
                b.last_activity_at = now

    def build_download_spec(
        self,
        public_base: str,
        token: str,
        prioritized_vols: list[VolumeInfo],
    ) -> tuple[str, list[str]]:
        """Return `(base_url, files)` for single-volume (direct `/files/`) or multi-volume (`/bundle/<id>/files/`)."""
        if not prioritized_vols:
            return f"{public_base}/s/{token}/files/", []
        if len(prioritized_vols) == 1:
            vol = prioritized_vols[0]
            return f"{public_base}/s/{token}/files/", [vol.rel_path, f"{vol.rel_path}.meta.json"]

        # Deduplicate while preserving priority order (reset-owning volume stays at index 0 -> `staged.front()`)
        seen: set[str] = set()
        xtc_files: list[str] = []
        for vol in prioritized_vols:
            if vol.rel_path not in seen:
                seen.add(vol.rel_path)
                xtc_files.append(vol.rel_path)
        meta_files = [f"{rp}.meta.json" for rp in xtc_files]
        if len(xtc_files) == 1:
            return f"{public_base}/s/{token}/files/", [xtc_files[0], meta_files[0]]

        ordered_files = xtc_files + meta_files
        bundle_id = secrets.token_urlsafe(12)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._bundles[bundle_id] = _PendingBundle(
                bundle_id=bundle_id,
                expected_vols=tuple(xtc_files),
                commit_sentinel=ordered_files[-1],
                created_at=now,
                last_activity_at=now,
            )
        return f"{public_base}/s/{token}/bundle/{bundle_id}/files/", ordered_files

    def has_bundle(self, bundle_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            bundle = self._bundles.get(bundle_id)
            return bundle is not None and not bundle.committed

    def stage_volume(
        self,
        bundle_id: str,
        rel_path: str,
        signature: str | None,
        snapshot: VolumeSnapshot | None,
    ) -> bool:
        """Stage a completed `.xtc` transfer inside `bundle_id`. Returns False if bundle_id is unknown/expired."""
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            bundle = self._bundles.get(bundle_id)
            if bundle is None or bundle.committed:
                return False
            self._bundles.move_to_end(bundle_id)
            bundle.last_activity_at = now
            bundle.staged[rel_path] = _StagedVolume(rel_path=rel_path, signature=signature, snapshot=snapshot)
            return True

    def serve_or_commit_bundle_sidecar(
        self,
        bundle_id: str,
        meta_rel_path: str,
        vol_rel: str,
        state: SyncState,
        *,
        is_head: bool,
    ) -> tuple[str, VolumeSnapshot | None]:
        """Atomically validate bundle sidecar & commit on sentinel under lock.

        Returns `(status, staged_snapshot)` where `status` is `"ok"`, `"expired"`, or `"incomplete"`.
        """
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            bundle = self._bundles.get(bundle_id)
            if bundle is None or bundle.committed:
                return "expired", None
            bundle.last_activity_at = now
            staged = bundle.staged.get(vol_rel)
            snap = staged.snapshot if staged is not None else None
            if is_head or meta_rel_path != bundle.commit_sentinel:
                return "ok", snap
            if not all(rp in bundle.staged for rp in bundle.expected_vols):
                return "incomplete", None
            to_commit = [bundle.staged[rp] for rp in bundle.expected_vols]
            bundle.committed = True

        try:
            state.mark_downloaded_batch([(item.rel_path, item.signature, item.snapshot) for item in to_commit])
        except Exception:
            with self._lock:
                b2 = self._bundles.get(bundle_id)
                if b2 is not None:
                    b2.committed = False
            raise

        with self._lock:
            self._bundles.pop(bundle_id, None)
        return "ok", snap


async def serve_volume_or_sidecar(
    cfg: Settings,
    state: SyncState,
    request: Request,
    rel_path: str,
    *,
    bundle_tracker: BundleTracker | None = None,
    bundle_id: str | None = None,
) -> Response:
    """Serve `.meta.json` sidecar or RFC 9110 GET/HEAD Range-capable `.xtc`/`.xtch` with atomic bundle commit."""
    rel_clean = rel_path.lstrip("/")
    if not is_safe_rel_path(rel_clean):
        raise HTTPException(status_code=400, detail="Invalid path")

    if bundle_id is not None and (bundle_tracker is None or not bundle_tracker.has_bundle(bundle_id)):
        raise HTTPException(status_code=410, detail="Bundle session expired; please refresh and retry")

    is_head = request.method.upper() == "HEAD"

    # 1) Dynamic `<book>.meta.json` sidecar from staged bundle snapshot or live volume + progress state
    if rel_clean.endswith(".meta.json"):
        vol_rel = rel_clean[: -len(".meta.json")]
        if not is_safe_rel_path(vol_rel) or not vol_rel.lower().endswith(SERVABLE_VOLUME_EXTS):
            raise HTTPException(status_code=400, detail="Invalid path")
        series, vol = state.get_volume(vol_rel)
        if series is None or vol is None:
            raise HTTPException(status_code=404, detail="Volume metadata not found")

        if bundle_id is not None:
            if bundle_tracker is None:
                raise HTTPException(status_code=410, detail="Bundle session expired; please refresh and retry")
            b_status, staged_snap = await asyncio.to_thread(
                bundle_tracker.serve_or_commit_bundle_sidecar, bundle_id, rel_clean, vol_rel, state, is_head=is_head
            )
            if b_status != "ok":
                raise HTTPException(status_code=410, detail="Bundle session expired or incomplete; please refresh and retry")
        elif bundle_tracker is not None:
            staged_snap = bundle_tracker.get_recent_direct_snapshot(vol_rel)
        else:
            staged_snap = None
        sidecar_bytes = (json.dumps(state.build_sidecar_payload(series, vol, snapshot_override=staged_snap), indent=2) + "\n").encode("utf-8")
        return Response(content=b"" if is_head else sidecar_bytes, media_type="application/json",
                        headers={"Content-Length": str(len(sidecar_bytes)), "Cache-Control": "no-store"})

    # 2) Volume `.xtc` / `.xtch` binary file with RFC 9110 Byte Ranges + ETag + If-Range + HEAD
    if not rel_clean.lower().endswith(SERVABLE_VOLUME_EXTS):
        raise HTTPException(status_code=404, detail="File not found")

    opened = await asyncio.to_thread(_open_and_stat_volume, cfg.output_dir, rel_clean)
    if opened is None:
        raise HTTPException(status_code=404, detail="File not found")
    fh, disk_name, file_size, mtime_ns, inode = opened

    _, snap_vol = state.get_volume(rel_clean)
    # Guard against concurrent rebuilds changing disk bytes (checking size + mtime_ns + inode!)
    same_file = (
        snap_vol is not None
        and snap_vol.size_bytes == file_size
        and (snap_vol.mtime_ns == 0 or snap_vol.mtime_ns == mtime_ns)
        and (snap_vol.inode == 0 or snap_vol.inode == inode)
    )
    if same_file and snap_vol is not None:
        sent_sig: str | None = snap_vol.signature
        sent_snap: VolumeSnapshot | None = VolumeSnapshot(
            signature=snap_vol.signature, page_count=snap_vol.page_count, chapters=tuple(snap_vol.chapters),
        )
    else:
        sent_sig = None
        sent_snap = None

    etag = make_strong_etag(sent_sig, file_size, mtime_ns)
    range_hdr = request.headers.get("range")
    if_range_hdr = request.headers.get("if-range")
    if range_hdr and not if_range_matches(if_range_hdr, etag):
        kind, start, end = "full", 0, max(0, file_size - 1)
    else:
        kind, start, end = parse_single_byte_range(range_hdr, file_size)

    if kind == "invalid":
        with contextlib.suppress(OSError):
            fh.close()
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes", "ETag": etag})

    is_partial = kind == "partial"
    content_len = (end - start + 1) if file_size > 0 else 0
    headers = {
        "Content-Length": str(content_len), "Accept-Ranges": "bytes", "ETag": etag,
        "Content-Disposition": f'attachment; filename="{_ascii_disposition_filename(disk_name)}"',
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if is_head:
        with contextlib.suppress(OSError):
            fh.close()
        return Response(content=b"", status_code=206 if is_partial else 200, media_type="application/octet-stream", headers=headers)

    if is_partial and start > 0:
        try:
            await asyncio.to_thread(fh.seek, start)
        except OSError:
            with contextlib.suppress(OSError):
                fh.close()
            raise HTTPException(status_code=500, detail="Failed to seek file") from None

    # Exclude tiny suffix probes like `Range: bytes=-1` from marking a full volume synced
    is_suffix_probe = is_partial and range_hdr is not None and range_hdr.strip()[6:].strip().startswith("-") and content_len < file_size
    reaches_eof = file_size > 0 and end == file_size - 1 and not is_suffix_probe
    on_complete: Callable[[], None] | None = None
    tracked_bid: str | None = None
    if bundle_id is not None:
        if bundle_tracker is None or sent_sig is None or not bundle_tracker.begin_transfer(bundle_id):
            with contextlib.suppress(OSError):
                fh.close()
            raise HTTPException(status_code=410, detail="Bundle session expired or volume superseded; please refresh and retry")
        tracked_bid = bundle_id
        if reaches_eof:
            bt_ref, bid_ref = bundle_tracker, tracked_bid

            def _stage_bundle() -> None:
                bt_ref.stage_volume(bid_ref, rel_clean, sent_sig, sent_snap)

            on_complete = _stage_bundle
    elif reaches_eof and sent_sig is not None:
        def _mark_direct() -> None:
            state.mark_downloaded(rel_clean, sent_sig, sent_snap)
            if bundle_tracker is not None and sent_snap is not None:
                bundle_tracker.record_direct_snapshot(rel_clean, sent_snap)
        on_complete = _mark_direct

    async def _file_stream():
        remaining, sent = content_len, 0
        try:
            while remaining > 0:
                chunk = await asyncio.to_thread(fh.read, min(_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                sent += len(chunk)
                yield chunk
            if content_len > 0 and sent == content_len and on_complete is not None:
                await asyncio.to_thread(on_complete)
        finally:
            with contextlib.suppress(OSError):
                fh.close()
            if bundle_tracker is not None and tracked_bid is not None:
                bundle_tracker.end_transfer(tracked_bid)

    return StreamingResponse(_file_stream(), status_code=206 if is_partial else 200, media_type="application/octet-stream", headers=headers)
