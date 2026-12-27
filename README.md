# crosspoint-manga-sync

**Self-hosted Suwayomi & CBZ manga sync server + CrossPoint e-reader Wi-Fi plugin, powered by [`komapress`](https://github.com/LWZearfoss/komapress).**

`crosspoint-manga-sync` watches your [Suwayomi](https://github.com/Suwayomi/Suwayomi-Server) downloads (or a plain folder of CBZ/EPUB chapters), automatically converts them into upright smart-panel `.xtc` / `.xtch` volumes via [`komapress`](https://github.com/LWZearfoss/komapress), and serves a token-scoped catalog directly to CrossPoint e-ink readers (EEGO A4, Xteink X4, Xteink X3) over Wi-Fi.

## How It Works

```mermaid
flowchart LR
    A["Suwayomi Downloads<br/>or Manual CBZ/EPUB Folder"] --> B["crosspoint-manga-sync<br/>Volume Chunker & SQLite State"]
    B --> C["komapress<br/>Upright Smart-Panel .xtc/.xtch"]
    C --> D["Token-Scoped API<br/>/s/{secret}/* (Range + ETag)"]
    D --> E["CrossPoint Reader<br/>1-Tap Sync + Two-Way Progress"]
```

## Features

- **1-Tap Wi-Fi Delta Sync & Resumable Downloads:** Tracks downloaded volumes by content and encoder signature so CrossPoint's **Sync New Updates** action only pulls new or changed volumes, with full HTTP `Range` and `ETag` resume support.
- **Progress-Safe Growing Volumes:** Groups chapters into stable volumes (`Vol 01.xtc`, `Vol 02.xtc`) with chapter tables of contents and `<book>.meta.json` sidecars. Appending new chapters preserves your exact page automatically; if layout settings or volume boundaries shift, the companion CrossPoint plugin resets `progress.bin` to the start of your active chapter so you never lose your place.
- **Two-Way Suwayomi Reading-Progress Sync:**
  - **Pull (`SUWAYOMI_PULL_PROGRESS=true`):** Seeds initial reading position from Suwayomi when adding a series without overwriting existing on-device progress.
  - **Push (`SUWAYOMI_WRITEBACK=true`):** Maps CrossPoint reading progress back to Suwayomi chapter IDs (with durable retries for offline or transient errors), keeping AniList, MAL, and MangaUpdates trackers in sync.
- **Crash-Safe SQLite Storage:** Persists tracked series, volume snapshots, reading progress, and pending writebacks in SQLite WAL (`state.db`), automatically migrating legacy `state.json` files on upgrade.
- **Web Dashboard & Pre-Configured Plugin Bundle:** Includes a web UI (protected by persistent login cookies or HTTP Basic Auth) to browse your library, trigger rescans, and download a pre-configured `plugin.zip` ready to extract onto your CrossPoint SD card.
- **Flexible Deployment & Full `komapress` Controls:** Supports Suwayomi (`UI_LOGIN` JWT or `BASIC_AUTH`) as well as manual-folder-only mode, `PUID`/`PGID` NAS share permissions, device bezel safe areas, status-bar reserves, and all `komapress` layout, spread, dithering, and preprocessing options.

## Quick Start (Docker Compose)

1. Copy the example configuration files and set `PUBLIC_URL`, `WEB_PASS`, and `SUWAYOMI_PASS`:
   ```bash
   cp .env.example .env
   cp docker-compose.example.yml docker-compose.yml
   ```
2. Start the server:
   ```bash
   docker compose up -d --build
   ```
3. Open the dashboard at `PUBLIC_URL`, sign in with `WEB_USER` / `WEB_PASS`, click **Download CrossPoint Plugin (.zip)**, and copy the extracted `manga/` folder into `/plugins/manga/` on your CrossPoint SD card.
4. On your reader, open **Home → Plugins → Manga Sync → Browse All Series** to download your first volume, then use **Sync New Updates** whenever new chapters arrive.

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
| `ENCODE_WORKERS` | *(auto `4–12`)* | Parallel encoding worker budget split across chapters and pages |
| `XTC_WIDTH` / `XTC_HEIGHT` | `552` / `768` | Target e-ink screen dimensions (`552x768` EEGO A4, `480x800` Xteink X4/X4 Pro, `528x792` X3) |
| `XTC_DEVICE_PRESET` | *(auto)* | Optional explicit `komapress` device preset slug (`eego-a4`, `xteink-x4-pro`, etc.) |
| `XTC_BEZEL_INSETS` / `XTC_FOOTER_CORNER_PAD` | *(auto)* | Override hardware bezel insets `'top,right,bottom,left'` and rounded-corner footer clearance |
| `XTC_STATUS_BAR_TOP` / `XTC_STATUS_BAR_BOTTOM` | `0` / `0` | Reserve top/bottom pixels for CrossPoint's native status bar |
| `XTC_BIT_DEPTH` / `XTC_DITHER_MODE` | `1` / `hybrid_ostro` | `1` (`.xtc`) or `2` (`.xtch`) across all 5 dither engines (`hybrid_ostro`, `hybrid`, `ostromoukhov`, `floyd`, `atkinson`) |
| `XTC_LAYOUT_MODE` / `XTC_SPREAD_MODE` | `smart_panels` / `split` | Layout (`smart_panels`, `whole`, `landscape_halves`) and spreads (`split`, `auto_rotate`, `upright`) |
| `XTC_DESCREEN_HALFTONES` / `XTC_FLAT_FIELD` / `XTC_CONTRAST_COLOR` | `true` / `true` / `true` | Halftone Moiré suppression, spine flat-fielding, and contrast-preserving color conversion |
| `XTC_TYPOGRAPHY_PACK` / `XTC_KEEP_COVER_UPRIGHT` | `false` / `false` | Optional small-text panel zoom floor and upright cover preservation |
| `XTC_XTH_LEVELS` | *(auto)* | Optional 4-level 2-bit calibration (`0,65,185,255`) |
| `KOMAPRESS_DEVICE` | `AUTO` | OpenVINO hardware accelerator preference for RTMDet-Ins-960 (`AUTO` prefers Intel NPU → Intel iGPU → CPU) |
| `XTC_PRUNE_FOLIOS` / `XTC_DIAGONAL_PANELS` / `XTC_SKIP_BLANK_PAGES` | `true` / `true` / `true` | Margin folio pruning, diagonal panel splitting, and blank flyleaf skipping |
| `XTC_PROGRESS_BAR` / `XTC_PAGE_NUMBERS` / `XTC_EMBED_THUMBNAIL` | `false` / `false` / `false` | Stamped progress bar, 5×7 page counter (`N/Total`), and stock firmware cover thumbnail |

## Development

```bash
pip install -e ".[dev]"
make lint          # ruff linter
make test          # pytest suite
make plugin-check  # validate CrossPoint plugin manifest, device.json & plugin.js
make bench         # performance & memory benchmark checks
```

## License

MIT License — see [LICENSE](LICENSE).
