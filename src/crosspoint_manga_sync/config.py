"""Typed environment configuration for crosspoint-manga-sync."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from komapress import EncoderConfig


def _env_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    """All runtime, Suwayomi, path, and komapress encoding settings."""

    # Suwayomi connection (optional; leave SUWAYOMI_URL empty for manual-folder-only mode)
    suwayomi_url: str = "http://suwayomi:4567"
    suwayomi_user: str = "admin"
    suwayomi_pass: str = ""
    suwayomi_public_url: str = ""

    # Web dashboard session/Basic Auth & external URL (embedded in generated CrossPoint plugin)
    web_user: str = "admin"
    web_pass: str = ""
    disable_web_auth: bool = False
    session_ttl_days: int = 30
    public_url: str = "http://localhost:8090"

    # Display labels for dashboard and CrossPoint plugin
    device_name: str = "CrossPoint"
    plugin_author: str = "CrossPoint Manga Sync"
    auto_category_name: str = "crosspoint"

    # Filesystem layout
    downloads_dir: Path = Path("/data/media/manga/downloads")
    manual_dir: Path = Path("/data/media/manga/manual")
    output_dir: Path = Path("/data/media/manga/xtc")
    cache_dir: Path = Path("/data/media/manga/cache")
    config_dir: Path = Path("/config")

    # Volume grouping & sync cadence
    chapters_per_volume: int = 10
    short_series_max: int = 16
    sync_interval_sec: int = 30
    encode_workers: int = 4

    # komapress rendering options
    xtc_width: int = 552
    xtc_height: int = 768
    xtc_bit_depth: int = 1
    xtc_layout_mode: str = "smart_panels"
    xtc_dither_mode: str = "hybrid_ostro"
    xtc_rtl: bool = True
    xtc_auto_deskew: bool = True
    xtc_prune_folios: bool = True
    xtc_diagonal_panels: bool = True
    xtc_split_wide_panels: bool = False
    xtc_skip_blank_pages: bool = True
    xtc_progress_bar: bool = False
    xtc_page_numbers: bool = False
    xtc_embed_thumbnail: bool = False

    @property
    def vol_ext(self) -> str:
        return ".xtc" if self.xtc_bit_depth == 1 else ".xtch"

    @property
    def format_label(self) -> str:
        depth = "1-bit" if self.xtc_bit_depth == 1 else "2-bit"
        return f"{depth} {self.xtc_layout_mode} ({self.xtc_dither_mode})"

    @property
    def state_path(self) -> Path:
        return self.config_dir / "state.json"

    @property
    def secret_path(self) -> Path:
        return self.config_dir / "secret.txt"

    def to_encoder_config(self, *, rtl: bool | None = None) -> EncoderConfig:
        from komapress import EncoderConfig

        return EncoderConfig(
            width=self.xtc_width,
            height=self.xtc_height,
            bit_depth=1 if self.xtc_bit_depth == 1 else 2,
            rtl=self.xtc_rtl if rtl is None else rtl,
            layout_mode=self.xtc_layout_mode,
            dither_mode=self.xtc_dither_mode,
            auto_deskew=self.xtc_auto_deskew,
            prune_page_numbers=self.xtc_prune_folios,
            diagonal_panels=self.xtc_diagonal_panels,
            split_wide_panels=self.xtc_split_wide_panels,
            skip_blank_pages=self.xtc_skip_blank_pages,
            progress_bar=self.xtc_progress_bar,
            page_numbers=self.xtc_page_numbers,
            embed_thumbnail=self.xtc_embed_thumbnail,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        src = os.environ if env is None else env
        suwayomi_pass = src.get("SUWAYOMI_PASS", "")
        out_dir = src.get("OUTPUT_DIR") or src.get("XTCH_DIR") or "/data/media/manga/xtc"
        return cls(
            suwayomi_url=src.get("SUWAYOMI_URL", "http://suwayomi:4567").rstrip("/"),
            suwayomi_user=src.get("SUWAYOMI_USER", "admin"),
            suwayomi_pass=suwayomi_pass,
            suwayomi_public_url=src.get("SUWAYOMI_PUBLIC_URL", "").rstrip("/"),
            web_user=src.get("WEB_USER", "admin"),
            web_pass=src.get("WEB_PASS", suwayomi_pass),
            disable_web_auth=_env_bool(src, "DISABLE_WEB_AUTH", False),
            session_ttl_days=max(1, min(365, int(src.get("SESSION_TTL_DAYS", "30")))),
            public_url=src.get("PUBLIC_URL", "http://localhost:8090").rstrip("/"),
            device_name=src.get("DEVICE_NAME", "CrossPoint").strip() or "CrossPoint",
            plugin_author=src.get("PLUGIN_AUTHOR", "CrossPoint Manga Sync").strip() or "CrossPoint Manga Sync",
            auto_category_name=src.get("AUTO_CATEGORY_NAME", "crosspoint").strip().lower(),
            downloads_dir=Path(src.get("DOWNLOADS_DIR", "/data/media/manga/downloads")),
            manual_dir=Path(src.get("MANUAL_DIR", "/data/media/manga/manual")),
            output_dir=Path(out_dir),
            cache_dir=Path(src.get("CACHE_DIR", "/data/media/manga/cache")),
            config_dir=Path(src.get("CONFIG_DIR", "/config")),
            chapters_per_volume=max(1, int(src.get("CHAPTERS_PER_VOLUME", "10"))),
            short_series_max=max(1, int(src.get("SHORT_SERIES_MAX", "16"))),
            sync_interval_sec=max(5, int(src.get("SYNC_INTERVAL_SEC", "30"))),
            encode_workers=max(1, int(src.get("ENCODE_WORKERS", "4"))),
            xtc_width=int(src.get("XTC_WIDTH", "552")),
            xtc_height=int(src.get("XTC_HEIGHT", "768")),
            xtc_bit_depth=1 if int(src.get("XTC_BIT_DEPTH", "1")) == 1 else 2,
            xtc_layout_mode=src.get("XTC_LAYOUT_MODE", "smart_panels"),
            xtc_dither_mode=src.get("XTC_DITHER_MODE", "hybrid_ostro"),
            xtc_rtl=_env_bool(src, "XTC_RTL", True),
            xtc_auto_deskew=_env_bool(src, "XTC_AUTO_DESKEW", True),
            xtc_prune_folios=_env_bool(src, "XTC_PRUNE_FOLIOS", True),
            xtc_diagonal_panels=_env_bool(src, "XTC_DIAGONAL_PANELS", True),
            xtc_split_wide_panels=_env_bool(src, "XTC_SPLIT_WIDE_PANELS", False),
            xtc_skip_blank_pages=_env_bool(src, "XTC_SKIP_BLANK_PAGES", True),
            xtc_progress_bar=_env_bool(src, "XTC_PROGRESS_BAR", False),
            xtc_page_numbers=_env_bool(src, "XTC_PAGE_NUMBERS", False),
            xtc_embed_thumbnail=_env_bool(src, "XTC_EMBED_THUMBNAIL", False),
        )
