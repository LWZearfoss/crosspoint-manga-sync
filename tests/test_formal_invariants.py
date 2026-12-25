"""Permanent formal-invariant & adversarial regression tests for crosspoint-manga-sync v3.0.0.

Codifies every arithmetic theorem formally verified in `formal/ProgressModel.lean`,
every safety/liveness invariant verified by TLC in `formal/MangaSync.tla`, and
every confirmed bug from the Systems & Sync adversarial audit (H-SYS-01 .. H-SYS-12).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.auth import SESSION_COOKIE, is_same_origin_header
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.encoder import compute_volume_signature
from crosspoint_manga_sync.plugin import build_plugin_files
from crosspoint_manga_sync.progress import (
    ChapterSpan,
    ReadingProgress,
    VolumeSnapshot,
    crosspoint_progress_path,
    page_index_from_bp,
    page_index_from_percent,
    source_page_to_xtc_screen,
    xtc_screen_to_source_page,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo, safe_folder_name
from crosspoint_manga_sync.suwayomi import (
    _allocate_unique_slug,
    _drain_pending_suwayomi_writebacks,
    _maybe_seed_suwayomi_progress,
    _sync_one_pass,
    find_manga_download_dir,
)
from crosspoint_manga_sync.suwayomi_client import (
    _SUWAYOMI_TOKENS,
    fetch_suwayomi_mangas,
    push_progress_to_suwayomi,
)


def _settings(tmp: Path, **overrides: Any) -> Settings:
    cfg_args: dict[str, Any] = {
        "suwayomi_url": "http://suwayomi.test:4567",
        "suwayomi_user": "admin",
        "suwayomi_pass": "secret",
        "suwayomi_writeback": True,
        "suwayomi_pull_progress": True,
        "web_user": "admin",
        "web_pass": "webpass123",
        "disable_web_auth": False,
        "public_url": "https://manga.example.com",
        "downloads_dir": tmp / "downloads",
        "manual_dir": tmp / "manual",
        "output_dir": tmp / "xtc",
        "cache_dir": tmp / "cache",
        "config_dir": tmp / "config",
    }
    cfg_args.update(overrides)
    for k in ("downloads_dir", "manual_dir", "output_dir", "cache_dir", "config_dir"):
        Path(cfg_args[k]).mkdir(parents=True, exist_ok=True)
    return Settings(**cfg_args)


def _mk_vol(out_dir: Path, slug: str, vol_num: int, sig: str, chaps: list[ChapterSpan], payload: bytes = b"X" * 4096) -> VolumeInfo:
    fname = f"Vol {vol_num:02d}.xtc"
    disk = out_dir / slug / fname
    disk.parent.mkdir(parents=True, exist_ok=True)
    disk.write_bytes(payload)
    st = disk.stat()
    pc = (chaps[-1].end_page + 1) if chaps else 10
    return VolumeInfo(
        vol_num=vol_num, filename=fname, rel_path=f"{slug}/{fname}", disk_path=disk,
        chapter_start_label=chaps[0].label if chaps else "",
        chapter_end_label=chaps[-1].label if chaps else "",
        chapter_count=len(chaps), page_count=pc, size_bytes=st.st_size, signature=sig,
        updated_at=time.time(), chapters=chaps, mtime_ns=st.st_mtime_ns, inode=st.st_ino,
    )


# =============================================================================
# 1. Lean 4 ProgressModel.lean Arithmetic Theorems (Formal 5A & 5B)
# =============================================================================


def test_formal_5a_screen_source_page_galois_invariants() -> None:
    """Lean 4 `galois_exact_left_inverse`, bounds, monotonicity, endpoints, and `spc == 1` clamping."""
    for P in range(1, 36):
        for S in range(1, 36):
            ch = ChapterSpan("Ch 1", "1", start_page=10, end_page=10 + S - 1, source_page_count=P)
            fs = [xtc_screen_to_source_page(ch, s) for s in range(S)]
            gs = [source_page_to_xtc_screen(ch, p) - ch.start_page for p in range(P)]
            assert all(0 <= v < P for v in fs)
            assert all(0 <= v < S for v in gs)
            assert all(fs[i] <= fs[i + 1] for i in range(S - 1))
            assert all(gs[i] <= gs[i + 1] for i in range(P - 1))
            if P >= 2 and S >= 2:
                assert fs[0] == 0 and fs[-1] == P - 1
                assert gs[0] == 0 and gs[-1] == S - 1
            if 2 <= P <= S:
                for p in range(P):
                    assert xtc_screen_to_source_page(ch, gs[p]) == p

    # spc == 1 with stale out-of-range lastPageRead=5 must clamp to ch.start_page (H-SYS-03B / 5A)
    ch1 = ChapterSpan("Ch 10.5", "10.5", 20, 22, source_page_count=1)
    assert source_page_to_xtc_screen(ch1, 5) == 20


def test_formal_5b_bp_and_percent_galois_adjoint_monotonicity() -> None:
    """Lean 4 `pageFromBpUnified_mono`, `pageFromBp_galois_connection`, & `pageFromBp_exact_roundtrip_highres`."""
    for N in (2, 3, 7, 13, 50, 99, 100, 149):
        prev_p = -1
        for bp in range(0, 10001):
            cur = page_index_from_bp(bp, N)
            assert 0 <= cur < N and cur >= prev_p
            prev_p = cur
        # Exact high-res round-trip for every page
        for p in range(N):
            bp_fwd = ((p + 1) * 10000) // N
            assert page_index_from_bp(bp_fwd, N) == p
            # Exact CrossPoint whole-percent floor agreement
            pct_fwd = ((p + 1) * 100) // N
            assert ((page_index_from_percent(pct_fwd, N) + 1) * 100) // N == pct_fwd


# =============================================================================
# 2. TLA+ MangaSync.tla Safety & Liveness Invariants (Formal 5C..5G + H-SYS-01..06)
# =============================================================================


def test_h_sys_01_graphql_html_and_null_data_never_wipe_catalog(tmp_path: Path) -> None:
    """H-SYS-01 Critical: HTTP 200 HTML / data:null raises instead of wiping catalog & deleting XTC/cache."""
    cfg = _settings(tmp_path)
    st = SyncState(cfg.state_path)
    chaps = [ChapterSpan("Ch 1", "1", 0, 9, suwayomi_chapter_id=101, source_page_count=10)]
    vol = _mk_vol(cfg.output_dir, "TestSeries", 1, "sig-1", chaps)
    st.set_series(SeriesInfo("TestSeries", "TestSeries", "Auth", "ONGOING", "suwayomi", 42, True, 1, [vol]))
    rec = ReadingProgress("TestSeries/Vol 01.xtc", "sig-1", "Ch 1", "1", 0, 5, 5, 10, time.time())

    html_resp = httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>Login</html>",
                               request=httpx.Request("POST", f"{cfg.suwayomi_url}/api/graphql"))
    null_resp = httpx.Response(200, json={"data": None},
                               request=httpx.Request("POST", f"{cfg.suwayomi_url}/api/graphql"))

    async def _run() -> None:
        _SUWAYOMI_TOKENS.clear()
        with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=html_resp)):
            await _sync_one_pass(cfg, st)
            wb = await push_progress_to_suwayomi(cfg, chaps, rec)
        assert [s.slug for s in st.list_series()] == ["TestSeries"]
        assert vol.disk_path.exists()
        assert st.last_error
        assert wb["pushed"] is False and "error" in wb
        with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=null_resp)):
            with pytest.raises(RuntimeError, match="missing 'data'"):
                await fetch_suwayomi_mangas(cfg)

    asyncio.run(_run())


def test_formal_5d_5e_h_sys_02_writeback_races_rechunk_and_zombie_gc(tmp_path: Path) -> None:
    """TLA+ `NoLostWriteback`, `DeletedSeriesWritebackGC`, H-SYS-02a/b/c (future chapters, CAS clear, name match)."""
    cfg = _settings(tmp_path, suwayomi_writeback=True, suwayomi_pull_progress=False)

    # 2A: Re-chunking never marks future unread chapters (108..110) read
    st = SyncState(tmp_path / "cfg_a" / "state.db")
    old_v2 = [ChapterSpan(f"Chapter {i}", str(i), (i - 6) * 10, (i - 6) * 10 + 9, 100 + i, 10) for i in range(6, 11)]
    live_v1 = [ChapterSpan(f"Chapter {i}", str(i), (i - 1) * 10, (i - 1) * 10 + 9, 100 + i, 10) for i in range(1, 11)]
    live_v2 = [ChapterSpan(f"Chapter {i}", str(i), (i - 11) * 10, (i - 11) * 10 + 9, 100 + i, 10) for i in range(11, 21)]
    st.set_series(SeriesInfo("M", "M", "A", "ONGOING", "suwayomi", 1, True, 20,
                             [_mk_vol(cfg.output_dir, "M", 1, "s1", live_v1), _mk_vol(cfg.output_dir, "M", 2, "s2", live_v2)]))
    st.synced_volumes["M/Vol 02.xtc"] = "s2-old"
    st.synced_volume_snapshots["M/Vol 02.xtc"] = VolumeSnapshot("s2-old", 50, tuple(old_v2))
    rec, _ = st.record_device_progress("/Manga/M/Vol 02.xtc", page_index=15, event_ts=1_700_000_100)
    assert rec is not None

    async def _ok_gql(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"data": {"ok": True}}

    with patch("crosspoint_manga_sync.suwayomi_client.suwayomi_graphql_post", side_effect=_ok_gql):
        res_2a = asyncio.run(push_progress_to_suwayomi(
            cfg, st.get_chapters_for_volume(rec.rel_path), rec,
            prior_volume_chapter_ids=st.get_prior_volume_chapter_ids(rec.rel_path),
        ))
    assert res_2a["active_chapter_id"] == 107
    assert not any(cid in res_2a["marked_read_ids"] for cid in (107, 108, 109, 110))

    # 5E / 2B: Join-semilattice outbox + compare-and-clear prevents slow Ch 3 from wiping newer Ch 5
    rec_old = ReadingProgress("M/Vol 01.xtc", "s1", "Chapter 3", "3", 2, 25, 5, 100, 1000.0)
    rec_new = ReadingProgress("M/Vol 01.xtc", "s1", "Chapter 5", "5", 4, 45, 5, 100, 2000.0)
    st.enqueue_suwayomi_writeback("M/Vol 01.xtc", rec_new)
    st.enqueue_suwayomi_writeback("M/Vol 01.xtc", rec_old)  # older must NOT overwrite newer
    assert st.clear_suwayomi_writeback("M/Vol 01.xtc", expected_updated_at=1000.0, expected_page=25) is False
    assert len(st.list_pending_suwayomi_writebacks()) == 1
    assert st.clear_suwayomi_writeback("M/Vol 01.xtc", expected_updated_at=2000.0, expected_page=45) is True
    assert st.list_pending_suwayomi_writebacks() == []

    # 5D / 2C: Shifted volume drains by chapter_name (ID 205, not index-4 ID 208) + deleted series pruned
    st_c = SyncState(tmp_path / "cfg_c" / "state.db")
    st_c.enqueue_suwayomi_writeback("Shift/Vol 01.xtc", ReadingProgress("Shift/Vol 01.xtc", "old", "Chapter 5", "5", 4, 45, 5, 100, 1000.0))
    st_c.enqueue_suwayomi_writeback("Gone/Vol 01.xtc", ReadingProgress("Gone/Vol 01.xtc", "old", "Chapter 1", "1", 0, 5, 5, 10, 1000.0))
    shifted = [ChapterSpan(f"Chapter {i}", str(i), (i - 4) * 10, (i - 4) * 10 + 9, 200 + i, 10) for i in range(4, 14)]
    st_c.set_series(SeriesInfo("Shift", "Shift", "A", "ONGOING", "suwayomi", 3, True, 10, [_mk_vol(cfg.output_dir, "Shift", 1, "new", shifted)]))
    seen_vars: list[dict[str, Any]] = []

    async def _cap(_s: Any, _q: Any, v: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        if v:
            seen_vars.append(v)
        return {"data": {"ok": True}}

    with patch("crosspoint_manga_sync.suwayomi_client.suwayomi_graphql_post", side_effect=_cap):
        asyncio.run(_drain_pending_suwayomi_writebacks(cfg, st_c))
    assert any(v.get("id") == 205 for v in seen_vars) and not any(v.get("id") == 208 for v in seen_vars)
    assert st_c.list_pending_suwayomi_writebacks() == []


def test_formal_5c_h_sys_03_04_offline_rtc_and_contiguous_seed(tmp_path: Path) -> None:
    """TLA+ `OfflineNeverRegressesOnline`, H-SYS-04 (NTP after ts=0), and H-SYS-03 (contiguous seed + bad lastPageRead)."""
    cfg = _settings(tmp_path)
    st = SyncState(cfg.state_path)
    chaps = [ChapterSpan(f"Chapter {i}", str(i), (i - 1) * 10, (i - 1) * 10 + 9, 300 + i, 10) for i in range(1, 7)]
    vol = _mk_vol(cfg.output_dir, "ClockS", 1, "sig1", chaps)
    series = SeriesInfo("ClockS", "ClockS", "A", "ONGOING", "suwayomi", 10, True, 6, [vol])
    st.set_series(series)
    st.mark_downloaded("ClockS/Vol 01.xtc", "sig1")

    # H-SYS-03: Ch 1-3 read, Ch 4 unread, Ch 5 read -> seeds at Ch 4 (page 30), never skips unread Ch 4
    meta = {tmp_path / f"c{i}.cbz": {"id": 300 + i, "isRead": i in (1, 2, 3, 5), "lastPageRead": "bad" if i == 4 else 0, "pageCount": 10} for i in range(1, 7)}
    assert _maybe_seed_suwayomi_progress(cfg, st, series, meta) is True
    p_seed = st.get_reading_progress("ClockS/Vol 01.xtc")
    assert p_seed is not None and p_seed.chapter_name == "Chapter 4" and p_seed.page_in_volume == 30

    # H-SYS-04: offline ts=0 followed by 30s-old NTP event MUST accept NTP event
    st2 = SyncState(tmp_path / "cfg2" / "state.db")
    st2.set_series(series)
    st2.mark_downloaded("ClockS/Vol 01.xtc", "sig1")
    st2.record_device_progress("/Manga/ClockS/Vol 01.xtc", event_id="off1", event_ts=0.0, page_index=5)
    rec_ntp, dup_ntp = st2.record_device_progress("/Manga/ClockS/Vol 01.xtc", event_id="ntp2", event_ts=time.time() - 30, page_index=45)
    assert not dup_ntp and rec_ntp is not None and rec_ntp.page_in_volume == 45

    # Formal 5C: later stale offline ts=0 event (page=4) MUST NOT regress RTC progress (page=45)
    rec_clob, dup_clob = st2.record_device_progress("/Manga/ClockS/Vol 01.xtc", event_id="off3", event_ts=0.0, page_index=4)
    assert dup_clob and rec_clob is not None and rec_clob.page_in_volume == 45


def test_formal_5f_5g_h_sys_05_06_sidecar_append_carry_and_suffix_probe(tmp_path: Path) -> None:
    """TLA+ `SidecarResetSafety` (5F/5G), H-SYS-05 (bundle rebuild), and H-SYS-06 (1-byte suffix probe)."""
    cfg = _settings(tmp_path, suwayomi_writeback=False)
    app = create_app(cfg, enable_background_sync=False)
    st: SyncState = app.state.sync_state
    tok = app.state.api_secret

    ch0 = [ChapterSpan("Ch 1", "1", 0, 9), ChapterSpan("Ch 2", "2", 10, 19)]
    chA = [ChapterSpan("Ch 1", "1", 0, 14), ChapterSpan("Ch 2", "2", 15, 24)]
    chB = [ChapterSpan("Ch 1", "1", 0, 14), ChapterSpan("Ch 2", "2", 15, 24), ChapterSpan("Ch 3", "3", 25, 34)]
    v0 = _mk_vol(cfg.output_dir, "S", 1, "sig0", ch0, payload=b"Z" * 16384)
    st.set_series(SeriesInfo("S", "S", "A", "ONGOING", "manual", None, True, 2, [v0]))
    st.mark_downloaded("S/Vol 01.xtc", "sig0", VolumeSnapshot("sig0", 20, tuple(ch0)))
    st.record_device_progress("/Manga/S/Vol 01.xtc", event_ts=1000.0, page_index=14)

    # 5F: mid-bundle rebuild (sig0 -> sigA staged -> live rebuilt to sigB) STILL emits progress_dest for sigA!
    vB = _mk_vol(cfg.output_dir, "S", 1, "sigB", chB, payload=b"B" * 16384)
    serB = SeriesInfo("S", "S", "A", "ONGOING", "manual", None, True, 3, [vB])
    st.set_series(serB)
    snapA = VolumeSnapshot("sigA", 25, tuple(chA))
    sidecar = st.build_sidecar_payload(serB, vB, snapshot_override=snapA)
    assert sidecar["signature"] == "sigA" and "progress_dest" in sidecar and sidecar["target_page"] == "15"

    # 5G: append-only upgrade carries forward unapplied pending_progress_reset instead of dropping it!
    st.mark_downloaded("S/Vol 01.xtc", "sigA", snapA)
    assert st.get_pending_progress_reset("S/Vol 01.xtc", signature="sigA") is not None
    st.mark_downloaded("S/Vol 01.xtc", "sigB", VolumeSnapshot("sigB", 35, tuple(chB)))
    carried = st.get_pending_progress_reset("S/Vol 01.xtc", signature="sigB")
    assert carried is not None and carried.target_page == 15

    # H-SYS-06: 1-byte suffix range probe MUST NOT mark full volume synced
    st.synced_volumes.clear()
    client = TestClient(app)
    r_tail = client.get(f"/s/{tok}/files/S/Vol 01.xtc", headers={"Range": "bytes=-1"})
    assert r_tail.status_code == 206 and not st.is_volume_synced("S/Vol 01.xtc", "sigB")


# =============================================================================
# 3. Resilience, Symlinks, Unicode, Companion Plugin & Security (H-SYS-07..11)
# =============================================================================


def test_h_sys_07_08_09_11_resilience_symlinks_unicode_and_csrf(tmp_path: Path) -> None:
    """H-SYS-07 (malformed migration & 0-byte WAL), H-SYS-08 (symlinks), H-SYS-09 (emoji/slug/NFC), H-SYS-11 (CSRF/Secure)."""
    # H-SYS-07: malformed state.json + 0-byte DB with corrupt WAL + corrupt snapshot row all recover cleanly
    for name, raw in [
        ("dup", json.dumps({"tracked_series": ["A", "A"]})),
        ("null", json.dumps({"tracked_series": None})),
        ("nan", '{"synced_volume_snapshots": {"S/Vol 01.xtc": {"signature": "s", "page_count": NaN}}}'),
    ]:
        d = tmp_path / f"mig_{name}"
        d.mkdir()
        (d / "state.json").write_text(raw, encoding="utf-8")
        SyncState(d / "state.db")
        assert not (d / "state.json").exists()

    zdir = tmp_path / "zero_wal"
    zdir.mkdir()
    zdb = zdir / "state.db"
    zdb.write_bytes(b"")
    Path(f"{zdb}-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\xff" * 4096)
    st_z = SyncState(zdb)
    st_z.set_tracked("Ok", True)
    with sqlite3.connect(str(zdb)) as conn:
        conn.execute("INSERT INTO synced_volumes VALUES ('Ok/Vol 01.xtc', 's1', '{\"page_count\":\"bad\"}')")
        conn.commit()
    assert "Ok" in SyncState(zdb).tracked_series

    # H-SYS-08: symlinked subdir detected & dangling symlink does not crash
    enc = _settings(tmp_path).to_encoder_config()
    real_d = tmp_path / "real_pages"
    real_d.mkdir()
    (real_d / "01.png").write_bytes(b"v1")
    sym_ch = tmp_path / "sym_ch"
    sym_ch.mkdir()
    (sym_ch / "pages").symlink_to(real_d)
    sig1 = compute_volume_signature([("Ch 1", "1", sym_ch)], enc)
    (real_d / "01.png").write_bytes(b"v2_modified")
    assert compute_volume_signature([("Ch 1", "1", sym_ch)], enc) != sig1
    broken = tmp_path / "broken.cbz"
    broken.symlink_to(tmp_path / "missing.cbz")
    assert len(compute_volume_signature([("Ch 1", "1", broken)], enc)) == 16

    # H-SYS-09: emoji dirs separate, lossy slugs order-independent, NFC == NFD progress path
    dl = tmp_path / "dl"
    for sym in ("⭐", "🔥"):
        (dl / "mangas" / "Src" / sym).mkdir(parents=True)
    assert find_manga_download_dir(dl, {"title": "⭐"}) != find_manga_download_dir(dl, {"title": "🔥"})
    u1: set[str] = set()
    _allocate_unique_slug("Star/Zero", "suwayomi:1:/a", u1)
    s_b1 = _allocate_unique_slug("Star:Zero", "suwayomi:2:/b", u1)
    u2: set[str] = set()
    s_b2 = _allocate_unique_slug("Star:Zero", "suwayomi:2:/b", u2)
    assert s_b1 == s_b2
    nfd_name = "Cafe\u0301"
    assert crosspoint_progress_path(f"{safe_folder_name('Café')}/Vol 01.xtc") == crosspoint_progress_path(
        f"{safe_folder_name(nfd_name)}/Vol 01.xtc"
    )

    # H-SYS-11: Secure cookie under https PUBLIC_URL, missing Origin & HTTP downgrade blocked, :443 allowed
    cfg_sec = _settings(tmp_path / "sec", public_url="https://manga.example.com", web_user="admin", web_pass="pw123")
    app = create_app(cfg_sec, enable_background_sync=False)
    client = TestClient(app, raise_server_exceptions=False)
    r_log = client.post("/login", content="username=admin&password=pw123&next=/",
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Host": "manga.example.com"},
                        follow_redirects=False)
    assert r_log.status_code == 303 and "secure" in r_log.headers.get("set-cookie", "").lower()
    ck = r_log.cookies.get(SESSION_COOKIE, "")
    assert client.post("/toggle/X/track", headers={"Host": "manga.example.com"}, cookies={SESSION_COOKIE: ck}).status_code == 403
    assert client.post("/toggle/X/track", headers={"Host": "manga.example.com", "Origin": "http://manga.example.com", "X-Forwarded-Proto": "https"},
                       cookies={SESSION_COOKIE: ck}).status_code == 403
    assert is_same_origin_header("https://manga.example.com", "manga.example.com:443", expected_scheme="https") is True


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js required for plugin.js test")
def test_h_sys_10_plugin_js_ack_error_and_partial_flush(tmp_path: Path) -> None:
    """H-SYS-10: plugin.js throws on /progress-ack HTTP 500 and flushes partial acks in finally on writeFile error."""
    cfg = _settings(tmp_path)
    pjs = tmp_path / "plugin.js"
    pjs.write_text(build_plugin_files(cfg, "tok")["plugin.js"], encoding="utf-8")
    harness = tmp_path / "h.js"
    harness.write_text(
        r"""
const fs = require('fs');
const code = fs.readFileSync(process.argv[2], 'utf8');
async function run(mode) {
  let reg = null;
  global.window = { CrossPoint: { registerPlugin(fn) { reg = fn; } } };
  eval(code);
  const acts = {}, written = [], acks = [];
  reg(null, {
    registerAction(n, f) { acts[n] = f; },
    async relay(m, u, h, b) {
      if (u.endsWith('/progress-sync')) return { status: 200, body: JSON.stringify({ resets: [
        { rel_path: 'A/Vol 01.xtc', signature: 's1', dest: '/d1', progress_b64: 'CgAAAA==' },
        { rel_path: 'B/Vol 01.xtc', signature: 's2', dest: '/d2', progress_b64: 'FAAAAA==' }
      ]})};
      if (u.endsWith('/progress-ack')) { acks.push(JSON.parse(b)); return mode === 'ack_500' ? { status: 500, body: 'err' } : { status: 200, body: '{}' }; }
      return { status: 0, body: '' };
    },
    async writeFile(d) { if (mode === 'partial' && written.length === 1) throw new Error('disk full'); written.push(d); }
  });
  try { return { ok: true, out: await acts.syncProgress(), written, acks }; }
  catch (e) { return { ok: false, err: e.message, written, acks }; }
}
(async () => console.log(JSON.stringify({ s1: await run('ack_500'), s2: await run('partial') })))();
""",
        encoding="utf-8",
    )
    res = json.loads(subprocess.check_output(["node", str(harness), str(pjs)], text=True))
    assert res["s1"]["ok"] is False  # HTTP 500 ack MUST NOT be silently swallowed
    assert res["s2"]["ok"] is False and len(res["s2"]["written"]) == 1 and len(res["s2"]["acks"]) == 1
    assert res["s2"]["acks"][0]["applied"] == [{"rel_path": "A/Vol 01.xtc", "signature": "s1"}]


def test_round2_adversarial_sync_and_outbox_regressions(tmp_path: Path) -> None:
    """Permanent synthetic regression suite covering ALL 13 Round 2 Formal & Systems Critic findings (C1..C13)."""
    from crosspoint_manga_sync.progress import (
        _norm_chapter_key,
        rel_path_from_book_path,
        resolve_volume_change_progress,
    )
    from crosspoint_manga_sync.suwayomi import _sync_one_pass, match_downloaded_chapters_with_meta

    cfg = _settings(tmp_path, suwayomi_writeback=True)

    # C1: Join-semilattice writeback outbox + product-order CAS clear preserves high-water progress across outage+re-read
    st1 = SyncState(tmp_path / "c1" / "state.db")
    r_hi = ReadingProgress("S1/Vol 01.xtc", "s1", "Chapter 5", "5", 4, 49, 9, 50, 1000.0, suwayomi_chapter_id=105)
    r_lo = ReadingProgress("S1/Vol 01.xtc", "s1", "Chapter 1", "1", 0, 5, 5, 50, 2000.0, suwayomi_chapter_id=101)
    st1.enqueue_suwayomi_writeback("S1/Vol 01.xtc", r_hi)
    st1.enqueue_suwayomi_writeback("S1/Vol 01.xtc", r_lo)
    wbs = st1.list_pending_suwayomi_writebacks()
    assert len(wbs) == 1 and wbs[0][1].page_in_volume == 49 and wbs[0][1].updated_at == 2000.0
    assert st1.clear_suwayomi_writeback("S1/Vol 01.xtc", expected_updated_at=2000.0, expected_page=5) is False
    assert len(st1.list_pending_suwayomi_writebacks()) == 1
    assert st1.clear_suwayomi_writeback("S1/Vol 01.xtc", expected_updated_at=2000.0, expected_page=49, expected_chapter_index=4) is True

    # C2: Deleted-series zombie writeback GC fires even when synced_volume_snapshots exists!
    st2 = SyncState(tmp_path / "c2" / "state.db")
    ch2 = [ChapterSpan("Ch 1", "1", 0, 9, 501, 10)]
    st2.set_series(SeriesInfo("DelS", "DelS", "A", "ONGOING", "suwayomi", 5, True, 1, [_mk_vol(cfg.output_dir, "DelS", 1, "sig1", ch2)]))
    st2.mark_downloaded("DelS/Vol 01.xtc", "sig1")
    rec2, _ = st2.record_device_progress("/Manga/DelS/Vol 01.xtc", event_ts=1000.0, page_index=5, enqueue_writeback=True)
    assert rec2 is not None and len(st2.list_pending_suwayomi_writebacks()) == 1
    st2.replace_series_map({})
    gql_calls: list[Any] = []

    async def _fail_if_called(*a: Any, **kw: Any) -> dict[str, Any]:
        gql_calls.append((a, kw))
        return {"data": {"ok": True}}

    with patch("crosspoint_manga_sync.suwayomi_client.suwayomi_graphql_post", side_effect=_fail_if_called):
        asyncio.run(_drain_pending_suwayomi_writebacks(cfg, st2, allow_gc=True))
    assert gql_calls == [] and st2.list_pending_suwayomi_writebacks() == []

    # C3: Cold-start sync while Suwayomi is unreachable MUST NOT wipe persisted writebacks
    st3_path = tmp_path / "c3" / "state.db"
    st3a = SyncState(st3_path)
    st3a.enqueue_suwayomi_writeback("Alive/Vol 01.xtc", r_hi)
    st3b = SyncState(st3_path)  # fresh cold start: series_map == {}
    with patch("crosspoint_manga_sync.suwayomi.fetch_suwayomi_mangas", side_effect=RuntimeError("refused")):
        asyncio.run(_sync_one_pass(cfg, st3b))
    assert len(st3b.list_pending_suwayomi_writebacks()) == 1

    # C4: Sticky-RTC prevents 2-step offline advance from regressing via stale offline or older RTC
    st4 = SyncState(tmp_path / "c4" / "state.db")
    ch4 = [ChapterSpan(f"Ch {i}", str(i), (i - 1) * 10, (i - 1) * 10 + 9, 400 + i, 10) for i in range(1, 5)]
    st4.set_series(SeriesInfo("StickyS", "StickyS", "A", "ONGOING", "suwayomi", 4, True, 4, [_mk_vol(cfg.output_dir, "StickyS", 1, "sig1", ch4)]))
    st4.mark_downloaded("StickyS/Vol 01.xtc", "sig1")
    st4.record_device_progress("/Manga/StickyS/Vol 01.xtc", event_id="e1", event_ts=1000.0, page_index=20)
    r_adv, dup_adv = st4.record_device_progress("/Manga/StickyS/Vol 01.xtc", event_id="e2", event_ts=0.0, page_index=25)
    assert not dup_adv and r_adv is not None and r_adv.page_in_volume == 25 and r_adv.ts_is_rtc is True
    r_reg1, dup_reg1 = st4.record_device_progress("/Manga/StickyS/Vol 01.xtc", event_id="e3", event_ts=0.0, page_index=2)
    assert dup_reg1 and r_reg1 is not None and r_reg1.page_in_volume == 25
    r_reg2, dup_reg2 = st4.record_device_progress("/Manga/StickyS/Vol 01.xtc", event_id="e4", event_ts=500.0, page_index=1)
    assert dup_reg2 and r_reg2 is not None and r_reg2.page_in_volume == 25

    # C5: Duplicate chapter names ("Extra") disambiguated by persisted suwayomi_chapter_id
    dup_ch = [
        ChapterSpan("Ch 1", "1", 0, 9, 101, 10),
        ChapterSpan("Extra", "1.5", 10, 19, 102, 10),
        ChapterSpan("Ch 2", "2", 20, 29, 103, 10),
        ChapterSpan("Ch 3", "3", 30, 39, 104, 10),
        ChapterSpan("Extra", "3.5", 40, 49, 105, 10),
    ]
    st5 = SyncState(tmp_path / "c5" / "state.db")
    st5.set_series(SeriesInfo("DupS", "DupS", "A", "ONGOING", "suwayomi", 5, True, 5, [_mk_vol(cfg.output_dir, "DupS", 1, "sig1", dup_ch)]))
    st5.mark_downloaded("DupS/Vol 01.xtc", "sig1")
    rec5, _ = st5.record_device_progress("/Manga/DupS/Vol 01.xtc", event_ts=1000.0, page_index=45)
    assert rec5 is not None and rec5.suwayomi_chapter_id == 105
    with patch("crosspoint_manga_sync.suwayomi_client.suwayomi_graphql_post", return_value={"data": {"ok": True}}):
        res5 = asyncio.run(push_progress_to_suwayomi(cfg, dup_ch, rec5))
    assert res5["active_chapter_id"] == 105 and res5["marked_read_ids"] == [101, 102, 103, 104]
    shifted_dup = [ChapterSpan(c.name, c.label, c.start_page + 5, c.end_page + 5, c.suwayomi_chapter_id, c.source_page_count) for c in dup_ch]
    rem5 = resolve_volume_change_progress(rec5, st5.synced_volume_snapshots["DupS/Vol 01.xtc"], "DupS/Vol 01.xtc", "sig2", shifted_dup, 55)
    assert rem5.target_page == 45  # second Extra (40+5), NOT first Extra (10+5=15)!

    # C6: Expired/evicted /bundle/<id>/files/... MUST NOT non-atomically mark_downloaded
    cfg6 = _settings(tmp_path / "c6", suwayomi_writeback=False)
    app6 = create_app(cfg6, enable_background_sync=False)
    st6: SyncState = app6.state.sync_state
    tok6 = app6.state.api_secret
    v6 = _mk_vol(cfg6.output_dir, "S6", 1, "sig1", [ChapterSpan("Ch 1", "1", 0, 9)], payload=b"XTC\x00" + b"Z" * 1024)
    st6.set_series(SeriesInfo("S6", "S6", "A", "ONGOING", "manual", None, True, 1, [v6]))
    with TestClient(app6) as cl6:
        r6 = cl6.get(f"/s/{tok6}/bundle/expired_id/files/S6/Vol 01.xtc")
        assert r6.status_code == 200 and st6.synced_volumes == {}

    # C7: Delayed pre-download RTC event MUST NOT clobber armed pending_progress_resets
    st7 = SyncState(tmp_path / "c7" / "state.db")
    c7a = [ChapterSpan("Ch 1", "1", 0, 9), ChapterSpan("Ch 2", "2", 10, 19)]
    c7b = [ChapterSpan("Ch 1", "1", 0, 19), ChapterSpan("Ch 2", "2", 20, 29)]
    st7.set_series(SeriesInfo("S7", "S7", "A", "ONGOING", "manual", None, True, 2, [_mk_vol(cfg.output_dir, "S7", 1, "sig1", c7a)]))
    st7.mark_downloaded("S7/Vol 01.xtc", "sig1")
    t0 = time.time() - 300.0
    st7.record_device_progress("/Manga/S7/Vol 01.xtc", event_id="t0", event_ts=t0, page_index=14)
    st7.set_series(SeriesInfo("S7", "S7", "A", "ONGOING", "manual", None, True, 2, [_mk_vol(cfg.output_dir, "S7", 1, "sig2", c7b)]))
    st7.mark_downloaded("S7/Vol 01.xtc", "sig2")
    assert st7.get_pending_progress_reset("S7/Vol 01.xtc", signature="sig2") is not None
    _, dup7 = st7.record_device_progress("/Manga/S7/Vol 01.xtc", event_id="stale_pre", event_ts=t0 + 60.0, page_index=15)
    assert dup7 is True and st7.get_pending_progress_reset("S7/Vol 01.xtc", signature="sig2") is not None

    # C8: Single-series build failure preserves existing SeriesInfo in series_map
    st8 = SyncState(tmp_path / "c8" / "state.db")
    s8_dir = cfg.downloads_dir / "mangas" / "Src" / "S8"
    s8_dir.mkdir(parents=True, exist_ok=True)
    (s8_dir / "Chapter 1.cbz").write_bytes(b"badzip")
    st8.set_series(SeriesInfo("S8", "S8", "A", "ONGOING", "suwayomi", 8, True, 1, [_mk_vol(cfg.output_dir, "S8", 1, "sig1", c7a)]))
    fake_mangas = [{"id": 8, "title": "S8", "author": "A", "status": "ONGOING", "categories": {"nodes": []}, "chapters": {"nodes": [{"id": 801, "name": "Chapter 1", "chapterNumber": 1.0, "sourceOrder": 1, "isDownloaded": True}]}}]
    with (
        patch("crosspoint_manga_sync.suwayomi.fetch_suwayomi_mangas", return_value=fake_mangas),
        patch("crosspoint_manga_sync.suwayomi.process_series_sync", side_effect=RuntimeError("bad zip")),
    ):
        asyncio.run(_sync_one_pass(cfg, st8))
    assert st8.get_series("S8") is not None

    # C9: Transactional outbox commits writeback atomically WITH record_device_progress before RPC starts
    st9 = SyncState(tmp_path / "c9" / "state.db")
    st9.set_series(SeriesInfo("S9", "S9", "A", "ONGOING", "suwayomi", 9, True, 1, [_mk_vol(cfg.output_dir, "S9", 1, "sig1", ch2)]))
    st9.mark_downloaded("S9/Vol 01.xtc", "sig1")
    st9.record_device_progress("/Manga/S9/Vol 01.xtc", event_id="tx1", event_ts=1000.0, page_index=4, enqueue_writeback=True)
    assert len(SyncState(tmp_path / "c9" / "state.db").list_pending_suwayomi_writebacks()) == 1

    # C10: _apply_self_volume_reset preserves ts_is_rtc=False on offline progress (H-SYS-04)
    st10 = SyncState(tmp_path / "c10" / "state.db")
    st10.set_series(SeriesInfo("S10", "S10", "A", "ONGOING", "manual", None, True, 2, [_mk_vol(cfg.output_dir, "S10", 1, "sig1", c7a)]))
    st10.mark_downloaded("S10/Vol 01.xtc", "sig1")
    st10.record_device_progress("/Manga/S10/Vol 01.xtc", event_id="off_a", event_ts=0.0, page_index=14)
    st10.set_series(SeriesInfo("S10", "S10", "A", "ONGOING", "manual", None, True, 2, [_mk_vol(cfg.output_dir, "S10", 1, "sig2", c7b)]))
    st10.mark_downloaded("S10/Vol 01.xtc", "sig2")
    p10 = st10.get_reading_progress("S10/Vol 01.xtc")
    assert p10 is not None and p10.ts_is_rtc is False

    # C11: match_downloaded_chapters_with_meta ranks exact-suffix over Extra substring collision
    d11 = tmp_path / "d11"
    d11.mkdir()
    (d11 / "GroupB_Chapter 1 - Extra.cbz").write_bytes(b"a")
    (d11 / "GroupB_Chapter 1.cbz").write_bytes(b"b")
    m11, _ = match_downloaded_chapters_with_meta(
        d11,
        [
            {"id": 1, "name": "Chapter 1", "chapterNumber": 1.0, "sourceOrder": 1, "isDownloaded": True, "scanlator": "GroupA"},
            {"id": 2, "name": "Chapter 1 - Extra", "chapterNumber": 1.5, "sourceOrder": 2, "isDownloaded": True, "scanlator": "GroupA"},
        ],
    )
    assert m11[0][2].name == "GroupB_Chapter 1.cbz" and m11[1][2].name == "GroupB_Chapter 1 - Extra.cbz"

    # C12: NFD book_path NFC normalization + CJK/underscore/vulgar-fraction chapter keys
    assert rel_path_from_book_path("/Manga/Cafe\u0301/Vol 01.xtc") == "Café/Vol 01.xtc"
    assert _norm_chapter_key("第01話") == _norm_chapter_key("第1話")
    assert _norm_chapter_key("Chapter_01") == _norm_chapter_key("Chapter 01")
    assert _norm_chapter_key("Ch. 1½") != _norm_chapter_key("Ch. 112")

    # C13: Legacy state.json migration preserves writebacks & last_receipt_ts, skips null synced_volumes, respects updated_at==0 ts_is_rtc
    d13 = tmp_path / "c13"
    d13.mkdir()
    (d13 / "state.json").write_text(
        json.dumps({
            "synced_volumes": {"A/Vol 01.xtc": "s1", "Null/Vol 01.xtc": None},
            "pending_suwayomi_writebacks": {"A/Vol 01.xtc": {"rec": r_hi.to_dict(), "created_at": 500.0}},
            "reading_progress": {"A/Vol 01.xtc": {"rel_path": "A/Vol 01.xtc", "volume_signature": "s1", "chapter_name": "Ch 1", "chapter_label": "1", "chapter_index": 0, "page_in_volume": 3, "page_in_chapter": 3, "total_pages": 10, "updated_at": 0.0}},
            "last_receipt_ts": 12345.0,
        }),
        encoding="utf-8",
    )
    st13 = SyncState(d13 / "state.db")
    assert "Null/Vol 01.xtc" not in st13.synced_volumes
    assert len(st13.list_pending_suwayomi_writebacks()) == 1
    assert st13._last_receipt_ts == 12345.0
    assert st13.reading_progress["A/Vol 01.xtc"].ts_is_rtc is False


def test_round3_adversarial_sync_regressions(tmp_path: Path, monkeypatch) -> None:
    """Permanent synthetic regression suite covering ALL 9 Round 3 crosspoint-manga-sync findings (F3-1..F3-9)."""
    import asyncio
    import io
    import sqlite3
    import time
    import zipfile

    from fastapi.testclient import TestClient

    from crosspoint_manga_sync.app import create_app
    from crosspoint_manga_sync.plugin import build_plugin_zip
    from crosspoint_manga_sync.progress import ChapterSpan, ReadingProgress, _norm_chapter_key
    from crosspoint_manga_sync.state import SeriesInfo, SyncState, norm_key
    from crosspoint_manga_sync.suwayomi import (
        _drain_pending_suwayomi_writebacks,
        _sync_one_pass,
        match_downloaded_chapters_with_meta,
    )

    # --- F3-1: Append-only carry-forward preserves progress_dest sidecar & bundle sort priority ---
    d1 = tmp_path / "f3_1"
    cfg1 = _settings(d1, suwayomi_writeback=False)
    app1 = create_app(cfg1, enable_background_sync=False)
    st1: SyncState = app1.state.sync_state
    tok1: str = app1.state.api_secret
    z_v1_sig0 = _mk_vol(cfg1.output_dir, "Zeta", 1, "sig0", [ChapterSpan("Ch 1", "1", 0, 14, 101, 15), ChapterSpan("Ch 2", "2", 15, 29, 102, 15)])
    st1.replace_series_map({"Zeta": SeriesInfo("Zeta", "Zeta", "", "ONGOING", "manual", None, True, 2, [z_v1_sig0])})
    st1.mark_downloaded("Zeta/Vol 01.xtc", "sig0")
    st1.record_device_progress("/Manga/Zeta/Vol 01.xtc", page_index=25, event_ts=1750000100.0)
    # Shrink -> sig1 -> mark downloaded (arms pending_progress_resets at sig1, target_page=10)
    z_v1_sig1 = _mk_vol(cfg1.output_dir, "Zeta", 1, "sig1", [ChapterSpan("Ch 1", "1", 0, 9, 101, 10), ChapterSpan("Ch 2", "2", 10, 24, 102, 15)])
    st1.replace_series_map({"Zeta": SeriesInfo("Zeta", "Zeta", "", "ONGOING", "manual", None, True, 2, [z_v1_sig1])})
    st1.mark_downloaded("Zeta/Vol 01.xtc", "sig1")
    assert st1.get_pending_progress_reset("Zeta/Vol 01.xtc", signature="sig1") is not None
    # Append Ch 3 -> sig2 + add Vol 02 + unrelated new Alpha/Vol 01
    z_v1_sig2 = _mk_vol(
        cfg1.output_dir, "Zeta", 1, "sig2",
        [ChapterSpan("Ch 1", "1", 0, 9, 101, 10), ChapterSpan("Ch 2", "2", 10, 24, 102, 15), ChapterSpan("Ch 3", "3", 25, 39, 103, 15)],
    )
    z_v2 = _mk_vol(cfg1.output_dir, "Zeta", 2, "sig_z2", [ChapterSpan("Ch 4", "4", 0, 19, 104, 20)])
    a_v1 = _mk_vol(cfg1.output_dir, "Alpha", 1, "sig_a1", [ChapterSpan("Ch 1", "1", 0, 19, 201, 20)])
    z_ser = SeriesInfo("Zeta", "Zeta", "", "ONGOING", "manual", None, True, 4, [z_v1_sig2, z_v2])
    a_ser = SeriesInfo("Alpha", "Alpha", "", "ONGOING", "manual", None, True, 1, [a_v1])
    st1.replace_series_map({"Alpha": a_ser, "Zeta": z_ser})
    sc_z1 = st1.build_sidecar_payload(z_ser, z_v1_sig2)
    assert "progress_dest" in sc_z1 and sc_z1["target_page"] == "10", f"F3-1: carry-forward dropped progress_dest: {sc_z1}"
    with TestClient(app1) as cli1:
        upd = cli1.get(f"/s/{tok1}/updates").json()
        sync_all = upd["items"][0]
        assert sync_all["files"][0] == "Zeta/Vol 01.xtc", f"F3-1: Zeta carry-forward not prioritized first: {sync_all['files']}"

    # --- F3-2: Two-pass match_downloaded_chapters_with_meta never steals another chapter's exact match ---
    d2 = tmp_path / "f3_2"
    d2.mkdir()
    (d2 / "Chapter 1 - The Awakening.cbz").write_bytes(b"a")
    (d2 / "Chapter 1 - Extra.cbz").write_bytes(b"b")
    gql2 = [
        {"id": 1, "name": "Chapter 1", "chapterNumber": 1.0, "isDownloaded": True, "scanlator": ""},
        {"id": 2, "name": "Chapter 1 - Extra", "chapterNumber": 1.5, "isDownloaded": True, "scanlator": ""},
    ]
    matched2, meta2 = match_downloaded_chapters_with_meta(d2, gql2)
    by_name2 = {p.name: meta2.get(p, {}).get("id") for _, _, p in matched2}
    assert by_name2["Chapter 1 - Extra.cbz"] == 2, f"F3-2: exact match stolen: {by_name2}"
    assert by_name2["Chapter 1 - The Awakening.cbz"] == 1, f"F3-2: fallback chapter lost: {by_name2}"

    # --- F3-3: Chapterless live volumes do NOT create permanent zombie outbox entries ---
    d3 = tmp_path / "f3_3"
    cfg3 = _settings(d3, suwayomi_writeback=True)
    app3 = create_app(cfg3, enable_background_sync=False)
    st3: SyncState = app3.state.sync_state
    tok3: str = app3.state.api_secret
    v_nc = _mk_vol(cfg3.output_dir, "NoCh", 1, "sig_nc", [])
    v_nc.page_count = 20
    st3.replace_series_map({"NoCh": SeriesInfo("NoCh", "NoCh", "", "ONGOING", "manual", None, False, 0, [v_nc])})
    with TestClient(app3) as cli3:
        r3 = cli3.post(f"/s/{tok3}/events/progress", json={"book": "/Manga/NoCh/Vol 01.xtc", "page": 5, "ts": 1750000200})
        assert r3.status_code == 200
    assert st3.list_pending_suwayomi_writebacks() == [], "F3-3: chapterless volume created zombie outbox entry!"

    # --- F3-4: Deterministic signature + ESP32 clock lag acceptance + offline ts=0 pending protection ---
    zbytes = build_plugin_zip(cfg1, tok1)
    with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
        dev_cfg = json.loads(zf.read("manga/device.json").decode("utf-8"))
    for ev_k in ("reader.session", "reader.exit", "sleep.enter"):
        assert '"signature":"{meta.signature}"' in dev_cfg["events"][ev_k]["request"]["body"]

    d4 = tmp_path / "f3_4"
    cfg4 = _settings(d4)
    st4 = SyncState(cfg4.state_path)
    v4_old = _mk_vol(cfg4.output_dir, "S4", 1, "sig_old", [ChapterSpan("Ch 1", "1", 0, 14, 1, 15), ChapterSpan("Ch 2", "2", 15, 29, 2, 15)])
    st4.replace_series_map({"S4": SeriesInfo("S4", "S4", "", "ONGOING", "manual", None, False, 2, [v4_old])})
    st4.mark_downloaded("S4/Vol 01.xtc", "sig_old")
    t_now = time.time()
    st4.record_device_progress("/Manga/S4/Vol 01.xtc", page_index=20, event_ts=t_now - 300.0)
    v4_new = _mk_vol(cfg4.output_dir, "S4", 1, "sig_new", [ChapterSpan("Ch 1", "1", 0, 9, 1, 10), ChapterSpan("Ch 2", "2", 10, 29, 2, 20)])
    st4.replace_series_map({"S4": SeriesInfo("S4", "S4", "", "ONGOING", "manual", None, False, 2, [v4_new])})
    st4.mark_downloaded("S4/Vol 01.xtc", "sig_new")
    # Delayed offline ts=0 event without signature must NOT clobber armed pending_progress_resets!
    _, dup_off4 = st4.record_device_progress("/Manga/S4/Vol 01.xtc", page_index=18, event_ts=0.0)
    assert dup_off4 is True and st4.get_pending_progress_reset("S4/Vol 01.xtc", signature="sig_new") is not None
    # Stale old-signature event must NOT clobber even with newer clock!
    _, dup_old_sig = st4.record_device_progress("/Manga/S4/Vol 01.xtc", page_index=22, event_ts=t_now + 10.0, event_signature="sig_old")
    assert dup_old_sig is True and st4.get_pending_progress_reset("S4/Vol 01.xtc", signature="sig_new") is not None
    # Genuine post-download RTC event lagging server clock by 30s MUST succeed!
    rec_lag, dup_lag = st4.record_device_progress("/Manga/S4/Vol 01.xtc", page_index=25, event_ts=t_now - 30.0)
    assert dup_lag is False and rec_lag is not None and rec_lag.page_in_volume == 25
    assert st4.get_pending_progress_reset("S4/Vol 01.xtc", signature="sig_new") is None

    # --- F3-5: Clean full sync prunes orphaned synced_volume_snapshots / synced_volumes / pending_progress_resets ---
    d5 = tmp_path / "f3_5"
    cfg5 = _settings(d5, suwayomi_writeback=True)
    st5 = SyncState(cfg5.state_path)
    v5 = _mk_vol(cfg5.output_dir, "DelS", 1, "sig_d5", [ChapterSpan("Ch 1", "1", 0, 19, 9999, 20)])
    st5.replace_series_map({"DelS": SeriesInfo("DelS", "DelS", "", "ONGOING", "suwayomi", 55, False, 1, [v5])})
    st5.mark_downloaded("DelS/Vol 01.xtc", "sig_d5")

    async def _empty_mangas(_cfg):
        return []

    monkeypatch.setattr("crosspoint_manga_sync.suwayomi.fetch_suwayomi_mangas", _empty_mangas)
    asyncio.run(_sync_one_pass(cfg5, st5))
    assert "DelS/Vol 01.xtc" not in st5.synced_volume_snapshots
    assert "DelS/Vol 01.xtc" not in st5.synced_volumes
    # Also verify drain clears a manually planted chapterless entry when allow_gc=True
    st5.enqueue_suwayomi_writeback("NoCh/Vol 01.xtc", ReadingProgress("NoCh/Vol 01.xtc", "s", "", "", 0, 1, 1, 10, 1.0, "e"))
    asyncio.run(_drain_pending_suwayomi_writebacks(cfg5, st5, allow_gc=True))
    assert st5.list_pending_suwayomi_writebacks() == []

    # --- F3-6: Corrupt non-integer suwayomi_chapter_id in SQLite must NOT crash SyncState.__init__ ---
    d6 = tmp_path / "f3_6"
    st6 = SyncState(d6 / "state.db")
    st6.reading_progress["S6/Vol 01.xtc"] = ReadingProgress("S6/Vol 01.xtc", "s6", "Ch 1", "1", 0, 3, 3, 20, 100.0, "e", True, 100.0, 42)
    st6.save()
    with sqlite3.connect(d6 / "state.db") as conn6:
        conn6.execute("UPDATE reading_progress SET suwayomi_chapter_id = 'not_an_int'")
        conn6.commit()
    st6_reloaded = SyncState(d6 / "state.db")
    assert st6_reloaded.reading_progress["S6/Vol 01.xtc"].suwayomi_chapter_id is None

    # --- F3-7: Vulgar fractions never collide across spaces or in state.norm_key ---
    assert _norm_chapter_key("Ch. 1 ½") == "ch1.5" == _norm_chapter_key("Ch. 1½") != _norm_chapter_key("Ch. 15")
    assert _norm_chapter_key("Extra ½") == "extra0.5" != _norm_chapter_key("Extra 5")
    assert norm_key("Ch. 1½") == "ch1.5" == norm_key("Ch. 1 ½") != norm_key("Ch. 112")
    assert norm_key("Extra ½") == "extra0.5" != norm_key("Extra 5")

    # --- F3-8: Unsynced live_vol rebuild preserves Sticky-RTC and blocks offline regression ---
    d8 = tmp_path / "f3_8"
    cfg8 = _settings(d8)
    st8 = SyncState(cfg8.state_path)
    v8a = _mk_vol(cfg8.output_dir, "S8", 1, "sig1", [ChapterSpan("Ch 1", "1", 0, 29, 1, 30)])
    st8.replace_series_map({"S8": SeriesInfo("S8", "S8", "", "ONGOING", "manual", None, False, 1, [v8a])})
    st8.record_device_progress("/Manga/S8/Vol 01.xtc", page_index=20, event_ts=1750000500.0)
    v8b = _mk_vol(cfg8.output_dir, "S8", 1, "sig2", [ChapterSpan("Ch 1", "1", 0, 29, 1, 30), ChapterSpan("Ch 2", "2", 30, 49, 2, 20)])
    st8.replace_series_map({"S8": SeriesInfo("S8", "S8", "", "ONGOING", "manual", None, False, 2, [v8b])})
    rec8, dup8 = st8.record_device_progress("/Manga/S8/Vol 01.xtc", page_index=5, event_ts=0.0)
    assert dup8 is True and rec8 is not None and rec8.page_in_volume == 20 and rec8.ts_is_rtc is True

    # --- F3-9: _join_writeback_locked preserves rec.ts_is_rtc=True when cur wins on position ---
    d9 = tmp_path / "f3_9"
    st9 = SyncState(d9 / "state.db")
    st9.enqueue_suwayomi_writeback(
        "S9/Vol 01.xtc",
        ReadingProgress("S9/Vol 01.xtc", "s", "Ch 2", "2", 1, 25, 5, 40, 1750000100.0, "e", ts_is_rtc=False, rtc_updated_at=0.0),
    )
    st9.enqueue_suwayomi_writeback(
        "S9/Vol 01.xtc",
        ReadingProgress("S9/Vol 01.xtc", "s", "Ch 1", "1", 0, 10, 10, 40, 1750000200.0, "e", ts_is_rtc=True, rtc_updated_at=1750000200.0),
    )
    joined9 = st9.list_pending_suwayomi_writebacks()[0][1]
    assert joined9.page_in_volume == 25 and joined9.ts_is_rtc is True and joined9.rtc_updated_at == 1750000200.0


def test_round4_adversarial_sync_regressions(tmp_path: Path) -> None:
    """Permanent synthetic regression suite covering ALL 3 Round 4 crosspoint-manga-sync findings (F4-1..F4-3) + device.json.example."""
    from fastapi.testclient import TestClient

    from crosspoint_manga_sync.app import create_app
    from crosspoint_manga_sync.progress import ChapterSpan
    from crosspoint_manga_sync.state import SeriesInfo, SyncState
    from crosspoint_manga_sync.suwayomi import match_downloaded_chapters_with_meta

    # --- F4-1: Cold-start webhook before initial sync MUST NOT wipe durable outbox; chapterless Vol 02 never enqueued ---
    d1 = tmp_path / "f4_1"
    cfg1 = _settings(d1, suwayomi_writeback=True)
    # Pre-seed SQLite with a downloaded volume snapshot (simulating a server restart before first sync populates series_map)
    st1_pre = SyncState(cfg1.state_path)
    op_v1 = _mk_vol(cfg1.output_dir, "PirateSaga", 1, "sig_op1", [ChapterSpan("Ch 1", "1", 0, 19, 101, 20)])
    op_v2 = _mk_vol(cfg1.output_dir, "PirateSaga", 2, "sig_op2", [ChapterSpan("Ch 2", "2", 0, 19, None, 20)])
    st1_pre.replace_series_map({"PirateSaga": SeriesInfo("PirateSaga", "PirateSaga", "", "ONGOING", "suwayomi", 88, False, 2, [op_v1, op_v2])})
    st1_pre.mark_downloaded("PirateSaga/Vol 01.xtc", "sig_op1")
    st1_pre.mark_downloaded("PirateSaga/Vol 02.xtc", "sig_op2")
    # Cold restart: new app with empty series_map -> webhooks for BOTH Vol 01 (with ID) and Vol 02 (needs prior_ids) stay queued!
    app1 = create_app(cfg1, enable_background_sync=False)
    st1: SyncState = app1.state.sync_state
    tok1: str = app1.state.api_secret
    with TestClient(app1) as cli1:
        r_cold1 = cli1.post(f"/s/{tok1}/events/progress", json={"book": "/Manga/PirateSaga/Vol 01.xtc", "page": 12, "ts": 1750000100})
        r_cold2 = cli1.post(f"/s/{tok1}/events/progress", json={"book": "/Manga/PirateSaga/Vol 02.xtc", "page": 8, "ts": 1750000105})
        assert r_cold1.status_code == 200 and r_cold2.status_code == 200
    assert {k for k, _ in st1.list_pending_suwayomi_writebacks()} == {
        "PirateSaga/Vol 01.xtc",
        "PirateSaga/Vol 02.xtc",
    }, f"F4-1a: cold-start webhook wiped its own durable outbox: {st1.list_pending_suwayomi_writebacks()}"
    # Reload from SQLite to confirm durability across restart
    st1_re = SyncState(cfg1.state_path)
    assert {k for k, _ in st1_re.list_pending_suwayomi_writebacks()} == {
        "PirateSaga/Vol 01.xtc",
        "PirateSaga/Vol 02.xtc",
    }, "F4-1a: cold-start outbox not persisted to SQLite!"

    # Chapterless Vol 02 alongside chaptered Vol 01 in a Suwayomi series MUST NOT enqueue a zombie outbox entry!
    v_ch = _mk_vol(cfg1.output_dir, "MixS", 1, "sig_m1", [ChapterSpan("Ch 1", "1", 0, 19, 101, 20)])
    v_noch = _mk_vol(cfg1.output_dir, "MixS", 2, "sig_m2", [])
    v_noch.page_count = 20
    st1.replace_series_map({"MixS": SeriesInfo("MixS", "MixS", "", "ONGOING", "suwayomi", 77, False, 1, [v_ch, v_noch])})
    with TestClient(app1) as cli1:
        r_nc = cli1.post(f"/s/{tok1}/events/progress", json={"book": "/Manga/MixS/Vol 02.xtc", "page": 5, "ts": 1750000200})
        assert r_nc.status_code == 200
    wb_keys = [k for k, _ in st1.list_pending_suwayomi_writebacks()]
    assert "MixS/Vol 02.xtc" not in wb_keys, f"F4-1b: chapterless Vol 02 created zombie outbox entry: {wb_keys}"

    # --- F4-2: OfflineNeverRegressesOnline still holds after an acked volume_change_revert ---
    d2 = tmp_path / "f4_2"
    cfg2 = _settings(d2)
    st2 = SyncState(cfg2.state_path)
    v2_old = _mk_vol(cfg2.output_dir, "S2", 1, "sig_old", [ChapterSpan("Ch 1", "1", 0, 14, 1, 15), ChapterSpan("Ch 2", "2", 15, 29, 2, 15)])
    st2.replace_series_map({"S2": SeriesInfo("S2", "S2", "", "ONGOING", "manual", None, False, 2, [v2_old])})
    st2.mark_downloaded("S2/Vol 01.xtc", "sig_old")
    st2.record_device_progress("/Manga/S2/Vol 01.xtc", page_index=25, event_ts=1750000500.0)
    # Shrink -> sig_new -> mark_downloaded (arms pending reset) -> ack reset (sets source_event="volume_change_revert", page=10, ts_is_rtc=True)
    v2_new = _mk_vol(cfg2.output_dir, "S2", 1, "sig_new", [ChapterSpan("Ch 1", "1", 0, 9, 1, 10), ChapterSpan("Ch 2", "2", 10, 24, 2, 15)])
    st2.replace_series_map({"S2": SeriesInfo("S2", "S2", "", "ONGOING", "manual", None, False, 2, [v2_new])})
    st2.mark_downloaded("S2/Vol 01.xtc", "sig_new")
    st2.ack_progress_reset("S2/Vol 01.xtc", signature="sig_new")
    assert st2.reading_progress["S2/Vol 01.xtc"].source_event == "volume_change_revert"
    assert st2.reading_progress["S2/Vol 01.xtc"].page_in_volume == 10
    # Backward offline ts=0 event (page=5) MUST be rejected!
    rec2, dup2 = st2.record_device_progress("/Manga/S2/Vol 01.xtc", page_index=5, event_ts=0.0, event_signature="sig_new")
    assert dup2 is True and rec2 is not None and rec2.page_in_volume == 10, f"F4-2: offline ts=0 regressed volume_change_revert: {rec2}"

    # --- F4-3: Pass-2 global best-score ranking never lets Chapter 1 steal TeamX_Chapter 1 - Extra.cbz ---
    d3 = tmp_path / "f4_3"
    d3.mkdir()
    (d3 / "TeamX_Chapter 1 - Extra.cbz").write_bytes(b"e")
    (d3 / "TeamX_Chapter 1 - The Awakening.cbz").write_bytes(b"a")
    gql3 = [
        {"id": 1, "name": "Chapter 1", "chapterNumber": 1.0, "isDownloaded": True, "scanlator": ""},
        {"id": 2, "name": "Chapter 1 - Extra", "chapterNumber": 1.5, "isDownloaded": True, "scanlator": ""},
    ]
    matched3, meta3 = match_downloaded_chapters_with_meta(d3, gql3)
    by_name3 = {p.name: meta3.get(p, {}).get("id") for _, _, p in matched3}
    assert by_name3["TeamX_Chapter 1 - Extra.cbz"] == 2, f"F4-3: Pass-2 stole scanlator-prefixed suffix match: {by_name3}"
    assert by_name3["TeamX_Chapter 1 - The Awakening.cbz"] == 1, f"F4-3: Chapter 1 lost fallback file: {by_name3}"

    # --- Housekeeping: crosspoint-plugin/manga/device.json.example stays in sync with plugin.py signature ---
    example_path = Path(__file__).resolve().parents[1] / "crosspoint-plugin" / "manga" / "device.json.example"
    ex_cfg = json.loads(example_path.read_text(encoding="utf-8"))
    for ev_k in ("reader.session", "reader.exit", "sleep.enter"):
        assert '"signature":"{meta.signature}"' in ex_cfg["events"][ev_k]["request"]["body"], f"device.json.example missing signature on {ev_k}"


def test_critic_r2_state_atomicity_and_config_bit_depth(tmp_path: Path) -> None:
    """Permanent regressions for Critic R2 m-5 (atomic progress-bin target), m-6 (SQLite rollback), m-7 (bit_depth)."""
    import sqlite3

    # m-7: XTC_BIT_DEPTH rejects invalid values instead of coercing to 2
    for bad_bd in ("0", "3", "-1"):
        with pytest.raises(ValueError, match="XTC_BIT_DEPTH"):
            Settings.from_env({"XTC_BIT_DEPTH": bad_bd})
    assert Settings.from_env({"XTC_BIT_DEPTH": "1"}).xtc_bit_depth == 1
    assert Settings.from_env({"XTC_BIT_DEPTH": "2"}).xtc_bit_depth == 2

    # m-5 & m-6: atomic resolve_progress_bin_target + in-memory state stays untouched on SQLite OperationalError
    cfg = _settings(tmp_path / "r2_atom")
    st = SyncState(cfg.state_path)
    ch = [ChapterSpan("Ch 1", "1", 0, 9, 101, 10), ChapterSpan("Ch 2", "2", 10, 19, 102, 10)]
    v1 = _mk_vol(cfg.output_dir, "AtomS", 1, "sig1", ch)
    st.set_series(SeriesInfo("AtomS", "AtomS", "A", "ONGOING", "suwayomi", 10, False, 2, [v1]))
    st.mark_downloaded("AtomS/Vol 01.xtc", "sig1")
    st.record_device_progress("/Manga/AtomS/Vol 01.xtc", event_id="e0", event_ts=1000.0, page_index=5, enqueue_writeback=True)

    # Atomic progress-bin target check
    pg, msig = st.resolve_progress_bin_target("AtomS/Vol 01.xtc", 99)
    assert pg == 19 and msig is None

    # Inject OperationalError across every persistent mutator -> memory MUST remain unchanged!
    def _boom(*_a: Any, **_kw: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with patch.object(st._store, "upsert_reading_progress", side_effect=_boom):
        with pytest.raises(sqlite3.OperationalError):
            st.record_device_progress("/Manga/AtomS/Vol 01.xtc", event_id="e_fail", event_ts=2000.0, page_index=15, enqueue_writeback=True)
    assert st.reading_progress["AtomS/Vol 01.xtc"].page_in_volume == 5
    assert "e_fail" not in st._seen_event_ids

    with patch.object(st._store, "set_tracked_slug", side_effect=_boom):
        with pytest.raises(sqlite3.OperationalError):
            st.set_tracked("AtomS", False)
    assert "AtomS" in st.tracked_series and "AtomS/Vol 01.xtc" in st.synced_volumes

    with patch.object(st._store, "save_payload", side_effect=_boom):
        with pytest.raises(sqlite3.OperationalError):
            st.mark_downloaded("AtomS/Vol 01.xtc", "sig_uncommitted")
    assert st.synced_volumes["AtomS/Vol 01.xtc"] == "sig1"

    with patch.object(st._store, "delete_writeback", side_effect=_boom):
        with pytest.raises(sqlite3.OperationalError):
            st.clear_suwayomi_writeback("AtomS/Vol 01.xtc")
    assert "AtomS/Vol 01.xtc" in st.pending_suwayomi_writebacks



