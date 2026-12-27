"""Thin encoding, XTC chapter inspection, and volume-signature bridge to komapress."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable
from pathlib import Path

from crosspoint_manga_sync.komapress_native import (
    EncoderConfig,
    build_xtc_volume,
    get_or_encode_chapter_cached,
    inspect_xtc,
    is_hybrid_available,
    natural_sort_key,
)
from crosspoint_manga_sync.progress import ChapterSpan


def _dir_sig_entries(root: Path) -> list[str]:
    """Walk `root` following symlinked subdirectories safely (cycle-guarded by (dev, ino), skipping dangling links)."""
    entries: list[str] = []
    visited: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        cur = Path(dirpath)
        try:
            dst = os.stat(cur)
        except OSError:
            dirnames[:] = []
            continue
        key = (dst.st_dev, dst.st_ino)
        if key in visited:
            dirnames[:] = []
            continue
        visited.add(key)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(f for f in filenames if not f.startswith(".")):
            fp = cur / fname
            try:
                st = fp.stat()
            except OSError:
                continue
            entries.append(f"{fp.relative_to(root).as_posix()}:{st.st_size}:{st.st_mtime_ns}")
    entries.sort()
    return entries


def compute_volume_signature(
    items: list[tuple[str, str, Path]],
    config: EncoderConfig,
) -> str:
    """Deterministic signature combining komapress encoder/container settings and input chapter mtimes/sizes."""
    container_flags = (
        f"pb={int(config.progress_bar)}:{config.progress_bar_height}:"
        f"pbs={int(config.progress_bar_skip_cover)}:"
        f"pn={int(config.page_numbers)}:th={int(config.embed_thumbnail)}:"
        f"cp={int(config.footer_corner_pad)}:hyb={int(is_hybrid_available())}"
    )
    h = hashlib.sha1(f"komapress:{config.cache_signature()}:{container_flags}\n".encode("utf-8"))
    for label, _, p in items:
        if p.is_dir():
            sig = ",".join(_dir_sig_entries(p))
        else:
            try:
                st = p.stat()
                sig = f"{st.st_size}:{st.st_mtime_ns}"
            except OSError:
                sig = "missing"
        h.update(f"{label}|{p.name}|{sig}\n".encode("utf-8", errors="ignore"))
    return h.hexdigest()[:16]


def encode_chapter_cached(
    source_path: Path,
    cache_dir: Path,
    config: EncoderConfig,
    *,
    workers: int = 1,
    is_first_chapter: bool = True,
) -> list[bytes]:
    return get_or_encode_chapter_cached(
        source_path,
        cache_dir,
        config=config,
        workers=workers,
        is_first_chapter=is_first_chapter,
    )


def write_volume(
    output_path: Path,
    title: str,
    author: str,
    chapters: Iterable[tuple[str, list[bytes]]],
    config: EncoderConfig,
) -> tuple[int, int]:
    return build_xtc_volume(
        output_path,
        title=title,
        author=author,
        chapters=chapters,
        config=config,
    )


def inspect_volume_chapters(
    xtc_path: Path,
    short_labels: list[str] | None = None,
) -> list[ChapterSpan]:
    """Read 0-indexed inclusive chapter page spans from an existing `.xtc`/`.xtch` volume."""
    try:
        meta = inspect_xtc(xtc_path)
    except Exception:
        return []
    spans: list[ChapterSpan] = []
    for idx, ch in enumerate(meta.chapters):
        lbl = short_labels[idx] if short_labels and idx < len(short_labels) else str(idx + 1)
        spans.append(
            ChapterSpan(
                name=ch.name,
                label=lbl,
                start_page=max(0, int(ch.start_page)),
                end_page=max(0, int(ch.end_page)),
            )
        )
    return spans


__all__ = [
    "compute_volume_signature",
    "encode_chapter_cached",
    "inspect_volume_chapters",
    "inspect_xtc",
    "natural_sort_key",
    "write_volume",
]
