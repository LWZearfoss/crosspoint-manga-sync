# crosspoint-manga-sync

**Self-hosted Suwayomi & CBZ manga sync server + CrossPoint e-reader Wi-Fi plugin powered by [`komapress`](https://github.com/LWZearfoss/komapress) `v3.0.0`.**

`crosspoint-manga-sync` watches your [Suwayomi](https://github.com/Suwayomi/Suwayomi-Server) downloads (or a plain folder of CBZ/EPUB chapters), automatically converts them into upright smart-panel `.xtc` / `.xtch` volumes via [`komapress`](https://github.com/LWZearfoss/komapress), and serves a token-scoped JSON catalog directly to CrossPoint e-ink readers (EEGO A4, Xteink X4, Xteink X3) over Wi-Fi.

## How It Works

```mermaid
flowchart LR
    A["Suwayomi Downloads<br/>or Manual CBZ/EPUB Folder"] --> B["crosspoint-manga-sync<br/>SQLite WAL + Volume Chunker"]
    B --> C["komapress v3.0.0 (C11)<br/>Upright Smart-Panel .xtc/.xtch"]
    C --> D["Token-Scoped Plugin API<br/>/s/{secret}/* (Range + ETag)"]
    D --> E["CrossPoint Reader<br/>1-Tap Sync + Two-Way Progress"]
```

## Key Features (`v3.0.0`)

- **SQLite WAL ACID Persistence (`state.db`):** Normalized transactional SQLite WAL store (`PRAGMA page_size = 4096`) with automatic one-shot migration from legacy `state.json` (`state.json.migrated`), per-row snapshot decode resilience, nanosecond-stamped corrupt DB/JSON quarantine recovery, and atomic batch download tracking (`mark_downloaded_batch`) verified by `(size, mtime_ns, inode)` against the exact streamed file.
- **Two-Way Suwayomi GraphQL Reading-Progress Sync:**
  - **Pull pre-seeding (`SUWAYOMI_PULL_PROGRESS=true`):** Proportionally maps Suwayomi chapter `lastPageRead`/`pageCount` (including fully-read series) to CrossPoint screen indices when adding a series without overwriting local CrossPoint progress.
  - **Durable push writeback (`SUWAYOMI_WRITEBACK=true`):** Proportionally maps CrossPoint reading-progress events (`reader.exit`, `reader.session`, `sleep.enter`) back to Suwayomi chapter IDs (including prior-volume completion catch-up) without regressing `isRead` on re-reads/rewinds, queuing failed GraphQL mutations durably in `pending_suwayomi_writebacks` for automatic retry on the next sync cycle (driving AniList / MAL / MangaUpdates trackers reliably).
- **1-Tap Delta Sync (`Sync New Updates`) & Resumable RFC 9110 Downloads:** Tracks every downloaded volume by recursive content + encoder signature, disambiguates colliding series slugs deterministically, supports `GET`/`HEAD` HTTP `Range`, strong `(sig, size, mtime_ns)` `ETag` + `If-Range`, paginate-before-bundle-spec catalog browsing (~3–4 ms on 100-series libraries), and strict printable-ASCII glyph hygiene for CrossPoint's on-device renderer.
- **Progress-Safe Growing Volumes & Chapter-Start Revert:** Groups chapters into stable volumes (`Vol 01.xtc`, `Vol 02.xtc`) with 1-based CrossPoint chapter TOCs and `<book>.meta.json` sidecars. Append-only growth preserves your exact page automatically; whenever volume boundaries shift (including offline ESP32 `ts=0` events or ms/skewed RTC timestamps), `crosspoint-manga-sync` resets CrossPoint's `progress.bin` cleanly to the first page of your active chapter via `book.downloaded` + companion `plugin.js`.
- **Optical Quality & Screen Controls (`komapress v3.0.0`):** Exposes screentone Moiré descreening (`XTC_DESCREEN_HALFTONES`), spine-shadow flat-fielding (`XTC_FLAT_FIELD`), contrast-preserving color rescue (`XTC_CONTRAST_COLOR`), typography-aware packing (`XTC_TYPOGRAPHY_PACK`), native CrossPoint status-bar reserves (`XTC_STATUS_BAR_TOP`/`BOTTOM`), `XTC_SPREAD_MODE`, `XTC_KEEP_COVER_UPRIGHT`, calibrated 4-level 2-bit `XTC_XTH_LEVELS`, and hardware bezel safe insets (`EEGO A4`, `Xteink X4 Pro`).
- **Persistent Web Session Auth & Flexible NAS Permissions (`PUID`/`PGID`):** 30-day HMAC-SHA256 `HttpOnly` cookie sessions via `/login` (plus Basic Auth for scripts), Suwayomi `UI_LOGIN` JWT or `BASIC_AUTH` (or manual-folder-only mode), and a `docker-entrypoint.sh` that drops privileges from root to match your host `PUID`/`PGID`.

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and set `PUBLIC_URL`, `WEB_PASS`, and `SUWAYOMI_PASS`:
   ```bash
   cp .env.example .env
   cp docker-compose.example.yml docker-compose.yml
   ```
2. Start the stack:
   ```bash
   docker compose up -d --build
   ```
3. Open the dashboard at `PUBLIC_URL`, sign in with `WEB_USER` / `WEB_PASS`, click **Download CrossPoint Plugin (.zip)**, and copy the extracted `manga/` folder into `/plugins/manga/` on your CrossPoint SD card.
4. On your reader, open **Home → Plugins → Manga Sync → Browse All Series** to pull your first volume, and use **Sync New Updates** whenever new chapters arrive.

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PUBLIC_URL` | `http://localhost:8090` | External HTTPS/HTTP base URL embedded into the CrossPoint plugin |
| `WEB_USER` / `WEB_PASS` | `admin` / *(required)* | Credentials for the `/login` web session cookie and HTTP Basic Auth API |
| `SESSION_TTL_DAYS` | `30` | Persistent browser login cookie lifetime in days (`1`–`365`) |
| `DISABLE_WEB_AUTH` | `false` | Set `true` only if protected by reverse-proxy SSO (Authentik/Authelia/Access) |
| `SUWAYOMI_URL` | `http://suwayomi:4567` | Suwayomi server URL (set empty `""` for manual-folder-only mode) |
| `SUWAYOMI_USER` / `SUWAYOMI_PASS` | `admin` / `""` | Suwayomi credentials (auto-detects `UI_LOGIN` JWT + refresh or `BASIC_AUTH`) |
| `SUWAYOMI_WRITEBACK` / `SUWAYOMI_PULL_PROGRESS` | `false` / `false` | Enable two-way reading progress sync between CrossPoint and Suwayomi |
| `SUWAYOMI_PUBLIC_URL` | `""` | Optional browser URL shown as an "Open Suwayomi" link on the dashboard |
| `AUTO_CATEGORY_NAME` | `crosspoint` | Suwayomi category whose series are auto-tracked for device updates |
| `DEVICE_NAME` | `CrossPoint` | Display label shown in dashboard & plugin README (auto-enables EEGO A4 / X4 Pro bezel safe insets) |
| `PUID` / `PGID` | `10001` / `10001` | Container runtime UID/GID matching host NAS share ownership |
| `CHAPTERS_PER_VOLUME` / `SHORT_SERIES_MAX` | `10` / `16` | Volume grouping size and single-volume threshold for completed short series |
| `ENCODE_WORKERS` | *(auto `4–12`)* | Parallel encoding worker budget dynamically split across chapters and pages |
| `XTC_WIDTH` / `XTC_HEIGHT` | `552` / `768` | Target e-ink screen dimensions (`552x768` EEGO A4, `480x800` Xteink X4/X4 Pro, `528x792` X3) |
| `XTC_DEVICE_PRESET` | *(auto)* | Optional explicit `komapress` device preset slug (`eego-a4`, `xteink-x4-pro`, etc.) |
| `XTC_BEZEL_INSETS` / `XTC_FOOTER_CORNER_PAD` | *(auto)* | Override hardware bezel insets `'top,right,bottom,left'` and rounded-corner footer clearance |
| `XTC_STATUS_BAR_TOP` / `XTC_STATUS_BAR_BOTTOM` | `0` / `0` | Reserve top/bottom pixels for CrossPoint's native status bar |
| `XTC_BIT_DEPTH` / `XTC_DITHER_MODE` | `1` / `hybrid_ostro` | `1` (`.xtc`) or `2` (`.xtch`) across all 5 dither engines (`hybrid_ostro`, `hybrid`, `ostromoukhov`, `floyd`, `atkinson`) |
| `XTC_LAYOUT_MODE` / `XTC_SPREAD_MODE` | `smart_panels` / `split` | Layout (`smart_panels`, `whole`, `landscape_halves`) and spreads (`split`, `auto_rotate`, `upright`) |
| `XTC_DESCREEN_HALFTONES` / `XTC_FLAT_FIELD` / `XTC_CONTRAST_COLOR` | `true` / `true` / `true` | `komapress v3.0.0` optical Moiré suppression, spine flat-fielding, and contrast-preserving color rescue |
| `XTC_TYPOGRAPHY_PACK` / `XTC_KEEP_COVER_UPRIGHT` | `false` / `false` | Optional small-text panel zoom floor and upright cover preservation |
| `XTC_XTH_LEVELS` / `XTC_DETECTOR` | *(auto)* / `classical` | Optional 4-level 2-bit calibration (`0,65,185,255`) and registered `PanelDetector` slug |
| `XTC_PRUNE_FOLIOS` / `XTC_DIAGONAL_PANELS` / `XTC_SKIP_BLANK_PAGES` | `true` / `true` / `true` | 2D CC folio pruning, diagonal polygon splitting, and blank flyleaf skipping |
| `XTC_PROGRESS_BAR` / `XTC_PAGE_NUMBERS` / `XTC_EMBED_THUMBNAIL` | `false` / `false` / `false` | Stamped progress bar, 5×7 page counter (`N/Total`), and stock firmware cover thumbnail |

## Development

```bash
pip install -e ".[dev]"
make lint          # ruff check src tests benchmarks scripts
make arch          # AST architecture, 4-layer DAG & hygiene gate
make test          # pytest -v
make plugin-check  # validate manifest.json, device.json & node --check plugin.js
make bench         # deterministic performance, complexity-scaling & peak-memory gate
node tests/e2e/test_dashboard.spec.mjs  # live Playwright Chromium Dashboard E2E
```

## License

MIT License — see [LICENSE](LICENSE).
