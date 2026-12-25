"""Shared pytest fixtures for crosspoint-manga-sync test suites."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from crosspoint_manga_sync.config import Settings
from crosspoint_manga_sync.progress import ChapterSpan
from crosspoint_manga_sync.state import VolumeInfo


@pytest.fixture
def make_settings(tmp_path: Path) -> Callable[..., Settings]:
    """Build an isolated `Settings` rooted under `tmp_path`."""
    def _factory(subdir: str = "cms", **overrides: Any) -> Settings:
        base = tmp_path / subdir
        base.mkdir(parents=True, exist_ok=True)
        defaults: dict[str, Any] = {
            "public_url": "https://sync.example.com",
            "downloads_dir": base / "downloads",
            "manual_dir": base / "manual",
            "output_dir": base / "out",
            "cache_dir": base / "cache",
            "state_path": base / "state.db",
            "secret_path": base / "secret.txt",
            "web_user": "admin",
            "web_pass": "secret-pass",
            "suwayomi_url": "http://suwayomi.local:4567",
            "suwayomi_writeback": False,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    return _factory


@pytest.fixture
def make_volume() -> Callable[..., VolumeInfo]:
    """Create a real on-disk dummy XTC volume + `VolumeInfo` metadata."""
    def _factory(
        output_dir: Path,
        slug: str,
        vol_num: int,
        sig: str,
        chapters: list[ChapterSpan],
        payload: bytes = b"XTC\x00" + b"\x00" * 64,
    ) -> VolumeInfo:
        fname = f"Vol {vol_num:02d}.xtc"
        rel = f"{slug}/{fname}"
        disk = output_dir / slug / fname
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_bytes(payload)
        pages = (max(c.end_page for c in chapters) + 1) if chapters else 20
        return VolumeInfo(
            vol_num=vol_num,
            filename=fname,
            rel_path=rel,
            disk_path=disk,
            chapter_start_label=chapters[0].label if chapters else "1",
            chapter_end_label=chapters[-1].label if chapters else "1",
            chapter_count=len(chapters),
            page_count=pages,
            size_bytes=len(payload),
            signature=sig,
            updated_at=1.0,
            chapters=chapters,
        )

    return _factory
