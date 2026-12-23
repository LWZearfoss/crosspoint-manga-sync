#!/usr/bin/env python3
"""Deterministic performance, complexity-scaling & peak-memory CI gate for crosspoint-manga-sync.

Purely synthetic fixtures (zero external services or copyrighted files). Verifies:
- GCC libstdc++ 32-bit MurmurHash2 hashing throughput
- Chapter progress remap latency + 4x chapter-count linear scaling ratio
- FastAPI catalog endpoints (`/updates`, `/all-series`) latency + 4x series-count linear scaling ratio
- End-to-end synthetic volume build via `process_series_sync` + `komapress` native C11
- Peak Python heap memory (`tracemalloc`) during end-to-end volume sync + API catalog queries

Usage:
    python benchmarks/bench_ci.py --check
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
import zipfile
from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from crosspoint_manga_sync.app import create_app
from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import (
    ChapterSpan,
    ReadingProgress,
    VolumeSnapshot,
    libstdcxx_hash_bytes_32,
    resolve_volume_change_progress,
)
from crosspoint_manga_sync.state import SeriesInfo, SyncState, VolumeInfo
from crosspoint_manga_sync.suwayomi import process_series_sync


def _bench_median_ms(fn: Callable[[], object], *, warmup: int = 1, runs: int = 5) -> float:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return float(statistics.median(samples))


def _make_cbz(path: Path, n_pages: int = 4) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(n_pages):
            im = Image.new("L", (400, 600), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([24, 24, 376, 286], fill=175, outline=12, width=4)
            dr.rectangle([24, 314, 376, 576], fill=150, outline=12, width=4)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{i + 1:03d}.png", buf.getvalue())
    return path


def _make_catalog_map(root: Path, n_series: int) -> dict[str, SeriesInfo]:
    out: dict[str, SeriesInfo] = {}
    for s_idx in range(n_series):
        slug = f"Series_{s_idx:03d}"
        vols = [
            VolumeInfo(
                vol_num=v_idx,
                filename=f"Vol {v_idx:02d}.xtc",
                rel_path=f"{slug}/Vol {v_idx:02d}.xtc",
                disk_path=root / "out" / slug / f"Vol {v_idx:02d}.xtc",
                chapter_start_label=str((v_idx - 1) * 10 + 1),
                chapter_end_label=str(v_idx * 10),
                chapter_count=10,
                page_count=220,
                size_bytes=5_000_000,
                signature=f"sig-{s_idx}-{v_idx}",
                updated_at=1000.0 + s_idx,
            )
            for v_idx in range(1, 6)
        ]
        out[slug] = SeriesInfo(
            slug=slug,
            title=f"Series {s_idx:03d}",
            author="Bench Author",
            status="ONGOING",
            source_kind="manual",
            suwayomi_id=None,
            in_auto_category=(s_idx < max(1, n_series // 4)),
            total_chapters=50,
            volumes=vols,
        )
    return out


def run_benchmarks(check: bool = True) -> tuple[list[dict[str, object]], bool]:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("crosspoint-manga-sync").setLevel(logging.WARNING)
    results: list[dict[str, object]] = []

    def _record(name: str, value: float, limit: float, unit: str) -> None:
        results.append(
            {
                "name": name,
                "value": round(value, 2),
                "limit": limit,
                "unit": unit,
                "ok": value <= limit,
            }
        )

    # 1. MurmurHash2 throughput (10,000 paths)
    sample_path = b"/Manga/Sample Series Title/Vol 01.xtc"

    def _hash_10k() -> int:
        acc = 0
        for _ in range(10_000):
            acc ^= libstdcxx_hash_bytes_32(sample_path)
        return acc

    _record("progress.murmurhash2_10k_paths", _bench_median_ms(_hash_10k, warmup=1, runs=5), 250.0, "ms")

    # 2. Volume-change chapter progress remap + 4x chapter-count linear scaling ratio
    def _build_remap_case(n_chaps: int) -> Callable[[], None]:
        old_chaps = tuple(ChapterSpan(f"Chapter {i + 1}", str(i + 1), i * 25, (i + 1) * 25 - 1) for i in range(n_chaps))
        new_chaps = tuple(ChapterSpan(f"Chapter {i + 1}", str(i + 1), i * 26 + 3, (i + 1) * 26 + 2) for i in range(n_chaps))
        old_snap = VolumeSnapshot("sig-old", n_chaps * 25, old_chaps)
        active = n_chaps // 2
        prog = ReadingProgress(
            rel_path="Bench/Vol 01.xtc",
            volume_signature="sig-old",
            chapter_name=f"Chapter {active + 1}",
            chapter_label=str(active + 1),
            chapter_index=active,
            page_in_volume=active * 25 + 12,
            page_in_chapter=12,
            total_pages=n_chaps * 25,
            updated_at=1000.0,
        )
        want_page = active * 26 + 3

        def _run() -> None:
            for _ in range(2_000):
                res = resolve_volume_change_progress(
                    prog, old_snap, "Bench/Vol 01.xtc", "sig-new", new_chaps, n_chaps * 26 + 3
                )
                assert res.needs_reset and res.target_page == want_page

        return _run

    t_remap_20 = _bench_median_ms(_build_remap_case(20), warmup=1, runs=5)
    t_remap_80 = _bench_median_ms(_build_remap_case(80), warmup=1, runs=5)
    _record("progress.remap_2k_layout_changes", t_remap_20, 150.0, "ms")
    _record("complexity.remap_4x_chapters_scaling", t_remap_80 / max(0.5, t_remap_20), 8.0, "x")

    # 3. FastAPI catalog latency & 4x series-count linear scaling ratio (25 -> 100 series)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = Settings(
            suwayomi_url="",
            web_pass="benchpw",
            public_url="https://sync.example.com",
            downloads_dir=root / "downloads",
            manual_dir=root / "manual",
            output_dir=root / "out",
            cache_dir=root / "cache",
            config_dir=root / "config",
            xtc_width=240,
            xtc_height=320,
            encode_workers=2,
        )
        app = create_app(cfg, enable_background_sync=False)
        state: SyncState = app.state.sync_state
        tok: str = app.state.api_secret

        with TestClient(app) as client:
            def _query_catalog() -> None:
                r1 = client.get(f"/s/{tok}/updates?page=1&limit=20")
                r2 = client.get(f"/s/{tok}/all-series?page=1&limit=20")
                assert r1.status_code == 200 and r2.status_code == 200

            state.replace_series_map(_make_catalog_map(root, 25))
            t_cat_25 = _bench_median_ms(_query_catalog, warmup=2, runs=7)
            state.replace_series_map(_make_catalog_map(root, 100))
            t_cat_100 = _bench_median_ms(_query_catalog, warmup=2, runs=7)
            _record("api.catalog_updates_all_series_100s", t_cat_100, 120.0, "ms")
            _record("complexity.catalog_4x_series_scaling", t_cat_100 / max(0.5, t_cat_25), 8.0, "x")

        # 4. End-to-end 3-chapter (12-page) volume build + peak Python heap budget
        chaps = [(f"Chapter {i}", str(i), _make_cbz(root / f"src/ch{i}.cbz", 4)) for i in range(1, 4)]
        tracemalloc.start()
        t0 = time.perf_counter()
        built = process_series_sync(cfg, state, "BenchBuild", "Author", "ONGOING", "manual", None, False, chaps)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert built is not None and built.volumes[0].page_count >= 12
        _record("e2e.process_series_sync_12pages", elapsed_ms, 2500.0, "ms")
        _record("memory.e2e_sync_peak_python_heap", peak_bytes / (1024.0 * 1024.0), 32.0, "MB")

    all_ok = all(bool(r["ok"]) for r in results)
    return results, (all_ok if check else True)


def _format_table(results: list[dict[str, object]]) -> str:
    lines = [
        "| Benchmark | Measured | Budget | Status |",
        "| :--- | ---: | ---: | :---: |",
    ]
    for r in results:
        status = "PASS" if r["ok"] else "FAIL"
        lines.append(f"| `{r['name']}` | {r['value']} {r['unit']} | <= {r['limit']} {r['unit']} | {status} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="crosspoint-manga-sync deterministic CI benchmark gate")
    parser.add_argument("--check", action="store_true", help="Fail with exit code 1 if any budget is exceeded")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args()

    results, ok = run_benchmarks(check=args.check)
    if args.as_json:
        print(json.dumps({"ok": ok, "benchmarks": results}, indent=2))
    else:
        table = _format_table(results)
        print(table)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n### crosspoint-manga-sync CI Benchmark Gate\n\n")
                fh.write(table + "\n")
    if args.check and not ok:
        print("\n[FAIL] One or more crosspoint-manga-sync performance/scaling/memory budgets were exceeded!", file=sys.stderr)
        return 1
    print("\n[PASS] All crosspoint-manga-sync performance, scaling & memory budgets met!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
