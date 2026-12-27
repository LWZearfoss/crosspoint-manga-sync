"""Suwayomi GraphQL discovery, chapter-to-disk matching, and komapress volume packaging."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import (
    compute_volume_signature,
    encode_chapter_cached,
    inspect_volume_chapters,
    inspect_xtc,
    natural_sort_key,
    write_volume,
)
from crosspoint_manga_sync.progress import ChapterSpan, _norm_chapter_key, source_page_to_xtc_screen
from crosspoint_manga_sync.state import (
    SeriesInfo,
    SyncState,
    VolumeInfo,
    atomic_write_text,
    norm_key,
    safe_folder_name,
)
from crosspoint_manga_sync.suwayomi_client import (
    _SUWAYOMI_TOKENS,  # noqa: F401
    SUWAYOMI_QUERY,  # noqa: F401
    fetch_suwayomi_mangas,
    push_progress_to_suwayomi,  # noqa: F401
)

log = logging.getLogger("crosspoint-manga-sync")

SUPPORTED_CHAPTER_EXTS = (".cbz", ".zip", ".epub")


def _allocate_unique_slug(title: str, identity: str, used_slugs: set[str]) -> str:
    """Return a FAT32-safe deterministic slug, hashing lossy/sanitized or colliding titles stably."""
    base = safe_folder_name(title)
    clean_orig = re.sub(r"\s+", " ", title.strip())
    lossy = base != clean_orig or (base == "Untitled" and clean_orig != "Untitled")
    if not lossy and base not in used_slugs:
        used_slugs.add(base)
        return base
    tag = hashlib.sha1(identity.encode("utf-8", errors="ignore")).hexdigest()[:6]
    cand = f"{base[:57].rstrip(' .')}-{tag}"
    while cand in used_slugs:
        tag = hashlib.sha1(f"{identity}:{cand}".encode("utf-8", errors="ignore")).hexdigest()[:6]
        cand = f"{base[:57].rstrip(' .')}-{tag}"
    used_slugs.add(cand)
    return cand


def find_manga_download_dir(
    downloads_dir: Path, manga: dict[str, Any], *, claimed_dirs: set[Path] | None = None
) -> Path | None:
    mangas_root = downloads_dir / "mangas"
    if not mangas_root.exists():
        return None
    src = manga.get("source") or {}
    src_candidates = [src.get("displayName") or "", src.get("name") or ""]
    raw_title = (manga.get("title") or "").strip()
    title_norm = norm_key(raw_title)
    claimed = claimed_dirs if claimed_dirs is not None else set()

    def _matches(mdir: Path) -> bool:
        if not mdir.is_dir() or mdir in claimed:
            return False
        return norm_key(mdir.name) == title_norm if title_norm else (mdir.name.strip() == raw_title)

    for sdir in mangas_root.iterdir():
        if sdir.is_dir() and any(norm_key(c) and norm_key(c) == norm_key(sdir.name) for c in src_candidates if c):
            for mdir in sdir.iterdir():
                if _matches(mdir):
                    return mdir
    for sdir in mangas_root.iterdir():
        if sdir.is_dir():
            for mdir in sdir.iterdir():
                if _matches(mdir):
                    return mdir
    return None


def _safe_substring_match(needle: str, haystack: str) -> bool:
    """Return True if `needle` appears inside `haystack` without splitting a multi-digit or decimal number."""
    if len(needle) < 2 or len(haystack) < 2:
        return False
    idx = haystack.find(needle)
    while idx != -1:
        end = idx + len(needle)
        left_digit_collision = idx > 0 and needle[0].isdigit() and (
            haystack[idx - 1].isdigit()
            or (idx > 1 and haystack[idx - 1] == "." and haystack[idx - 2].isdigit())
        )
        right_digit_collision = end < len(haystack) and needle[-1].isdigit() and (
            haystack[end].isdigit()
            or (end + 1 < len(haystack) and haystack[end] == "." and haystack[end + 1].isdigit())
        )
        if not left_digit_collision and not right_digit_collision:
            return True
        idx = haystack.find(needle, idx + 1)
    return False


def _chapter_sort_key(ch: dict[str, Any]) -> tuple[int, float, int]:
    """Sort numbered chapters ascending (>= 0) ahead of unnumbered/negative extras (-1/None) by sourceOrder."""
    raw_so = ch.get("sourceOrder")
    try:
        so = int(raw_so) if (raw_so is not None and not isinstance(raw_so, bool)) else 0
    except (TypeError, ValueError):
        so = 0
    raw_cn = ch.get("chapterNumber")
    if raw_cn is not None and not isinstance(raw_cn, bool):
        try:
            cn = float(raw_cn)
            if math.isfinite(cn) and cn >= 0.0:
                return (0, cn, so)
        except (TypeError, ValueError):
            pass
    return (1, float(so), so)


def match_downloaded_chapters_with_meta(
    manga_dir: Path, gql_chapters: list[dict[str, Any]]
) -> tuple[list[tuple[str, str, Path]], dict[Path, dict[str, Any]]]:
    """Return `(ordered_chapters, path_to_gql_chapter_meta)` for downloaded Suwayomi chapters."""
    entries = sorted(
        (
            p for p in manga_dir.iterdir()
            if not p.name.startswith(".") and ((p.is_file() and p.suffix.lower() in SUPPORTED_CHAPTER_EXTS) or p.is_dir())
        ),
        key=lambda p: natural_sort_key(p.name),
    )
    if not entries:
        return [], {}

    by_norm: dict[str, list[Path]] = {}
    for p in entries:
        nk_stem = norm_key(p.stem if p.is_file() else p.name)
        if nk_stem:
            by_norm.setdefault(nk_stem, []).append(p)

    dl_chaps = [c for c in gql_chapters if c.get("isDownloaded")]
    dl_chaps.sort(key=_chapter_sort_key)

    meta_by_path: dict[Path, dict[str, Any]] = {}
    used_paths: set[Path] = set()
    assigned: list[Path | None] = [None] * len(dl_chaps)
    chap_info: list[tuple[str, str, str, list[str]]] = []

    for ch in dl_chaps:
        cname = ch.get("name") or ""
        scanlator = (ch.get("scanlator") or "").strip()
        cnum = ch.get("chapterNumber")
        if isinstance(cnum, (int, float)) and not isinstance(cnum, bool) and math.isfinite(float(cnum)) and cnum >= 0:
            short_num = f"{int(cnum)}" if float(cnum).is_integer() else f"{cnum:g}"
        else:
            short_num = cname[:16]
        candidates = ([f"{scanlator}_{cname}", f"{scanlator} {cname}"] if scanlator else []) + [cname]
        chap_info.append((cname, short_num, norm_key(cname), candidates))

    # Pass 1: exact normalized-key matches across ALL chapters first (fuzzy matches can never steal an exact match!)
    for idx, (_, _, _, candidates) in enumerate(chap_info):
        for cand in candidates:
            key = norm_key(cand)
            if key and key in by_norm:
                found = next((p for p in by_norm[key] if p not in used_paths), None)
                if found is not None:
                    assigned[idx] = found
                    used_paths.add(found)
                    break

    # Pass 2: global best-score ranked substring matching ONLY for chapters unmatched after Pass 1
    # (prevents an earlier chapter's interior substring hit from stealing a later chapter's exact-suffix match!)
    entry_order = {p: pos for pos, p in enumerate(entries)}
    pass2_edges: list[tuple[int, int, int, int, Path]] = []
    for idx, (_, _, nk, _) in enumerate(chap_info):
        if assigned[idx] is not None or len(nk) < 2:
            continue
        for key, paths in by_norm.items():
            if _safe_substring_match(nk, key) or _safe_substring_match(key, nk):
                suffix_rank = 0 if (key.endswith(nk) or nk.endswith(key)) else 1
                delta = abs(len(key) - len(nk))
                for cand_p in paths:
                    if cand_p not in used_paths:
                        pass2_edges.append((suffix_rank, delta, idx, entry_order.get(cand_p, 0), cand_p))
    pass2_edges.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    for _, _, idx, _, cand_p in pass2_edges:
        if assigned[idx] is None and cand_p not in used_paths:
            assigned[idx] = cand_p
            used_paths.add(cand_p)

    matched: list[tuple[str, str, Path]] = []
    for ch, (cname, short_num, _, _), found in zip(dl_chaps, chap_info, assigned, strict=True):
        if found is not None:
            matched.append((cname.strip() or f"Chapter {short_num}", short_num, found))
            meta_by_path[found] = ch

    leftovers = sorted([p for p in entries if p not in used_paths], key=lambda p: natural_sort_key(p.name))
    for idx, path in enumerate(leftovers, start=len(matched) + 1):
        matched.append((path.stem if path.is_file() else path.name, str(idx), path))

    return matched, meta_by_path


def match_downloaded_chapters(manga_dir: Path, gql_chapters: list[dict[str, Any]]) -> list[tuple[str, str, Path]]:
    """Return ordered list of (chapter_label, short_num_label, path) for downloaded chapters."""
    matched, _ = match_downloaded_chapters_with_meta(manga_dir, gql_chapters)
    return matched


def chunk_chapters(
    chapters: list[tuple[str, str, Path]],
    status_str: str,
    total_known_chapters: int,
    chapters_per_volume: int,
    short_series_max: int,
) -> list[list[tuple[str, str, Path]]]:
    """Group chapters into volumes while keeping omnibus/tankobon entries 1-per-volume."""
    vol_like = sum(
        1
        for lbl, _, _ in chapters
        if re.match(r"^(?:vol\.?|volume|v)\s*\d+", lbl.strip(), re.I)
        and not re.search(r"(?:\b(?:ch\.?|chapter|ep\.?|episode|c)\s*\d+|#\s*\d+)", lbl.strip(), re.I)
    )
    is_volume_entries = len(chapters) > 0 and vol_like >= max(1, len(chapters) // 2)
    if is_volume_entries:
        return [[c] for c in chapters]
    if status_str.upper() == "COMPLETED" and total_known_chapters <= short_series_max:
        return [chapters]
    return [chapters[i : i + chapters_per_volume] for i in range(0, len(chapters), chapters_per_volume)]


def _load_volumes_meta_safely(meta_path: Path) -> dict[str, dict[str, Any]]:
    """Read `.volumes.json` safely, quarantining corrupt or non-dict JSON instead of crashing."""
    if not meta_path.exists():
        return {}
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(".volumes.json root must be a JSON object")
        return {str(k): v for k, v in loaded.items() if isinstance(v, dict)}
    except Exception as exc:
        log.warning("Could not load corrupt %s (%s); quarantining and rebuilding metadata", meta_path, exc)
        with contextlib.suppress(OSError):
            backup = meta_path.with_suffix(f".corrupt.{time.time_ns()}")
            os.replace(meta_path, backup)
        return {}


def _int_from_meta(meta: dict[str, Any] | None, key: str) -> int:
    if not isinstance(meta, dict):
        return 0
    raw = meta.get(key)
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _chapter_id_from_meta(meta: dict[str, Any] | None) -> int | None:
    v = _int_from_meta(meta, "id")
    return v if v > 0 else None


def _source_pages_from_meta(meta: dict[str, Any] | None) -> int:
    return _int_from_meta(meta, "pageCount")


def _attach_suwayomi_ids(
    vol_chaps: list[ChapterSpan],
    chunk: list[tuple[str, str, Path]],
    chapter_meta: dict[Path, dict[str, Any]] | None,
) -> list[ChapterSpan]:
    """Attach Suwayomi chapter IDs & source pageCount (matching by index or chapter name even if empty chapters were skipped)."""
    if not vol_chaps:
        return vol_chaps
    used_idx: set[int] = set()
    out: list[ChapterSpan] = []
    same_len = len(vol_chaps) == len(chunk)
    for idx, sp in enumerate(vol_chaps):
        matched_short = sp.label
        matched_path: Path | None = None
        if same_len:
            matched_short, matched_path = chunk[idx][1], chunk[idx][2]
        else:
            k = _norm_chapter_key(sp.name)
            for ci, (lbl, slbl, cp) in enumerate(chunk):
                if ci not in used_idx and (lbl == sp.name or (k and _norm_chapter_key(lbl) == k)):
                    used_idx.add(ci)
                    matched_short, matched_path = slbl, cp
                    break
        meta = chapter_meta.get(matched_path) if (chapter_meta and matched_path is not None) else None
        sid = sp.suwayomi_chapter_id or _chapter_id_from_meta(meta)
        spc = sp.source_page_count or _source_pages_from_meta(meta)
        out.append(ChapterSpan(
            name=sp.name, label=matched_short or sp.label, start_page=sp.start_page,
            end_page=sp.end_page, suwayomi_chapter_id=sid, source_page_count=spc,
        ))
    return out


def _try_load_cached_volume(
    prev: dict[str, Any] | None, *, vol_idx: int, fname: str, rel_path: str,
    out_path: Path, sig: str, chunk: list[tuple[str, str, Path]],
    chapter_meta: dict[Path, dict[str, Any]] | None = None,
) -> VolumeInfo | None:
    """Validate and reconstruct cached VolumeInfo from `.volumes.json` (recovering via inspect_xtc if needed)."""
    if not isinstance(prev, dict) or prev.get("signature") != sig or not out_path.is_file():
        return None
    try:
        st = out_path.stat()
        if st.st_size <= 0:
            return None
    except OSError:
        return None

    page_count = _int_from_meta(prev, "page_count")
    updated_at = st.st_mtime
    raw_ua = prev.get("updated_at")
    if raw_ua is not None and not isinstance(raw_ua, bool):
        with contextlib.suppress(TypeError, ValueError):
            parsed_ua = float(raw_ua)
            if math.isfinite(parsed_ua):
                updated_at = parsed_ua

    vol_chaps: list[ChapterSpan] = []
    raw_chaps = prev.get("chapters")
    if isinstance(raw_chaps, list) and raw_chaps:
        with contextlib.suppress(TypeError, ValueError):
            vol_chaps = [ChapterSpan.from_dict(c) for c in raw_chaps if isinstance(c, dict)]
    if not vol_chaps:
        vol_chaps = inspect_volume_chapters(out_path, [c[1] for c in chunk])
    vol_chaps = _attach_suwayomi_ids(vol_chaps, chunk, chapter_meta)

    if page_count <= 0:
        with contextlib.suppress(Exception):
            page_count = int(inspect_xtc(out_path).page_count)
    if page_count <= 0:
        return None

    return VolumeInfo(
        vol_num=vol_idx, filename=fname, rel_path=rel_path, disk_path=out_path,
        chapter_start_label=chunk[0][1], chapter_end_label=chunk[-1][1],
        chapter_count=len(chunk), page_count=page_count, size_bytes=st.st_size,
        signature=sig, updated_at=updated_at, chapters=vol_chaps,
        mtime_ns=st.st_mtime_ns, inode=st.st_ino,
    )


def process_series_sync(
    settings: Settings, state: SyncState, title: str, author: str, status_str: str,
    source_kind: str, suwayomi_id: int | None, in_auto_category: bool,
    chapters: list[tuple[str, str, Path]], total_known_chapters: int | None = None,
    chapter_meta: dict[Path, dict[str, Any]] | None = None, *, slug_override: str | None = None,
) -> SeriesInfo | None:
    if not chapters:
        return None
    slug = slug_override or safe_folder_name(title)
    series_out_dir = settings.output_dir / slug
    series_cache_dir = settings.cache_dir / slug
    series_out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = series_out_dir / ".volumes.json"
    existing_meta = _load_volumes_meta_safely(meta_path)

    enc_cfg = settings.to_encoder_config()
    total_ch = total_known_chapters if total_known_chapters is not None else len(chapters)
    chunks = chunk_chapters(
        chapters,
        status_str=status_str,
        total_known_chapters=total_ch,
        chapters_per_volume=settings.chapters_per_volume,
        short_series_max=settings.short_series_max,
    )

    volumes: list[VolumeInfo] = []
    # Preserve existing metadata for later volumes during mid-series builds so crashes never wipe them!
    working_meta: dict[str, dict[str, Any]] = dict(existing_meta)
    final_meta: dict[str, dict[str, Any]] = {}
    valid_filenames: set[str] = set()
    existing_series = state.get_series(slug)
    existing_by_name = {v.filename: v for v in existing_series.volumes} if existing_series else {}

    for vol_idx, chunk in enumerate(chunks, start=1):
        fname = f"Vol {vol_idx:02d}{settings.vol_ext}"
        valid_filenames.add(fname)
        rel_path = f"{slug}/{fname}"
        out_path = series_out_dir / fname
        sig = compute_volume_signature(chunk, enc_cfg)
        ch_start = chunk[0][1]
        ch_end = chunk[-1][1]

        vol = _try_load_cached_volume(
            existing_meta.get(fname), vol_idx=vol_idx, fname=fname, rel_path=rel_path,
            out_path=out_path, sig=sig, chunk=chunk, chapter_meta=chapter_meta,
        )
        if vol is None:
            log.info("Building %s (%d chapters: %s..%s)...", rel_path, len(chunk), ch_start, ch_end)
            chap_workers = max(1, min(settings.encode_workers, len(chunk)))
            page_workers = max(1, settings.encode_workers // chap_workers)
            pool = ThreadPoolExecutor(max_workers=chap_workers)
            futs: list[tuple[str, str, Path, Any]] = []
            try:
                futs = [
                    (
                        label, short_lbl, path,
                        pool.submit(
                            encode_chapter_cached, path, series_cache_dir, enc_cfg, workers=page_workers,
                            **({"is_first_chapter": False} if (enc_cfg.keep_cover_upright and ch_i != 0) else {}),
                        ),
                    )
                    for ch_i, (label, short_lbl, path) in enumerate(chunk)
                ]
                encoded_chaps: list[tuple[str, list[bytes]]] = []
                vol_chaps: list[ChapterSpan] = []
                cur_page = 0
                for label, short_lbl, path, fut in futs:
                    pages = fut.result()
                    if pages:
                        encoded_chaps.append((label, pages))
                        meta_c = chapter_meta.get(path) if chapter_meta else None
                        vol_chaps.append(ChapterSpan(
                            name=label, label=short_lbl, start_page=cur_page, end_page=cur_page + len(pages) - 1,
                            suwayomi_chapter_id=_chapter_id_from_meta(meta_c),
                            source_page_count=_source_pages_from_meta(meta_c),
                        ))
                        cur_page += len(pages)
            except BaseException:
                for _, _, _, fut in futs:
                    fut.cancel()
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            if not encoded_chaps:
                continue
            vol_title = (
                f"{title} - Vol {vol_idx:02d} (Ch {ch_start}-{ch_end})"
                if len(chunks) > 1
                else f"{title} (Ch {ch_start}-{ch_end})"
            )
            page_count, chap_count = write_volume(
                out_path, title=vol_title, author=author, chapters=encoded_chaps, config=enc_cfg,
            )
            st_built = out_path.stat()
            vol = VolumeInfo(
                vol_num=vol_idx, filename=fname, rel_path=rel_path, disk_path=out_path,
                chapter_start_label=ch_start, chapter_end_label=ch_end, chapter_count=chap_count,
                page_count=page_count, size_bytes=st_built.st_size, signature=sig,
                updated_at=time.time(), chapters=vol_chaps,
                mtime_ns=st_built.st_mtime_ns, inode=st_built.st_ino,
            )
            log.info("Built %s: %d chapters, %d pages, %.1f MB", rel_path, chap_count, page_count, vol.size_bytes / (1024 * 1024))

        volumes.append(vol)
        meta_entry = {
            "signature": vol.signature, "page_count": vol.page_count, "chapter_count": vol.chapter_count,
            "updated_at": vol.updated_at, "chapters": [c.to_dict() for c in vol.chapters],
        }
        working_meta[fname] = final_meta[fname] = meta_entry
        atomic_write_text(meta_path, json.dumps(working_meta, indent=2, allow_nan=False))
        merged_vols = sorted(
            list(volumes) + [v for fn, v in existing_by_name.items() if fn not in {x.filename for x in volumes}],
            key=lambda v: v.vol_num,
        )
        state.set_series(SeriesInfo(
            slug=slug, title=title, author=author, status=status_str, source_kind=source_kind,
            suwayomi_id=suwayomi_id, in_auto_category=in_auto_category,
            total_chapters=sum(v.chapter_count for v in merged_vols), volumes=merged_vols,
        ))

    for old_file in list(series_out_dir.glob("Vol *.xtc")) + list(series_out_dir.glob("Vol *.xtch")):
        if old_file.name not in valid_filenames:
            old_file.unlink(missing_ok=True)

    atomic_write_text(meta_path, json.dumps(final_meta, indent=2, allow_nan=False))
    if not volumes:
        return None
    final_info = SeriesInfo(
        slug=slug, title=title, author=author, status=status_str, source_kind=source_kind,
        suwayomi_id=suwayomi_id, in_auto_category=in_auto_category,
        total_chapters=sum(v.chapter_count for v in volumes), volumes=volumes,
    )
    state.set_series(final_info)
    return final_info


def _maybe_seed_suwayomi_progress(
    settings: Settings,
    state: SyncState,
    series: SeriesInfo,
    chapter_meta: dict[Path, dict[str, Any]],
) -> bool:
    """When SUWAYOMI_PULL_PROGRESS=true, pre-seed unread position from Suwayomi `isRead`/`lastPageRead`."""
    if not settings.suwayomi_pull_progress or not chapter_meta:
        return False
    meta_by_id: dict[int, dict[str, Any]] = {}
    for ch in chapter_meta.values():
        cid = _chapter_id_from_meta(ch)
        if cid is not None:
            meta_by_id[cid] = ch
    if not meta_by_id:
        return False

    flat: list[tuple[VolumeInfo, ChapterSpan, dict[str, Any] | None]] = []
    for vol in series.volumes:
        for sp in vol.chapters:
            m = meta_by_id.get(sp.suwayomi_chapter_id) if sp.suwayomi_chapter_id is not None else None
            flat.append((vol, sp, m))

    # Stop at the first unread chapter so non-contiguous gaps (e.g. Ch 1-3 read, Ch 4 unread, Ch 5 read) never skip Ch 4!
    last_read_idx = -1
    for idx, (vol, sp, m) in enumerate(flat):
        if m is None:
            break
        is_read = bool(m.get("isRead"))
        last_page = _int_from_meta(m, "lastPageRead")
        if is_read:
            last_read_idx = idx
            continue
        if last_page > 0:
            return state.seed_suwayomi_progress(series, vol, page_in_volume=source_page_to_xtc_screen(sp, last_page))
        break
    if last_read_idx < 0:
        return False
    if last_read_idx + 1 < len(flat):
        next_vol, next_sp, _ = flat[last_read_idx + 1]
        return state.seed_suwayomi_progress(series, next_vol, page_in_volume=next_sp.start_page)
    vol, sp, _ = flat[last_read_idx]
    return state.seed_suwayomi_progress(series, vol, page_in_volume=sp.end_page)


async def _drain_pending_suwayomi_writebacks(
    settings: Settings, state: SyncState, *, allow_gc: bool = True
) -> None:
    if not settings.suwayomi_writeback or not settings.suwayomi_url:
        return
    for rp, rec in state.list_pending_suwayomi_writebacks():
        slug = rp.split("/", 1)[0] if "/" in rp else ""
        # DeletedSeriesWritebackGC: check live series existence BEFORE get_chapters_for_volume (whose cached
        # synced_volume_snapshots would otherwise keep dead chapter IDs retrying forever!), gated by `allow_gc`
        # so cold-start outages never wipe persisted writebacks.
        if allow_gc and (not slug or state.get_series(slug) is None):
            await asyncio.to_thread(
                state.clear_suwayomi_writeback,
                rp,
                expected_updated_at=rec.updated_at,
                expected_page=rec.page_in_volume,
                expected_chapter_index=rec.chapter_index,
            )
            continue
        chaps = state.get_chapters_for_volume(rp)
        prior_ids = state.get_prior_volume_chapter_ids(rp)
        if not chaps or (not any(c.suwayomi_chapter_id for c in chaps) and not prior_ids):
            if allow_gc or (slug and state.get_series(slug) is not None):
                await asyncio.to_thread(
                    state.clear_suwayomi_writeback,
                    rp,
                    expected_updated_at=rec.updated_at,
                    expected_page=rec.page_in_volume,
                    expected_chapter_index=rec.chapter_index,
                )
            continue
        res = await push_progress_to_suwayomi(
            settings, chaps, rec, prior_volume_chapter_ids=prior_ids,
        )
        if res.get("pushed") or "error" not in res:
            await asyncio.to_thread(
                state.clear_suwayomi_writeback,
                rp,
                expected_updated_at=rec.updated_at,
                expected_page=rec.page_in_volume,
                expected_chapter_index=rec.chapter_index,
            )


def _prune_removed_series_dirs(settings: Settings, active_slugs: set[str]) -> None:
    """Remove orphaned output/cache series folders when a clean full sync confirms they are gone."""
    protected: set[Path] = set()
    for p_cand in (
        settings.config_dir,
        settings.downloads_dir,
        settings.manual_dir,
        settings.output_dir,
        settings.cache_dir,
        settings.state_path.parent,
    ):
        with contextlib.suppress(OSError):
            protected.add(p_cand.resolve())
    ov_env = os.environ.get("KOMAPRESS_OV_CACHE_DIR", "").strip()
    if ov_env:
        with contextlib.suppress(OSError):
            protected.add(Path(ov_env).resolve())
    for root in (settings.output_dir, settings.cache_dir):
        if not root.exists():
            continue
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name.startswith(".") or entry.name in ("ov_cache", ".ov_cache"):
                continue
            if entry.name in active_slugs:
                continue
            try:
                resolved = entry.resolve()
                if any(p == resolved or resolved in p.parents for p in protected):
                    continue
            except OSError:
                continue
            with contextlib.suppress(OSError):
                shutil.rmtree(entry)


def _scan_manual_series_dirs(manual_dir: Path) -> tuple[bool, list[tuple[str, list[tuple[str, str, Path]]]]]:
    """Synchronously discover manual manga series & chapters (called via `asyncio.to_thread`)."""
    if not manual_dir.is_dir():
        return False, []
    found: list[tuple[str, list[tuple[str, str, Path]]]] = []
    for sdir in sorted(manual_dir.iterdir(), key=lambda p: natural_sort_key(p.name)):
        if not sdir.is_dir() or sdir.name.startswith("."):
            continue
        files = sorted(
            [p for p in sdir.iterdir() if not p.name.startswith(".") and ((p.is_file() and p.suffix.lower() in SUPPORTED_CHAPTER_EXTS) or p.is_dir())],
            key=lambda p: natural_sort_key(p.name),
        )
        if not files:
            continue
        chapters = [(p.stem if p.is_file() else p.name, str(i + 1), p) for i, p in enumerate(files)]
        found.append((sdir.name, chapters))
    return True, found


async def _sync_one_pass(settings: Settings, state: SyncState) -> None:
    new_map: dict[str, SeriesInfo] = {}
    used_slugs: set[str] = set()
    claimed_dirs: set[Path] = set()
    errors: list[str] = []
    suwayomi_err = ""
    mangas: list[dict[str, Any]] = []
    if settings.suwayomi_url:
        try:
            mangas = await fetch_suwayomi_mangas(settings)
        except Exception as exc:
            suwayomi_err = str(exc)
            errors.append(suwayomi_err)
            log.warning("Suwayomi fetch failed: %s", exc)

    server_has_downloaded = False
    matched_any_suwayomi_dir = False
    for manga in mangas:
        gql_chaps = (manga.get("chapters") or {}).get("nodes") or []
        if any(bool(ch.get("isDownloaded")) for ch in gql_chaps):
            server_has_downloaded = True
        mdir = await asyncio.to_thread(find_manga_download_dir, settings.downloads_dir, manga, claimed_dirs=claimed_dirs)
        if not mdir:
            continue
        claimed_dirs.add(mdir)
        matched, chap_meta = await asyncio.to_thread(match_downloaded_chapters_with_meta, mdir, gql_chaps)
        if not matched:
            continue
        matched_any_suwayomi_dir = True
        cats = [c.get("name", "").strip().lower() for c in ((manga.get("categories") or {}).get("nodes") or [])]
        in_auto = bool(settings.auto_category_name) and settings.auto_category_name in cats
        title = manga.get("title") or mdir.name
        slug = _allocate_unique_slug(title, f"suwayomi:{manga.get('id')}:{mdir}", used_slugs)
        try:
            info = await asyncio.to_thread(
                process_series_sync, settings, state, title, manga.get("author") or "",
                manga.get("status") or "ONGOING", "suwayomi", manga.get("id"), in_auto,
                matched, len(gql_chaps) or len(matched), chap_meta, slug_override=slug,
            )
            if info:
                new_map[info.slug] = info
                if settings.suwayomi_pull_progress:
                    await asyncio.to_thread(_maybe_seed_suwayomi_progress, settings, state, info, chap_meta)
        except Exception as exc:
            log.exception("Failed to sync Suwayomi series %s", title)
            errors.append(f"{title}: {exc}")
            existing_s = state.get_series(slug)
            if existing_s is not None and slug not in new_map:
                new_map[slug] = existing_s

    manual_err = ""
    manual_ok, manual_entries = await asyncio.to_thread(_scan_manual_series_dirs, settings.manual_dir)
    if manual_ok:
        for sdir_name, chapters in manual_entries:
            base_slug = safe_folder_name(sdir_name)
            if base_slug in new_map and new_map[base_slug].title == sdir_name:
                continue
            slug = _allocate_unique_slug(sdir_name, f"manual:{sdir_name}", used_slugs)
            try:
                info = await asyncio.to_thread(
                    process_series_sync, settings, state, sdir_name, "",
                    "COMPLETED" if len(chapters) <= settings.short_series_max else "ONGOING",
                    "manual", None, False, chapters, slug_override=slug,
                )
                if info:
                    new_map[info.slug] = info
            except Exception as exc:
                log.exception("Failed to sync manual series %s", sdir_name)
                errors.append(f"{sdir_name}: {exc}")
                existing_m = state.get_series(slug)
                if existing_m is not None and slug not in new_map:
                    new_map[slug] = existing_m
    elif any(s.source_kind == "manual" for s in state.list_series()):
        manual_err = f"Manual manga directory inaccessible or unmounted: {settings.manual_dir}"
        errors.append(manual_err)
        log.warning("%s — preserving existing manual series and skipping pruning", manual_err)
        for existing in state.list_series():
            if existing.source_kind == "manual" and existing.slug not in new_map:
                new_map[existing.slug] = existing

    if settings.suwayomi_url and not suwayomi_err:
        has_existing_suwayomi = any(s.source_kind == "suwayomi" for s in state.list_series())
        downloads_ok = True if not has_existing_suwayomi else await asyncio.to_thread(settings.downloads_dir.is_dir)
        if (server_has_downloaded and not matched_any_suwayomi_dir) or (
            has_existing_suwayomi and not downloads_ok
        ):
            suwayomi_err = f"Suwayomi downloads directory inaccessible or unmounted: {settings.downloads_dir}"
            errors.append(suwayomi_err)
            log.warning("%s — skipping destructive pruning and writeback GC", suwayomi_err)

    if suwayomi_err:
        for existing in state.list_series():
            if existing.source_kind == "suwayomi" and existing.slug not in new_map:
                new_map[existing.slug] = existing

    state.replace_series_map(new_map)
    clean_sync = not errors and not suwayomi_err and not manual_err
    if clean_sync:
        active_slugs = set(new_map)
        await asyncio.to_thread(_prune_removed_series_dirs, settings, active_slugs)
        await asyncio.to_thread(state.prune_removed_series, active_slugs)
    if not suwayomi_err:
        await _drain_pending_suwayomi_writebacks(settings, state, allow_gc=clean_sync)
    state.last_sync_at = time.time()
    state.last_error = "; ".join(errors)


async def run_sync_once(settings: Settings, state: SyncState, lock: asyncio.Lock) -> None:
    if lock.locked():
        state.rescan_requested = True
        return
    async with lock:
        while True:
            state.rescan_requested = False
            state.syncing = True
            try:
                await _sync_one_pass(settings, state)
            except Exception as exc:
                state.last_error = str(exc)
                log.exception("Sync failed")
            finally:
                state.syncing = False
            if not state.rescan_requested:
                break
