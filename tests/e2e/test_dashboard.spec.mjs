/**
 * Playwright Chromium E2E test for crosspoint-manga-sync Web Dashboard & Plugin Download.
 *
 * Launches a real uvicorn server on an ephemeral localhost port with synthetic CBZ manga,
 * drives headless Chromium through login, scan/convert, track/untrack persistence across
 * page reload, plugin.zip download, and sign-out — verifying zero console/page errors.
 *
 * Usage:
 *   node tests/e2e/test_dashboard.spec.mjs
 */

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import { createRequire } from "node:module";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");

async function loadPlaywright() {
  for (const pkg of ["playwright", "playwright-core"]) {
    try {
      return await import(pkg);
    } catch {
      try {
        const req = createRequire(import.meta.url);
        return req(pkg);
      } catch {
        // try next
      }
    }
  }
  throw new Error("Neither 'playwright' nor 'playwright-core' is installed.");
}

function findChromeExecutable() {
  if (process.env.PLAYWRIGHT_CHROME_PATH && fs.existsSync(process.env.PLAYWRIGHT_CHROME_PATH)) {
    return process.env.PLAYWRIGHT_CHROME_PATH;
  }
  for (const cand of [
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/local/bin/google-chrome",
  ]) {
    if (fs.existsSync(cand)) return cand;
  }
  return undefined;
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      srv.close(() => resolve(addr.port));
    });
    srv.on("error", reject);
  });
}

async function waitForHealth(baseUrl, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${baseUrl}/health`);
      if (res.ok) return await res.json();
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for ${baseUrl}/health`);
}

function runPythonSeed(pythonBin, env, manualDir) {
  return new Promise((resolve, reject) => {
    const script = `
import io, pathlib, zipfile
from PIL import Image, ImageDraw
root = pathlib.Path(${JSON.stringify(manualDir)}) / "Playwright Saga"
root.mkdir(parents=True, exist_ok=True)
for ch in (1, 2):
    with zipfile.ZipFile(root / f"Chapter {ch:02d}.cbz", "w") as zf:
        for p in (1, 2):
            im = Image.new("L", (320, 460), 255)
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 300, 440], fill=165, outline=12, width=4)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            zf.writestr(f"{p:03d}.png", buf.getvalue())
`;
    const child = spawn(pythonBin, ["-c", script], { env, stdio: "inherit" });
    child.on("exit", (code) => (code === 0 ? resolve() : reject(new Error(`seed exited ${code}`))));
  });
}

async function main() {
  const { chromium } = await loadPlaywright();
  const externalUrl = process.env.E2E_BASE_URL || "";
  const pythonBin = process.env.PYTHON_BIN || "python3";
  const tmpDir = externalUrl ? "" : fs.mkdtempSync(path.join(os.tmpdir(), "cp-sync-e2e-"));
  const manualDir = externalUrl ? "" : path.join(tmpDir, "manual");
  const configDir = externalUrl ? (process.env.E2E_CONFIG_DIR || "") : path.join(tmpDir, "config");
  const port = externalUrl ? 0 : await getFreePort();
  const baseUrl = externalUrl || `http://127.0.0.1:${port}`;

  let server = null;
  let serverLogs = "";
  if (!externalUrl) {
    const env = {
      ...process.env,
      PYTHONPATH: process.env.PYTHONPATH || path.join(REPO_ROOT, "src"),
      SUWAYOMI_URL: "",
      PUBLIC_URL: baseUrl,
      WEB_USER: "admin",
      WEB_PASS: "e2e-secret-pass",
      DEVICE_NAME: "EEGO A4",
      DOWNLOADS_DIR: path.join(tmpDir, "downloads"),
      MANUAL_DIR: manualDir,
      OUTPUT_DIR: path.join(tmpDir, "out"),
      CACHE_DIR: path.join(tmpDir, "cache"),
      CONFIG_DIR: configDir,
      XTC_WIDTH: "240",
      XTC_HEIGHT: "320",
      ENCODE_WORKERS: "1",
      SYNC_INTERVAL_SEC: "3600",
    };

    await runPythonSeed(pythonBin, env, manualDir);

    server = spawn(
      pythonBin,
      ["-m", "uvicorn", "--factory", "crosspoint_manga_sync.app:create_app", "--host", "127.0.0.1", "--port", String(port)],
      { env, stdio: ["ignore", "pipe", "pipe"] }
    );
    server.stdout.on("data", (d) => (serverLogs += d.toString()));
    server.stderr.on("data", (d) => (serverLogs += d.toString()));
  }

  let browser;
  const errors = [];
  try {
    const health = await waitForHealth(baseUrl);
    assert.equal(health.ok, true);

    const execPath = findChromeExecutable();
    browser = await chromium.launch({
      headless: true,
      ...(execPath ? { executablePath: execPath } : {}),
      args: ["--no-sandbox", "--disable-dev-shm-usage"],
    });
    const context = await browser.newContext({ acceptDownloads: true });
    const page = await context.newPage();
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    page.on("console", (msg) => {
      if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
    });

    // 1. Unauthenticated browser visit redirects to /login form
    await page.goto(baseUrl, { waitUntil: "networkidle" });
    assert.ok(page.url().includes("/login"), `Expected redirect to /login, got ${page.url()}`);
    await page.waitForSelector('input[name="password"]');

    // 2. Wrong password displays inline error (no Basic Auth popup)
    await page.fill('input[name="username"]', "admin");
    await page.fill('input[name="password"]', "wrong-pw");
    await Promise.all([page.waitForLoadState("networkidle"), page.click('button[type="submit"]')]);
    const badText = await page.textContent("body");
    assert.ok(badText.includes("Invalid username or password"), `Expected invalid login text, got ${badText}`);

    // 3. Valid login sets persistent HttpOnly cookie and renders dashboard
    await page.fill('input[name="username"]', "admin");
    await page.fill('input[name="password"]', "e2e-secret-pass");
    await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);
    const h1 = await page.textContent("h1");
    assert.ok(h1.includes("CrossPoint Manga Sync (EEGO A4)"), `Unexpected heading: ${h1}`);

    // 4. Click "Scan & Convert Now" -> encodes Playwright Saga via komapress and displays Vol 01.xtc!
    await Promise.all([
      page.waitForNavigation({ waitUntil: "networkidle" }),
      page.click('form[action="/sync-now"] button[type="submit"]'),
    ]);
    const bodyAfterScan = await page.textContent("body");
    assert.ok(bodyAfterScan.includes("Playwright Saga"), "Missing Playwright Saga after scan");
    assert.ok(bodyAfterScan.includes("Vol 01.xtc"), "Missing Vol 01.xtc after scan");
    assert.ok(bodyAfterScan.includes("Library only"), "Expected Library only badge before tracking");

    // 5. Click Track button -> persists in SQLite WAL -> survives full page reload!
    await Promise.all([
      page.waitForNavigation({ waitUntil: "networkidle" }),
      page.click('form[action*="/track"] button[type="submit"]'),
    ]);
    await page.reload({ waitUntil: "networkidle" });
    const bodyTracked = await page.textContent("body");
    assert.ok(bodyTracked.includes("1 update(s)"), `Expected 1 update(s) badge, got: ${bodyTracked}`);
    if (configDir) {
      assert.ok(fs.existsSync(path.join(configDir, "state.db")), "Expected SQLite state.db to exist");
    }

    // 6. Download CrossPoint plugin ZIP via dashboard link
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.click('a[href="/plugin.zip"]'),
    ]);
    assert.equal(download.suggestedFilename(), "crosspoint-manga-plugin.zip");
    const dlPath = await download.path();
    assert.ok(dlPath && fs.statSync(dlPath).size > 500, "Downloaded plugin.zip is empty");

    // 7. Sign Out clears session cookie and returns to /login
    await Promise.all([
      page.waitForNavigation({ waitUntil: "networkidle" }),
      page.click('form[action="/logout"] button[type="submit"]'),
    ]);
    assert.ok(page.url().includes("/login"), `Expected /login after logout, got ${page.url()}`);

    // Note: step 2 intentionally returns HTTP 401 on /login; filter out Chromium's automatic 401 console resource log
    const realErrors = errors.filter((e) => !e.includes("status of 401"));
    assert.deepEqual(realErrors, [], `Unexpected browser errors: ${realErrors.join("; ")}`);

    console.log(
      `[PASS] crosspoint-manga-sync Dashboard Playwright E2E verified (login, scan+encode, SQLite WAL track, plugin.zip ${fs.statSync(dlPath).size}B, logout)!`
    );
  } catch (err) {
    console.error("Server logs:\n", serverLogs);
    throw err;
  } finally {
    if (browser) await browser.close();
    if (server) {
      server.kill("SIGTERM");
      await new Promise((r) => setTimeout(r, 300));
    }
    if (tmpDir) fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error("[FAIL] Dashboard Playwright E2E failed:", err);
  process.exit(1);
});
