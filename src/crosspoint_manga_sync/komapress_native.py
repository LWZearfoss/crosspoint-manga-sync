"""Direct ctypes ABI bridge to the native C11 `libkomapress.so` shared library.

Zero Python `komapress` dependency: calls `libkomapress.so` (and its dynamically
loaded OpenVINO Fast-120 NPU/iGPU/CPU backend `libkomapress_ov.so`) directly.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import logging
import math
import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

log = logging.getLogger("crosspoint-manga-sync")

LayoutMode = Literal["smart_panels", "landscape_halves", "whole"]
DitherMode = Literal["floyd", "ostromoukhov", "atkinson", "hybrid", "hybrid_ostro"]
SpreadMode = Literal["split", "upright", "auto_rotate"]

_LAYOUT_TO_ID: dict[str, int] = {
    "smart_panels": 0,
    "landscape_halves": 1,
    "whole": 2,
}
_DITHER_TO_ID: dict[str, int] = {
    "floyd": 0,
    "ostromoukhov": 1,
    "atkinson": 2,
    "hybrid": 3,
    "hybrid_ostro": 4,
}
_SPREAD_TO_ID: dict[str, int] = {
    "split": 0,
    "upright": 1,
    "auto_rotate": 2,
}
_LANDSCAPE_ROT_TO_ID: dict[str, int] = {
    "cw": 1,
    "ccw": 2,
}


class _KpDevicePreset(ctypes.Structure):
    _fields_ = [
        ("slug", ctypes.c_char_p),
        ("name", ctypes.c_char_p),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("ppi", ctypes.c_int32),
        ("bezel_insets", ctypes.c_int32 * 4),
        ("footer_corner_pad", ctypes.c_int32),
    ]


class _KpConfig(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("bit_depth", ctypes.c_int32),
        ("rtl", ctypes.c_int32),
        ("layout_mode", ctypes.c_int32),
        ("landscape_rotation", ctypes.c_int32),
        ("spread_mode", ctypes.c_int32),
        ("split_spreads", ctypes.c_int32),
        ("skip_blank_pages", ctypes.c_int32),
        ("prune_page_numbers", ctypes.c_int32),
        ("flat_field_illumination", ctypes.c_int32),
        ("auto_deskew", ctypes.c_int32),
        ("diagonal_panels", ctypes.c_int32),
        ("split_wide_panels", ctypes.c_int32),
        ("typography_aware_pack", ctypes.c_int32),
        ("descreen_halftones", ctypes.c_int32),
        ("keep_cover_upright", ctypes.c_int32),
        ("margin_pad", ctypes.c_int32),
        ("panel_gap", ctypes.c_int32),
        ("dither_mode", ctypes.c_int32),
        ("gamma", ctypes.c_double),
        ("dither_strength", ctypes.c_float),
        ("threshold", ctypes.c_float),
        ("has_xth_levels", ctypes.c_int32),
        ("xth_levels", ctypes.c_float * 4),
        ("target_zoom", ctypes.c_float),
        ("max_zoom", ctypes.c_float),
        ("min_solo_ratio", ctypes.c_float),
        ("bezel_insets", ctypes.c_int32 * 4),
        ("status_bar_reserve_top", ctypes.c_int32),
        ("status_bar_reserve_bottom", ctypes.c_int32),
        ("progress_bar", ctypes.c_int32),
        ("progress_bar_height", ctypes.c_int32),
        ("progress_bar_skip_cover", ctypes.c_int32),
        ("page_numbers", ctypes.c_int32),
        ("footer_corner_pad", ctypes.c_int32),
        ("embed_thumbnail", ctypes.c_int32),
        ("contrast_preserving_color", ctypes.c_int32),
    ]


class _KpBlobList(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_int32),
        ("offsets", ctypes.POINTER(ctypes.c_int32)),
        ("sizes", ctypes.POINTER(ctypes.c_int32)),
        ("rots", ctypes.POINTER(ctypes.c_int32)),
        ("data", ctypes.POINTER(ctypes.c_uint8)),
        ("data_len", ctypes.c_int64),
    ]


class _KpXtcInfo(ctypes.Structure):
    _fields_ = [
        ("bit_depth", ctypes.c_int32),
        ("version_major", ctypes.c_int32),
        ("version_minor", ctypes.c_int32),
        ("page_count", ctypes.c_int32),
        ("read_direction", ctypes.c_int32),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("chapter_count", ctypes.c_int32),
        ("has_thumbnails", ctypes.c_int32),
        ("thumb_width", ctypes.c_int32),
        ("thumb_height", ctypes.c_int32),
        ("thumb_offset", ctypes.c_uint64),
        ("title", ctypes.c_char * 129),
        ("author", ctypes.c_char * 65),
        ("publisher", ctypes.c_char * 33),
        ("language", ctypes.c_char * 17),
    ]


class _KpXtcChapter(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char * 81),
        ("start_page", ctypes.c_int32),
        ("end_page", ctypes.c_int32),
    ]


class EncodedPage(bytes):
    """Rendered XTG/XTH page blob carrying its optional landscape rotation code (0=none, 1=cw, 2=ccw)."""

    rot: int = 0

    def __new__(cls, data: bytes, rot: int = 0) -> EncodedPage:
        obj = super().__new__(cls, data)
        obj.rot = int(rot)
        return obj


@dataclass(frozen=True)
class DevicePreset:
    slug: str
    name: str
    width: int
    height: int
    ppi: int
    bezel_insets: tuple[int, int, int, int]
    footer_corner_pad: int


@dataclass(frozen=True)
class XtcChapter:
    name: str
    start_page: int
    end_page: int


@dataclass(frozen=True)
class XtcInfo:
    bit_depth: int
    version_major: int
    version_minor: int
    page_count: int
    rtl: bool
    width: int
    height: int
    title: str
    author: str
    publisher: str
    language: str
    chapters: tuple[XtcChapter, ...]


_LIB_LOCK = threading.Lock()
_LIB: ctypes.CDLL | None = None
_RTMDET_LOCK = threading.Lock()
_RTMDET_INIT_DONE = False
_RTMDET_PTR: ctypes.c_void_p | None = None
_RTMDET_DEVICE = "Symbolic"


def _candidate_lib_paths() -> list[str]:
    out: list[str] = []
    env_p = os.environ.get("KOMAPRESS_LIB_PATH", "").strip()
    if env_p:
        out.append(env_p)
    # Local sibling build (dev & monorepo testing)
    here = Path(__file__).resolve()
    for anc in here.parents:
        cand = anc / "komapress" / "build" / "libkomapress.so"
        if cand.is_file():
            out.append(str(cand))
            break
    out.extend(
        [
            "/usr/local/lib/libkomapress.so",
            "/usr/lib/libkomapress.so",
            "/usr/local/lib/libkomapress.dylib",
        ]
    )
    found = ctypes.util.find_library("komapress")
    if found:
        out.append(found)
    out.extend(["libkomapress.so", "libkomapress.dylib"])
    return out


def _configure_lib(lib: ctypes.CDLL) -> ctypes.CDLL:
    lib.kp_get_device_preset.argtypes = [ctypes.c_char_p, ctypes.POINTER(_KpDevicePreset)]
    lib.kp_get_device_preset.restype = ctypes.c_int

    lib.kp_config_default.argtypes = [ctypes.POINTER(_KpConfig)]
    lib.kp_config_default.restype = None

    lib.kp_config_cache_signature.argtypes = [ctypes.POINTER(_KpConfig), ctypes.c_char_p, ctypes.c_int]
    lib.kp_config_cache_signature.restype = ctypes.c_int

    lib.kp_rtmdet_create.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.kp_rtmdet_create.restype = ctypes.c_void_p

    lib.kp_rtmdet_device_name.argtypes = [ctypes.c_void_p]
    lib.kp_rtmdet_device_name.restype = ctypes.c_char_p

    lib.kp_rtmdet_destroy.argtypes = [ctypes.c_void_p]
    lib.kp_rtmdet_destroy.restype = None

    lib.kp_encode_chapter_cached.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.POINTER(_KpConfig),
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(_KpBlobList),
    ]
    lib.kp_encode_chapter_cached.restype = ctypes.c_int

    lib.kp_blob_list_free.argtypes = [ctypes.POINTER(_KpBlobList)]
    lib.kp_blob_list_free.restype = None

    lib.kp_xtc_build_file.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_char_p),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
        ctypes.POINTER(_KpConfig),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int64),
    ]
    lib.kp_xtc_build_file.restype = ctypes.c_int

    lib.kp_xtc_inspect_file.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(_KpXtcInfo),
        ctypes.POINTER(ctypes.POINTER(_KpXtcChapter)),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.kp_xtc_inspect_file.restype = ctypes.c_int

    lib.kp_free_buf.argtypes = [ctypes.c_void_p]
    lib.kp_free_buf.restype = None
    return lib


def get_lib() -> ctypes.CDLL:
    global _LIB
    if _LIB is not None:
        return _LIB
    with _LIB_LOCK:
        if _LIB is not None:
            return _LIB
        last_err: OSError | None = None
        for cand in _candidate_lib_paths():
            try:
                _LIB = _configure_lib(ctypes.CDLL(cand))
                return _LIB
            except OSError as exc:
                last_err = exc
        raise RuntimeError(
            f"Could not load native libkomapress.so (set KOMAPRESS_LIB_PATH or run `make install` in komapress): {last_err}"
        )


def is_native_available() -> bool:
    try:
        get_lib()
        return True
    except RuntimeError:
        return False


def _cleanup_rtmdet() -> None:
    global _RTMDET_PTR
    if _RTMDET_PTR is not None and _LIB is not None:
        _LIB.kp_rtmdet_destroy(_RTMDET_PTR)
        _RTMDET_PTR = None


atexit.register(_cleanup_rtmdet)


def _get_rtmdet_ptr() -> ctypes.c_void_p | None:
    global _RTMDET_INIT_DONE, _RTMDET_PTR, _RTMDET_DEVICE
    if _RTMDET_INIT_DONE:
        return _RTMDET_PTR
    with _RTMDET_LOCK:
        if _RTMDET_INIT_DONE:
            return _RTMDET_PTR
        lib = get_lib()
        dev_pref = os.environ.get("KOMAPRESS_DEVICE", "AUTO").encode("utf-8")
        ov_cache_env = os.environ.get("KOMAPRESS_OV_CACHE_DIR", "").strip()
        ov_cache = ov_cache_env.encode("utf-8") if ov_cache_env else None
        ptr = lib.kp_rtmdet_create(None, dev_pref, ov_cache, 4, 1)
        if ptr:
            _RTMDET_PTR = ctypes.c_void_p(ptr)
            raw_name = lib.kp_rtmdet_device_name(_RTMDET_PTR)
            _RTMDET_DEVICE = raw_name.decode("utf-8", errors="replace") if raw_name else "OpenVINO"
            log.info("Native komapress hybrid engine active (%s)", _RTMDET_DEVICE)
        else:
            _RTMDET_PTR = None
            _RTMDET_DEVICE = "Symbolic"
        _RTMDET_INIT_DONE = True
        return _RTMDET_PTR


def is_hybrid_available() -> bool:
    return _get_rtmdet_ptr() is not None


def get_active_accelerator(init: bool = False) -> str:
    if init:
        _get_rtmdet_ptr()
    return _RTMDET_DEVICE if _RTMDET_INIT_DONE else "uninitialized"


@dataclass(frozen=True)
class EncoderConfig:
    """Typed encoder configuration mirrored 1:1 onto native C11 `kp_config_t`."""

    width: int = 552
    height: int = 768
    bit_depth: Literal[1, 2] = 1
    rtl: bool = True
    layout_mode: LayoutMode = "smart_panels"
    landscape_rotation: Literal["cw", "ccw"] = "cw"
    spread_mode: SpreadMode = "split"
    split_spreads: bool = True
    skip_blank_pages: bool = True
    prune_page_numbers: bool = True
    flat_field_illumination: bool = True
    auto_deskew: bool = True
    diagonal_panels: bool = True
    split_wide_panels: bool = False
    typography_aware_pack: bool = False
    descreen_halftones: bool = True
    keep_cover_upright: bool = False
    margin_pad: int = 2
    panel_gap: int = 12
    dither_mode: DitherMode = "hybrid_ostro"
    gamma: float = 1.06
    dither_strength: float = 0.94
    threshold: float = 128.0
    xth_levels: tuple[float, float, float, float] | None = None
    target_zoom: float = 1.48
    max_zoom: float = 2.45
    min_solo_ratio: float = 0.61
    bezel_insets: tuple[int, int, int, int] = (0, 0, 0, 0)
    status_bar_reserve_top: int = 0
    status_bar_reserve_bottom: int = 0
    progress_bar: bool = False
    progress_bar_height: int = 4
    progress_bar_skip_cover: bool = True
    page_numbers: bool = False
    footer_corner_pad: int = 0
    embed_thumbnail: bool = False
    contrast_preserving_color: bool = True

    def __post_init__(self) -> None:
        if not (64 <= int(self.width) <= 32768) or not (64 <= int(self.height) <= 32768):
            raise ValueError(f"Invalid screen dimensions: {self.width}x{self.height}")
        if self.bit_depth not in (1, 2):
            raise ValueError(f"bit_depth must be 1 or 2, got {self.bit_depth!r}")
        if self.layout_mode not in _LAYOUT_TO_ID:
            raise ValueError(f"Unknown layout_mode: {self.layout_mode!r}")
        if self.dither_mode not in _DITHER_TO_ID:
            raise ValueError(f"Unknown dither_mode: {self.dither_mode!r}")
        if self.spread_mode not in _SPREAD_TO_ID:
            raise ValueError(f"Unknown spread_mode: {self.spread_mode!r}")
        if self.landscape_rotation not in _LANDSCAPE_ROT_TO_ID:
            raise ValueError(f"Unknown landscape_rotation: {self.landscape_rotation!r}")
        if len(self.bezel_insets) != 4 or any(int(v) < 0 for v in self.bezel_insets):
            raise ValueError(f"Invalid bezel_insets: {self.bezel_insets!r}")
        it, ir, ib, il = (int(v) for v in self.bezel_insets)
        if il + ir >= int(self.width) // 2 or it + ib >= int(self.height) // 2:
            raise ValueError(f"bezel_insets {self.bezel_insets!r} exceed usable screen area {self.width}x{self.height}")
        if self.status_bar_reserve_top < 0 or self.status_bar_reserve_bottom < 0:
            raise ValueError("status_bar_reserve_top/bottom must be non-negative")
        eff_it = it + int(self.status_bar_reserve_top)
        eff_ib = ib + int(self.status_bar_reserve_bottom)
        if eff_it + eff_ib >= int(self.height) // 2:
            raise ValueError(
                f"bezel + status_bar reserves ({eff_it}+{eff_ib}) exceed usable screen height {self.height}"
            )
        if self.footer_corner_pad < 0 or 2 * int(self.footer_corner_pad) >= int(self.width) - il - ir - 32:
            raise ValueError(f"Invalid footer_corner_pad: {self.footer_corner_pad!r}")
        if not (2 <= int(self.progress_bar_height) <= 24):
            raise ValueError(f"progress_bar_height must be in [2, 24], got {self.progress_bar_height!r}")
        if int(self.margin_pad) < 0 or int(self.panel_gap) < 0:
            raise ValueError("margin_pad and panel_gap must be non-negative")
        if not math.isfinite(self.threshold) or not (0.0 <= float(self.threshold) <= 255.0):
            raise ValueError(f"threshold must be finite and in [0.0, 255.0], got {self.threshold!r}")
        if not math.isfinite(self.gamma) or self.gamma <= 0.0:
            raise ValueError(f"gamma must be finite and > 0, got {self.gamma!r}")
        if not math.isfinite(self.dither_strength) or not (0.0 <= self.dither_strength <= 1.0):
            raise ValueError(f"dither_strength must be in [0.0, 1.0], got {self.dither_strength!r}")
        if not math.isfinite(self.target_zoom) or self.target_zoom <= 0.0 or self.target_zoom > 1e30:
            raise ValueError(f"target_zoom must be finite and in (0, 1e30], got {self.target_zoom!r}")
        tz32 = ctypes.c_float(float(self.target_zoom)).value
        if not math.isfinite(tz32) or tz32 <= 0.0 or tz32 > 1e30:
            raise ValueError(f"target_zoom must be finite and in (0, 1e30] in float32, got {self.target_zoom!r}")
        if not math.isfinite(self.max_zoom) or self.max_zoom < self.target_zoom or self.max_zoom > 1e30:
            raise ValueError(f"max_zoom must be finite and in [target_zoom, 1e30], got {self.max_zoom!r}")
        mz32 = ctypes.c_float(float(self.max_zoom)).value
        if not math.isfinite(mz32) or mz32 < tz32 or mz32 > 1e30:
            raise ValueError(f"max_zoom must be finite and in [target_zoom, 1e30] in float32, got {self.max_zoom!r}")
        if not math.isfinite(self.min_solo_ratio) or not (0.0 < self.min_solo_ratio <= 1.0):
            raise ValueError(f"min_solo_ratio must be in (0.0, 1.0], got {self.min_solo_ratio!r}")
        ms32 = ctypes.c_float(float(self.min_solo_ratio)).value
        if not math.isfinite(ms32) or not (0.0 < ms32 <= 1.0):
            raise ValueError(f"min_solo_ratio must be in (0.0, 1.0] in float32, got {self.min_solo_ratio!r}")
        if self.xth_levels is not None:
            if len(self.xth_levels) != 4 or any(not math.isfinite(v) or v < 0.0 or v > 255.0 for v in self.xth_levels):
                raise ValueError(f"Invalid xth_levels: {self.xth_levels!r}")
            f32 = tuple(ctypes.c_float(float(v)).value for v in self.xth_levels)
            if not (f32[0] < f32[1] < f32[2] < f32[3]):
                raise ValueError(f"xth_levels must be strictly increasing in float32: {self.xth_levels!r}")

    def with_overrides(self, **kwargs: object) -> EncoderConfig:
        return replace(self, **kwargs)  # type: ignore[arg-type]

    def to_c_struct(self) -> _KpConfig:
        c = _KpConfig()
        get_lib().kp_config_default(ctypes.byref(c))
        c.width = int(self.width)
        c.height = int(self.height)
        c.bit_depth = int(self.bit_depth)
        c.rtl = 1 if self.rtl else 0
        c.layout_mode = _LAYOUT_TO_ID[self.layout_mode]
        c.landscape_rotation = _LANDSCAPE_ROT_TO_ID[self.landscape_rotation]
        c.spread_mode = _SPREAD_TO_ID[self.spread_mode]
        c.split_spreads = 1 if self.split_spreads else 0
        c.skip_blank_pages = 1 if self.skip_blank_pages else 0
        c.prune_page_numbers = 1 if self.prune_page_numbers else 0
        c.flat_field_illumination = 1 if self.flat_field_illumination else 0
        c.auto_deskew = 1 if self.auto_deskew else 0
        c.diagonal_panels = 1 if self.diagonal_panels else 0
        c.split_wide_panels = 1 if self.split_wide_panels else 0
        c.typography_aware_pack = 1 if self.typography_aware_pack else 0
        c.descreen_halftones = 1 if self.descreen_halftones else 0
        c.keep_cover_upright = 1 if self.keep_cover_upright else 0
        c.margin_pad = int(self.margin_pad)
        c.panel_gap = int(self.panel_gap)
        c.dither_mode = _DITHER_TO_ID[self.dither_mode]
        c.gamma = float(self.gamma)
        c.dither_strength = float(self.dither_strength)
        c.threshold = float(self.threshold)
        if self.xth_levels is not None:
            c.has_xth_levels = 1
            for i in range(4):
                c.xth_levels[i] = float(self.xth_levels[i])
        else:
            c.has_xth_levels = 0
        c.target_zoom = float(self.target_zoom)
        c.max_zoom = float(self.max_zoom)
        c.min_solo_ratio = float(self.min_solo_ratio)
        for i in range(4):
            c.bezel_insets[i] = int(self.bezel_insets[i])
        c.status_bar_reserve_top = int(self.status_bar_reserve_top)
        c.status_bar_reserve_bottom = int(self.status_bar_reserve_bottom)
        c.progress_bar = 1 if self.progress_bar else 0
        c.progress_bar_height = int(self.progress_bar_height)
        c.progress_bar_skip_cover = 1 if self.progress_bar_skip_cover else 0
        c.page_numbers = 1 if self.page_numbers else 0
        c.footer_corner_pad = int(self.footer_corner_pad)
        c.embed_thumbnail = 1 if self.embed_thumbnail else 0
        c.contrast_preserving_color = 1 if self.contrast_preserving_color else 0
        return c

    def cache_signature(self) -> str:
        buf = ctypes.create_string_buffer(256)
        c_cfg = self.to_c_struct()
        n = get_lib().kp_config_cache_signature(ctypes.byref(c_cfg), buf, 256)
        if n <= 0:
            raise RuntimeError("kp_config_cache_signature failed")
        return buf.value.decode("ascii")


def get_device_preset(slug: str) -> DevicePreset:
    lib = get_lib()
    p = _KpDevicePreset()
    rc = lib.kp_get_device_preset(slug.strip().lower().replace("_", "-").encode("utf-8"), ctypes.byref(p))
    if rc != 0:
        raise KeyError(f"Unknown komapress device preset: {slug!r}")
    return DevicePreset(
        slug=p.slug.decode("utf-8") if p.slug else slug,
        name=p.name.decode("utf-8") if p.name else slug,
        width=int(p.width),
        height=int(p.height),
        ppi=int(p.ppi),
        bezel_insets=(int(p.bezel_insets[0]), int(p.bezel_insets[1]), int(p.bezel_insets[2]), int(p.bezel_insets[3])),
        footer_corner_pad=int(p.footer_corner_pad),
    )


_NAT_RE = re.compile(r"(\d+)")


def natural_sort_key(text: str) -> tuple[tuple[int, int | str], ...]:
    parts = _NAT_RE.split(text)
    out: list[tuple[int, int | str]] = []
    for tok in parts:
        if not tok:
            continue
        if tok.isdigit():
            out.append((0, int(tok)))
        else:
            out.append((1, tok.lower()))
    return tuple(out)


def get_or_encode_chapter_cached(
    source_path: Path,
    cache_dir: Path | None,
    config: EncoderConfig,
    *,
    workers: int = 1,
    is_first_chapter: bool = True,
) -> list[bytes]:
    lib = get_lib()
    c_cfg = config.to_c_struct()
    det_ptr = _get_rtmdet_ptr()
    c_cache = str(cache_dir).encode("utf-8") if cache_dir is not None else None
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
    blobs = _KpBlobList()
    rc = lib.kp_encode_chapter_cached(
        str(source_path).encode("utf-8"),
        c_cache,
        ctypes.byref(c_cfg),
        det_ptr,
        max(1, int(workers)),
        1 if is_first_chapter else 0,
        ctypes.byref(blobs),
    )
    if rc != 0:
        lib.kp_blob_list_free(ctypes.byref(blobs))
        raise RuntimeError(f"komapress failed to encode chapter {source_path} (rc={rc})")
    try:
        out: list[bytes] = []
        n = int(blobs.count)
        if n > 0 and blobs.data:
            raw_addr = ctypes.cast(blobs.data, ctypes.c_void_p).value or 0
            for i in range(n):
                off = int(blobs.offsets[i])
                sz = int(blobs.sizes[i])
                rot = int(blobs.rots[i]) if blobs.rots else 0
                raw = ctypes.string_at(raw_addr + off, sz)
                out.append(EncodedPage(raw, rot=rot))
        return out
    finally:
        lib.kp_blob_list_free(ctypes.byref(blobs))


def build_xtc_volume(
    output_path: Path,
    *,
    title: str,
    author: str = "",
    publisher: str = "komapress",
    language: str = "en",
    chapters: Iterable[tuple[str, list[bytes]]],
    config: EncoderConfig,
) -> tuple[int, int]:
    lib = get_lib()
    chap_list = [(name, pages) for name, pages in chapters if pages]
    if not chap_list:
        raise ValueError("Cannot build XTC volume with zero pages")

    n_chaps = len(chap_list)
    c_chap_names = (ctypes.c_char_p * n_chaps)()
    c_chap_counts = (ctypes.c_int * n_chaps)()
    all_pages: list[bytes] = []
    for i, (cname, pages) in enumerate(chap_list):
        c_chap_names[i] = cname.encode("utf-8", errors="replace")
        c_chap_counts[i] = len(pages)
        all_pages.extend(pages)

    n_pages = len(all_pages)
    c_page_ptrs = (ctypes.POINTER(ctypes.c_uint8) * n_pages)()
    c_page_sizes = (ctypes.c_int * n_pages)()
    c_page_rots = (ctypes.c_int * n_pages)()
    pinned_bufs: list[ctypes.Array[ctypes.c_char]] = []
    for i, blob in enumerate(all_pages):
        buf = ctypes.create_string_buffer(blob, len(blob))
        pinned_bufs.append(buf)
        c_page_ptrs[i] = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
        c_page_sizes[i] = len(blob)
        c_page_rots[i] = int(getattr(blob, "rot", 0))

    c_cfg = config.to_c_struct()
    out_pages = ctypes.c_int(0)
    out_bytes = ctypes.c_int64(0)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rc = lib.kp_xtc_build_file(
        str(output_path).encode("utf-8"),
        title.encode("utf-8", errors="replace"),
        author.encode("utf-8", errors="replace"),
        publisher.encode("utf-8", errors="replace"),
        language.encode("utf-8", errors="replace"),
        c_chap_names,
        c_chap_counts,
        n_chaps,
        c_page_ptrs,
        c_page_sizes,
        c_page_rots,
        n_pages,
        ctypes.byref(c_cfg),
        ctypes.byref(out_pages),
        ctypes.byref(out_bytes),
    )
    if rc != 0:
        raise RuntimeError(f"kp_xtc_build_file failed for {output_path} (rc={rc})")
    return int(out_pages.value), n_chaps


def inspect_xtc(xtc_path: Path) -> XtcInfo:
    lib = get_lib()
    info = _KpXtcInfo()
    chaps_ptr = ctypes.POINTER(_KpXtcChapter)()
    n_chaps = ctypes.c_int(0)
    rc = lib.kp_xtc_inspect_file(
        str(xtc_path).encode("utf-8"),
        ctypes.byref(info),
        ctypes.byref(chaps_ptr),
        ctypes.byref(n_chaps),
    )
    if rc != 0:
        raise ValueError(f"Invalid or unreadable XTC file: {xtc_path} (rc={rc})")
    try:
        chaps: list[XtcChapter] = []
        for i in range(int(n_chaps.value)):
            ch = chaps_ptr[i]
            chaps.append(
                XtcChapter(
                    name=ch.name.decode("utf-8", errors="replace"),
                    start_page=int(ch.start_page),
                    end_page=int(ch.end_page),
                )
            )
        return XtcInfo(
            bit_depth=int(info.bit_depth),
            version_major=int(info.version_major),
            version_minor=int(info.version_minor),
            page_count=int(info.page_count),
            rtl=(int(info.read_direction) == 1),
            width=int(info.width),
            height=int(info.height),
            title=info.title.decode("utf-8", errors="replace"),
            author=info.author.decode("utf-8", errors="replace"),
            publisher=info.publisher.decode("utf-8", errors="replace"),
            language=info.language.decode("utf-8", errors="replace"),
            chapters=tuple(chaps),
        )
    finally:
        if chaps_ptr:
            lib.kp_free_buf(chaps_ptr)
