"""CrossPoint v2.1.0 SD card plugin bundle generator (catalog + chapter-progress events + companion plugin.js)."""

from __future__ import annotations

import io
import json
import zipfile

from crosspoint_manga_sync.config import Settings


def _build_companion_plugin_js(base_url: str) -> str:
    """Classic-script CrossPoint v2.1.0 companion `plugin.js` (loaded via `<script>`, NOT ES module).

    Registers via `window.CrossPoint.registerPlugin((container, api) => { ... })`, renders a
    status/sync card in the Web UI Plugins panel, writes pending `progress.bin` chapter-start
    resets via `api.writeFile`, and acknowledges applied resets to `/progress-ack`.
    """
    escaped_base = json.dumps(base_url)
    return (
        "// CrossPoint Manga Sync companion script (CrossPoint v2.1.0 Web UI)\n"
        "(function () {\n"
        f"  const MANGA_SYNC_BASE = {escaped_base};\n"
        "  if (!window.CrossPoint || typeof window.CrossPoint.registerPlugin !== 'function') return;\n"
        "  window.CrossPoint.registerPlugin(function (container, api) {\n"
        "    async function syncProgress() {\n"
        "      const res = await api.relay('GET', MANGA_SYNC_BASE + '/progress-sync', {}, '');\n"
        "      if (!res || res.status < 200 || res.status >= 300) {\n"
        "        throw new Error('Failed to fetch progress sync manifest (' + (res ? res.status : 'no response') + ')');\n"
        "      }\n"
        "      const data = JSON.parse(res.body || '{}');\n"
        "      const resets = Array.isArray(data.resets) ? data.resets : [];\n"
        "      const applied = [];\n"
        "      let writeErr = null;\n"
        "      try {\n"
        "        for (const item of resets) {\n"
        "          if (!item || !item.dest || !item.progress_b64) continue;\n"
        "          await api.writeFile(item.dest, item.progress_b64);\n"
        "          applied.push({ rel_path: item.rel_path, signature: item.signature || '' });\n"
        "        }\n"
        "      } catch (err) {\n"
        "        writeErr = err;\n"
        "      } finally {\n"
        "        if (applied.length > 0) {\n"
        "          const ackRes = await api.relay(\n"
        "            'POST',\n"
        "            MANGA_SYNC_BASE + '/progress-ack',\n"
        "            { 'Content-Type': 'application/json' },\n"
        "            JSON.stringify({ applied: applied })\n"
        "          );\n"
        "          if (!writeErr && (!ackRes || ackRes.status < 200 || ackRes.status >= 300)) {\n"
        "            throw new Error('Failed to acknowledge progress resets (' + (ackRes ? ackRes.status : 'no response') + ')');\n"
        "          }\n"
        "        }\n"
        "      }\n"
        "      if (writeErr) throw writeErr;\n"
        "      return { applied: applied.length, total: resets.length };\n"
        "    }\n"
        "    if (api && typeof api.registerAction === 'function') {\n"
        "      api.registerAction('syncProgress', syncProgress);\n"
        "    }\n"
        "    if (container) {\n"
        "      const wrap = document.createElement('div');\n"
        "      const btn = document.createElement('button');\n"
        "      btn.type = 'button';\n"
        "      btn.textContent = 'Sync Pending Chapter Progress';\n"
        "      const status = document.createElement('span');\n"
        "      status.style.marginLeft = '10px';\n"
        "      btn.addEventListener('click', async function () {\n"
        "        btn.disabled = true;\n"
        "        status.textContent = 'Syncing...';\n"
        "        try {\n"
        "          const out = await syncProgress();\n"
        "          status.textContent = 'Applied ' + out.applied + ' of ' + out.total + ' reset(s).';\n"
        "        } catch (err) {\n"
        "          status.textContent = 'Error: ' + (err && err.message ? err.message : String(err));\n"
        "        } finally {\n"
        "          btn.disabled = false;\n"
        "        }\n"
        "      });\n"
        "      wrap.appendChild(btn);\n"
        "      wrap.appendChild(status);\n"
        "      container.appendChild(wrap);\n"
        "    }\n"
        "  });\n"
        "})();\n"
    )


def build_plugin_files(settings: Settings, api_secret: str) -> dict[str, str]:
    """Build manifest.json, device.json, plugin.js, and README.md for SD card /plugins/manga/."""
    pub = settings.public_url.rstrip("/")
    base = f"{pub}/s/{api_secret}"
    dims = f"{settings.xtc_width}x{settings.xtc_height} {settings.vol_ext.upper().lstrip('.')}"
    manifest = {
        "title": "Manga Sync",
        "description": f"Sync subscribed manga volumes ({dims}) & chapter progress over Wi-Fi.",
        "author": settings.plugin_author,
        "version": "3.0.0",
    }
    device = {
        "title": "Manga Sync",
        "description": f"Download & sync manga volumes ({dims}) over Wi-Fi.",
        "author": settings.plugin_author,
        "version": "3.0.0",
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
        "events": {
            "reader.session": {
                "connect": True,
                "require_meta": "manga_sync_id",
                "request": {
                    "method": "POST",
                    "url": f"{base}/events/session",
                    "headers": {"Content-Type": "application/json"},
                    "body": (
                        '{"id":"{event.id}","ts":"{event.ts}","book":"{event.book}",'
                        '"signature":"{meta.signature}",'
                        '"end_progress_bp":"{event.end_progress_bp}","start_progress_bp":"{event.start_progress_bp}",'
                        '"duration_seconds":"{event.duration_seconds}"}'
                    ),
                },
            },
            "reader.exit": {
                "require_meta": "manga_sync_id",
                "request": {
                    "method": "POST",
                    "url": f"{base}/events/progress",
                    "headers": {"Content-Type": "application/json"},
                    "body": (
                        '{"id":"{event.id}","ts":"{event.ts}","book":"{event.book}",'
                        '"signature":"{meta.signature}",'
                        '"percent":"{event.percent}","end_percent":"{event.end_percent}","source":"reader.exit"}'
                    ),
                },
            },
            "sleep.enter": {
                "require_meta": "manga_sync_id",
                "request": {
                    "method": "POST",
                    "url": f"{base}/events/progress",
                    "headers": {"Content-Type": "application/json"},
                    "body": (
                        '{"id":"{event.id}","ts":"{event.ts}","book":"{event.book}",'
                        '"signature":"{meta.signature}",'
                        '"percent":"{event.percent}","end_percent":"{event.end_percent}","source":"sleep.enter"}'
                    ),
                },
            },
            "book.downloaded": {
                "connect": True,
                "require_meta": "progress_dest",
                "download": {
                    "method": "GET",
                    "url": f"{base}/progress-bin?page={{meta.target_page}}&path={{event.path}}",
                    "dest": "{meta.progress_dest}",
                },
                "toast": "Resumed {meta.target_chapter} (p.{meta.target_page_1})",
            },
        },
    }
    lines = [
        f"Manga Sync ({settings.device_name}) v3.0.0",
        "",
        "1. Copy this 'manga' folder into /plugins/manga/ on your CrossPoint SD card.",
        "2. On device, open Home -> Plugins -> Manga Sync.",
        "3. Pick 'Browse All Series' (or any series listed below) to add manga to your device.",
        "4. Any series you download is tracked automatically along with chapter reading progress.",
        "5. Whenever new chapters drop, open 'Sync New Updates' -> 'Sync All Updates':",
        "   - Append-only volume growth preserves your exact page automatically.",
        "   - If a volume's page layout changes, progress reverts cleanly to the first page of your active chapter.",
        "",
        f"Dashboard: {settings.public_url}",
    ]
    if settings.suwayomi_public_url:
        lines.append(f"Suwayomi: {settings.suwayomi_public_url}")

    return {
        "manifest.json": json.dumps(manifest, indent=2) + "\n",
        "device.json": json.dumps(device, indent=2) + "\n",
        "plugin.js": _build_companion_plugin_js(base),
        "README.md": "\n".join(lines) + "\n",
    }


def build_plugin_zip(settings: Settings, api_secret: str) -> bytes:
    """Package the generated CrossPoint plugin folder into an in-memory .zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname, content in build_plugin_files(settings, api_secret).items():
            zf.writestr(f"manga/{fname}", content)
    return buf.getvalue()
