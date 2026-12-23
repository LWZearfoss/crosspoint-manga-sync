"""Suwayomi GraphQL discovery, chapter-to-disk matching, and komapress volume packaging."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import (
    compute_volume_signature,
    encode_chapter_cached,
    natural_sort_key,
    write_volume,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo, norm_key, safe_folder_name

log = logging.getLogger("crosspoint-manga-sync")

SUPPORTED_CHAPTER_EXTS = (".cbz", ".zip", ".epub", ".cbr", ".pdf")

SUWAYOMI_QUERY = """
{
  mangas(condition: { inLibrary: true }) {
    nodes {
      id
      title
      author
      status
      source { id name displayName }
      categories { nodes { id name } }
      chapters {
        nodes {
          id
          name
          chapterNumber
          sourceOrder
          isDownloaded
          scanlator
        }
      }
    }
  }
}
"""


async def fetch_suwayomi_mangas(settings: Settings) -> list[dict[str, Any]]:
    if not settings.suwayomi_url:
        return []
    headers: dict[str, str] = {}
    if settings.suwayomi_user or settings.suwayomi_pass:
        auth_raw = base64.b64encode(f"{settings.suwayomi_user}:{settings.suwayomi_pass}".encode()).decode()
        headers["Authorization"] = f"Basic {auth_raw}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{settings.suwayomi_url}/api/graphql",
            json={"query": SUWAYOMI_QUERY},
            headers=headers,
        )
        resp.raise_for_status()
        payload = resp.json()
        if "errors" in payload:
            raise RuntimeError(f"Suwayomi GraphQL error: {payload['errors']}")
        return payload.get("data", {}).get("mangas", {}).get("nodes", [])


def find_manga_download_dir(downloads_dir: Path, manga: dict[str, Any]) -> Path | None:
    mangas_root = downloads_dir / "mangas"
    if not mangas_root.exists():
        return None
    src = manga.get("source") or {}
    src_candidates = [src.get("displayName") or "", src.get("name") or ""]
    title = manga.get("title") or ""
    title_norm = norm_key(title)

    for sdir in mangas_root.iterdir():
        if not sdir.is_dir():
            continue
        if any(norm_key(c) == norm_key(sdir.name) for c in src_candidates if c):
            for mdir in sdir.iterdir():
                if mdir.is_dir() and norm_key(mdir.name) == title_norm:
                    return mdir

    for sdir in mangas_root.iterdir():
        if not sdir.is_dir():
            continue
        for mdir in sdir.iterdir():
            if mdir.is_dir() and norm_key(mdir.name) == title_norm:
                return mdir
    return None


def match_downloaded_chapters(manga_dir: Path, gql_chapters: list[dict[str, Any]]) -> list[tuple[str, str, Path]]:
    """Return ordered list of (chapter_label, short_num_label, path) for downloaded chapters."""
    entries = [
        p
        for p in manga_dir.iterdir()
        if not p.name.startswith(".")
        and ((p.is_file() and p.suffix.lower() in SUPPORTED_CHAPTER_EXTS) or p.is_dir())
    ]
    if not entries:
        return []

    by_norm: dict[str, Path] = {}
    for p in entries:
        stem = p.stem if p.is_file() else p.name
        by_norm[norm_key(stem)] = p

    dl_chaps = [c for c in gql_chapters if c.get("isDownloaded")]
    dl_chaps.sort(key=lambda c: (float(c.get("chapterNumber") or 0), int(c.get("sourceOrder") or 0)))

    matched: list[tuple[str, str, Path]] = []
    used_paths: set[Path] = set()

    for ch in dl_chaps:
        cname = ch.get("name") or ""
        scanlator = (ch.get("scanlator") or "").strip()
        cnum = ch.get("chapterNumber")
        short_num = (
            f"{int(cnum)}"
            if isinstance(cnum, (int, float)) and float(cnum).is_integer() and cnum > 0
            else (f"{cnum:g}" if isinstance(cnum, (int, float)) and cnum > 0 else cname[:16])
        )
        candidates = []
        if scanlator:
            candidates.append(f"{scanlator}_{cname}")
            candidates.append(f"{scanlator} {cname}")
        candidates.append(cname)

        found: Path | None = None
        for cand in candidates:
            key = norm_key(cand)
            if key in by_norm and by_norm[key] not in used_paths:
                found = by_norm[key]
                break
        if found is None:
            nk = norm_key(cname)
            if nk:
                for key, path in by_norm.items():
                    if path not in used_paths and (nk in key or key in nk):
                        found = path
                        break
        if found is not None:
            used_paths.add(found)
            label = cname.strip() or f"Chapter {short_num}"
            matched.append((label, short_num, found))

    leftovers = sorted([p for p in entries if p not in used_paths], key=lambda p: natural_sort_key(p.name))
    for idx, path in enumerate(leftovers, start=len(matched) + 1):
        stem = path.stem if path.is_file() else path.name
        matched.append((stem, str(idx), path))

    return matched


def chunk_chapters(
    chapters: list[tuple[str, str, Path]],
    status_str: str,
    total_known_chapters: int,
    chapters_per_volume: int,
    short_series_max: int,
) -> list[list[tuple[str, str, Path]]]:
    """Group chapters into volumes while keeping omnibus/tankobon entries 1-per-volume."""
    vol_like = sum(1 for lbl, _, _ in chapters if re.match(r"^(vol\.?|volume)\s*\d+", lbl.strip(), re.I))
    is_volume_entries = len(chapters) > 0 and vol_like >= max(1, len(chapters) // 2)
    if is_volume_entries:
        return [[c] for c in chapters]
    if status_str.upper() == "COMPLETED" and total_known_chapters <= short_series_max:
        return [chapters]
    return [chapters[i : i + chapters_per_volume] for i in range(0, len(chapters), chapters_per_volume)]


def process_series_sync(
    settings: Settings,
    state: SyncState,
    title: str,
    author: str,
    status_str: str,
    source_kind: str,
    suwayomi_id: int | None,
    in_auto_category: bool,
    chapters: list[tuple[str, str, Path]],
    total_known_chapters: int | None = None,
) -> SeriesInfo | None:
    if not chapters:
        return None
    slug = safe_folder_name(title)
    series_out_dir = settings.output_dir / slug
    series_cache_dir = settings.cache_dir / slug
    series_out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = series_out_dir / ".volumes.json"
    existing_meta: dict[str, dict[str, Any]] = {}
    if meta_path.exists():
        try:
            existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            existing_meta = {}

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
    new_meta: dict[str, dict[str, Any]] = {}
    valid_filenames: set[str] = set()

    for vol_idx, chunk in enumerate(chunks, start=1):
        fname = f"Vol {vol_idx:02d}{settings.vol_ext}"
        valid_filenames.add(fname)
        rel_path = f"{slug}/{fname}"
        out_path = series_out_dir / fname
        sig = compute_volume_signature(chunk, enc_cfg)
        ch_start = chunk[0][1]
        ch_end = chunk[-1][1]

        prev = existing_meta.get(fname)
        if prev and prev.get("signature") == sig and out_path.exists():
            vol = VolumeInfo(
                vol_num=vol_idx,
                filename=fname,
                rel_path=rel_path,
                disk_path=out_path,
                chapter_start_label=ch_start,
                chapter_end_label=ch_end,
                chapter_count=len(chunk),
                page_count=int(prev.get("page_count", 0)),
                size_bytes=out_path.stat().st_size,
                signature=sig,
                updated_at=float(prev.get("updated_at", out_path.stat().st_mtime)),
            )
        else:
            log.info("Building %s (%d chapters: %s..%s)...", rel_path, len(chunk), ch_start, ch_end)
            with ThreadPoolExecutor(max_workers=settings.encode_workers) as pool:
                futs = [
                    (label, pool.submit(encode_chapter_cached, path, series_cache_dir, enc_cfg))
                    for label, _, path in chunk
                ]
                encoded_chaps: list[tuple[str, list[bytes]]] = []
                for label, fut in futs:
                    pages = fut.result()
                    if pages:
                        encoded_chaps.append((label, pages))
            if not encoded_chaps:
                continue
            vol_title = (
                f"{title} - Vol {vol_idx:02d} (Ch {ch_start}-{ch_end})"
                if len(chunks) > 1
                else f"{title} (Ch {ch_start}-{ch_end})"
            )
            page_count, chap_count = write_volume(
                out_path,
                title=vol_title,
                author=author,
                chapters=encoded_chaps,
                config=enc_cfg,
            )
            vol = VolumeInfo(
                vol_num=vol_idx,
                filename=fname,
                rel_path=rel_path,
                disk_path=out_path,
                chapter_start_label=ch_start,
                chapter_end_label=ch_end,
                chapter_count=chap_count,
                page_count=page_count,
                size_bytes=out_path.stat().st_size,
                signature=sig,
                updated_at=time.time(),
            )
            log.info(
                "Built %s: %d chapters, %d pages, %.1f MB",
                rel_path,
                chap_count,
                page_count,
                vol.size_bytes / (1024 * 1024),
            )

        volumes.append(vol)
        new_meta[fname] = {
            "signature": vol.signature,
            "page_count": vol.page_count,
            "chapter_count": vol.chapter_count,
            "updated_at": vol.updated_at,
        }
        meta_path.write_text(json.dumps(new_meta, indent=2), encoding="utf-8")
        state.series_map[slug] = SeriesInfo(
            slug=slug,
            title=title,
            author=author,
            status=status_str,
            source_kind=source_kind,
            suwayomi_id=suwayomi_id,
            in_auto_category=in_auto_category,
            total_chapters=sum(v.chapter_count for v in volumes),
            volumes=list(volumes),
        )

    for old_file in list(series_out_dir.glob("Vol *.xtc")) + list(series_out_dir.glob("Vol *.xtch")):
        if old_file.name not in valid_filenames:
            old_file.unlink(missing_ok=True)

    meta_path.write_text(json.dumps(new_meta, indent=2), encoding="utf-8")
    if not volumes:
        return None
    return SeriesInfo(
        slug=slug,
        title=title,
        author=author,
        status=status_str,
        source_kind=source_kind,
        suwayomi_id=suwayomi_id,
        in_auto_category=in_auto_category,
        total_chapters=sum(v.chapter_count for v in volumes),
        volumes=volumes,
    )


async def run_sync_once(settings: Settings, state: SyncState, lock: asyncio.Lock) -> None:
    if lock.locked():
        return
    async with lock:
        state.syncing = True
        try:
            new_map: dict[str, SeriesInfo] = {}
            suwayomi_err = ""
            if settings.suwayomi_url:
                try:
                    mangas = await fetch_suwayomi_mangas(settings)
                except Exception as exc:
                    mangas = []
                    suwayomi_err = str(exc)
                    log.warning("Suwayomi fetch failed: %s", exc)
            else:
                mangas = []

            for manga in mangas:
                mdir = find_manga_download_dir(settings.downloads_dir, manga)
                if not mdir:
                    continue
                gql_chaps = (manga.get("chapters") or {}).get("nodes") or []
                matched = match_downloaded_chapters(mdir, gql_chaps)
                if not matched:
                    continue
                cats = [
                    c.get("name", "").strip().lower()
                    for c in ((manga.get("categories") or {}).get("nodes") or [])
                ]
                in_auto = bool(settings.auto_category_name) and settings.auto_category_name in cats
                info = await asyncio.to_thread(
                    process_series_sync,
                    settings,
                    state,
                    manga.get("title") or mdir.name,
                    manga.get("author") or "",
                    manga.get("status") or "ONGOING",
                    "suwayomi",
                    manga.get("id"),
                    in_auto,
                    matched,
                    len(gql_chaps) or len(matched),
                )
                if info:
                    new_map[info.slug] = info
                    state.series_map[info.slug] = info

            if settings.manual_dir.exists():
                for sdir in sorted(settings.manual_dir.iterdir(), key=lambda p: natural_sort_key(p.name)):
                    if not sdir.is_dir() or sdir.name.startswith("."):
                        continue
                    files = sorted(
                        [
                            p
                            for p in sdir.iterdir()
                            if not p.name.startswith(".")
                            and ((p.is_file() and p.suffix.lower() in SUPPORTED_CHAPTER_EXTS) or p.is_dir())
                        ],
                        key=lambda p: natural_sort_key(p.name),
                    )
                    if not files:
                        continue
                    chapters = [(p.stem if p.is_file() else p.name, str(i + 1), p) for i, p in enumerate(files)]
                    slug = safe_folder_name(sdir.name)
                    if slug in new_map:
                        continue
                    info = await asyncio.to_thread(
                        process_series_sync,
                        settings,
                        state,
                        sdir.name,
                        "",
                        "COMPLETED" if len(chapters) <= settings.short_series_max else "ONGOING",
                        "manual",
                        None,
                        False,
                        chapters,
                    )
                    if info:
                        new_map[info.slug] = info

            state.series_map = new_map
            state.last_sync_at = time.time()
            state.last_error = suwayomi_err
        except Exception as exc:
            state.last_error = str(exc)
            log.exception("Sync failed")
        finally:
            state.syncing = False
