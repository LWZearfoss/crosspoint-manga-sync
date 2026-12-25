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
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

# GCC libstdc++ 32-bit _Hash_bytes seed (size_t == 4, little-endian, ESP32-C3 / RISC-V / Xtensa)
_LIBSTDCXX_MURMUR2_SEED = 0xC70F6907
_LIBSTDCXX_MURMUR2_M = 0x5BD1E995


_VULGAR_DIGITS: dict[str, str] = {
    "½": "5", "¼": "25", "¾": "75", "⅓": "33", "⅔": "67",
    "⅕": "2", "⅖": "4", "⅗": "6", "⅘": "8", "⅙": "17", "⅚": "83",
    "⅛": "125", "⅜": "375", "⅝": "625", "⅞": "875",
}
_VULGAR_AFTER_DIGIT_RE = re.compile(r"(?<=\d)\s*([¼½¾⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])")
_VULGAR_STANDALONE_RE = re.compile(r"([¼½¾⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])")
_NON_ALNUM_DEC_RE = re.compile(r"(?:[^\w.]+|(?<!\d)\.|(?<=\d)\.(?!\d))")
_CHAP_PREFIX_RE = re.compile(r"\b(?:chapter|chap|ch)\.?\s*0*(\d+)")
_LEADING_ZERO_RE = re.compile(r"(?<![.\d])0+(\d+)")
_NON_CHAP_KEY_RE = re.compile(r"(?:[^\w./]+|(?<!\d)\.|(?<=\d)\.(?!\d))")


def normalize_vulgar_fractions(text: str) -> str:
    """Convert vulgar fractions before NFKC so 'Ch. 1 ½'=='Ch. 1½'=='Ch. 1.5' and 'Extra ½'=='Extra 0.5'."""
    if text.isascii():
        return text
    s = _VULGAR_AFTER_DIGIT_RE.sub(lambda m: "." + _VULGAR_DIGITS[m.group(1)], text)
    return _VULGAR_STANDALONE_RE.sub(lambda m: "0." + _VULGAR_DIGITS[m.group(1)], s)


def norm_alnum_decimal_key(text: str) -> str:
    """Unicode-preserving alphanumeric normalization keeping decimal fractions ('1.5'/'1½' vs '15'/'112') distinct."""
    s = text.lower() if text.isascii() else unicodedata.normalize("NFKC", normalize_vulgar_fractions(text)).casefold()
    return _NON_ALNUM_DEC_RE.sub("", s).replace("_", "")


@lru_cache(maxsize=4096)
def _norm_chapter_key(text: str) -> str:
    """Unicode-preserving canonical chapter key (handles CJK '第01話'=='第1話', 'Chapter_01'=='Chapter 01', '1 ½'=='1.5')."""
    s = (text.lower() if text.isascii() else unicodedata.normalize("NFKC", normalize_vulgar_fractions(text)).casefold()).strip()
    if not s:
        return ""
    s = s.replace("_", " ").replace("\u2044", "/")
    s = _CHAP_PREFIX_RE.sub(r"ch\1", s)
    s = _LEADING_ZERO_RE.sub(r"\1", s)
    # Preserve decimal dots flanked on both sides by digits so 'Chapter 1.5' never collides with 'Chapter 15'
    return _NON_CHAP_KEY_RE.sub("", s)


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
    """Extract NFC-normalized `<slug>/<Vol XX.xtc>` from a CrossPoint SD path like `/Manga/<slug>/<file>`."""
    raw = unicodedata.normalize("NFC", book_path.strip())
    if not raw or "\x00" in raw or "\\" in raw or ".." in raw or any(ord(ch) < 32 for ch in raw):
        return None
    norm = "/" + raw.lstrip("/")
    prefix = f"/{unicodedata.normalize('NFC', subdir.strip('/'))}/" if subdir.strip("/") else "/"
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
    suwayomi_chapter_id: int | None = None
    source_page_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "start_page": self.start_page,
            "end_page": self.end_page,
        }
        if self.suwayomi_chapter_id is not None:
            out["suwayomi_chapter_id"] = self.suwayomi_chapter_id
        if self.source_page_count > 0:
            out["source_page_count"] = self.source_page_count
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChapterSpan:
        raw_sid = data.get("suwayomi_chapter_id")
        sid: int | None = None
        if raw_sid is not None and not isinstance(raw_sid, bool):
            try:
                parsed = int(raw_sid)
                if parsed > 0:
                    sid = parsed
            except (TypeError, ValueError):
                sid = None
        raw_spc = data.get("source_page_count")
        spc = 0
        if raw_spc is not None and not isinstance(raw_spc, bool):
            try:
                spc = max(0, int(raw_spc))
            except (TypeError, ValueError):
                spc = 0
        return cls(
            name=str(data.get("name", "")),
            label=str(data.get("label", "")),
            start_page=max(0, int(data.get("start_page", 0))),
            end_page=max(0, int(data.get("end_page", 0))),
            suwayomi_chapter_id=sid,
            source_page_count=spc,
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
    ts_is_rtc: bool = True
    rtc_updated_at: float = 0.0
    suwayomi_chapter_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
            "ts_is_rtc": self.ts_is_rtc,
            "rtc_updated_at": self.rtc_updated_at if self.rtc_updated_at > 0.0 else (self.updated_at if self.ts_is_rtc else 0.0),
        }
        if self.suwayomi_chapter_id is not None:
            out["suwayomi_chapter_id"] = self.suwayomi_chapter_id
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReadingProgress:
        upd = float(data.get("updated_at", 0.0))
        raw_rtc = data.get("ts_is_rtc")
        ts_rtc = bool(raw_rtc) if raw_rtc is not None else (upd > 0.0)
        raw_rtc_ts = data.get("rtc_updated_at")
        if raw_rtc_ts is not None and not isinstance(raw_rtc_ts, bool):
            try:
                rtc_ts = float(raw_rtc_ts)
                if not math.isfinite(rtc_ts) or rtc_ts < 0.0:
                    rtc_ts = 0.0
            except (TypeError, ValueError):
                rtc_ts = 0.0
        else:
            rtc_ts = upd if ts_rtc else 0.0
        if rtc_ts == 0.0 and ts_rtc and upd > 0.0:
            rtc_ts = upd
        raw_sid = data.get("suwayomi_chapter_id")
        sid: int | None = None
        if raw_sid is not None and not isinstance(raw_sid, bool):
            try:
                parsed_sid = int(raw_sid)
                if parsed_sid > 0:
                    sid = parsed_sid
            except (TypeError, ValueError):
                sid = None
        return cls(
            rel_path=str(data.get("rel_path", "")),
            volume_signature=str(data.get("volume_signature", "")),
            chapter_name=str(data.get("chapter_name", "")),
            chapter_label=str(data.get("chapter_label", "")),
            chapter_index=max(0, int(data.get("chapter_index", 0))),
            page_in_volume=max(0, int(data.get("page_in_volume", 0))),
            page_in_chapter=max(0, int(data.get("page_in_chapter", 0))),
            total_pages=max(0, int(data.get("total_pages", 0))),
            updated_at=upd,
            source_event=str(data.get("source_event", "reader.exit")),
            ts_is_rtc=ts_rtc,
            rtc_updated_at=rtc_ts,
            suwayomi_chapter_id=sid,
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
    """Invert CrossPoint's `Xtc::calculateProgress` via the Lean-4-proved monotone Galois left adjoint."""
    if page_count <= 1:
        return 0
    raw = float(percent)
    if not math.isfinite(raw):
        return 0
    pct = max(0.0, min(100.0, raw))
    return page_index_from_bp(int(round(pct * 100.0)), page_count)


def xtc_screen_to_source_page(ch: ChapterSpan, screen_in_chapter: int) -> int:
    """Map a 0-indexed rendered XTC screen offset within `ch` back to Suwayomi's source-page index."""
    sc = max(0, int(screen_in_chapter))
    spc = max(0, int(ch.source_page_count))
    if spc <= 0:
        return sc
    if spc == 1:
        return 0
    xtc_len = max(1, ch.end_page - ch.start_page + 1)
    if xtc_len == 1:
        return 0
    clamped = min(sc, xtc_len - 1)
    return max(0, min(spc - 1, int(round(clamped * (spc - 1) / float(xtc_len - 1)))))


def source_page_to_xtc_screen(ch: ChapterSpan, source_page: int) -> int:
    """Map a 0-indexed Suwayomi source page (`lastPageRead`) into a 0-indexed volume XTC screen."""
    sp = max(0, int(source_page))
    spc = max(0, int(ch.source_page_count))
    xtc_len = max(1, ch.end_page - ch.start_page + 1)
    if spc == 1 or xtc_len <= 1:
        return ch.start_page
    if spc == 0:
        return min(ch.end_page, ch.start_page + sp)
    clamped = min(sp, spc - 1)
    rel = int(round(clamped * (xtc_len - 1) / float(spc - 1)))
    return max(ch.start_page, min(ch.end_page, ch.start_page + rel))


def page_index_from_bp(progress_bp: int, page_count: int) -> int:
    """Convert CrossPoint `reader.session` basis points (`0..10000`) to 0-indexed page.

    Unified branch-free Galois left adjoint (`ceil(bp * N / 10000) - 1`), formally proved monotone in Lean 4
    over all `bp in 0..10000` and exact on CrossPoint's floored `(((page + 1) * 100) // N) * 100` reports.
    """
    if page_count <= 1:
        return 0
    bp = max(0, min(10000, int(progress_bp)))
    if bp == 0:
        return 0
    if bp >= 10000:
        return page_count - 1
    return max(0, min(page_count - 1, ((bp * page_count + 9999) // 10000) - 1))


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
    if (
        a.suwayomi_chapter_id is not None and b.suwayomi_chapter_id is not None
        and a.suwayomi_chapter_id > 0 and b.suwayomi_chapter_id > 0
    ):
        return a.suwayomi_chapter_id == b.suwayomi_chapter_id
    an, bn = _norm_chapter_key(a.name), _norm_chapter_key(b.name)
    if an and bn:
        if an != bn:
            return False
        al, bl = _norm_chapter_key(a.label), _norm_chapter_key(b.label)
        if al and bl and al != bl:
            return False
        return True
    if a.name.strip() and b.name.strip():
        return a.name.strip().casefold() == b.name.strip().casefold()
    al, bl = _norm_chapter_key(a.label), _norm_chapter_key(b.label)
    return bool(al and bl and al == bl)


def _find_matching_chapter(
    chapters: Sequence[ChapterSpan],
    target_name: str,
    target_label: str,
    *,
    target_chapter_id: int | None = None,
    preferred_index: int | None = None,
) -> tuple[int, ChapterSpan] | None:
    # 1) Unique Suwayomi chapter ID lookup first (aligns with ProgressModel.lean & resolves duplicate "Extra" names!)
    if target_chapter_id is not None and target_chapter_id > 0:
        for idx, ch in enumerate(chapters):
            if ch.suwayomi_chapter_id is not None and ch.suwayomi_chapter_id == target_chapter_id:
                return idx, ch

    norm_name = _norm_chapter_key(target_name)
    norm_label = _norm_chapter_key(target_label)

    def _pick_best(cands: list[tuple[int, ChapterSpan]]) -> tuple[int, ChapterSpan]:
        if len(cands) == 1:
            return cands[0]
        if norm_label:
            by_lbl = [c for c in cands if _norm_chapter_key(c[1].label) == norm_label]
            if len(by_lbl) == 1:
                return by_lbl[0]
            if by_lbl:
                cands = by_lbl
        if preferred_index is not None:
            return min(cands, key=lambda c: (abs(c[0] - preferred_index), c[0]))
        return cands[0]

    if norm_name:
        matches = [(idx, ch) for idx, ch in enumerate(chapters) if _norm_chapter_key(ch.name) == norm_name]
        if matches:
            return _pick_best(matches)
    elif target_name.strip():
        tn = target_name.strip().casefold()
        matches = [(idx, ch) for idx, ch in enumerate(chapters) if ch.name.strip().casefold() == tn]
        if matches:
            return _pick_best(matches)
    if norm_label and not target_name.strip():
        matches = [(idx, ch) for idx, ch in enumerate(chapters) if _norm_chapter_key(ch.label) == norm_label]
        if matches:
            return _pick_best(matches)
    if norm_label:
        # Secondary match by label ONLY when target chapter had no matching name anywhere AND the candidate has no conflicting name
        matches = [
            (idx, ch)
            for idx, ch in enumerate(chapters)
            if _norm_chapter_key(ch.label) == norm_label and (not ch.name.strip() or not target_name.strip())
        ]
        if matches:
            return _pick_best(matches)
    return None


def is_prefix_append_compatible(
    old_chapters: Sequence[ChapterSpan],
    new_chapters: Sequence[ChapterSpan],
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
        if oc.start_page != nc.start_page or oc.end_page != nc.end_page:
            return False
        if not _chapters_match(oc, nc):
            return False
    return True


def resolve_volume_change_progress(
    progress: ReadingProgress | None,
    old_snapshot: VolumeSnapshot | None,
    new_rel_path: str,
    new_signature: str,
    new_chapters: Sequence[ChapterSpan],
    new_page_count: int,
    *,
    fallback_series_volumes: Sequence[tuple[str, Sequence[ChapterSpan]]] | None = None,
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
    matched = _find_matching_chapter(
        new_chapters, progress.chapter_name, progress.chapter_label,
        target_chapter_id=progress.suwayomi_chapter_id, preferred_index=progress.chapter_index,
    )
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
            sib_match = _find_matching_chapter(
                sib_chaps, progress.chapter_name, progress.chapter_label,
                target_chapter_id=progress.suwayomi_chapter_id, preferred_index=progress.chapter_index,
            )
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
