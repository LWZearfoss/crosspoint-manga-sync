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

- **1-Tap Delta Sync (`Sync New Updates`):** Tracks every volume downloaded to your device by content + encoder signature. When new chapters land, only new or updated volumes appear in `Sync New Updates`, with clean non-redundant download sizes in catalog titles and strict printable-ASCII glyph hygiene for CrossPoint's on-device font renderer.
- **Progress-Safe Growing Volumes & Chapter-Start Revert:** Groups chapters into clean volumes (default 10 chapters/volume, or single volume for completed short series, or 1-to-1 for omnibus `Vol. 1` archives) with stable filenames (`Vol 01.xtc`, `Vol 02.xtc`), 1-based CrossPoint chapter TOCs, and `<book>.meta.json` sidecars. Append-only growth preserves your exact page automatically; whenever a volume's layout or chunk boundaries change (e.g. an earlier chapter is revised, encoder settings change, or chapters move across volumes), `crosspoint-manga-sync` automatically reverts CrossPoint's `progress.bin` to the exact first page of your active chapter via `book.downloaded` + `/progress-bin` (and the bundled companion `plugin.js` via `/progress-sync` + `/progress-ack` for multi-volume bundles).
- **Persistent Web Session Auth & Suwayomi `UI_LOGIN` JWT Support:** Browser sessions sign in once via `/login` and stay authenticated for 30 days (`SESSION_TTL_DAYS`) using an `HttpOnly; SameSite=Lax; Secure` HMAC-SHA256 cookie (while keeping HTTP Basic Auth for scripts/API calls). Connects transparently to Suwayomi in either `UI_LOGIN` (automatic GraphQL JWT login & token refresh) or `BASIC_AUTH` mode — or runs standalone against `MANUAL_DIR/<Series>/` with `SUWAYOMI_URL=` left empty.
- **Hardware Bezel & Rounded-Corner Safe Area + AVX2/C11 Engine (`komapress v2.3.0`):** Automatically applies hardware-verified CrossPoint/Free-Ink bezel safe insets and rounded-corner footer clearance for recessed-bezel readers (`EEGO A4` `{26,12,18,12}` + `32px` footer corner clearance, `Xteink X4 Pro` `{10,8,4,8}`) so edge footnotes, corner speech bubbles, reading progress bars, and `N/Total` page numbers are never hidden behind the physical bezel. Powered by `komapress v2.3.0` with runtime AVX2 Bubble-Clean & Lanczos-3/Bicubic kernels, Q16 Ostromoukhov dithering, $O(N \log N)$ folio pruning, discrete Jordan-curve 2D CC overlap masking, and automatic chapter + page multi-core scaling (`ENCODE_WORKERS`).
- **Zero-Config CrossPoint SD Plugin:** Download a ready-to-drop `crosspoint-manga-plugin.zip` directly from the web dashboard (`GET /plugin.zip`), pre-wired with `manifest.json`, `device.json`, companion `plugin.js`, your `PUBLIC_URL`, and auto-generated secret token.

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
| `SUWAYOMI_PUBLIC_URL` | `""` | Optional browser URL shown as an "Open Suwayomi" link on the dashboard |
| `AUTO_CATEGORY_NAME` | `crosspoint` | Suwayomi category whose series are auto-tracked for device updates |
| `DEVICE_NAME` | `CrossPoint` | Display label shown in dashboard & plugin README (auto-enables EEGO A4 / X4 Pro bezel safe insets) |
| `CHAPTERS_PER_VOLUME` | `10` | Chapters grouped into each `.xtc` / `.xtch` volume |
| `SHORT_SERIES_MAX` | `16` | Completed series at or below this chapter count pack into one volume |
| `ENCODE_WORKERS` | *(auto `4–12`)* | Parallel encoding worker budget dynamically split across chapters and pages |
| `XTC_WIDTH` / `XTC_HEIGHT` | `552` / `768` | Target e-ink screen dimensions (`552x768` EEGO A4, `480x800` Xteink X4/X4 Pro, `528x792` X3) |
| `XTC_DEVICE_PRESET` | *(auto)* | Optional explicit `komapress` device preset slug (e.g. `eego-a4`, `xteink-x4-pro`) |
| `XTC_BEZEL_INSETS` | *(auto)* | Override hardware bezel insets `'top,right,bottom,left'` in portrait px (`0,0,0,0` disables) |
| `XTC_FOOTER_CORNER_PAD` | *(auto)* | Extra horizontal corner clearance (px) keeping bottom progress bar & page counter inside rounded corners |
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
