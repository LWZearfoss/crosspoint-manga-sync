Manga Sync CrossPoint Plugin (v2.1.0)

The easiest installation method is to download the pre-configured plugin bundle
directly from your running server dashboard (`GET /plugin.zip`) and extract its
`manga/` directory (`manifest.json`, `device.json`, `plugin.js`, `README.md`)
into `/plugins/manga/` on your CrossPoint SD card.

Chapter-progress sync:
- Each downloaded volume ships with a `<book>.meta.json` sidecar so CrossPoint
  reports reading progress (`reader.session`, `reader.exit`, `sleep.enter`).
- Append-only volume updates preserve your exact page automatically.
- Layout or volume-boundary changes automatically revert `progress.bin` to the
  first page of your active chapter via `book.downloaded` + `/progress-bin`
  (and the bundled companion `plugin.js` for multi-volume bundles).

Manual setup:
1. Copy `device.json.example` to `device.json`.
2. Replace `https://manga-sync.example.com` with your `PUBLIC_URL`.
3. Replace `YOUR_API_SECRET` with the token from `/config/secret.txt`.
4. Copy the `manga/` folder to `/plugins/manga/` on your device SD card.
