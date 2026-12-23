"""Persistent on-device sync tracking state and data models."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("crosspoint-manga-sync")


def safe_folder_name(name: str, max_len: int = 64) -> str:
    """FAT32-safe clean folder name for SD card storage (/Manga/<Series>/)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "Untitled"
    return cleaned[:max_len].strip().strip(".")


def norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def load_or_create_secret(secret_path: Path) -> str:
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if secret_path.exists():
        val = secret_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = secrets.token_urlsafe(24)
    tmp = secret_path.with_suffix(".tmp")
    tmp.write_text(val + "\n", encoding="utf-8")
    os.replace(tmp, secret_path)
    return val


@dataclass
class VolumeInfo:
    vol_num: int
    filename: str
    rel_path: str
    disk_path: Path
    chapter_start_label: str
    chapter_end_label: str
    chapter_count: int
    page_count: int
    size_bytes: int
    signature: str
    updated_at: float


@dataclass
class SeriesInfo:
    slug: str
    title: str
    author: str
    status: str
    source_kind: str  # "suwayomi" or "manual"
    suwayomi_id: int | None
    in_auto_category: bool
    total_chapters: int
    volumes: list[VolumeInfo] = field(default_factory=list)


class SyncState:
    """Tracks which series are synced on device and the last downloaded volume signatures."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.tracked_series: set[str] = set()
        self.untracked_overrides: set[str] = set()
        self.synced_volumes: dict[str, str] = {}
        self.series_map: dict[str, SeriesInfo] = {}
        self.last_sync_at: float = 0.0
        self.last_error: str = ""
        self.syncing: bool = False
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.tracked_series = set(data.get("tracked_series", []))
            self.untracked_overrides = set(data.get("untracked_overrides", []))
            self.synced_volumes = dict(data.get("synced_volumes", {}))
        except Exception as exc:
            log.warning("Could not load %s: %s", self.state_path, exc)

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "tracked_series": sorted(self.tracked_series),
                    "untracked_overrides": sorted(self.untracked_overrides),
                    "synced_volumes": self.synced_volumes,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def is_tracked(self, series: SeriesInfo) -> bool:
        if series.slug in self.tracked_series:
            return True
        if series.in_auto_category and series.slug not in self.untracked_overrides:
            return True
        return False

    def mark_downloaded(self, rel_path: str, signature: str | None = None) -> None:
        parts = rel_path.split("/", 1)
        if len(parts) != 2:
            return
        slug, fname = parts
        series = self.series_map.get(slug)
        if not series:
            return
        self.tracked_series.add(slug)
        self.untracked_overrides.discard(slug)
        if signature is not None:
            self.synced_volumes[rel_path] = signature
        else:
            for vol in series.volumes:
                if vol.filename == fname:
                    self.synced_volumes[rel_path] = vol.signature
                    break
        self.save()
        log.info("Marked synced on device: %s", rel_path)

    def pending_volumes_for_series(self, series: SeriesInfo) -> list[VolumeInfo]:
        return [v for v in series.volumes if self.synced_volumes.get(v.rel_path) != v.signature]

    def set_tracked(self, slug: str, tracked: bool) -> None:
        if tracked:
            self.tracked_series.add(slug)
            self.untracked_overrides.discard(slug)
        else:
            self.tracked_series.discard(slug)
            self.untracked_overrides.add(slug)
            for key in [k for k in self.synced_volumes if k.startswith(f"{slug}/")]:
                del self.synced_volumes[key]
        self.save()
