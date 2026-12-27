"""Typed environment configuration for crosspoint-manga-sync."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from crosspoint_manga_sync.komapress_native import (
    DitherMode,
    EncoderConfig,
    LayoutMode,
    SpreadMode,
    get_device_preset,
)


def _env_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_bezel_insets(raw: str) -> tuple[int, int, int, int]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"XTC_BEZEL_INSETS must be 4 comma-separated ints 'top,right,bottom,left', got {raw!r}")
    vals = tuple(int(p) for p in parts)
    if any(v < 0 for v in vals):
        raise ValueError(f"XTC_BEZEL_INSETS values must be non-negative, got {raw!r}")
    return (vals[0], vals[1], vals[2], vals[3])


def _parse_xth_levels(raw: str) -> tuple[float, float, float, float]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"XTC_XTH_LEVELS must be 4 comma-separated floats 'l0,l1,l2,l3', got {raw!r}")
    vals = tuple(float(p) for p in parts)
    return (vals[0], vals[1], vals[2], vals[3])


def _resolve_device_geometry(
    preset_slug: str,
    device_name: str,
    raw_w: str,
    raw_h: str,
) -> tuple[int, int, tuple[int, int, int, int], int]:
    """Resolve screen dimensions + hardware bezel safe insets from komapress presets."""
    slug = preset_slug.strip().lower().replace("_", "-")
    if slug:
        try:
            preset = get_device_preset(slug)
        except KeyError as exc:
            raise ValueError(f"Unknown XTC_DEVICE_PRESET {slug!r}") from exc
        w = int(raw_w) if raw_w else preset.width
        h = int(raw_h) if raw_h else preset.height
        if (w, h) == (preset.width, preset.height):
            return w, h, preset.bezel_insets, preset.footer_corner_pad
        return w, h, (0, 0, 0, 0), 0
    w = int(raw_w) if raw_w else 552
    h = int(raw_h) if raw_h else 768
    dn = device_name.strip().lower()
    if "eego" in dn and "a4" in dn and (w, h) == (552, 768):
        p = get_device_preset("eego-a4")
        return w, h, p.bezel_insets, p.footer_corner_pad
    if ("x4 pro" in dn or "x4-pro" in dn or "x4 classic" in dn) and (w, h) == (480, 800):
        p = get_device_preset("xteink-x4-pro")
        return w, h, p.bezel_insets, p.footer_corner_pad
    if ("xteink x4" in dn or "xteink-x4" in dn) and (w, h) == (480, 800):
        p = get_device_preset("xteink-x4")
        return w, h, p.bezel_insets, p.footer_corner_pad
    if ("xteink x3" in dn or "xteink-x3" in dn) and (w, h) == (528, 792):
        p = get_device_preset("xteink-x3")
        return w, h, p.bezel_insets, p.footer_corner_pad
    return w, h, (0, 0, 0, 0), 0


@dataclass(frozen=True)
class Settings:
    """All runtime, Suwayomi, path, and komapress encoding settings."""

    # Suwayomi connection (optional; leave SUWAYOMI_URL empty for manual-folder-only mode)
    suwayomi_url: str = "http://suwayomi:4567"
    suwayomi_user: str = "admin"
    suwayomi_pass: str = ""
    suwayomi_public_url: str = ""
    suwayomi_writeback: bool = False
    suwayomi_pull_progress: bool = False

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
    xtc_bezel_insets: tuple[int, int, int, int] = (0, 0, 0, 0)
    xtc_footer_corner_pad: int = 0
    xtc_descreen_halftones: bool = True
    xtc_flat_field: bool = True
    xtc_contrast_color: bool = True
    xtc_typography_pack: bool = False
    xtc_status_bar_top: int = 0
    xtc_status_bar_bottom: int = 0
    xtc_keep_cover_upright: bool = False
    xtc_spread_mode: str = "split"
    xtc_xth_levels: tuple[float, float, float, float] | None = None

    @property
    def vol_ext(self) -> str:
        return ".xtc" if self.xtc_bit_depth == 1 else ".xtch"

    @property
    def format_label(self) -> str:
        depth = "1-bit" if self.xtc_bit_depth == 1 else "2-bit"
        return f"{depth} {self.xtc_layout_mode} ({self.xtc_dither_mode})"

    @property
    def state_path(self) -> Path:
        return self.config_dir / "state.db"

    @property
    def secret_path(self) -> Path:
        return self.config_dir / "secret.txt"

    def to_encoder_config(self, *, rtl: bool | None = None) -> EncoderConfig:
        return EncoderConfig(
            width=self.xtc_width,
            height=self.xtc_height,
            bit_depth=1 if self.xtc_bit_depth == 1 else 2,
            rtl=self.xtc_rtl if rtl is None else rtl,
            layout_mode=cast("LayoutMode", self.xtc_layout_mode),
            dither_mode=cast("DitherMode", self.xtc_dither_mode),
            auto_deskew=self.xtc_auto_deskew,
            prune_page_numbers=self.xtc_prune_folios,
            diagonal_panels=self.xtc_diagonal_panels,
            split_wide_panels=self.xtc_split_wide_panels,
            skip_blank_pages=self.xtc_skip_blank_pages,
            progress_bar=self.xtc_progress_bar,
            page_numbers=self.xtc_page_numbers,
            embed_thumbnail=self.xtc_embed_thumbnail,
            bezel_insets=self.xtc_bezel_insets,
            footer_corner_pad=self.xtc_footer_corner_pad,
            descreen_halftones=self.xtc_descreen_halftones,
            flat_field_illumination=self.xtc_flat_field,
            contrast_preserving_color=self.xtc_contrast_color,
            typography_aware_pack=self.xtc_typography_pack,
            status_bar_reserve_top=self.xtc_status_bar_top,
            status_bar_reserve_bottom=self.xtc_status_bar_bottom,
            keep_cover_upright=self.xtc_keep_cover_upright,
            spread_mode=cast("SpreadMode", self.xtc_spread_mode),
            xth_levels=self.xtc_xth_levels,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        src = os.environ if env is None else env
        suwayomi_pass = src.get("SUWAYOMI_PASS", "")
        out_dir = src.get("OUTPUT_DIR") or src.get("XTCH_DIR") or "/data/media/manga/xtc"
        device_name = src.get("DEVICE_NAME", "CrossPoint").strip() or "CrossPoint"
        xtc_width, xtc_height, def_insets, def_corner_pad = _resolve_device_geometry(
            src.get("XTC_DEVICE_PRESET", ""), device_name, src.get("XTC_WIDTH", "").strip(), src.get("XTC_HEIGHT", "").strip()
        )
        raw_insets = src.get("XTC_BEZEL_INSETS", "").strip()
        xtc_bezel_insets = _parse_bezel_insets(raw_insets) if raw_insets else def_insets
        raw_cp = src.get("XTC_FOOTER_CORNER_PAD", "").strip()
        if raw_cp:
            xtc_footer_corner_pad = int(raw_cp)
        elif raw_insets and xtc_bezel_insets == (0, 0, 0, 0):
            xtc_footer_corner_pad = 0
        else:
            xtc_footer_corner_pad = def_corner_pad
        raw_xlv = src.get("XTC_XTH_LEVELS", "").strip()
        xtc_xth_levels = _parse_xth_levels(raw_xlv) if raw_xlv else None
        raw_bd = int(src.get("XTC_BIT_DEPTH", "1"))
        if raw_bd not in (1, 2):
            raise ValueError(f"XTC_BIT_DEPTH must be 1 or 2, got {raw_bd}")
        settings = cls(
            suwayomi_url=src.get("SUWAYOMI_URL", "http://suwayomi:4567").rstrip("/"),
            suwayomi_user=src.get("SUWAYOMI_USER", "admin"),
            suwayomi_pass=suwayomi_pass,
            suwayomi_public_url=src.get("SUWAYOMI_PUBLIC_URL", "").rstrip("/"),
            suwayomi_writeback=_env_bool(src, "SUWAYOMI_WRITEBACK", False),
            suwayomi_pull_progress=_env_bool(src, "SUWAYOMI_PULL_PROGRESS", False),
            web_user=src.get("WEB_USER", "admin"),
            web_pass=src.get("WEB_PASS", suwayomi_pass),
            disable_web_auth=_env_bool(src, "DISABLE_WEB_AUTH", False),
            session_ttl_days=max(1, min(365, int(src.get("SESSION_TTL_DAYS", "30")))),
            public_url=src.get("PUBLIC_URL", "http://localhost:8090").rstrip("/"),
            device_name=device_name,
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
            encode_workers=max(1, int(src.get("ENCODE_WORKERS") or min(12, max(4, (os.cpu_count() or 4) // 2)))),
            xtc_width=xtc_width,
            xtc_height=xtc_height,
            xtc_bit_depth=raw_bd,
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
            xtc_bezel_insets=xtc_bezel_insets,
            xtc_footer_corner_pad=xtc_footer_corner_pad,
            xtc_descreen_halftones=_env_bool(src, "XTC_DESCREEN_HALFTONES", True),
            xtc_flat_field=_env_bool(src, "XTC_FLAT_FIELD", True),
            xtc_contrast_color=_env_bool(src, "XTC_CONTRAST_COLOR", True),
            xtc_typography_pack=_env_bool(src, "XTC_TYPOGRAPHY_PACK", False),
            xtc_status_bar_top=int(src.get("XTC_STATUS_BAR_TOP", "0") or "0"),
            xtc_status_bar_bottom=int(src.get("XTC_STATUS_BAR_BOTTOM", "0") or "0"),
            xtc_keep_cover_upright=_env_bool(src, "XTC_KEEP_COVER_UPRIGHT", False),
            xtc_spread_mode=src.get("XTC_SPREAD_MODE", "split").strip() or "split",
            xtc_xth_levels=xtc_xth_levels,
        )
        # Fail fast on invalid screen dimensions, bezel insets, or layout/dither modes at startup
        settings.to_encoder_config()
        return settings
