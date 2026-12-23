"""Persistent on-device sync tracking, atomic storage, and chapter-progress state."""

from __future__ import annotations

import contextlib
import json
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
    page_index_from_bp,
    page_index_from_percent,
    rel_path_from_book_path,
    resolve_volume_change_progress,
)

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
    """FAT32-safe clean folder name for SD card storage (/Manga/<Series>/), never containing '..'."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:max_len].strip(" .")
    return cleaned or "Untitled"


def norm_key(text: str) -> str:
    """Unicode-preserving alphanumeric normalization (keeps CJK/Kana/Latin and decimal '1.5' vs '15' distinct)."""
    s = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"(?:[^\w.]+|(?<!\d)\.|(?<=\d)\.(?!\d))", "", s).replace("_", "")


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
        self.state_path = state_path
        self._lock = threading.RLock()
        self.tracked_series: set[str] = set()
        self.untracked_overrides: set[str] = set()
        self.synced_volumes: dict[str, str] = {}
        self.synced_volume_snapshots: dict[str, VolumeSnapshot] = {}
        self.reading_progress: dict[str, ReadingProgress] = {}
        self.pending_progress_resets: dict[str, PendingProgressReset] = {}
        self._seen_event_ids: list[str] = []
        self.series_map: dict[str, SeriesInfo] = {}
        self.last_sync_at: float = 0.0
        self.last_error: str = ""
        self.syncing: bool = False
        self.load()

    def load(self) -> None:
        with self._lock:
            if not self.state_path.exists():
                return
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("state.json root must be a JSON object")
                self.tracked_series = {str(x) for x in data.get("tracked_series", []) if isinstance(x, str)}
                self.untracked_overrides = {
                    str(x) for x in data.get("untracked_overrides", []) if isinstance(x, str)
                }
                raw_sv = data.get("synced_volumes", {})
                self.synced_volumes = (
                    {str(k): str(v) for k, v in raw_sv.items()} if isinstance(raw_sv, dict) else {}
                )
                raw_snaps = data.get("synced_volume_snapshots", {})
                self.synced_volume_snapshots = {}
                if isinstance(raw_snaps, dict):
                    for k, v in raw_snaps.items():
                        if isinstance(v, dict):
                            self.synced_volume_snapshots[str(k)] = VolumeSnapshot.from_dict(v)
                raw_prog = data.get("reading_progress", {})
                self.reading_progress = {}
                if isinstance(raw_prog, dict):
                    for k, v in raw_prog.items():
                        if isinstance(v, dict):
                            rec = ReadingProgress.from_dict(v)
                            if math.isfinite(rec.updated_at):
                                self.reading_progress[str(k)] = rec
                raw_resets = data.get("pending_progress_resets", {})
                self.pending_progress_resets = {}
                if isinstance(raw_resets, dict):
                    for k, v in raw_resets.items():
                        if isinstance(v, dict):
                            self.pending_progress_resets[str(k)] = PendingProgressReset.from_dict(v)
                raw_events = data.get("seen_event_ids", [])
                self._seen_event_ids = (
                    [str(x)[:MAX_EVENT_ID_LEN] for x in raw_events[-MAX_SEEN_EVENT_IDS:] if isinstance(x, str)]
                    if isinstance(raw_events, list)
                    else []
                )
            except Exception as exc:
                log.warning("Could not load corrupt %s (%s); quarantining and resetting state", self.state_path, exc)
                with contextlib.suppress(OSError):
                    backup = self.state_path.with_suffix(f".corrupt.{int(time.time())}")
                    os.replace(self.state_path, backup)
                self.tracked_series = set()
                self.untracked_overrides = set()
                self.synced_volumes = {}
                self.synced_volume_snapshots = {}
                self.reading_progress = {}
                self.pending_progress_resets = {}
                self._seen_event_ids = []

    def save(self) -> None:
        with self._lock:
            payload = {
                "tracked_series": sorted(self.tracked_series),
                "untracked_overrides": sorted(self.untracked_overrides),
                "synced_volumes": self.synced_volumes,
                "synced_volume_snapshots": {k: v.to_dict() for k, v in self.synced_volume_snapshots.items()},
                "reading_progress": {k: v.to_dict() for k, v in self.reading_progress.items()},
                "pending_progress_resets": {k: v.to_dict() for k, v in self.pending_progress_resets.items()},
                "seen_event_ids": self._seen_event_ids[-MAX_SEEN_EVENT_IDS:],
            }
            atomic_write_text(self.state_path, json.dumps(payload, indent=2, allow_nan=False))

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
        if len(parts) != 2:
            return None, None
        series = self.series_map.get(parts[0])
        if not series:
            return None, None
        for vol in series.volumes:
            if vol.filename == parts[1]:
                return series, vol
        return series, None

    def mark_downloaded(
        self,
        rel_path: str,
        signature: str | None = None,
        snapshot: VolumeSnapshot | None = None,
    ) -> None:
        with self._lock:
            parts = rel_path.split("/", 1)
            if len(parts) != 2:
                return
            slug, fname = parts
            series = self.series_map.get(slug)
            if not series:
                return
            self.tracked_series.add(slug)
            self.untracked_overrides.discard(slug)
            was_already_synced = rel_path in self.synced_volumes
            matched_vol: VolumeInfo | None = None
            for vol in series.volumes:
                if vol.filename == fname:
                    matched_vol = vol
                    break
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
                # Evaluate layout-change remapping BEFORE updating `synced_volume_snapshots`!
                # Persist an explicit `PendingProgressReset` so the immediately following `.meta.json`
                # sidecar (`files[1]` in CrossPoint `downloadBundle`), `/progress-bin`, and `/progress-sync`
                # ALL see the chapter-start reset until the device actually fetches/applies it!
                if matched_vol is not None and matched_vol.signature == eff_snap.signature:
                    own_prog = self.reading_progress.get(rel_path)
                    remap = self.remap_for_volume(series, matched_vol)
                    if remap.needs_reset and remap.target_rel_path == rel_path and remap.target_page is not None:
                        self._apply_self_volume_reset(
                            series, slug, rel_path, own_prog, eff_snap, remap, was_already_synced
                        )
                    elif remap.needs_reset and remap.target_rel_path and remap.target_rel_path != rel_path:
                        self._apply_sibling_volume_migration(series, rel_path, own_prog, remap)
                    elif remap.action == "append_preserved" and rel_path in self.reading_progress:
                        prev_p = self.reading_progress[rel_path]
                        self.reading_progress[rel_path] = ReadingProgress(
                            rel_path=rel_path,
                            volume_signature=eff_snap.signature,
                            chapter_name=prev_p.chapter_name,
                            chapter_label=prev_p.chapter_label,
                            chapter_index=prev_p.chapter_index,
                            page_in_volume=prev_p.page_in_volume,
                            page_in_chapter=prev_p.page_in_chapter,
                            total_pages=eff_snap.page_count,
                            updated_at=prev_p.updated_at,
                            source_event=prev_p.source_event,
                        )
                        self.pending_progress_resets.pop(rel_path, None)
                    self._purge_removed_series_volumes(series, slug)
                self.synced_volume_snapshots[rel_path] = eff_snap

            self.save()
            log.info("Marked synced on device: %s", rel_path)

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
        self,
        series: SeriesInfo,
        slug: str,
        rel_path: str,
        own_prog: ReadingProgress | None,
        eff_snap: VolumeSnapshot,
        remap: ProgressRemapResult,
        was_already_synced: bool,
    ) -> None:
        """Apply a chapter-start reset targeting `rel_path`, preserving winning source timestamp."""
        assert remap.target_page is not None
        source_ts = own_prog.updated_at if own_prog is not None else 0.0
        prefix = f"{slug}/"
        for other_rel in [k for k in self.reading_progress if k.startswith(prefix) and k != rel_path]:
            other_prog = self.reading_progress[other_rel]
            other_snap = self.synced_volume_snapshots.get(other_rel)
            other_live = next((v for v in series.volumes if v.rel_path == other_rel), None)
            o_remap = resolve_volume_change_progress(
                other_prog,
                other_snap,
                other_rel,
                other_live.signature if other_live else "",
                other_live.chapters if other_live else (),
                other_live.page_count if other_live else 0,
                fallback_series_volumes=self._eligible_migration_targets(series, other_rel),
            )
            if o_remap.needs_reset and o_remap.target_rel_path == rel_path:
                if other_prog.updated_at > source_ts:
                    source_ts = other_prog.updated_at
                del self.reading_progress[other_rel]
                self.pending_progress_resets.pop(other_rel, None)
                if other_live is None:
                    self.synced_volumes.pop(other_rel, None)
                    self.synced_volume_snapshots.pop(other_rel, None)

        loc = locate_chapter_for_page(eff_snap.chapters, remap.target_page)
        ch_idx = loc[0] if loc else 0
        ch_name = loc[1].name if loc else remap.target_chapter
        ch_label = loc[1].label if loc else remap.target_chapter_label
        self.reading_progress[rel_path] = ReadingProgress(
            rel_path=rel_path,
            volume_signature=eff_snap.signature,
            chapter_name=ch_name,
            chapter_label=ch_label,
            chapter_index=ch_idx,
            page_in_volume=remap.target_page,
            page_in_chapter=0,
            total_pages=eff_snap.page_count,
            updated_at=source_ts,
            source_event="volume_change_revert",
        )
        is_new_vol = not was_already_synced
        if is_new_vol and remap.target_page == 0:
            self.pending_progress_resets.pop(rel_path, None)
        else:
            self.pending_progress_resets[rel_path] = PendingProgressReset(
                rel_path=rel_path,
                volume_signature=eff_snap.signature,
                target_page=remap.target_page,
                target_chapter=ch_name,
                target_chapter_label=ch_label,
                reason=remap.reason,
                created_at=time.time(),
                is_new_volume=is_new_vol,
            )

    def _apply_sibling_volume_migration(
        self,
        series: SeriesInfo,
        rel_path: str,
        own_prog: ReadingProgress | None,
        remap: ProgressRemapResult,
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
                s_idx = sib_loc[0] if sib_loc else 0
                s_name = sib_loc[1].name if sib_loc else remap.target_chapter
                s_label = sib_loc[1].label if sib_loc else remap.target_chapter_label
                is_new_sib = target_rel not in self.synced_volumes
                if is_new_sib and remap.target_page == 0:
                    self.pending_progress_resets.pop(target_rel, None)
                else:
                    existing_pend = self.pending_progress_resets.get(target_rel)
                    if (
                        existing_pend is None
                        or existing_pend.volume_signature != sib_vol.signature
                        or existing_pend.target_page != remap.target_page
                    ):
                        self.pending_progress_resets[target_rel] = PendingProgressReset(
                            rel_path=target_rel,
                            volume_signature=sib_vol.signature,
                            target_page=remap.target_page,
                            target_chapter=s_name,
                            target_chapter_label=s_label,
                            reason=remap.reason,
                            created_at=time.time(),
                            is_new_volume=is_new_sib,
                        )
                self.reading_progress[target_rel] = ReadingProgress(
                    rel_path=target_rel,
                    volume_signature=sib_vol.signature,
                    chapter_name=s_name,
                    chapter_label=s_label,
                    chapter_index=s_idx,
                    page_in_volume=remap.target_page,
                    page_in_chapter=0,
                    total_pages=sib_vol.page_count,
                    updated_at=own_ts,
                    source_event="volume_change_revert",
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
                    dead_prog,
                    self.synced_volume_snapshots.get(dead_rel),
                    dead_rel,
                    "",
                    (),
                    0,
                    fallback_series_volumes=self._eligible_migration_targets(series, dead_rel),
                )
                target_vol = live_by_rel.get(res.target_rel_path) if res.needs_reset else None
                if target_vol is not None and self.synced_volumes.get(target_vol.rel_path) != target_vol.signature:
                    # Target volume hasn't downloaded yet — keep removed progress until it absorbs it!
                    continue
            self.reading_progress.pop(dead_rel, None)
            self.pending_progress_resets.pop(dead_rel, None)
            self.synced_volumes.pop(dead_rel, None)
            self.synced_volume_snapshots.pop(dead_rel, None)

    def get_pending_progress_reset(self, rel_path: str, signature: str | None = None) -> PendingProgressReset | None:
        with self._lock:
            pending = self.pending_progress_resets.get(rel_path)
            if pending is None:
                return None
            if signature is not None and pending.volume_signature and pending.volume_signature != signature:
                return None
            return pending

    def ack_progress_reset(self, rel_path: str, signature: str | None = None) -> bool:
        """Clear a delivered `PendingProgressReset` once the device fetched `/progress-bin` or acked via `plugin.js`."""
        with self._lock:
            pending = self.pending_progress_resets.get(rel_path)
            if pending is None:
                return False
            if signature is not None and pending.volume_signature and pending.volume_signature != signature:
                return False
            del self.pending_progress_resets[rel_path]
            self.save()
            return True

    def pending_volumes_for_series(self, series: SeriesInfo) -> list[VolumeInfo]:
        with self._lock:
            return [v for v in series.volumes if self.synced_volumes.get(v.rel_path) != v.signature]

    def set_tracked(self, slug: str, tracked: bool) -> None:
        with self._lock:
            if tracked:
                self.tracked_series.add(slug)
                self.untracked_overrides.discard(slug)
            else:
                self.tracked_series.discard(slug)
                self.untracked_overrides.add(slug)
                for key in [k for k in self.synced_volumes if k.startswith(f"{slug}/")]:
                    del self.synced_volumes[key]
                for key in [k for k in self.synced_volume_snapshots if k.startswith(f"{slug}/")]:
                    del self.synced_volume_snapshots[key]
                for key in [k for k in self.pending_progress_resets if k.startswith(f"{slug}/")]:
                    del self.pending_progress_resets[key]
            self.save()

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
    ) -> tuple[ReadingProgress | None, bool]:
        """Record a CrossPoint device reading-progress event idempotently.

        Returns `(ReadingProgress | None, was_duplicate)`.
        """
        with self._lock:
            clean_event_id = event_id[:MAX_EVENT_ID_LEN] if event_id else ""
            clean_source = (source_event[:MAX_SOURCE_EVENT_LEN] or "reader.exit") if source_event else "reader.exit"
            safe_ts = event_ts if (math.isfinite(event_ts) and event_ts > 0.0) else 0.0

            if clean_event_id and clean_event_id in self._seen_event_ids:
                rel_dup = rel_path_from_book_path(book_path, subdir=subdir)
                return (self.reading_progress.get(rel_dup) if rel_dup else None), True

            rel_path = rel_path_from_book_path(book_path, subdir=subdir)
            if rel_path is None:
                return None, False

            prev = self.reading_progress.get(rel_path)
            if safe_ts > 0.0 and prev is not None and prev.updated_at > 0.0 and safe_ts < prev.updated_at:
                if clean_event_id:
                    self._remember_event_id(clean_event_id)
                    self.save()
                return prev, True

            # Resolve against the EXACT volume snapshot currently on device (falling back to live server volume)
            snap = self.synced_volume_snapshots.get(rel_path)
            _, live_vol = self._find_volume(rel_path)
            if snap is not None and snap.page_count > 0:
                sig = snap.signature
                page_count = snap.page_count
                chapters: tuple[ChapterSpan, ...] | list[ChapterSpan] = snap.chapters
            elif live_vol is not None and live_vol.page_count > 0:
                sig = live_vol.signature
                page_count = live_vol.page_count
                chapters = live_vol.chapters
            else:
                return None, False

            if page_index is not None:
                page_idx = max(0, min(page_count - 1, int(page_index)))
            elif progress_bp is not None:
                page_idx = page_index_from_bp(progress_bp, page_count)
            elif percent is not None:
                page_idx = page_index_from_percent(percent, page_count)
            else:
                return None, False

            loc = locate_chapter_for_page(chapters, page_idx)
            if loc is not None:
                ch_idx, ch_span = loc
                ch_name = ch_span.name
                ch_label = ch_span.label
                page_in_ch = max(0, page_idx - ch_span.start_page)
            else:
                ch_idx = 0
                ch_name = ""
                ch_label = ""
                page_in_ch = page_idx

            rec = ReadingProgress(
                rel_path=rel_path,
                volume_signature=sig,
                chapter_name=ch_name,
                chapter_label=ch_label,
                chapter_index=ch_idx,
                page_in_volume=page_idx,
                page_in_chapter=page_in_ch,
                total_pages=page_count,
                updated_at=safe_ts,
                source_event=clean_source,
            )
            self.reading_progress[rel_path] = rec
            # A genuine reading event from the device supersedes any earlier pending reset on this volume
            self.pending_progress_resets.pop(rel_path, None)
            if clean_event_id:
                self._remember_event_id(clean_event_id)
            self.save()
            log.info(
                "Recorded progress for %s: %s (page %d/%d via %s)",
                rel_path,
                ch_name or f"ch#{ch_idx + 1}",
                page_idx + 1,
                page_count,
                clean_source,
            )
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

            # If `vol` itself is already on its current signature, do not override its active progress
            if prog is not None and prog.volume_signature and prog.volume_signature == vol.signature:
                return resolve_volume_change_progress(
                    prog,
                    old_snap,
                    vol.rel_path,
                    vol.signature,
                    vol.chapters,
                    vol.page_count,
                    fallback_series_volumes=self._eligible_migration_targets(series, vol.rel_path),
                )

            # Check if ANY sibling volume (removed on merge OR still live on re-chunk!) carries strictly
            # newer active reading progress whose chapter migrated into `vol` — prefer it over stale `vol` progress!
            prefix = f"{series.slug}/"
            best_mig: tuple[float, ProgressRemapResult] | None = None
            for other_rel, other_prog in self.reading_progress.items():
                if not other_rel.startswith(prefix) or other_rel == vol.rel_path:
                    continue
                if prog is not None and other_prog.updated_at <= prog.updated_at:
                    continue
                other_live = live_by_rel.get(other_rel)
                other_snap = self.synced_volume_snapshots.get(other_rel)
                res = resolve_volume_change_progress(
                    other_prog,
                    other_snap,
                    other_rel,
                    other_live.signature if other_live else "",
                    other_live.chapters if other_live else (),
                    other_live.page_count if other_live else 0,
                    fallback_series_volumes=self._eligible_migration_targets(series, other_rel),
                )
                if res.needs_reset and res.target_rel_path == vol.rel_path:
                    if best_mig is None or other_prog.updated_at > best_mig[0]:
                        best_mig = (other_prog.updated_at, res)

            if best_mig is not None:
                return best_mig[1]

            if prog is not None:
                return resolve_volume_change_progress(
                    prog,
                    old_snap,
                    vol.rel_path,
                    vol.signature,
                    vol.chapters,
                    vol.page_count,
                    fallback_series_volumes=self._eligible_migration_targets(series, vol.rel_path),
                )
            return ProgressRemapResult(action="no_progress", needs_reset=False, reason="No recorded reading progress")

    def build_sidecar_payload(self, series: SeriesInfo, vol: VolumeInfo, subdir: str = "Manga") -> dict[str, Any]:
        """Build CrossPoint `<book>.meta.json` sidecar for a volume.

        Always includes `manga_sync_id` (for `require_meta` filtering on `reader.session`/`reader.exit`/`sleep.enter`).
        Includes `progress_dest` + `target_page` whenever a volume layout change requires reverting
        CrossPoint's `progress.bin` to the first page of the reader's active chapter — checking BOTH
        persisted `pending_progress_resets` (populated when `files[0]` `.xtc` finished streaming right
        before `files[1]` `.meta.json`!) AND live `remap_for_volume`.

        Skips `progress_dest` ONLY when a brand-new never-opened volume targets page 0 (CrossPoint opens
        new files at page 0 natively and its cache dir does not exist yet).
        """
        with self._lock:
            payload: dict[str, Any] = {
                "manga_sync_id": vol.rel_path,
                "series": series.title,
                "volume": f"Vol {vol.vol_num:02d}",
                "signature": vol.signature,
                "page_count": str(vol.page_count),
            }
            pending = self.get_pending_progress_reset(vol.rel_path, signature=vol.signature)
            if pending is not None:
                if not (pending.is_new_volume and pending.target_page == 0):
                    payload["progress_dest"] = crosspoint_progress_path(vol.rel_path, subdir=subdir)
                    payload["target_page"] = str(pending.target_page)
                    payload["target_page_1"] = str(pending.target_page + 1)
                    payload["target_chapter"] = pending.target_chapter or f"Ch {pending.target_chapter_label or 1}"
                return payload

            remap = self.remap_for_volume(series, vol)
            if remap.needs_reset and remap.target_rel_path == vol.rel_path and remap.target_page is not None:
                is_new = vol.rel_path not in self.synced_volumes
                if not (is_new and remap.target_page == 0):
                    payload["progress_dest"] = crosspoint_progress_path(vol.rel_path, subdir=subdir)
                    payload["target_page"] = str(remap.target_page)
                    payload["target_page_1"] = str(remap.target_page + 1)
                    payload["target_chapter"] = remap.target_chapter or f"Ch {remap.target_chapter_label or 1}"
            return payload

    def all_pending_progress_resets(self, subdir: str = "Manga") -> list[dict[str, Any]]:
        """List all downloaded volumes currently awaiting a chapter-start `progress.bin` revert.

        Strictly emits only persisted `pending_progress_resets` matching the current volume signature
        (populated when the rebuilt `.xtc` is downloaded) so `/progress-sync` never prematurely
        overwrites `progress.bin` on an older on-device volume and `/progress-ack` always clears them.
        """
        with self._lock:
            out: list[dict[str, Any]] = []
            for series in sorted(self.series_map.values(), key=lambda s: s.title.lower()):
                for vol in series.volumes:
                    if self.synced_volumes.get(vol.rel_path) != vol.signature:
                        continue
                    pending = self.get_pending_progress_reset(vol.rel_path, signature=vol.signature)
                    if pending is None:
                        continue
                    if pending.is_new_volume and pending.target_page == 0:
                        continue
                    out.append(
                        {
                            "rel_path": vol.rel_path,
                            "signature": vol.signature,
                            "dest": crosspoint_progress_path(vol.rel_path, subdir=subdir),
                            "target_page": pending.target_page,
                            "target_chapter": pending.target_chapter,
                            "reason": pending.reason,
                        }
                    )
            return out
