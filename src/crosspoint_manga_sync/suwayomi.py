"""Suwayomi GraphQL discovery, chapter-to-disk matching, and komapress volume packaging."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from komapress import inspect_xtc

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import (
    compute_volume_signature,
    encode_chapter_cached,
    inspect_volume_chapters,
    natural_sort_key,
    write_volume,
)
from crosspoint_manga_sync.progress import ChapterSpan
from crosspoint_manga_sync.state import (
    SeriesInfo,
    SyncState,
    VolumeInfo,
    atomic_write_text,
    norm_key,
    safe_folder_name,
)

log = logging.getLogger("crosspoint-manga-sync")

SUPPORTED_CHAPTER_EXTS = (".cbz", ".zip", ".epub", ".cbr", ".pdf")

SUWAYOMI_QUERY = """
{ mangas(condition: { inLibrary: true }) { nodes {
  id title author status
  source { id name displayName }
  categories { nodes { id name } }
  chapters { nodes { id name chapterNumber sourceOrder isDownloaded scanlator } }
} } }
"""


_SUWAYOMI_LOGIN_Q = (
    "mutation ($username: String!, $password: String!) "
    "{ login(input: { username: $username, password: $password }) { accessToken refreshToken } }"
)
_SUWAYOMI_REFRESH_Q = "mutation ($refreshToken: String!) { refreshToken(input: { refreshToken: $refreshToken }) { accessToken } }"
_SUWAYOMI_TOKENS: dict[tuple[str, str, str], tuple[str, str]] = {}


def _safe_json_dict(resp: httpx.Response) -> dict[str, Any] | None:
    try:
        val = resp.json()
    except ValueError:
        return None
    return val if isinstance(val, dict) else None


def _suwayomi_cache_key(settings: Settings) -> tuple[str, str, str]:
    pw_hash = hashlib.sha256(settings.suwayomi_pass.encode("utf-8")).hexdigest()
    return (settings.suwayomi_url, settings.suwayomi_user, pw_hash)


async def _acquire_suwayomi_jwt(client: httpx.AsyncClient, settings: Settings) -> str | None:
    """Authenticate against Suwayomi `UI_LOGIN` GraphQL auth (refreshing before full re-login)."""
    key, gql_url = _suwayomi_cache_key(settings), f"{settings.suwayomi_url}/api/graphql"
    cached = _SUWAYOMI_TOKENS.get(key)
    if cached and cached[1]:
        r_ref = await client.post(gql_url, json={"query": _SUWAYOMI_REFRESH_Q, "variables": {"refreshToken": cached[1]}})
        body = (_safe_json_dict(r_ref) or {}) if r_ref.status_code == 200 else {}
        ref_obj = (body.get("data") or {}).get("refreshToken") if isinstance(body.get("data"), dict) else None
        tok = ref_obj.get("accessToken") if isinstance(ref_obj, dict) else None
        if tok:
            _SUWAYOMI_TOKENS[key] = (tok, cached[1])
            return tok

    r_log = await client.post(
        gql_url,
        json={"query": _SUWAYOMI_LOGIN_Q, "variables": {"username": settings.suwayomi_user, "password": settings.suwayomi_pass}},
    )
    body = (_safe_json_dict(r_log) or {}) if r_log.status_code == 200 else {}
    log_obj = (body.get("data") or {}).get("login") if isinstance(body.get("data"), dict) else None
    access_tok = (log_obj.get("accessToken") or "") if isinstance(log_obj, dict) else ""
    refresh_tok = (log_obj.get("refreshToken") or "") if isinstance(log_obj, dict) else ""
    if access_tok:
        _SUWAYOMI_TOKENS[key] = (access_tok, refresh_tok)
        return access_tok
    _SUWAYOMI_TOKENS.pop(key, None)
    return None


def _is_graphql_unauthorized(resp: httpx.Response, payload: dict[str, Any] | None) -> bool:
    if resp.status_code == 401:
        return True
    errs = payload.get("errors") if isinstance(payload, dict) else None
    return isinstance(errs, list) and any(
        isinstance(e, dict) and "unauthorized" in str(e.get("message") or "").lower() for e in errs
    )


async def fetch_suwayomi_mangas(settings: Settings) -> list[dict[str, Any]]:
    if not settings.suwayomi_url:
        return []
    gql_url, key = f"{settings.suwayomi_url}/api/graphql", _suwayomi_cache_key(settings)
    has_creds = bool(settings.suwayomi_user or settings.suwayomi_pass)
    basic_hdr = (
        f"Basic {base64.b64encode(f'{settings.suwayomi_user}:{settings.suwayomi_pass}'.encode()).decode()}"
        if has_creds else ""
    )
    cached = _SUWAYOMI_TOKENS.get(key)
    used_bearer = bool(cached and cached[0])
    headers: dict[str, str] = {"Authorization": f"Bearer {cached[0]}"} if used_bearer else (
        {"Authorization": basic_hdr} if basic_hdr else {}
    )

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(gql_url, json={"query": SUWAYOMI_QUERY}, headers=headers)
        payload = _safe_json_dict(resp)
        if has_creds and _is_graphql_unauthorized(resp, payload):
            tok = await _acquire_suwayomi_jwt(client, settings)
            if tok:
                resp = await client.post(gql_url, json={"query": SUWAYOMI_QUERY}, headers={"Authorization": f"Bearer {tok}"})
            elif used_bearer and basic_hdr:
                resp = await client.post(gql_url, json={"query": SUWAYOMI_QUERY}, headers={"Authorization": basic_hdr})
            payload = _safe_json_dict(resp)
        resp.raise_for_status()
        payload = payload or {}
        if "errors" in payload:
            raise RuntimeError(f"Suwayomi GraphQL error: {payload['errors']}")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        mangas = data.get("mangas") if isinstance(data.get("mangas"), dict) else {}
        return mangas.get("nodes") or []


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


def match_downloaded_chapters(manga_dir: Path, gql_chapters: list[dict[str, Any]]) -> list[tuple[str, str, Path]]:
    """Return ordered list of (chapter_label, short_num_label, path) for downloaded chapters."""
    entries = sorted(
        (
            p
            for p in manga_dir.iterdir()
            if not p.name.startswith(".")
            and ((p.is_file() and p.suffix.lower() in SUPPORTED_CHAPTER_EXTS) or p.is_dir())
        ),
        key=lambda p: natural_sort_key(p.name),
    )
    if not entries:
        return []

    by_norm: dict[str, Path] = {}
    for p in entries:
        stem = p.stem if p.is_file() else p.name
        nk_stem = norm_key(stem)
        if nk_stem:
            by_norm.setdefault(nk_stem, p)

    dl_chaps = [c for c in gql_chapters if c.get("isDownloaded")]
    dl_chaps.sort(key=lambda c: (float(c.get("chapterNumber") or 0), int(c.get("sourceOrder") or 0)))

    matched: list[tuple[str, str, Path]] = []
    used_paths: set[Path] = set()

    for ch in dl_chaps:
        cname = ch.get("name") or ""
        scanlator = (ch.get("scanlator") or "").strip()
        cnum = ch.get("chapterNumber")
        valid_num = isinstance(cnum, (int, float)) and not isinstance(cnum, bool) and math.isfinite(float(cnum)) and cnum >= 0
        short_num = (
            f"{int(cnum)}"
            if valid_num and float(cnum).is_integer()
            else (f"{cnum:g}" if valid_num else cname[:16])
        )
        candidates = []
        if scanlator:
            candidates.append(f"{scanlator}_{cname}")
            candidates.append(f"{scanlator} {cname}")
        candidates.append(cname)

        found: Path | None = None
        for cand in candidates:
            key = norm_key(cand)
            if key and key in by_norm and by_norm[key] not in used_paths:
                found = by_norm[key]
                break
        if found is None:
            nk = norm_key(cname)
            if len(nk) >= 2:
                for key, path in by_norm.items():
                    if path not in used_paths and (_safe_substring_match(nk, key) or _safe_substring_match(key, nk)):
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
            backup = meta_path.with_suffix(f".corrupt.{int(time.time())}")
            os.replace(meta_path, backup)
        return {}


def _try_load_cached_volume(
    prev: dict[str, Any] | None,
    *,
    vol_idx: int,
    fname: str,
    rel_path: str,
    out_path: Path,
    sig: str,
    chunk: list[tuple[str, str, Path]],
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

    page_count = 0
    try:
        raw_pc = prev.get("page_count")
        if raw_pc is not None and not isinstance(raw_pc, bool):
            page_count = int(raw_pc)
    except (TypeError, ValueError):
        page_count = 0

    updated_at = st.st_mtime
    try:
        raw_ua = prev.get("updated_at")
        if raw_ua is not None and not isinstance(raw_ua, bool):
            parsed_ua = float(raw_ua)
            if math.isfinite(parsed_ua):
                updated_at = parsed_ua
    except (TypeError, ValueError):
        updated_at = st.st_mtime

    vol_chaps: list[ChapterSpan] = []
    raw_chaps = prev.get("chapters")
    if isinstance(raw_chaps, list) and raw_chaps:
        try:
            vol_chaps = [ChapterSpan.from_dict(c) for c in raw_chaps if isinstance(c, dict)]
        except (TypeError, ValueError):
            vol_chaps = []
    if not vol_chaps:
        vol_chaps = inspect_volume_chapters(out_path, [c[1] for c in chunk])

    if page_count <= 0:
        try:
            page_count = int(inspect_xtc(out_path).page_count)
        except Exception:
            page_count = 0
    if page_count <= 0:
        return None

    return VolumeInfo(
        vol_num=vol_idx,
        filename=fname,
        rel_path=rel_path,
        disk_path=out_path,
        chapter_start_label=chunk[0][1],
        chapter_end_label=chunk[-1][1],
        chapter_count=len(chunk),
        page_count=page_count,
        size_bytes=st.st_size,
        signature=sig,
        updated_at=updated_at,
        chapters=vol_chaps,
    )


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
            existing_meta.get(fname),
            vol_idx=vol_idx,
            fname=fname,
            rel_path=rel_path,
            out_path=out_path,
            sig=sig,
            chunk=chunk,
        )
        if vol is None:
            log.info("Building %s (%d chapters: %s..%s)...", rel_path, len(chunk), ch_start, ch_end)
            chap_workers = max(1, min(settings.encode_workers, len(chunk)))
            page_workers = max(1, settings.encode_workers // chap_workers)
            with ThreadPoolExecutor(max_workers=chap_workers) as pool:
                futs = [
                    (
                        label,
                        short_lbl,
                        pool.submit(encode_chapter_cached, path, series_cache_dir, enc_cfg, workers=page_workers),
                    )
                    for label, short_lbl, path in chunk
                ]
                encoded_chaps: list[tuple[str, list[bytes]]] = []
                vol_chaps: list[ChapterSpan] = []
                cur_page = 0
                for label, short_lbl, fut in futs:
                    pages = fut.result()
                    if pages:
                        encoded_chaps.append((label, pages))
                        vol_chaps.append(
                            ChapterSpan(
                                name=label,
                                label=short_lbl,
                                start_page=cur_page,
                                end_page=cur_page + len(pages) - 1,
                            )
                        )
                        cur_page += len(pages)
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
                chapters=vol_chaps,
            )
            log.info(
                "Built %s: %d chapters, %d pages, %.1f MB",
                rel_path,
                chap_count,
                page_count,
                vol.size_bytes / (1024 * 1024),
            )

        volumes.append(vol)
        meta_entry = {
            "signature": vol.signature,
            "page_count": vol.page_count,
            "chapter_count": vol.chapter_count,
            "updated_at": vol.updated_at,
            "chapters": [c.to_dict() for c in vol.chapters],
        }
        working_meta[fname] = meta_entry
        final_meta[fname] = meta_entry
        atomic_write_text(meta_path, json.dumps(working_meta, indent=2, allow_nan=False))
        # Publish incrementally while preserving not-yet-rebuilt later volumes in live catalog!
        merged_vols = list(volumes) + [
            v for fn, v in existing_by_name.items() if fn not in {x.filename for x in volumes}
        ]
        merged_vols.sort(key=lambda v: v.vol_num)
        state.set_series(
            SeriesInfo(
                slug=slug,
                title=title,
                author=author,
                status=status_str,
                source_kind=source_kind,
                suwayomi_id=suwayomi_id,
                in_auto_category=in_auto_category,
                total_chapters=sum(v.chapter_count for v in merged_vols),
                volumes=merged_vols,
            )
        )

    for old_file in list(series_out_dir.glob("Vol *.xtc")) + list(series_out_dir.glob("Vol *.xtch")):
        if old_file.name not in valid_filenames:
            old_file.unlink(missing_ok=True)

    atomic_write_text(meta_path, json.dumps(final_meta, indent=2, allow_nan=False))
    if not volumes:
        return None
    final_info = SeriesInfo(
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
    state.set_series(final_info)
    return final_info


async def run_sync_once(settings: Settings, state: SyncState, lock: asyncio.Lock) -> None:
    if lock.locked():
        return
    async with lock:
        state.syncing = True
        try:
            new_map: dict[str, SeriesInfo] = {}
            errors: list[str] = []
            suwayomi_err = ""
            if settings.suwayomi_url:
                try:
                    mangas = await fetch_suwayomi_mangas(settings)
                except Exception as exc:
                    mangas = []
                    suwayomi_err = str(exc)
                    errors.append(suwayomi_err)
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
                title = manga.get("title") or mdir.name
                try:
                    info = await asyncio.to_thread(
                        process_series_sync,
                        settings,
                        state,
                        title,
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
                except Exception as exc:
                    log.exception("Failed to sync Suwayomi series %s", title)
                    errors.append(f"{title}: {exc}")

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
                    try:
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
                    except Exception as exc:
                        log.exception("Failed to sync manual series %s", sdir.name)
                        errors.append(f"{sdir.name}: {exc}")

            if suwayomi_err:
                # Preserve previously discovered Suwayomi series during transient Suwayomi outages
                for existing in state.list_series():
                    if existing.source_kind == "suwayomi" and existing.slug not in new_map:
                        new_map[existing.slug] = existing

            state.replace_series_map(new_map)
            state.last_sync_at = time.time()
            state.last_error = "; ".join(errors)
        except Exception as exc:
            state.last_error = str(exc)
            log.exception("Sync failed")
        finally:
            state.syncing = False
