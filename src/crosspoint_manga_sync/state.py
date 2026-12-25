"""Persistent on-device sync tracking, atomic storage, and chapter-progress state."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from crosspoint_manga_sync.progress import (
    ChapterSpan,
    PendingProgressReset,
    ProgressRemapResult,
    ReadingProgress,
    VolumeSnapshot,
    crosspoint_progress_path,
    locate_chapter_for_page,
    norm_alnum_decimal_key,
    page_index_from_bp,
    page_index_from_percent,
    rel_path_from_book_path,
    resolve_volume_change_progress,
)
from crosspoint_manga_sync.storage import SQLiteStateStore

log = logging.getLogger("crosspoint-manga-sync")

MAX_SEEN_EVENT_IDS = 512
MAX_EVENT_ID_LEN = 128
MAX_SOURCE_EVENT_LEN = 64


def atomic_write_text(path: Path, text: str) -> None:
    """Crash-safe, thread-safe atomic write via unique sibling temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def safe_folder_name(name: str, max_len: int = 64) -> str:
    """FAT32- and URL-safe NFC-normalized folder name for SD card storage (/Manga/<Series>/), never containing '..'."""
    cleaned = re.sub(r'[<>:"/\\|?*#%&+\x00-\x1f]+', " ", unicodedata.normalize("NFC", name))
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:max_len].strip(" .")
    return cleaned or "Untitled"


def norm_key(text: str) -> str:
    """Unicode-preserving alphanumeric normalization (keeps CJK/Kana/Latin and decimal '1.5'/'1½' vs '15'/'112' distinct)."""
    return norm_alnum_decimal_key(text)


def load_or_create_secret(secret_path: Path) -> str:
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if secret_path.exists():
        val = secret_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = secrets.token_urlsafe(24)
    atomic_write_text(secret_path, val + "\n")
    return val


@dataclass
class VolumeInfo:
    vol_num: int
    filename: str
    rel_path: str
    disk_path: Path
    chapter_start_label: str
    chapter_end_label: str
    chapter_count: int
    page_count: int
    size_bytes: int
    signature: str
    updated_at: float
    chapters: list[ChapterSpan] = field(default_factory=list)
    mtime_ns: int = 0
    inode: int = 0

    def with_snapshot(self, snap: VolumeSnapshot) -> VolumeInfo:
        """Return a view of this volume overlaid with an exact transferred `VolumeSnapshot`."""
        if snap.signature == self.signature:
            return self
        return VolumeInfo(
            vol_num=self.vol_num, filename=self.filename, rel_path=self.rel_path,
            disk_path=self.disk_path, chapter_start_label=self.chapter_start_label,
            chapter_end_label=self.chapter_end_label, chapter_count=len(snap.chapters),
            page_count=snap.page_count, size_bytes=self.size_bytes,
            signature=snap.signature, updated_at=self.updated_at,
            chapters=list(snap.chapters),
        )


@dataclass
class SeriesInfo:
    slug: str
    title: str
    author: str
    status: str
    source_kind: str  # "suwayomi" or "manual"
    suwayomi_id: int | None
    in_auto_category: bool
    total_chapters: int
    volumes: list[VolumeInfo] = field(default_factory=list)


class SyncState:
    """Thread-safe persistent tracking of on-device series, volume snapshots, and chapter progress."""

    def __init__(self, state_path: Path) -> None:
        self._store = SQLiteStateStore(state_path)
        self.state_path = self._store.db_path
        self._lock = threading.RLock()
        self.tracked_series: set[str] = set()
        self.untracked_overrides: set[str] = set()
        self.synced_volumes: dict[str, str] = {}
        self.synced_volume_snapshots: dict[str, VolumeSnapshot] = {}
        self.reading_progress: dict[str, ReadingProgress] = {}
        self.pending_progress_resets: dict[str, PendingProgressReset] = {}
        self.pending_suwayomi_writebacks: dict[str, dict[str, Any]] = {}
        self._seen_event_ids: list[str] = []
        self._last_receipt_ts: float = 0.0
        self.series_map: dict[str, SeriesInfo] = {}
        self.last_sync_at: float = 0.0
        self.last_error: str = ""
        self.syncing: bool = False
        self.rescan_requested: bool = False
        self.load()

    @property
    def db_path(self) -> Path:
        return self._store.db_path

    @staticmethod
    def _parse_map(raw: Any, parser: Any, label: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if not isinstance(raw, dict):
            return out
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            try:
                out[str(k)] = parser(v)
            except (TypeError, ValueError) as exc:
                log.warning("Skipping corrupt %s row for %s (%s)", label, k, exc)
        return out

    def load(self) -> None:
        with self._lock:
            data = self._store.load_payload()
            self.tracked_series = {str(x) for x in data.get("tracked_series", []) if isinstance(x, str)}
            self.untracked_overrides = {str(x) for x in data.get("untracked_overrides", []) if isinstance(x, str)}
            raw_sv = data.get("synced_volumes", {})
            self.synced_volumes = {str(k): str(v) for k, v in raw_sv.items()} if isinstance(raw_sv, dict) else {}
            self.synced_volume_snapshots = self._parse_map(data.get("synced_volume_snapshots"), VolumeSnapshot.from_dict, "snapshot")
            self.reading_progress = {
                k: rec for k, rec in self._parse_map(data.get("reading_progress"), ReadingProgress.from_dict, "progress").items()
                if math.isfinite(rec.updated_at)
            }
            self.pending_progress_resets = self._parse_map(data.get("pending_progress_resets"), PendingProgressReset.from_dict, "reset")
            raw_wb = data.get("pending_suwayomi_writebacks", {})
            self.pending_suwayomi_writebacks = {
                str(k): dict(v) for k, v in (raw_wb.items() if isinstance(raw_wb, dict) else ()) if isinstance(v, dict)
            }
            raw_events = data.get("seen_event_ids", [])
            self._seen_event_ids = (
                [str(x)[:MAX_EVENT_ID_LEN] for x in raw_events[-MAX_SEEN_EVENT_IDS:] if isinstance(x, str)]
                if isinstance(raw_events, list) else []
            )
            raw_rcpt = float(data.get("last_receipt_ts", 0.0) or 0.0)
            self._last_receipt_ts = raw_rcpt if (math.isfinite(raw_rcpt) and raw_rcpt >= 0.0) else 0.0

    def save(self) -> None:
        with self._lock:
            payload = {
                "tracked_series": sorted(self.tracked_series),
                "untracked_overrides": sorted(self.untracked_overrides),
                "synced_volumes": self.synced_volumes,
                "synced_volume_snapshots": {k: v.to_dict() for k, v in self.synced_volume_snapshots.items()},
                "reading_progress": {k: v.to_dict() for k, v in self.reading_progress.items()},
                "pending_progress_resets": {k: v.to_dict() for k, v in self.pending_progress_resets.items()},
                "pending_suwayomi_writebacks": self.pending_suwayomi_writebacks,
                "seen_event_ids": self._seen_event_ids[-MAX_SEEN_EVENT_IDS:],
                "last_receipt_ts": self._last_receipt_ts,
            }
            self._store.save_payload(payload)

    def list_series(self) -> list[SeriesInfo]:
        with self._lock:
            return sorted(self.series_map.values(), key=lambda s: s.title.lower())

    def get_series(self, slug: str) -> SeriesInfo | None:
        with self._lock:
            return self.series_map.get(slug)

    def set_series(self, info: SeriesInfo) -> None:
        with self._lock:
            self.series_map[info.slug] = info

    def replace_series_map(self, new_map: dict[str, SeriesInfo]) -> None:
        with self._lock:
            self.series_map = dict(new_map)

    def get_volume(self, rel_path: str) -> tuple[SeriesInfo | None, VolumeInfo | None]:
        with self._lock:
            return self._find_volume(rel_path)

    def get_reading_progress(self, rel_path: str) -> ReadingProgress | None:
        with self._lock:
            return self.reading_progress.get(rel_path)

    def is_volume_synced(self, rel_path: str, signature: str) -> bool:
        with self._lock:
            return self.synced_volumes.get(rel_path) == signature

    def is_tracked(self, series: SeriesInfo) -> bool:
        with self._lock:
            return series.slug in self.tracked_series or (
                series.in_auto_category and series.slug not in self.untracked_overrides
            )

    def _find_volume(self, rel_path: str) -> tuple[SeriesInfo | None, VolumeInfo | None]:
        parts = rel_path.split("/", 1)
        series = self.series_map.get(parts[0]) if len(parts) == 2 else None
        if not series:
            return None, None
        return series, next((vol for vol in series.volumes if vol.filename == parts[1]), None)

    def _mark_downloaded_locked(
        self, rel_path: str, signature: str | None = None, snapshot: VolumeSnapshot | None = None
    ) -> bool:
        parts = rel_path.split("/", 1)
        if len(parts) != 2:
            return False
        slug, fname = parts
        series = self.series_map.get(slug)
        if not series:
            return False
        self.tracked_series.add(slug)
        self.untracked_overrides.discard(slug)
        was_already_synced = rel_path in self.synced_volumes
        matched_vol = next((vol for vol in series.volumes if vol.filename == fname), None)
        eff_sig = signature if signature is not None else (matched_vol.signature if matched_vol else None)
        if eff_sig is not None:
            self.synced_volumes[rel_path] = eff_sig

        eff_snap = snapshot
        if eff_snap is None and matched_vol is not None and matched_vol.signature == eff_sig:
            eff_snap = VolumeSnapshot(
                signature=matched_vol.signature,
                page_count=matched_vol.page_count,
                chapters=tuple(matched_vol.chapters),
            )
        if eff_snap is not None:
            if matched_vol is not None:
                target_vol = matched_vol.with_snapshot(eff_snap)
                own_prog = self.reading_progress.get(rel_path)
                remap = self.remap_for_volume(series, target_vol)
                if remap.needs_reset and remap.target_rel_path == rel_path and remap.target_page is not None:
                    self._apply_self_volume_reset(series, slug, rel_path, own_prog, eff_snap, remap, was_already_synced)
                elif remap.needs_reset and remap.target_rel_path and remap.target_rel_path != rel_path:
                    self._apply_sibling_volume_migration(series, rel_path, own_prog, remap)
                elif remap.action == "append_preserved" and rel_path in self.reading_progress:
                    prev_p = self.reading_progress[rel_path]
                    self.reading_progress[rel_path] = ReadingProgress(
                        rel_path=rel_path, volume_signature=eff_snap.signature, chapter_name=prev_p.chapter_name,
                        chapter_label=prev_p.chapter_label, chapter_index=prev_p.chapter_index,
                        page_in_volume=prev_p.page_in_volume, page_in_chapter=prev_p.page_in_chapter,
                        total_pages=eff_snap.page_count, updated_at=prev_p.updated_at,
                        source_event=prev_p.source_event, ts_is_rtc=prev_p.ts_is_rtc,
                        rtc_updated_at=prev_p.rtc_updated_at, suwayomi_chapter_id=prev_p.suwayomi_chapter_id,
                    )
                    # Formal 5G: carry forward any unapplied reset to the new append-only signature (never drop it!)
                    if (old_pend := self.pending_progress_resets.get(rel_path)) is not None:
                        self.pending_progress_resets[rel_path] = PendingProgressReset(
                            rel_path=rel_path, volume_signature=eff_snap.signature, target_page=old_pend.target_page,
                            target_chapter=old_pend.target_chapter, target_chapter_label=old_pend.target_chapter_label,
                            reason=old_pend.reason, created_at=old_pend.created_at, is_new_volume=old_pend.is_new_volume,
                        )
                if matched_vol.signature == eff_snap.signature:
                    self._purge_removed_series_volumes(series, slug)
            self.synced_volume_snapshots[rel_path] = eff_snap
        return True

    @contextlib.contextmanager
    def _rollback_on_save_error(self):
        """Snapshot mutable persisted containers under `self._lock` and restore them if SQLite commit raises."""
        snap = (
            set(self.tracked_series),
            set(self.untracked_overrides),
            dict(self.synced_volumes),
            dict(self.synced_volume_snapshots),
            dict(self.reading_progress),
            dict(self.pending_progress_resets),
            {k: dict(v) for k, v in self.pending_suwayomi_writebacks.items()},
            list(self._seen_event_ids),
            self._last_receipt_ts,
        )
        try:
            yield
        except Exception:
            (
                self.tracked_series,
                self.untracked_overrides,
                self.synced_volumes,
                self.synced_volume_snapshots,
                self.reading_progress,
                self.pending_progress_resets,
                self.pending_suwayomi_writebacks,
                self._seen_event_ids,
                self._last_receipt_ts,
            ) = snap
            raise

    def mark_downloaded(
        self, rel_path: str, signature: str | None = None, snapshot: VolumeSnapshot | None = None
    ) -> None:
        with self._lock, self._rollback_on_save_error():
            if self._mark_downloaded_locked(rel_path, signature, snapshot):
                self.save()
                log.info("Marked synced on device: %s", rel_path)

    def mark_downloaded_batch(self, items: list[tuple[str, str | None, VolumeSnapshot | None]]) -> int:
        """Atomically mark multiple bundle volumes synced inside one lock and one SQLite WAL transaction."""
        with self._lock, self._rollback_on_save_error():
            marked = 0
            for rel_path, signature, snapshot in items:
                if self._mark_downloaded_locked(rel_path, signature, snapshot):
                    marked += 1
            if marked:
                self.save()
                log.info("Atomically marked %d bundle volume(s) synced on device", marked)
            return marked

    def _eligible_migration_targets(self, series: SeriesInfo, source_rel: str) -> list[tuple[str, list[ChapterSpan]]]:
        """Return candidate destination volumes for cross-volume chapter migration.

        Excludes sibling volumes that are already synced at their current unchanged signature:
        an unchanged on-device volume cannot have newly absorbed a chapter migrated from another volume.
        """
        targets: list[tuple[str, list[ChapterSpan]]] = []
        for v in series.volumes:
            if v.rel_path != source_rel:
                snap = self.synced_volume_snapshots.get(v.rel_path)
                if snap is not None and snap.signature == v.signature:
                    continue
            targets.append((v.rel_path, v.chapters))
        return targets

    def has_synced_volume(self, rel_path: str) -> bool:
        with self._lock:
            return rel_path in self.synced_volumes

    def _apply_self_volume_reset(
        self, series: SeriesInfo, slug: str, rel_path: str, own_prog: ReadingProgress | None,
        eff_snap: VolumeSnapshot, remap: ProgressRemapResult, was_already_synced: bool,
    ) -> None:
        """Apply a chapter-start reset targeting `rel_path`, preserving winning source timestamp."""
        assert remap.target_page is not None
        source_ts = own_prog.updated_at if own_prog is not None else 0.0
        source_is_rtc = own_prog.ts_is_rtc if own_prog is not None else False
        source_rtc_ts = (
            (own_prog.rtc_updated_at if own_prog.rtc_updated_at > 0.0 else (own_prog.updated_at if own_prog.ts_is_rtc else 0.0))
            if own_prog is not None
            else 0.0
        )
        prefix = f"{slug}/"
        for other_rel in [k for k in self.reading_progress if k.startswith(prefix) and k != rel_path]:
            other_prog = self.reading_progress[other_rel]
            other_live = next((v for v in series.volumes if v.rel_path == other_rel), None)
            o_remap = resolve_volume_change_progress(
                other_prog, self.synced_volume_snapshots.get(other_rel), other_rel,
                other_live.signature if other_live else "", other_live.chapters if other_live else (),
                other_live.page_count if other_live else 0,
                fallback_series_volumes=self._eligible_migration_targets(series, other_rel),
            )
            if o_remap.needs_reset and o_remap.target_rel_path == rel_path:
                source_ts = max(source_ts, other_prog.updated_at)
                source_is_rtc = source_is_rtc or other_prog.ts_is_rtc
                o_rtc = other_prog.rtc_updated_at if other_prog.rtc_updated_at > 0.0 else (other_prog.updated_at if other_prog.ts_is_rtc else 0.0)
                source_rtc_ts = max(source_rtc_ts, o_rtc)
                del self.reading_progress[other_rel]
                self.pending_progress_resets.pop(other_rel, None)
                if other_live is None:
                    self.synced_volumes.pop(other_rel, None)
                    self.synced_volume_snapshots.pop(other_rel, None)

        loc = locate_chapter_for_page(eff_snap.chapters, remap.target_page)
        ch_idx = loc[0] if loc else 0
        ch_name = loc[1].name if loc else remap.target_chapter
        ch_label = loc[1].label if loc else remap.target_chapter_label
        ch_sid = loc[1].suwayomi_chapter_id if loc else (own_prog.suwayomi_chapter_id if own_prog is not None else None)
        self.reading_progress[rel_path] = ReadingProgress(
            rel_path=rel_path, volume_signature=eff_snap.signature, chapter_name=ch_name, chapter_label=ch_label,
            chapter_index=ch_idx, page_in_volume=remap.target_page, page_in_chapter=0,
            total_pages=eff_snap.page_count, updated_at=source_ts, source_event="volume_change_revert",
            ts_is_rtc=source_is_rtc, rtc_updated_at=source_rtc_ts, suwayomi_chapter_id=ch_sid,
        )
        is_new_vol = not was_already_synced
        if is_new_vol and remap.target_page == 0:
            self.pending_progress_resets.pop(rel_path, None)
        else:
            self.pending_progress_resets[rel_path] = PendingProgressReset(
                rel_path=rel_path, volume_signature=eff_snap.signature, target_page=remap.target_page,
                target_chapter=ch_name, target_chapter_label=ch_label, reason=remap.reason,
                created_at=time.time(), is_new_volume=is_new_vol,
            )

    def _apply_sibling_volume_migration(
        self, series: SeriesInfo, rel_path: str, own_prog: ReadingProgress | None, remap: ProgressRemapResult,
    ) -> None:
        """Migrate active progress from `rel_path` -> sibling volume unless sibling holds newer progress."""
        target_rel = remap.target_rel_path
        sib_vol = next((v for v in series.volumes if v.rel_path == target_rel), None)
        sib_snap = self.synced_volume_snapshots.get(target_rel)
        sib_unchanged = sib_vol is not None and sib_snap is not None and sib_snap.signature == sib_vol.signature
        if sib_vol is not None and not sib_unchanged and remap.target_page is not None:
            existing_sib = self.reading_progress.get(target_rel)
            own_ts = own_prog.updated_at if own_prog is not None else 0.0
            sib_blocks = existing_sib is not None and (
                (existing_sib.updated_at > 0.0 and existing_sib.updated_at >= own_ts)
                or (existing_sib.volume_signature == sib_vol.signature and existing_sib.updated_at >= own_ts)
            )
            if not sib_blocks:
                sib_loc = locate_chapter_for_page(sib_vol.chapters, remap.target_page)
                s_idx, s_name = (sib_loc[0], sib_loc[1].name) if sib_loc else (0, remap.target_chapter)
                s_label = sib_loc[1].label if sib_loc else remap.target_chapter_label
                is_new_sib = target_rel not in self.synced_volumes
                if is_new_sib and remap.target_page == 0:
                    self.pending_progress_resets.pop(target_rel, None)
                else:
                    ep = self.pending_progress_resets.get(target_rel)
                    if ep is None or ep.volume_signature != sib_vol.signature or ep.target_page != remap.target_page:
                        self.pending_progress_resets[target_rel] = PendingProgressReset(
                            rel_path=target_rel, volume_signature=sib_vol.signature, target_page=remap.target_page,
                            target_chapter=s_name, target_chapter_label=s_label, reason=remap.reason,
                            created_at=time.time(), is_new_volume=is_new_sib,
                        )
                own_is_rtc = own_prog.ts_is_rtc if own_prog is not None else False
                own_rtc_ts = (
                    (own_prog.rtc_updated_at if own_prog.rtc_updated_at > 0.0 else (own_prog.updated_at if own_prog.ts_is_rtc else 0.0))
                    if own_prog is not None
                    else 0.0
                )
                s_sid = sib_loc[1].suwayomi_chapter_id if sib_loc else (own_prog.suwayomi_chapter_id if own_prog is not None else None)
                self.reading_progress[target_rel] = ReadingProgress(
                    rel_path=target_rel, volume_signature=sib_vol.signature, chapter_name=s_name, chapter_label=s_label,
                    chapter_index=s_idx, page_in_volume=remap.target_page, page_in_chapter=0,
                    total_pages=sib_vol.page_count, updated_at=own_ts, source_event="volume_change_revert",
                    ts_is_rtc=own_is_rtc, rtc_updated_at=own_rtc_ts, suwayomi_chapter_id=s_sid,
                )
        self.reading_progress.pop(rel_path, None)
        self.pending_progress_resets.pop(rel_path, None)

    def _purge_removed_series_volumes(self, series: SeriesInfo, slug: str) -> None:
        """Purge orphaned metadata for removed volumes once any pending migration target has been synced."""
        live_by_rel = {v.rel_path: v for v in series.volumes}
        prefix = f"{slug}/"
        stale_removed = (
            {k for k in self.reading_progress if k.startswith(prefix) and k not in live_by_rel}
            | {k for k in self.synced_volumes if k.startswith(prefix) and k not in live_by_rel}
            | {k for k in self.synced_volume_snapshots if k.startswith(prefix) and k not in live_by_rel}
            | {k for k in self.pending_progress_resets if k.startswith(prefix) and k not in live_by_rel}
        )
        for dead_rel in stale_removed:
            dead_prog = self.reading_progress.get(dead_rel)
            if dead_prog is not None:
                res = resolve_volume_change_progress(
                    dead_prog, self.synced_volume_snapshots.get(dead_rel), dead_rel, "", (), 0,
                    fallback_series_volumes=self._eligible_migration_targets(series, dead_rel),
                )
                target_vol = live_by_rel.get(res.target_rel_path) if res.needs_reset else None
                if target_vol is not None and self.synced_volumes.get(target_vol.rel_path) != target_vol.signature:
                    continue
            for store in (self.reading_progress, self.pending_progress_resets, self.synced_volumes, self.synced_volume_snapshots):
                store.pop(dead_rel, None)

    def get_pending_progress_reset(self, rel_path: str, signature: str | None = None) -> PendingProgressReset | None:
        with self._lock:
            pending = self.pending_progress_resets.get(rel_path)
            if pending is None:
                return None
            if signature is not None and pending.volume_signature and pending.volume_signature != signature:
                return None
            return pending

    def resolve_progress_bin_target(
        self, rel_path: str, parsed_page: int | None
    ) -> tuple[int | None, str | None]:
        """Atomically resolve `(target_page, matched_pending_signature)` for `/progress-bin` under one lock."""
        with self._lock:
            target_page = parsed_page
            series, vol = self._find_volume(rel_path)
            synced_sig = self.synced_volumes.get(rel_path)
            synced_snap = self.synced_volume_snapshots.get(rel_path)
            eff_sig = synced_sig if synced_sig is not None else (vol.signature if vol else None)
            pending = self.get_pending_progress_reset(rel_path, signature=eff_sig)
            if pending is not None:
                return pending.target_page, pending.volume_signature
            if series and vol:
                if synced_snap is not None and synced_snap.signature != vol.signature:
                    if target_page is not None:
                        target_page = max(0, min(max(0, synced_snap.page_count - 1), target_page))
                else:
                    remap = self.remap_for_volume(series, vol)
                    if remap.needs_reset and remap.target_rel_path == rel_path and remap.target_page is not None:
                        target_page = remap.target_page
                    elif target_page is not None:
                        target_page = max(0, min(max(0, vol.page_count - 1), target_page))
            return target_page, None

    def ack_progress_reset(self, rel_path: str, signature: str | None = None) -> bool:
        """Clear a delivered `PendingProgressReset` once the device fetched `/progress-bin` or acked via `plugin.js`."""
        with self._lock:
            pending = self.pending_progress_resets.get(rel_path)
            if pending is None:
                return False
            if signature is not None and pending.volume_signature and pending.volume_signature != signature:
                return False
            self._store.delete_pending_reset(rel_path)
            del self.pending_progress_resets[rel_path]
            return True

    def pending_volumes_for_series(self, series: SeriesInfo) -> list[VolumeInfo]:
        with self._lock:
            return [v for v in series.volumes if self.synced_volumes.get(v.rel_path) != v.signature]

    def set_tracked(self, slug: str, tracked: bool) -> None:
        with self._lock:
            removed_rps: list[str] = []
            if not tracked:
                prefix = f"{slug}/"
                removed_rps = sorted({
                    k for store in (self.synced_volumes, self.synced_volume_snapshots, self.pending_progress_resets)
                    for k in store if k.startswith(prefix)
                })
            self._store.set_tracked_slug(slug, tracked, remove_rel_paths=removed_rps)
            if tracked:
                self.tracked_series.add(slug)
                self.untracked_overrides.discard(slug)
            else:
                self.tracked_series.discard(slug)
                self.untracked_overrides.add(slug)
                for store in (self.synced_volumes, self.synced_volume_snapshots, self.pending_progress_resets):
                    for key in removed_rps:
                        store.pop(key, None)

    def record_device_progress(
        self,
        book_path: str,
        *,
        event_id: str = "",
        event_ts: float = 0.0,
        percent: float | None = None,
        progress_bp: int | None = None,
        page_index: int | None = None,
        source_event: str = "reader.exit",
        subdir: str = "Manga",
        enqueue_writeback: bool = False,
        event_signature: str = "",
    ) -> tuple[ReadingProgress | None, bool]:
        """Record a CrossPoint device reading-progress event idempotently (with optional atomic transactional outbox).

        Returns `(ReadingProgress | None, was_duplicate)`.
        """
        with self._lock:
            clean_event_id = event_id[:MAX_EVENT_ID_LEN] if event_id else ""
            clean_source = (source_event[:MAX_SOURCE_EVENT_LEN] or "reader.exit") if source_event else "reader.exit"
            raw_sig = str(event_signature or "").strip()[:128]
            clean_sig = "" if (not raw_sig or (raw_sig.startswith("{") and raw_sig.endswith("}"))) else raw_sig
            safe_ts = event_ts if (math.isfinite(event_ts) and event_ts > 0.0) else 0.0
            now = time.time()
            # Normalize millisecond Unix epochs and clamp future ESP32 RTC glitches to prevent permanent lockout
            if safe_ts > 1e11:
                safe_ts /= 1000.0
            if safe_ts > now + 300.0:
                safe_ts = now

            if clean_event_id and clean_event_id in self._seen_event_ids:
                rel_dup = rel_path_from_book_path(book_path, subdir=subdir)
                return (self.reading_progress.get(rel_dup) if rel_dup else None), True

            rel_path = rel_path_from_book_path(book_path, subdir=subdir)
            if rel_path is None:
                return None, False

            # Resolve against the EXACT volume snapshot currently on device (falling back to live server volume)
            snap = self.synced_volume_snapshots.get(rel_path)
            series, live_vol = self._find_volume(rel_path)
            if snap is not None and snap.page_count > 0:
                sig, page_count = snap.signature, snap.page_count
                chapters: tuple[ChapterSpan, ...] | list[ChapterSpan] = snap.chapters
            elif live_vol is not None and live_vol.page_count > 0:
                sig, page_count, chapters = live_vol.signature, live_vol.page_count, live_vol.chapters
            else:
                return None, False

            prev = self.reading_progress.get(rel_path)
            # Deterministic signature check when CrossPoint plugin reports `{meta.signature}`:
            # rejects stale pre-download RTC AND offline ts=0 events without cross-clock skew!
            if clean_sig and sig and clean_sig != sig:
                if clean_event_id:
                    self._store.append_seen_event_id(clean_event_id, max_seen=MAX_SEEN_EVENT_IDS)
                    self._remember_event_id(clean_event_id)
                return prev, True

            ts_is_rtc = safe_ts > 0.0
            prev_rtc_ts = (
                (prev.rtc_updated_at if prev.rtc_updated_at > 0.0 else (prev.updated_at if prev.ts_is_rtc else 0.0))
                if prev is not None
                else 0.0
            )
            # H-SYS-04 + Sticky-RTC: reject any older RTC event against the sticky verified RTC timestamp
            if ts_is_rtc and prev is not None and prev.ts_is_rtc and prev_rtc_ts > 0.0 and safe_ts < prev_rtc_ts:
                if clean_event_id:
                    self._store.append_seen_event_id(clean_event_id, max_seen=MAX_SEEN_EVENT_IDS)
                    self._remember_event_id(clean_event_id)
                return prev, True

            # SidecarResetSafety: for legacy plugins omitting `signature`, protect armed `pending_progress_resets`
            # on a layout-shifted volume against delayed pre-download offline (ts=0) and pre-download RTC events
            # (with 120s ESP32 clock-lag slack so genuine post-download RTC events under small clock lag succeed!).
            pending = self.pending_progress_resets.get(rel_path)
            if (
                not clean_sig
                and pending is not None
                and not pending.is_new_volume
                and prev is not None
                and prev.source_event == "volume_change_revert"
                and (
                    not ts_is_rtc
                    or (pending.created_at > 0.0 and safe_ts < pending.created_at - 120.0)
                )
            ):
                if clean_event_id:
                    self._store.append_seen_event_id(clean_event_id, max_seen=MAX_SEEN_EVENT_IDS)
                    self._remember_event_id(clean_event_id)
                return prev, True

            if page_index is not None:
                page_idx = max(0, min(page_count - 1, int(page_index)))
            elif progress_bp is not None:
                page_idx = page_index_from_bp(progress_bp, page_count)
            elif percent is not None:
                page_idx = page_index_from_percent(percent, page_count)
            else:
                return None, False

            # Formal 5C (Sticky-RTC OfflineNeverRegressesOnline): unclocked ts=0 must never regress RTC progress,
            # including across unsynced live_vol rebuilds where no device reset occurred (`snap is None`).
            same_or_unsynced_live = prev is not None and (prev.volume_signature == sig or snap is None)
            if (
                not ts_is_rtc
                and same_or_unsynced_live
                and prev is not None
                and prev.ts_is_rtc
                and page_idx <= prev.page_in_volume
            ):
                if clean_event_id:
                    self._store.append_seen_event_id(clean_event_id, max_seen=MAX_SEEN_EVENT_IDS)
                    self._remember_event_id(clean_event_id)
                return prev, True

            effective_ts = safe_ts if ts_is_rtc else max(now, self._last_receipt_ts + 0.001)
            new_last_receipt_ts = max(self._last_receipt_ts, effective_ts)
            eff_ts_is_rtc = ts_is_rtc or (same_or_unsynced_live and prev is not None and prev.ts_is_rtc)
            eff_rtc_ts = safe_ts if ts_is_rtc else (prev_rtc_ts if same_or_unsynced_live else 0.0)

            loc = locate_chapter_for_page(chapters, page_idx)
            if loc is not None:
                ch_idx, ch_span = loc
                ch_name, ch_label, page_in_ch = ch_span.name, ch_span.label, max(0, page_idx - ch_span.start_page)
                ch_sid = ch_span.suwayomi_chapter_id
            else:
                ch_idx, ch_name, ch_label, page_in_ch, ch_sid = 0, "", "", page_idx, None

            rec = ReadingProgress(
                rel_path=rel_path, volume_signature=sig, chapter_name=ch_name, chapter_label=ch_label,
                chapter_index=ch_idx, page_in_volume=page_idx, page_in_chapter=page_in_ch,
                total_pages=page_count, updated_at=effective_ts, source_event=clean_source,
                ts_is_rtc=eff_ts_is_rtc, rtc_updated_at=eff_rtc_ts, suwayomi_chapter_id=ch_sid,
            )
            wb_entry: dict[str, Any] | None = None
            if enqueue_writeback:
                has_wb_target = bool(chapters) and (
                    any(c.suwayomi_chapter_id for c in chapters)
                    or bool(self._prior_volume_chapter_ids_locked(rel_path))
                    or series is None
                )
                if has_wb_target:
                    wb_entry = self._compute_joined_writeback_locked(rel_path, rec)
            self._store.upsert_reading_progress(
                rel_path,
                rec.to_dict(),
                clear_pending_reset=True,
                writeback_entry=wb_entry,
                event_id=clean_event_id,
                max_seen=MAX_SEEN_EVENT_IDS,
                last_receipt_ts=new_last_receipt_ts,
            )
            self._last_receipt_ts = new_last_receipt_ts
            self.reading_progress[rel_path] = rec
            self.pending_progress_resets.pop(rel_path, None)
            if wb_entry is not None:
                self.pending_suwayomi_writebacks[rel_path] = wb_entry
            if clean_event_id:
                self._remember_event_id(clean_event_id)
            log.info("Recorded progress for %s: %s (page %d/%d via %s)", rel_path, ch_name or f"ch#{ch_idx + 1}", page_idx + 1, page_count, clean_source)
            return rec, False

    def _remember_event_id(self, event_id: str) -> None:
        self._seen_event_ids.append(event_id)
        if len(self._seen_event_ids) > MAX_SEEN_EVENT_IDS:
            self._seen_event_ids = self._seen_event_ids[-MAX_SEEN_EVENT_IDS:]

    def remap_for_volume(self, series: SeriesInfo, vol: VolumeInfo) -> ProgressRemapResult:
        """Compute whether updating `vol` preserves exact page or reverts to active chapter start."""
        with self._lock:
            prog = self.reading_progress.get(vol.rel_path)
            old_snap = self.synced_volume_snapshots.get(vol.rel_path)
            live_by_rel = {v.rel_path: v for v in series.volumes}

            if prog is not None and prog.volume_signature and prog.volume_signature == vol.signature:
                return resolve_volume_change_progress(
                    prog, old_snap, vol.rel_path, vol.signature, vol.chapters, vol.page_count,
                    fallback_series_volumes=self._eligible_migration_targets(series, vol.rel_path),
                )

            prefix = f"{series.slug}/"
            best_mig: tuple[float, ProgressRemapResult] | None = None
            for other_rel, other_prog in self.reading_progress.items():
                if not other_rel.startswith(prefix) or other_rel == vol.rel_path:
                    continue
                if prog is not None and other_prog.updated_at <= prog.updated_at:
                    continue
                other_live = live_by_rel.get(other_rel)
                res = resolve_volume_change_progress(
                    other_prog, self.synced_volume_snapshots.get(other_rel), other_rel,
                    other_live.signature if other_live else "", other_live.chapters if other_live else (),
                    other_live.page_count if other_live else 0,
                    fallback_series_volumes=self._eligible_migration_targets(series, other_rel),
                )
                if res.needs_reset and res.target_rel_path == vol.rel_path and (best_mig is None or other_prog.updated_at > best_mig[0]):
                    best_mig = (other_prog.updated_at, res)

            if best_mig is not None:
                return best_mig[1]
            if prog is not None:
                return resolve_volume_change_progress(
                    prog, old_snap, vol.rel_path, vol.signature, vol.chapters, vol.page_count,
                    fallback_series_volumes=self._eligible_migration_targets(series, vol.rel_path),
                )
            return ProgressRemapResult(action="no_progress", needs_reset=False, reason="No recorded reading progress")

    def get_chapters_for_volume(self, rel_path: str) -> tuple[ChapterSpan, ...]:
        """Return chapter spans for `rel_path` (preferring on-device snapshot, falling back to live catalog)."""
        with self._lock:
            snap = self.synced_volume_snapshots.get(rel_path)
            if snap is not None and snap.chapters:
                return snap.chapters
            _, vol = self._find_volume(rel_path)
            return tuple(vol.chapters) if vol is not None else ()

    def _prior_volume_chapter_ids_locked(self, rel_path: str) -> list[int]:
        series, vol = self._find_volume(rel_path)
        if series is None or vol is None:
            return []
        ids: list[int] = []
        for v in sorted(series.volumes, key=lambda x: x.vol_num):
            if v.vol_num >= vol.vol_num:
                break
            for ch in v.chapters:
                if ch.suwayomi_chapter_id is not None and int(ch.suwayomi_chapter_id) > 0:
                    ids.append(int(ch.suwayomi_chapter_id))
        return ids

    def get_prior_volume_chapter_ids(self, rel_path: str) -> list[int]:
        """Return Suwayomi chapter IDs for all volumes strictly preceding `rel_path` in the same series."""
        with self._lock:
            return self._prior_volume_chapter_ids_locked(rel_path)

    def prune_removed_series(self, active_slugs: set[str]) -> int:
        """Purge orphaned synced state for series confirmed removed during a clean full sync."""
        with self._lock, self._rollback_on_save_error():
            removed = 0
            for store in (self.synced_volume_snapshots, self.synced_volumes, self.pending_progress_resets):
                for rp in list(store):
                    slug = rp.split("/", 1)[0] if "/" in rp else ""
                    if not slug or slug not in active_slugs:
                        store.pop(rp, None)
                        removed += 1
            if removed > 0:
                self.save()
            return removed

    @staticmethod
    def _wb_pos(rec: ReadingProgress) -> tuple[int, int]:
        return (rec.chapter_index, rec.page_in_volume)

    def _compute_joined_writeback_locked(self, rel_path: str, rec: ReadingProgress) -> dict[str, Any]:
        """Pure component-wise join-semilattice `JoinWb`: high-water `(chapter_index, page_in_volume)` and `max(ts)`."""
        existing = self.pending_suwayomi_writebacks.get(rel_path)
        raw_cur = existing.get("rec") if isinstance(existing, dict) else None
        merged = rec
        if isinstance(raw_cur, dict):
            try:
                cur = ReadingProgress.from_dict(raw_cur)
                joined_ts = max(cur.updated_at, rec.updated_at)
                winner = rec if self._wb_pos(rec) >= self._wb_pos(cur) else cur
                merged = ReadingProgress(
                    rel_path=winner.rel_path,
                    volume_signature=winner.volume_signature,
                    chapter_name=winner.chapter_name,
                    chapter_label=winner.chapter_label,
                    chapter_index=winner.chapter_index,
                    page_in_volume=winner.page_in_volume,
                    page_in_chapter=winner.page_in_chapter,
                    total_pages=winner.total_pages,
                    updated_at=joined_ts,
                    source_event=winner.source_event,
                    ts_is_rtc=rec.ts_is_rtc or cur.ts_is_rtc,
                    rtc_updated_at=max(cur.rtc_updated_at, rec.rtc_updated_at),
                    suwayomi_chapter_id=winner.suwayomi_chapter_id,
                )
            except (TypeError, ValueError):
                pass
        return {"rec": merged.to_dict(), "created_at": time.time()}

    def enqueue_suwayomi_writeback(self, rel_path: str, rec: ReadingProgress) -> None:
        with self._lock:
            entry = self._compute_joined_writeback_locked(rel_path, rec)
            self._store.upsert_writeback(rel_path, entry)
            self.pending_suwayomi_writebacks[rel_path] = entry

    def clear_suwayomi_writeback(
        self,
        rel_path: str,
        *,
        expected_updated_at: float | None = None,
        expected_page: int | None = None,
        expected_chapter_index: int | None = None,
    ) -> bool:
        """Product-order Compare-and-Clear (`wb.ts <= exp_ts AND wb.pos <= exp_pos`, matching MangaSync.tla)."""
        with self._lock:
            existing = self.pending_suwayomi_writebacks.get(rel_path)
            if existing is None:
                return False
            if expected_updated_at is not None or expected_page is not None or expected_chapter_index is not None:
                raw_cur = existing.get("rec") if isinstance(existing, dict) else None
                if isinstance(raw_cur, dict):
                    try:
                        cur = ReadingProgress.from_dict(raw_cur)
                        exp_ts = cur.updated_at if expected_updated_at is None else expected_updated_at
                        exp_pg = cur.page_in_volume if expected_page is None else expected_page
                        exp_ch = cur.chapter_index if expected_chapter_index is None else expected_chapter_index
                        if cur.updated_at > exp_ts or cur.page_in_volume > exp_pg or cur.chapter_index > exp_ch:
                            return False
                    except (TypeError, ValueError):
                        pass
            self._store.delete_writeback(rel_path)
            self.pending_suwayomi_writebacks.pop(rel_path, None)
            return True

    def list_pending_suwayomi_writebacks(self) -> list[tuple[str, ReadingProgress]]:
        with self._lock:
            out: list[tuple[str, ReadingProgress]] = []
            for rp, item in list(self.pending_suwayomi_writebacks.items()):
                raw_rec = item.get("rec") if isinstance(item, dict) else None
                if isinstance(raw_rec, dict):
                    with contextlib.suppress(TypeError, ValueError):
                        out.append((rp, ReadingProgress.from_dict(raw_rec)))
            return out

    def seed_suwayomi_progress(
        self,
        series: SeriesInfo,
        vol: VolumeInfo,
        *,
        page_in_volume: int,
    ) -> bool:
        """Pre-seed reading position from Suwayomi when a series has zero local CrossPoint progress."""
        with self._lock:
            prefix = f"{series.slug}/"
            if any(k.startswith(prefix) for k in self.reading_progress):
                return False
            if vol.page_count <= 0:
                return False
            page_idx = max(0, min(vol.page_count - 1, int(page_in_volume)))
            loc = locate_chapter_for_page(vol.chapters, page_idx)
            ch_idx = loc[0] if loc else 0
            ch_name = loc[1].name if loc else ""
            ch_label = loc[1].label if loc else ""
            ch_sid = loc[1].suwayomi_chapter_id if loc else None
            page_in_ch = max(0, page_idx - loc[1].start_page) if loc else page_idx
            rec_seed = ReadingProgress(
                rel_path=vol.rel_path, volume_signature=vol.signature, chapter_name=ch_name, chapter_label=ch_label,
                chapter_index=ch_idx, page_in_volume=page_idx, page_in_chapter=page_in_ch,
                total_pages=vol.page_count, updated_at=0.0, source_event="suwayomi.pull",
                ts_is_rtc=False, rtc_updated_at=0.0, suwayomi_chapter_id=ch_sid,
            )
            pend_seed: PendingProgressReset | None = None
            if page_idx > 0:
                pend_seed = PendingProgressReset(
                    rel_path=vol.rel_path, volume_signature=vol.signature, target_page=page_idx,
                    target_chapter=ch_name, target_chapter_label=ch_label,
                    reason=f"Seeded from Suwayomi reading progress ({ch_name or f'Ch {ch_label or ch_idx + 1}'})",
                    created_at=time.time(), is_new_volume=False,
                )
            self._store.seed_reading_progress(
                vol.rel_path, rec_seed.to_dict(), pend_seed.to_dict() if pend_seed is not None else None
            )
            self.reading_progress[vol.rel_path] = rec_seed
            if pend_seed is not None:
                self.pending_progress_resets[vol.rel_path] = pend_seed
            return True

    def effective_pending_reset(self, series: SeriesInfo, target_vol: VolumeInfo) -> PendingProgressReset | None:
        """Return active pending reset for `target_vol`, including carry-forward across append-only updates."""
        with self._lock:
            direct = self.get_pending_progress_reset(target_vol.rel_path, signature=target_vol.signature)
            if direct is not None:
                return direct
            old_pend = self.pending_progress_resets.get(target_vol.rel_path)
            if old_pend is None:
                return None
            synced_sig = self.synced_volumes.get(target_vol.rel_path)
            if old_pend.volume_signature and synced_sig and old_pend.volume_signature != synced_sig:
                return None
            remap = self.remap_for_volume(series, target_vol)
            if remap.action == "append_preserved":
                return PendingProgressReset(
                    rel_path=old_pend.rel_path,
                    volume_signature=target_vol.signature,
                    target_page=old_pend.target_page,
                    target_chapter=old_pend.target_chapter,
                    target_chapter_label=old_pend.target_chapter_label,
                    reason=old_pend.reason,
                    created_at=old_pend.created_at,
                    is_new_volume=old_pend.is_new_volume,
                )
            return None

    def build_sidecar_payload(
        self,
        series: SeriesInfo,
        vol: VolumeInfo,
        subdir: str = "Manga",
        *,
        snapshot_override: VolumeSnapshot | None = None,
    ) -> dict[str, Any]:
        """Build CrossPoint `<book>.meta.json` sidecar for a volume."""
        with self._lock:
            eff_sig = snapshot_override.signature if snapshot_override is not None else vol.signature
            eff_pages = snapshot_override.page_count if snapshot_override is not None else vol.page_count
            payload: dict[str, Any] = {
                "manga_sync_id": vol.rel_path,
                "series": series.title,
                "volume": f"Vol {vol.vol_num:02d}",
                "signature": eff_sig,
                "page_count": str(eff_pages),
            }
            target_vol = vol.with_snapshot(snapshot_override) if snapshot_override is not None else vol

            pending = self.effective_pending_reset(series, target_vol)
            if pending is not None:
                if not (pending.is_new_volume and pending.target_page == 0):
                    payload["progress_dest"] = crosspoint_progress_path(vol.rel_path, subdir=subdir)
                    payload["target_page"] = str(pending.target_page)
                    payload["target_page_1"] = str(pending.target_page + 1)
                    payload["target_chapter"] = pending.target_chapter or f"Ch {pending.target_chapter_label or 1}"
                return payload

            remap = self.remap_for_volume(series, target_vol)
            if remap.needs_reset and remap.target_rel_path == vol.rel_path and remap.target_page is not None:
                is_new = vol.rel_path not in self.synced_volumes
                if not (is_new and remap.target_page == 0):
                    payload["progress_dest"] = crosspoint_progress_path(vol.rel_path, subdir=subdir)
                    payload["target_page"] = str(remap.target_page)
                    payload["target_page_1"] = str(remap.target_page + 1)
                    payload["target_chapter"] = remap.target_chapter or f"Ch {remap.target_chapter_label or 1}"
            return payload

    def all_pending_progress_resets(self, subdir: str = "Manga") -> list[dict[str, Any]]:
        """List all downloaded volumes currently awaiting a chapter-start `progress.bin` revert."""
        with self._lock:
            out: list[dict[str, Any]] = []
            for series in sorted(self.series_map.values(), key=lambda s: s.title.lower()):
                for vol in series.volumes:
                    if self.synced_volumes.get(vol.rel_path) != vol.signature:
                        continue
                    pending = self.get_pending_progress_reset(vol.rel_path, signature=vol.signature)
                    if pending is None or (pending.is_new_volume and pending.target_page == 0):
                        continue
                    out.append({
                        "rel_path": vol.rel_path, "signature": vol.signature,
                        "dest": crosspoint_progress_path(vol.rel_path, subdir=subdir),
                        "target_page": pending.target_page, "target_chapter": pending.target_chapter,
                        "reason": pending.reason,
                    })
            return out
