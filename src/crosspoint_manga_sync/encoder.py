"""Thin encoding, XTC chapter inspection, and volume-signature bridge to komapress."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from komapress import (
    EncoderConfig,
    build_xtc_volume,
    get_or_encode_chapter_cached,
    inspect_xtc,
    natural_sort_key,
)

from crosspoint_manga_sync.progress import ChapterSpan


def compute_volume_signature(
    items: list[tuple[str, str, Path]],
    config: EncoderConfig,
) -> str:
    """Deterministic signature combining komapress encoder/container settings and input chapter mtimes/sizes."""
    container_flags = (
        f"pb={int(config.progress_bar)}:{config.progress_bar_height}:"
        f"pn={int(config.page_numbers)}:th={int(config.embed_thumbnail)}"
    )
    h = hashlib.sha1(f"komapress:{config.cache_signature()}:{container_flags}\n".encode("utf-8"))
    for label, _, p in items:
        if p.is_dir():
            sig = ",".join(
                f"{x.name}:{x.stat().st_size}:{int(x.stat().st_mtime)}"
                for x in sorted(p.iterdir())
                if x.is_file()
            )
        else:
            st = p.stat()
            sig = f"{st.st_size}:{int(st.st_mtime)}"
        h.update(f"{label}|{p.name}|{sig}\n".encode("utf-8", errors="ignore"))
    return h.hexdigest()[:16]


def encode_chapter_cached(
    source_path: Path, cache_dir: Path, config: EncoderConfig, *, workers: int = 1
) -> list[bytes]:
    return get_or_encode_chapter_cached(source_path, cache_dir, config=config, workers=workers)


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
    "natural_sort_key",
    "write_volume",
]
