# Engineering & Quality Standards (`crosspoint-manga-sync`)

This document encodes the permanent engineering principles, mandatory adversarial review loops, regression testing rules, and release gates expected for every non-trivial change to `crosspoint-manga-sync`. These rules are automatically loaded by the agent harness and guarded by `scripts/check_architecture.py`.

---

## 1. Core Architectural Philosophy

1. **First-Principles Correctness & Crash Consistency:**
   - Persistent server state lives in transactional SQLite WAL (`state.db`, `PRAGMA page_size = 4096`) with per-row JSON decode resilience, durable `pending_suwayomi_writebacks` retry queuing, and nanosecond-stamped corrupt DB/JSON quarantine recovery.
   - Sidecar metadata writes (`.volumes.json`, `secret.txt`) must be **atomic** (unique sibling temp file + flush + `os.replace`) and **thread-safe** under concurrent streaming downloads, event webhooks, and background sync cycles.
   - Download completion checks `(size_bytes, mtime_ns, inode)` of the exact file descriptor actually streamed (preventing TOCTOU stale-signature marking), and bundle trackers refresh TTL on active progress without degrading expired bundles into non-atomic commits.
   - Transient upstream failures (e.g., Suwayomi restart or timeout) must **never** wipe out the live device catalog.
2. **Chapter-Level Progress Invariant (Volume Change & Two-Way Suwayomi Safety):**
   - CrossPoint tracks `.xtc` reading position by 0-indexed page number in `/.crosspoint/xtc_<hash>/progress.bin`, while Suwayomi tracks source manga pages per chapter (`lastPageRead`, `pageCount`).
   - **Proportional Mapping & Non-Destructive Writeback:** Map between packed e-ink screens and source manga pages proportionally (`xtc_screen_to_source_page` / `source_page_to_xtc_screen`), never clobbering `isRead: true` on mid-chapter re-reads or rewinds, marking prior-volume chapters read when advancing across volumes, and retrying failed GraphQL mutations durably via `pending_suwayomi_writebacks`.
   - **Append-only volume growth** (earlier chapter page spans unchanged): preserve the reader's exact page and leave `progress.bin` untouched so offline page turns are never clobbered.
   - **Layout / encoder / chapter change** (prefix chapter page offsets shifted or rebuilt): resolve the reader's active chapter against the on-device volume snapshot and **revert cleanly to the first page (`start_page`) of that chapter** in the new volume.
   - Deliver progress remaps strictly through CrossPoint's sanctioned public plugin surfaces (`device.json` declarative `events`, `<book>.meta.json` sidecars with `require_meta`, and companion `plugin.js`), never bypassing firmware path guards.
3. **Native C11 `komapress` Engine & OpenVINO Hybrid Acceleration (`v4.0.0`):**
   - All page preprocessing, variational segmentation, packing, dithering, and `.xtc`/`.xtch` serialization run in native C11 `libkomapress.so` bridged via `src/crosspoint_manga_sync/komapress_native.py` (`ctypes`). Keep every `ctypes.Structure` (`kp_device_preset_t`, `kp_config_t`, `kp_blob_list_t`, `kp_xtc_info_t`, `kp_xtc_chapter_t`) and function signature bit-exact with `komapress/include/komapress.h`.
   - When `libkomapress_ov.so` and verified `RTMDet-Ins-960` weights are present, `KOMAPRESS_DEVICE` (`AUTO` preferring Intel NPU → Intel iGPU → CPU) and `KOMAPRESS_OV_CACHE_DIR` enable hardware-accelerated neuro-symbolic layout detection without blocking the FastAPI event loop (offload all encoding and filesystem discovery via `asyncio.to_thread`).
4. **Security by Default:**
   - Constant-time comparison (`secrets.compare_digest`) for both Basic Auth and secret plugin tokens.
   - Strict path normalization and confinement (`is_relative_to`, rejecting `..`, `\`, NUL bytes, and header-injection characters) on every file, sidecar, and progress endpoint.
   - Zero hardcoded personal paths, hostnames, credentials, or copyrighted fixtures anywhere in git.

---

## 2. Mandatory Per-Issue Regression Test Rule

**HARD RULE — NO EXCEPTIONS:**
Whenever **any** real-world bug or defect is discovered — whether reported by the user, observed on a live device/sync run, caught in E2E testing, or uncovered by an adversarial critic — you **MUST** codify it into a permanent deterministic regression test in `tests/` before committing:
1. **Positive Reproduction:** Faithfully reproduce the failure mode (e.g., malformed event payload, race condition, corrupt WAL/JSON, layout-change remap, writeback retry) and assert the exact fixed behavior.
2. **Negative Control(s):** Verify the fix does not break adjacent invariants (e.g., offline page turns preserved on append-only updates, non-destructive `isRead: true` preservation, unauthorized tokens rejected).
3. **Zero Private / Copyrighted Fixtures:** All tests use synthetic temporary directories, mock servers, and synthetic `.xtc` / `.cbz` fixtures.

---

## 3. Mandatory Multi-Stage Adversarial Review Loops

Every significant feature, sync/progress change, or release MUST pass **all four** review stages — iterating until every critic returns **CLEAN**, performance benchmarks are rigorously hill-climbed, and the Judge issues **PASS**:

### Stage A — Parallel 3-Way Adversarial Review Loop (Iterate Until All 3 Return CLEAN)
Launch three independent reviewers in parallel on the full diff and test suite, fix every valid finding (adding regression tests per §2), and re-run until ALL THREE report **CLEAN**:
1. **Adversarial Security & Edge-Case Fuzzer:** Fuzzes path traversal (`..`, `%2e%2e`, `\`, NUL), auth/token timing & header injection, corrupt SQLite/JSON recovery, out-of-order/duplicate CrossPoint events, integer boundary inputs, and concurrent sync/download TOCTOU races.
2. **Adversarial Firmware-Contract & Sync Systems Critic:** Audits CrossPoint ESP32-C3 `device.json` budgets (`< 8 KB`, `<= 4` events, `<= 2` `connect: true`, deferrable `reader.exit`), `.meta.json` sidecars, companion `plugin.js`, SQLite WAL crash consistency, and two-way Suwayomi GraphQL writeback invariants.
3. **Adversarial Test & Gap Auditor:** Audits all unit, fuzz, and Playwright E2E tests to eliminate vacuous assertions, weak mocks, untested error branches, and missing negative controls.

### Stage B — Code Architecture & Anti-Entropy Review Loop (Iterate Until CLEAN)
Launch an independent **Code Architecture & Anti-Entropy Critic** to guard against heuristic creep, deeply nested conditionals, duplicated state/endpoint logic, locking gaps, oversized handlers, async event-loop blocking I/O, and drift across manifests/tests. Refactor and re-run until **CLEAN**.

### Stage C — Benchmark Rigor & Performance Hill-Climbing Loop (After Quality & Verification Are CLEAN)
ONLY AFTER Stages A and B are CLEAN, ensure `benchmarks/bench_ci.py` faithfully covers sync-cycle throughput, SQLite WAL state/writeback scaling, concurrent streaming downloads, catalog generation, and tail latencies (p50/p95/p99) with non-vacuous assertions; then profile real hotspots and hill-climb runtime and memory to empirical optima with zero correctness regressions.

### Stage D — Cold-Context Final Judge (Release Gate)
Runs in a fresh zero-history context ONLY AFTER Stages A, B, and C are CLEAN. Executes all 8 verification gates (§4), inspects `git status` and `git diff`, verifies privacy/version hygiene, and issues a strict **PASS / FAIL** verdict.

---

## 4. Required Verification Gate Before Commit / Tag

Every commit or release tag must pass all **8** CI gates cleanly:

1. Code architecture, 5-layer DAG, complexity, rules budget & hygiene gate (`make arch` / `python scripts/check_architecture.py`)
2. Static lint & type check (`make lint` / `ruff check src tests benchmarks scripts` & `mypy src`)
3. Full test & protocol fuzz suite across Python 3.11–3.13 (`make test` / `pytest -v`)
4. CrossPoint plugin manifest/contract & Node JS syntax check (`make plugin-check` / `node --check`)
5. Wheel & sdist packaging + clean sdist install smoke test (`make build`)
6. Performance, complexity-scaling & peak-memory benchmark gate (`make bench` / `python benchmarks/bench_ci.py --check`)
7. Live Playwright Chromium Dashboard E2E (`node tests/e2e/test_dashboard.spec.mjs`)
8. Docker image build & health smoke check (when `Dockerfile` or dependencies change)
