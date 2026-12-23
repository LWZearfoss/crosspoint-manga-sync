Manga Sync CrossPoint Plugin

The easiest installation method is to download the pre-configured plugin bundle
directly from your running server dashboard (`GET /plugin.zip`) and extract its
`manga/` directory into `/plugins/manga/` on your CrossPoint SD card.

Manual setup:
1. Copy `device.json.example` to `device.json`.
2. Replace `https://manga-sync.example.com` with your `PUBLIC_URL`.
3. Replace `YOUR_API_SECRET` with the token from `/config/secret.txt`.
4. Copy the `manga/` folder to `/plugins/manga/` on your device SD card.
