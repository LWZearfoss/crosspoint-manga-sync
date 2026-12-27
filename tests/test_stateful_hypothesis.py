"""Hypothesis property-based & stateful model-checking tests for SyncState, BundleTracker, and Range parsing."""

from __future__ import annotations

import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from crosspoint_manga_sync.progress import (
    ChapterSpan,
    VolumeSnapshot,
    decode_progress_bin,
    encode_progress_bin,
    page_index_from_bp,
    page_index_from_percent,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo
from crosspoint_manga_sync.transfers import BundleTracker, parse_single_byte_range


@settings(max_examples=80, deadline=None)
@given(
    file_size=st.integers(min_value=1, max_value=10_000_000),
    start=st.integers(min_value=0, max_value=10_000_000),
    span=st.integers(min_value=0, max_value=1_000_000),
)
def test_hypothesis_parse_single_byte_range_invariants(file_size: int, start: int, span: int) -> None:
    """Every parsed byte range must produce valid in-bounds inclusive indices or 416 invalid."""
    end = start + span
    kind, s, e = parse_single_byte_range(f"bytes={start}-{end}", file_size)
    if start >= file_size:
        assert kind == "invalid"
    else:
        assert kind == "partial"
        assert s == start
        assert e == min(end, file_size - 1)
        assert 0 <= s <= e < file_size

    kind_open, s2, e2 = parse_single_byte_range(f"bytes={start}-", file_size)
    if start >= file_size:
        assert kind_open == "invalid"
    else:
        assert kind_open == "partial" and s2 == start and e2 == file_size - 1

    suffix = max(1, span)
    kind_suf, s3, e3 = parse_single_byte_range(f"bytes=-{suffix}", file_size)
    assert kind_suf == "partial"
    assert e3 == file_size - 1
    assert s3 == max(0, file_size - suffix)
    assert (e3 - s3 + 1) == min(suffix, file_size)


@settings(max_examples=80, deadline=None)
@given(
    page_count=st.integers(min_value=1, max_value=5000),
    bp=st.integers(min_value=0, max_value=10000),
    pct=st.integers(min_value=0, max_value=100),
)
def test_hypothesis_progress_codec_and_bounds(page_count: int, bp: int, pct: int) -> None:
    """progress.bin uint32 codec round-trips exactly and bp/percent inversion always stays in [0, page_count - 1]."""
    p_bp = page_index_from_bp(bp, page_count)
    p_pct = page_index_from_percent(pct, page_count)
    assert 0 <= p_bp < page_count
    assert 0 <= p_pct < page_count
    assert decode_progress_bin(encode_progress_bin(p_bp)) == p_bp
    assert decode_progress_bin(encode_progress_bin(p_pct)) == p_pct


class _SyncProgressStateMachine(RuleBasedStateMachine):
    """Stateful model checker verifying SyncState + BundleTracker across arbitrary rebuilds, reads, drops & reloads."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "state.json"
        self.state = SyncState(self.state_path)
        self.tracker = BundleTracker()
        self.slug = "ModelManga"
        self.ch_pages: list[int] = [4, 4, 4, 4]
        self.ch_per_vol = 2
        self.ver = 1
        self.event_seq = 0
        self.max_ts = 1000.0
        self._rebuild_catalog()

    def teardown(self) -> None:
        self._tmp.cleanup()

    def _rebuild_catalog(self) -> None:
        vols: list[VolumeInfo] = []
        idx = 0
        vnum = 1
        while idx < len(self.ch_pages):
            chunk = self.ch_pages[idx : idx + self.ch_per_vol]
            spans: list[ChapterSpan] = []
            cur = 0
            for j, n_p in enumerate(chunk):
                cnum = idx + j + 1
                spans.append(ChapterSpan(f"Chapter {cnum}", str(cnum), cur, cur + n_p - 1))
                cur += n_p
            sig = f"sig-v{vnum}-c{idx + 1}..{idx + len(chunk)}-p{'_'.join(str(x) for x in chunk)}"
            rel = f"{self.slug}/Vol {vnum:02d}.xtc"
            vols.append(
                VolumeInfo(
                    vol_num=vnum,
                    filename=f"Vol {vnum:02d}.xtc",
                    rel_path=rel,
                    disk_path=self.root / rel,
                    chapter_start_label=str(idx + 1),
                    chapter_end_label=str(idx + len(chunk)),
                    chapter_count=len(chunk),
                    page_count=cur,
                    size_bytes=cur * 4096,
                    signature=sig,
                    updated_at=float(self.ver),
                    chapters=spans,
                )
            )
            idx += len(chunk)
            vnum += 1
        self.ver += 1
        self.state.replace_series_map(
            {
                self.slug: SeriesInfo(
                    slug=self.slug,
                    title="Model Manga",
                    author="Tester",
                    status="ONGOING",
                    source_kind="manual",
                    suwayomi_id=None,
                    in_auto_category=True,
                    total_chapters=len(self.ch_pages),
                    volumes=vols,
                )
            }
        )

    @rule(extra_pages=st.integers(min_value=2, max_value=8))
    def append_chapter(self, extra_pages: int) -> None:
        if len(self.ch_pages) < 10:
            self.ch_pages.append(extra_pages)
            self._rebuild_catalog()

    @rule(ch_idx=st.integers(min_value=0, max_value=9), delta=st.integers(min_value=-2, max_value=4))
    def shift_chapter_pages(self, ch_idx: int, delta: int) -> None:
        if ch_idx < len(self.ch_pages):
            self.ch_pages[ch_idx] = max(2, min(16, self.ch_pages[ch_idx] + delta))
            self._rebuild_catalog()

    @rule(ch_per_vol=st.sampled_from([2, 3, 4]))
    def rechunk_volumes(self, ch_per_vol: int) -> None:
        self.ch_per_vol = ch_per_vol
        self._rebuild_catalog()

    @rule(vol_pick=st.integers(min_value=0, max_value=4), bp=st.integers(min_value=0, max_value=10000), stale=st.booleans())
    def record_read_event(self, vol_pick: int, bp: int, stale: bool) -> None:
        s = self.state.get_series(self.slug)
        if not s or not s.volumes:
            return
        vol = s.volumes[vol_pick % len(s.volumes)]
        self.event_seq += 1
        ts = max(1.0, self.max_ts - 50.0) if stale else (self.max_ts + 10.0)
        if not stale:
            self.max_ts = ts
        self.state.record_device_progress(
            f"/Manga/{vol.rel_path}",
            event_id=f"ev-{self.event_seq}",
            event_ts=ts,
            progress_bp=bp,
            source_event="reader.session",
        )

    @rule(abort_before_commit=st.booleans())
    def download_pending_bundle(self, abort_before_commit: bool) -> None:
        s = self.state.get_series(self.slug)
        if not s or not s.volumes:
            return
        pending = self.state.pending_volumes_for_series(s)
        if not pending:
            return
        base, files = self.tracker.build_download_spec("https://sync.example.com", "tok", pending)
        before_synced = dict(self.state.synced_volumes)
        if len(pending) == 1:
            if not abort_before_commit:
                v = pending[0]
                self.state.mark_downloaded(
                    v.rel_path,
                    v.signature,
                    VolumeSnapshot(v.signature, v.page_count, tuple(v.chapters)),
                )
            return

        bid = base.split("/bundle/")[1].split("/files/")[0]
        if abort_before_commit:
            # Stage only the first volume and abort (simulates mid-bundle Wi-Fi drop!)
            v0 = pending[0]
            self.tracker.stage_volume(
                bid, v0.rel_path, v0.signature, VolumeSnapshot(v0.signature, v0.page_count, tuple(v0.chapters))
            )
            assert self.state.synced_volumes == before_synced
            return

        for v in pending:
            self.tracker.stage_volume(
                bid, v.rel_path, v.signature, VolumeSnapshot(v.signature, v.page_count, tuple(v.chapters))
            )
        sentinel = files[-1]
        vol_rel = sentinel[:-len(".meta.json")] if sentinel.endswith(".meta.json") else sentinel
        status, _ = self.tracker.serve_or_commit_bundle_sidecar(bid, sentinel, vol_rel, self.state, is_head=False)
        assert status == "ok"

    @rule()
    def ack_all_pending_resets(self) -> None:
        for item in self.state.all_pending_progress_resets():
            self.state.ack_progress_reset(item["rel_path"], item["signature"])

    @rule()
    def crash_and_reload_from_disk(self) -> None:
        s_map = dict(self.state.series_map)
        prev_synced = dict(self.state.synced_volumes)
        prev_prog = {k: (v.page_in_volume, v.chapter_name, v.updated_at) for k, v in self.state.reading_progress.items()}
        self.state = SyncState(self.state_path)
        self.state.replace_series_map(s_map)
        assert self.state.synced_volumes == prev_synced
        assert {k: (v.page_in_volume, v.chapter_name, v.updated_at) for k, v in self.state.reading_progress.items()} == prev_prog

    @invariant()
    def check_state_invariants(self) -> None:
        # 1. Every ReadingProgress has valid page bounds & non-negative timestamp
        for rp, prog in self.state.reading_progress.items():
            assert rp and "/" in rp
            assert 0 <= prog.page_in_volume < max(1, prog.total_pages)
            assert prog.updated_at >= 0.0
        # 2. `/progress-sync` ONLY emits resets for currently downloaded (signature-matched) volumes
        for item in self.state.all_pending_progress_resets():
            rel = item["rel_path"]
            assert self.state.synced_volumes.get(rel) == item["signature"]
            assert item["target_page"] >= 0
        # 3. Core AGENTS.md §1.2 oracle: append-only keeps exact page; prefix-shift reverts to chapter start_page!
        series = self.state.get_series(self.slug)
        if series is not None:
            for vol in series.volumes:
                prog = self.state.reading_progress.get(vol.rel_path)
                old_snap = self.state.synced_volume_snapshots.get(vol.rel_path)
                if prog is None or old_snap is None or old_snap.signature != prog.volume_signature:
                    continue
                remap = self.state.remap_for_volume(series, vol)
                sidecar = self.state.build_sidecar_payload(series, vol)
                assert sidecar["manga_sync_id"] == vol.rel_path
                if vol.signature == prog.volume_signature:
                    assert remap.needs_reset is False
                elif (
                    prog.chapter_index < len(old_snap.chapters)
                    and prog.chapter_index < len(vol.chapters)
                    and all(
                        old_snap.chapters[i].name == vol.chapters[i].name
                        and old_snap.chapters[i].start_page == vol.chapters[i].start_page
                        and old_snap.chapters[i].end_page == vol.chapters[i].end_page
                        for i in range(prog.chapter_index + 1)
                    )
                ):
                    # Append-only growth on this volume (unless a strictly newer sibling migrated into it)
                    if remap.target_chapter == prog.chapter_name:
                        assert remap.needs_reset is False
                elif remap.needs_reset and remap.target_rel_path == vol.rel_path and remap.target_page is not None:
                    # Layout change MUST revert strictly to the first page (`start_page`) of the target chapter!
                    assert any(c.start_page == remap.target_page for c in vol.chapters)


TestSyncStateMachine = _SyncProgressStateMachine.TestCase
TestSyncStateMachine.settings = settings(max_examples=35, stateful_step_count=20, deadline=None)
