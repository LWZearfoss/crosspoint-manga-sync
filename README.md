# crosspoint-manga-sync

**Self-hosted Suwayomi & CBZ manga sync server + CrossPoint e-reader Wi-Fi plugin powered by [`komapress`](https://github.com/LWZearfoss/komapress).**

`crosspoint-manga-sync` watches your [Suwayomi](https://github.com/Suwayomi/Suwayomi-Server) downloads (or a plain folder of CBZ/EPUB chapters), automatically converts them into upright smart-panel `.xtc` / `.xtch` volumes via [`komapress`](https://github.com/LWZearfoss/komapress), and serves a token-scoped JSON catalog directly to CrossPoint e-ink readers (EEGO A4, Xteink X4, Xteink X3) over Wi-Fi.

## How It Works

```mermaid
flowchart LR
    A["Suwayomi Downloads<br/>or Manual CBZ/EPUB Folder"] --> B["crosspoint-manga-sync<br/>Volume Chunker + Cache"]
    B --> C["komapress (C11)<br/>Upright Smart-Panel .xtc/.xtch"]
    C --> D["Token-Scoped Plugin API<br/>/s/{secret}/*"]
    D --> E["CrossPoint Reader<br/>Sync New Updates (1-tap)"]
```

## Key Features

- **1-Tap Delta Sync (`Sync New Updates`):** Tracks every volume downloaded to your device by content + encoder signature. When new chapters land, only new or updated volumes appear in `Sync New Updates`.
- **Progress-Safe Growing Volumes & Chapter-Start Revert (v2.0.0):** Groups chapters into clean volumes (default 10 chapters/volume, or single volume for completed short series, or 1-to-1 for omnibus `Vol. 1` archives) with stable filenames (`Vol 01.xtc`, `Vol 02.xtc`), 1-based CrossPoint chapter TOCs, and `<book>.meta.json` sidecars. Append-only growth preserves your exact page automatically; whenever a volume's layout or chunk boundaries change (e.g. an earlier chapter is revised, encoder settings change, or chapters move across volumes), `crosspoint-manga-sync` automatically reverts CrossPoint's `progress.bin` to the exact first page of your active chapter via `book.downloaded` + `/progress-bin` (and the bundled companion `plugin.js` via `/progress-sync` + `/progress-ack` for multi-volume bundles).
- **Zero-Config CrossPoint SD Plugin:** Download a ready-to-drop `crosspoint-manga-plugin.zip` directly from the web dashboard (`GET /plugin.zip`), pre-wired with `manifest.json`, `device.json`, companion `plugin.js`, your `PUBLIC_URL`, and auto-generated secret token.
- **Powered by `komapress v2.1.0`:** Supports upright Smart-Panel DP, discrete Jordan-curve 2D CC overlap masking, Ostromoukhov / hybrid 1-bit & 2-bit dithering, diagonal polygon masking, 2D CC folio pruning, progress bar, and synthetic 5×7 page numbers — all configurable via environment variables, with automatic rebuilds when settings change.
- **Works With or Without Suwayomi:** Connects to Suwayomi's GraphQL API automatically, or drop CBZ/EPUB/ZIP folders directly into `MANUAL_DIR/<Series>/` with `SUWAYOMI_URL=` left empty.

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
| `WEB_USER` / `WEB_PASS` | `admin` / *(required)* | HTTP Basic Auth credentials for the web dashboard and `/plugin.zip` |
| `DISABLE_WEB_AUTH` | `false` | Set `true` only if protected by reverse-proxy SSO (Authentik/Authelia/Access) |
| `SUWAYOMI_URL` | `http://suwayomi:4567` | Suwayomi server URL (set empty `""` for manual-folder-only mode) |
| `SUWAYOMI_USER` / `SUWAYOMI_PASS` | `admin` / `""` | Suwayomi HTTP Basic Auth credentials |
| `SUWAYOMI_PUBLIC_URL` | `""` | Optional browser URL shown as an "Open Suwayomi" link on the dashboard |
| `AUTO_CATEGORY_NAME` | `crosspoint` | Suwayomi category whose series are auto-tracked for device updates |
| `DEVICE_NAME` | `CrossPoint` | Display label shown in dashboard & plugin README |
| `CHAPTERS_PER_VOLUME` | `10` | Chapters grouped into each `.xtc` / `.xtch` volume |
| `SHORT_SERIES_MAX` | `16` | Completed series at or below this chapter count pack into one volume |
| `XTC_WIDTH` / `XTC_HEIGHT` | `552` / `768` | Target e-ink screen dimensions (`552x768` EEGO A4, `480x800` Xteink X4, `528x792` X3) |
| `XTC_BIT_DEPTH` | `1` | `1` for fast 1-bit `.xtc`, `2` for 4-level grayscale `.xtch` |
| `XTC_LAYOUT_MODE` | `smart_panels` | `smart_panels`, `whole`, or `landscape_halves` |
| `XTC_DITHER_MODE` | `hybrid_ostro` | `hybrid_ostro`, `hybrid`, `ostromoukhov`, `floyd`, or `atkinson` |
| `XTC_PRUNE_FOLIOS` | `true` | Strip floating print page numbers in bottom margins |
| `XTC_DIAGONAL_PANELS` | `true` | Polygon-masked slanted/diagonal panel splitting |
| `XTC_SKIP_BLANK_PAGES` | `true` | Automatically skip blank white/black scanner flyleaf pages |
| `XTC_PROGRESS_BAR` | `false` | Stamp subtle reading progress bar + chapter ticks on pages |
| `XTC_PAGE_NUMBERS` | `false` | Stamp crisp 5×7 synthetic page numbers (`N/Total`) in bottom-right corner |
| `XTC_EMBED_THUMBNAIL` | `false` | Embed 1-bit cover thumbnail in XTC header |

## Development

```bash
pip install -e ".[dev]"
make lint          # ruff check src tests benchmarks scripts
make arch          # AST architecture, 4-layer DAG & hygiene gate
make test          # pytest -v
make plugin-check  # validate manifest.json, device.json & node --check plugin.js
make bench         # deterministic performance, complexity-scaling & peak-memory gate
```

## License

MIT License — see [LICENSE](LICENSE).
