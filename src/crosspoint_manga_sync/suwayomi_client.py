"""Suwayomi GraphQL client: Basic/JWT auth, library discovery, and two-way progress writeback."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import weakref
from collections.abc import Sequence
from typing import Any

import httpx

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import (
    ChapterSpan,
    ReadingProgress,
    _find_matching_chapter,
    xtc_screen_to_source_page,
)

log = logging.getLogger("crosspoint-manga-sync")

SUWAYOMI_QUERY = """
{ mangas(condition: { inLibrary: true }) { nodes {
  id title author status
  source { id name displayName }
  categories { nodes { id name } }
  chapters { nodes { id name chapterNumber sourceOrder pageCount isDownloaded isRead lastPageRead scanlator } }
} } }
"""

_SUWAYOMI_LOGIN_Q = (
    "mutation ($username: String!, $password: String!) "
    "{ login(input: { username: $username, password: $password }) { accessToken refreshToken } }"
)
_SUWAYOMI_REFRESH_Q = (
    "mutation ($refreshToken: String!) { refreshToken(input: { refreshToken: $refreshToken }) { accessToken } }"
)
_SUWAYOMI_UPDATE_CHAPTERS_Q = (
    "mutation ($ids: [Int!]!, $isRead: Boolean!) "
    "{ updateChapters(input: { ids: $ids, patch: { isRead: $isRead } }) { chapters { id isRead } } }"
)
_SUWAYOMI_UPDATE_CHAPTER_Q = (
    "mutation ($id: Int!, $lastPageRead: Int!, $isRead: Boolean!) "
    "{ updateChapter(input: { id: $id, patch: { lastPageRead: $lastPageRead, isRead: $isRead } }) "
    "{ chapter { id isRead lastPageRead } } }"
)
_SUWAYOMI_UPDATE_CHAPTER_PAGE_Q = (
    "mutation ($id: Int!, $lastPageRead: Int!) "
    "{ updateChapter(input: { id: $id, patch: { lastPageRead: $lastPageRead } }) "
    "{ chapter { id isRead lastPageRead } } }"
)

_SUWAYOMI_TOKENS: dict[tuple[str, str, str], tuple[str, str]] = {}
_AUTH_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _auth_lock_for(key: tuple[str, str, str]) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _AUTH_LOCKS.setdefault(loop, {})
    lock = per_loop.get(key)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[key] = lock
    return lock


def _safe_json_dict(resp: httpx.Response) -> dict[str, Any] | None:
    try:
        val = resp.json()
    except ValueError:
        return None
    return val if isinstance(val, dict) else None


def _suwayomi_cache_key(settings: Settings) -> tuple[str, str, str]:
    pw_hash = hashlib.sha256(settings.suwayomi_pass.encode("utf-8")).hexdigest()
    return (settings.suwayomi_url, settings.suwayomi_user, pw_hash)


async def _acquire_suwayomi_jwt(client: httpx.AsyncClient, settings: Settings, failed_tok: str = "") -> str | None:
    """Authenticate against Suwayomi `UI_LOGIN` GraphQL auth (serialized per credential key to avoid refresh storms)."""
    key, gql_url = _suwayomi_cache_key(settings), f"{settings.suwayomi_url}/api/graphql"
    async with _auth_lock_for(key):
        cached = _SUWAYOMI_TOKENS.get(key)
        if cached and cached[0] and cached[0] != failed_tok:
            return cached[0]
        if cached and cached[1]:
            r_ref = await client.post(
                gql_url, json={"query": _SUWAYOMI_REFRESH_Q, "variables": {"refreshToken": cached[1]}}
            )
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


async def suwayomi_graphql_post(
    settings: Settings,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Execute a Suwayomi GraphQL query/mutation with automatic Basic Auth + UI_LOGIN JWT fallback."""
    gql_url = f"{settings.suwayomi_url}/api/graphql"
    key = _suwayomi_cache_key(settings)
    has_creds = bool(settings.suwayomi_user or settings.suwayomi_pass)
    basic_hdr = (
        f"Basic {base64.b64encode(f'{settings.suwayomi_user}:{settings.suwayomi_pass}'.encode()).decode()}"
        if has_creds
        else ""
    )
    cached = _SUWAYOMI_TOKENS.get(key)
    bearer_tok = cached[0] if cached is not None and cached[0] else ""
    used_bearer = bool(bearer_tok)
    headers: dict[str, str] = (
        {"Authorization": f"Bearer {bearer_tok}"}
        if used_bearer
        else ({"Authorization": basic_hdr} if basic_hdr else {})
    )
    req_body: dict[str, Any] = {"query": query}
    if variables is not None:
        req_body["variables"] = variables

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(gql_url, json=req_body, headers=headers)
        payload = _safe_json_dict(resp)
        if has_creds and _is_graphql_unauthorized(resp, payload):
            tok = await _acquire_suwayomi_jwt(client, settings, failed_tok=bearer_tok)
            if tok:
                resp = await client.post(gql_url, json=req_body, headers={"Authorization": f"Bearer {tok}"})
            elif used_bearer and basic_hdr:
                resp = await client.post(gql_url, json=req_body, headers={"Authorization": basic_hdr})
            payload = _safe_json_dict(resp)
        resp.raise_for_status()
        if payload is None:
            ctype = resp.headers.get("content-type", "unknown")
            raise RuntimeError(f"Suwayomi GraphQL returned non-JSON response ({ctype})")
        if payload.get("errors"):
            raise RuntimeError(f"Suwayomi GraphQL error: {payload['errors']}")
        if not isinstance(payload.get("data"), dict):
            raise RuntimeError("Suwayomi GraphQL response missing 'data' object")
        return payload


async def fetch_suwayomi_mangas(settings: Settings) -> list[dict[str, Any]]:
    if not settings.suwayomi_url:
        return []
    payload = await suwayomi_graphql_post(settings, SUWAYOMI_QUERY)
    raw_mangas = payload["data"].get("mangas")
    if not isinstance(raw_mangas, dict) or not isinstance(raw_mangas.get("nodes"), list):
        raise RuntimeError("Suwayomi GraphQL response missing 'data.mangas.nodes'")
    return raw_mangas["nodes"]


async def push_progress_to_suwayomi(
    settings: Settings,
    chapters: Sequence[ChapterSpan],
    rec: ReadingProgress,
    *,
    prior_volume_chapter_ids: Sequence[int] = (),
) -> dict[str, Any]:
    """Write CrossPoint reading progress back to Suwayomi (marks prior chapters read, never downgrades isRead)."""
    if not settings.suwayomi_writeback or not settings.suwayomi_url or not chapters:
        return {"pushed": False, "reason": "disabled"}

    matched = (
        _find_matching_chapter(
            chapters, rec.chapter_name, rec.chapter_label,
            target_chapter_id=rec.suwayomi_chapter_id, preferred_index=rec.chapter_index,
        )
        if (rec.suwayomi_chapter_id or rec.chapter_name or rec.chapter_label)
        else None
    )
    idx = matched[0] if matched is not None else max(0, min(len(chapters) - 1, int(rec.chapter_index)))
    raw_prior = [int(cid) for cid in prior_volume_chapter_ids if int(cid) > 0] + [
        int(ch.suwayomi_chapter_id) for ch in chapters[:idx]
        if ch.suwayomi_chapter_id is not None and int(ch.suwayomi_chapter_id) > 0
    ]
    # Exclude active AND all future chapters in this volume so re-chunking never marks unread chapters read (H-SYS-02a)
    cur_and_future = {
        int(ch.suwayomi_chapter_id) for ch in chapters[idx:]
        if ch.suwayomi_chapter_id is not None and int(ch.suwayomi_chapter_id) > 0
    }
    prior_ids = [cid for cid in dict.fromkeys(raw_prior) if cid not in cur_and_future]
    active_ch = chapters[idx]
    active_id = int(active_ch.suwayomi_chapter_id) if (active_ch.suwayomi_chapter_id and int(active_ch.suwayomi_chapter_id) > 0) else None
    if not prior_ids and active_id is None:
        return {"pushed": False, "reason": "no_suwayomi_chapter_ids"}

    active_is_read = bool(
        (rec.page_in_volume >= active_ch.end_page) if matched is None else (rec.page_in_chapter >= max(0, active_ch.end_page - active_ch.start_page))
    )
    last_page = xtc_screen_to_source_page(active_ch, rec.page_in_chapter)

    try:
        if prior_ids:
            await suwayomi_graphql_post(settings, _SUWAYOMI_UPDATE_CHAPTERS_Q, {"ids": prior_ids, "isRead": True}, timeout=10.0)
        if active_id is not None:
            q = _SUWAYOMI_UPDATE_CHAPTER_Q if active_is_read else _SUWAYOMI_UPDATE_CHAPTER_PAGE_Q
            v = {"id": active_id, "lastPageRead": last_page, **({"isRead": True} if active_is_read else {})}
            await suwayomi_graphql_post(settings, q, v, timeout=10.0)
    except Exception as exc:
        log.warning("Suwayomi progress writeback failed for %s: %s", rec.rel_path, exc)
        return {"pushed": False, "error": str(exc)}

    log.info("Suwayomi writeback for %s: marked %d prior chapter(s) read, active id=%s lastPageRead=%d isRead=%s",
             rec.rel_path, len(prior_ids), active_id, last_page, active_is_read)
    return {
        "pushed": True, "marked_read_ids": prior_ids, "active_chapter_id": active_id,
        "active_is_read": active_is_read, "last_page_read": last_page,
    }
