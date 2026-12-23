"""CrossPoint XTC chapter-progress tracking, volume-change remapping, and progress.bin codec.

Matches CrossPoint Reader firmware (`lib/Xtc/Xtc.h`, `src/activities/reader/XtcReaderActivity.cpp`):
- Cache path: `/.crosspoint/xtc_<std::hash<std::string>(filepath)>` (32-bit GCC libstdc++ MurmurHash2 on ESP32-C3)
- Progress file: `<cachePath>/progress.bin`, a 4-byte little-endian unsigned 32-bit 0-indexed page number.

Volume-change invariant:
- Unchanged signature -> no reset (keep exact page).
- Append-only volume growth where every chapter through the active chapter has identical
  `(start_page, end_page)` -> no reset (keep exact page, preserve offline page turns).
- Any layout/encoder/chapter change shifting the active chapter (or pages preceding it) ->
  revert cleanly to the FIRST PAGE (`start_page`) of the active chapter in the new volume.
"""

from __future__ import annotations

import math
import re
import struct
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# GCC libstdc++ 32-bit _Hash_bytes seed (size_t == 4, little-endian, ESP32-C3 / RISC-V / Xtensa)
_LIBSTDCXX_MURMUR2_SEED = 0xC70F6907
_LIBSTDCXX_MURMUR2_M = 0x5BD1E995


def _norm_chapter_key(text: str) -> str:
    """Unicode-preserving canonical chapter key (handles CJK, 'Ch. 3' == 'Chapter 03', and decimal '1.5' != '15')."""
    s = unicodedata.normalize("NFKC", text).casefold().strip()
    if not s:
        return ""
    s = re.sub(r"\b(?:chapter|chap|ch)\.?\s*0*(\d+)", r"ch\1", s)
    s = re.sub(r"(?<!\.)\b0+(\d+)", r"\1", s)
    # Preserve decimal dots flanked on both sides by digits so 'Chapter 1.5' never collides with 'Chapter 15'
    return re.sub(r"(?:[^\w.]+|(?<!\d)\.|(?<=\d)\.(?!\d))", "", s).replace("_", "")


def libstdcxx_hash_bytes_32(data: bytes, seed: int = _LIBSTDCXX_MURMUR2_SEED) -> int:
    """Exact 32-bit GCC libstdc++ `std::hash<std::string>` (MurmurHash2, little-endian)."""
    mask = 0xFFFFFFFF
    length = len(data)
    h = (seed ^ length) & mask
    nblocks = length // 4
    for i in range(nblocks):
        k = struct.unpack_from("<I", data, i * 4)[0]
        k = (k * _LIBSTDCXX_MURMUR2_M) & mask
        k ^= k >> 24
        k = (k * _LIBSTDCXX_MURMUR2_M) & mask
        h = (h * _LIBSTDCXX_MURMUR2_M) & mask
        h ^= k
    rem = length & 3
    off = nblocks * 4
    if rem == 3:
        h ^= data[off + 2] << 16
    if rem >= 2:
        h ^= data[off + 1] << 8
    if rem >= 1:
        h ^= data[off]
        h = (h * _LIBSTDCXX_MURMUR2_M) & mask
    h ^= h >> 13
    h = (h * _LIBSTDCXX_MURMUR2_M) & mask
    h ^= h >> 15
    return h


def crosspoint_book_path(rel_path: str, subdir: str = "Manga") -> str:
    """Canonical SD card path for a downloaded volume (e.g. '/Manga/Series/Vol 01.xtc')."""
    clean_sub = subdir.strip("/")
    clean_rel = rel_path.lstrip("/")
    return f"/{clean_sub}/{clean_rel}" if clean_sub else f"/{clean_rel}"


def crosspoint_progress_path(rel_path: str, subdir: str = "Manga") -> str:
    """Compute CrossPoint's exact `<cachePath>/progress.bin` path on SD for a volume."""
    book_path = crosspoint_book_path(rel_path, subdir=subdir)
    h32 = libstdcxx_hash_bytes_32(book_path.encode("utf-8"))
    return f"/.crosspoint/xtc_{h32}/progress.bin"


def rel_path_from_book_path(book_path: str, subdir: str = "Manga") -> str | None:
    """Extract normalized `<slug>/<Vol XX.xtc>` from a CrossPoint SD path like `/Manga/<slug>/<file>`."""
    raw = book_path.strip()
    if not raw or "\x00" in raw or "\\" in raw or ".." in raw or any(ord(ch) < 32 for ch in raw):
        return None
    norm = "/" + raw.lstrip("/")
    prefix = f"/{subdir.strip('/')}/" if subdir.strip("/") else "/"
    if not norm.startswith(prefix):
        return None
    rel = norm[len(prefix) :].lstrip("/")
    parts = [p for p in rel.split("/") if p]
    if len(parts) != 2 or any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    return f"{parts[0]}/{parts[1]}"


def encode_progress_bin(page_index: int) -> bytes:
    """Encode a 0-indexed page number into CrossPoint's 4-byte little-endian `progress.bin`."""
    idx = max(0, min(0xFFFFFFFF, int(page_index)))
    return struct.pack("<I", idx)


def decode_progress_bin(data: bytes) -> int:
    """Decode CrossPoint's 4-byte little-endian `progress.bin` into a 0-indexed page number."""
    if len(data) != 4:
        raise ValueError(f"Expected 4 bytes for progress.bin, got {len(data)}")
    return int(struct.unpack("<I", data)[0])


@dataclass(frozen=True)
class ChapterSpan:
    """0-indexed inclusive page span `[start_page, end_page]` of one chapter inside a volume."""

    name: str
    label: str
    start_page: int
    end_page: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "start_page": self.start_page,
            "end_page": self.end_page,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChapterSpan:
        return cls(
            name=str(data.get("name", "")),
            label=str(data.get("label", "")),
            start_page=max(0, int(data.get("start_page", 0))),
            end_page=max(0, int(data.get("end_page", 0))),
        )


@dataclass(frozen=True)
class VolumeSnapshot:
    """Snapshot of a volume's exact chapter layout as currently synced onto the device."""

    signature: str
    page_count: int
    chapters: tuple[ChapterSpan, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature": self.signature,
            "page_count": self.page_count,
            "chapters": [c.to_dict() for c in self.chapters],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VolumeSnapshot:
        chaps = tuple(ChapterSpan.from_dict(c) for c in data.get("chapters", []) if isinstance(c, dict))
        return cls(
            signature=str(data.get("signature", "")),
            page_count=max(0, int(data.get("page_count", 0))),
            chapters=chaps,
        )


@dataclass(frozen=True)
class ReadingProgress:
    """Last known chapter-level reading position for a volume on device."""

    rel_path: str
    volume_signature: str
    chapter_name: str
    chapter_label: str
    chapter_index: int
    page_in_volume: int
    page_in_chapter: int
    total_pages: int
    updated_at: float
    source_event: str = "reader.exit"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "volume_signature": self.volume_signature,
            "chapter_name": self.chapter_name,
            "chapter_label": self.chapter_label,
            "chapter_index": self.chapter_index,
            "page_in_volume": self.page_in_volume,
            "page_in_chapter": self.page_in_chapter,
            "total_pages": self.total_pages,
            "updated_at": self.updated_at,
            "source_event": self.source_event,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReadingProgress:
        return cls(
            rel_path=str(data.get("rel_path", "")),
            volume_signature=str(data.get("volume_signature", "")),
            chapter_name=str(data.get("chapter_name", "")),
            chapter_label=str(data.get("chapter_label", "")),
            chapter_index=max(0, int(data.get("chapter_index", 0))),
            page_in_volume=max(0, int(data.get("page_in_volume", 0))),
            page_in_chapter=max(0, int(data.get("page_in_chapter", 0))),
            total_pages=max(0, int(data.get("total_pages", 0))),
            updated_at=float(data.get("updated_at", 0.0)),
            source_event=str(data.get("source_event", "reader.exit")),
        )


@dataclass(frozen=True)
class PendingProgressReset:
    """Persisted pending `progress.bin` chapter-start reset awaiting delivery to the device."""

    rel_path: str
    volume_signature: str
    target_page: int
    target_chapter: str = ""
    target_chapter_label: str = ""
    reason: str = ""
    created_at: float = 0.0
    is_new_volume: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "volume_signature": self.volume_signature,
            "target_page": self.target_page,
            "target_chapter": self.target_chapter,
            "target_chapter_label": self.target_chapter_label,
            "reason": self.reason,
            "created_at": self.created_at,
            "is_new_volume": self.is_new_volume,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingProgressReset:
        created = float(data.get("created_at", 0.0))
        return cls(
            rel_path=str(data.get("rel_path", "")),
            volume_signature=str(data.get("volume_signature", "")),
            target_page=max(0, int(data.get("target_page", 0))),
            target_chapter=str(data.get("target_chapter", "")),
            target_chapter_label=str(data.get("target_chapter_label", "")),
            reason=str(data.get("reason", "")),
            created_at=created if math.isfinite(created) else 0.0,
            is_new_volume=bool(data.get("is_new_volume", False)),
        )


@dataclass(frozen=True)
class ProgressRemapResult:
    """Result of evaluating how a volume change affects the reader's chapter progress."""

    action: str  # "no_progress" | "unchanged" | "append_preserved" | "revert_chapter_start"
    needs_reset: bool
    target_page: int | None = None
    target_chapter: str = ""
    target_chapter_label: str = ""
    target_rel_path: str = ""
    reason: str = ""


def page_index_from_percent(percent: float, page_count: int) -> int:
    """Invert CrossPoint's `Xtc::calculateProgress`: `pct = ((page + 1) * 100) // page_count`."""
    if page_count <= 1:
        return 0
    raw = float(percent)
    if not math.isfinite(raw):
        return 0
    pct = max(0.0, min(100.0, raw))
    if pct <= 0.0:
        return 0
    if pct >= 100.0:
        return page_count - 1
    # Pick the lowest 0-indexed page whose floor-percentage matches `int(pct)` (safe lower bound in chapter)
    est = int((pct * page_count) / 100.0)
    est = max(0, min(page_count - 1, est))
    # Refine against exact integer formula ((p + 1) * 100) // page_count
    target_i = int(pct)
    while est > 0 and (((est) * 100) // page_count) >= target_i:
        est -= 1
    while est + 1 < page_count and (((est + 1) * 100) // page_count) < target_i:
        est += 1
    return est


def page_index_from_bp(progress_bp: int, page_count: int) -> int:
    """Convert CrossPoint `reader.session` basis points (`0..10000`) to 0-indexed page.

    CrossPoint 2.1.0 `XtcReaderActivity` reports floored whole-percent basis points
    `(((page + 1) * 100) // page_count) * 100`, while high-res readers report `0..10000`.
    """
    if page_count <= 1:
        return 0
    bp = max(0, min(10000, int(progress_bp)))
    if bp == 0:
        return 0
    if bp >= 10000:
        return page_count - 1
    if bp % 100 == 0:
        return page_index_from_percent(bp / 100.0, page_count)
    est = int(round((bp * page_count) / 10000.0)) - 1
    return max(0, min(page_count - 1, est))


def locate_chapter_for_page(chapters: tuple[ChapterSpan, ...] | list[ChapterSpan], page_index: int) -> tuple[int, ChapterSpan] | None:
    """Find the `(index, ChapterSpan)` containing 0-indexed `page_index`."""
    if not chapters:
        return None
    p = max(0, int(page_index))
    for idx, ch in enumerate(chapters):
        if ch.start_page <= p <= ch.end_page:
            return idx, ch
    if p < chapters[0].start_page:
        return 0, chapters[0]
    return len(chapters) - 1, chapters[-1]


def _chapters_match(a: ChapterSpan, b: ChapterSpan) -> bool:
    an, bn = _norm_chapter_key(a.name), _norm_chapter_key(b.name)
    if an and bn:
        return an == bn
    if a.name.strip() and b.name.strip():
        return a.name.strip().casefold() == b.name.strip().casefold()
    al, bl = _norm_chapter_key(a.label), _norm_chapter_key(b.label)
    return bool(al and bl and al == bl)


def _find_matching_chapter(
    chapters: tuple[ChapterSpan, ...] | list[ChapterSpan],
    target_name: str,
    target_label: str,
) -> tuple[int, ChapterSpan] | None:
    norm_name = _norm_chapter_key(target_name)
    norm_label = _norm_chapter_key(target_label)
    if norm_name:
        for idx, ch in enumerate(chapters):
            if _norm_chapter_key(ch.name) == norm_name:
                return idx, ch
    elif target_name.strip():
        tn = target_name.strip().casefold()
        for idx, ch in enumerate(chapters):
            if ch.name.strip().casefold() == tn:
                return idx, ch
    if norm_label and not target_name.strip():
        for idx, ch in enumerate(chapters):
            if _norm_chapter_key(ch.label) == norm_label:
                return idx, ch
    if norm_label:
        # Secondary match by label ONLY when target chapter had no matching name anywhere AND the candidate has no conflicting name
        for idx, ch in enumerate(chapters):
            if _norm_chapter_key(ch.label) == norm_label and (not ch.name.strip() or not target_name.strip()):
                return idx, ch
    return None


def is_prefix_append_compatible(
    old_chapters: tuple[ChapterSpan, ...] | list[ChapterSpan],
    new_chapters: tuple[ChapterSpan, ...] | list[ChapterSpan],
    active_chapter_index: int,
) -> bool:
    """Return True ONLY when every chapter `0..active_chapter_index` has identical identity & page offsets."""
    if not old_chapters or not new_chapters:
        return False
    if active_chapter_index < 0 or active_chapter_index >= len(old_chapters) or active_chapter_index >= len(new_chapters):
        return False
    for idx in range(active_chapter_index + 1):
        oc = old_chapters[idx]
        nc = new_chapters[idx]
        if not _chapters_match(oc, nc):
            return False
        if oc.start_page != nc.start_page or oc.end_page != nc.end_page:
            return False
    return True


def resolve_volume_change_progress(
    progress: ReadingProgress | None,
    old_snapshot: VolumeSnapshot | None,
    new_rel_path: str,
    new_signature: str,
    new_chapters: tuple[ChapterSpan, ...] | list[ChapterSpan],
    new_page_count: int,
    *,
    fallback_series_volumes: list[tuple[str, tuple[ChapterSpan, ...] | list[ChapterSpan]]] | None = None,
) -> ProgressRemapResult:
    """Decide whether a volume update preserves exact page or reverts to the active chapter's first page.

    Rules:
    1. No recorded reading progress -> `no_progress` (`needs_reset=False`).
    2. Same volume signature -> `unchanged` (`needs_reset=False`).
    3. Append-only growth where chapters `0..active_idx` have identical `(start_page, end_page)` ->
       `append_preserved` (`needs_reset=False`).
    4. Any volume layout/encoder/chapter change affecting the active chapter or prefix pages ->
       `revert_chapter_start` (`needs_reset=True`, `target_page = active_chapter.start_page`).
    """
    if progress is None:
        return ProgressRemapResult(action="no_progress", needs_reset=False, reason="No recorded reading progress")

    if progress.volume_signature and progress.volume_signature == new_signature:
        return ProgressRemapResult(
            action="unchanged",
            needs_reset=False,
            target_page=progress.page_in_volume,
            target_chapter=progress.chapter_name,
            target_chapter_label=progress.chapter_label,
            target_rel_path=new_rel_path,
            reason="Volume signature unchanged",
        )

    old_chaps = (
        old_snapshot.chapters
        if old_snapshot is not None
        and (not progress.volume_signature or old_snapshot.signature == progress.volume_signature)
        else ()
    )
    if old_chaps and is_prefix_append_compatible(old_chaps, new_chapters, progress.chapter_index):
        return ProgressRemapResult(
            action="append_preserved",
            needs_reset=False,
            target_page=progress.page_in_volume,
            target_chapter=progress.chapter_name,
            target_chapter_label=progress.chapter_label,
            target_rel_path=new_rel_path,
            reason="Prefix chapters byte/page offsets unchanged (append-only growth)",
        )

    # Volume changed! Revert to the FIRST PAGE (`start_page`) of the reader's active chapter!
    matched = _find_matching_chapter(new_chapters, progress.chapter_name, progress.chapter_label)
    if matched is not None:
        _, ch = matched
        target_p = max(0, min(max(0, new_page_count - 1), ch.start_page))
        return ProgressRemapResult(
            action="revert_chapter_start",
            needs_reset=True,
            target_page=target_p,
            target_chapter=ch.name,
            target_chapter_label=ch.label,
            target_rel_path=new_rel_path,
            reason=f"Volume changed; reverting to first page of {ch.name} (p.{target_p + 1})",
        )

    # Check if re-chunking moved the active chapter to a sibling volume in the same series
    if fallback_series_volumes:
        for sib_rel, sib_chaps in fallback_series_volumes:
            if sib_rel == new_rel_path:
                continue
            sib_match = _find_matching_chapter(sib_chaps, progress.chapter_name, progress.chapter_label)
            if sib_match is not None:
                _, ch = sib_match
                return ProgressRemapResult(
                    action="revert_chapter_start",
                    needs_reset=True,
                    target_page=max(0, ch.start_page),
                    target_chapter=ch.name,
                    target_chapter_label=ch.label,
                    target_rel_path=sib_rel,
                    reason=f"Chapter moved to {sib_rel}; reverting to first page of {ch.name} (p.{ch.start_page + 1})",
                )

    # Active chapter removed or renamed beyond match -> clamp to nearest surviving chapter's start_page (or 0)
    if new_chapters:
        clamped_idx = max(0, min(len(new_chapters) - 1, progress.chapter_index))
        ch = new_chapters[clamped_idx]
        target_p = max(0, min(max(0, new_page_count - 1), ch.start_page))
        return ProgressRemapResult(
            action="revert_chapter_start",
            needs_reset=True,
            target_page=target_p,
            target_chapter=ch.name,
            target_chapter_label=ch.label,
            target_rel_path=new_rel_path,
            reason=f"Active chapter unavailable; reverting to start of {ch.name} (p.{target_p + 1})",
        )

    return ProgressRemapResult(
        action="revert_chapter_start",
        needs_reset=True,
        target_page=0,
        target_chapter=progress.chapter_name,
        target_chapter_label=progress.chapter_label,
        target_rel_path=new_rel_path,
        reason="Volume changed without chapter index; reverting to page 1",
    )
