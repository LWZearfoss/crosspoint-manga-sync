"""CrossPoint v2.1.0 SD card plugin bundle generator."""

from __future__ import annotations

import io
import json
import zipfile

from crosspoint_manga_sync.config import Settings


def build_plugin_files(settings: Settings, api_secret: str) -> dict[str, str]:
    """Build manifest.json, device.json, and README.md for SD card /plugins/manga/."""
    base = f"{settings.public_url}/s/{api_secret}"
    dims = f"{settings.xtc_width}x{settings.xtc_height} {settings.vol_ext.upper().lstrip('.')}"
    manifest = {
        "title": "Manga Sync",
        "description": f"Sync subscribed manga volumes ({dims}) over Wi-Fi.",
        "author": settings.plugin_author,
        "version": "1.0.0",
    }
    device = {
        "title": "Manga Sync",
        "description": f"Download & sync manga volumes ({dims}) over Wi-Fi.",
        "author": settings.plugin_author,
        "version": "1.0.0",
        "browse": {
            "format": "json",
            "url": f"{base}/updates?page={{page}}&limit={{limit}}",
            "items": "items",
            "fields": {
                "title": "title",
                "author": "author",
                "id": "id",
                "description": "description",
            },
            "page_size": 8,
            "lists": [
                {
                    "title": "Sync New Updates",
                    "url": f"{base}/updates?page={{page}}&limit={{limit}}",
                },
                {
                    "title": "On-Device Series",
                    "url": f"{base}/on-device?page={{page}}&limit={{limit}}",
                },
                {
                    "title": "Browse All Series",
                    "url": f"{base}/all-series?page={{page}}&limit={{limit}}",
                },
            ],
            "lists_url": f"{base}/lists",
            "lists_items": "lists",
            "lists_fields": {
                "title": "title",
                "id": "id",
                "url": "url",
            },
            "search": {
                "url": f"{base}/search?q={{query}}&page={{page}}&limit={{limit}}",
            },
        },
        "download": {
            "bundle": {
                "base": "base",
                "files": "files",
                "subdir": "Manga",
            }
        },
    }
    lines = [
        f"Manga Sync ({settings.device_name})",
        "",
        "1. Copy this 'manga' folder into /plugins/manga/ on your CrossPoint SD card.",
        "2. On device, open Home -> Plugins -> Manga Sync.",
        "3. Pick 'Browse All Series' (or any series listed below) to add manga to your device.",
        "4. Any series you download is tracked automatically.",
        "5. Whenever new chapters drop, open 'Sync New Updates' -> 'Sync All Updates'.",
        "   Existing reading progress in growing volumes is preserved automatically.",
        "",
        f"Dashboard: {settings.public_url}",
    ]
    if settings.suwayomi_public_url:
        lines.append(f"Suwayomi: {settings.suwayomi_public_url}")

    return {
        "manifest.json": json.dumps(manifest, indent=2) + "\n",
        "device.json": json.dumps(device, indent=2) + "\n",
        "README.md": "\n".join(lines) + "\n",
    }


def build_plugin_zip(settings: Settings, api_secret: str) -> bytes:
    """Package the generated CrossPoint plugin folder into an in-memory .zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname, content in build_plugin_files(settings, api_secret).items():
            zf.writestr(f"manga/{fname}", content)
    return buf.getvalue()
