# Engineering & Quality Standards (`crosspoint-manga-sync`)

This document encodes the engineering principles, review architecture, and testing invariants expected for every non-trivial change to `crosspoint-manga-sync`.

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
3. **Security by Default:**
   - Constant-time comparison (`secrets.compare_digest`) for both Basic Auth and secret plugin tokens.
   - Strict path normalization and confinement (`is_relative_to`, rejecting `..`, `\`, NUL bytes, and header-injection characters) on every file, sidecar, and progress endpoint.
   - Zero hardcoded personal paths, hostnames, credentials, or copyrighted fixtures anywhere in git.

---

## 2. Implementer–Critic–Judge Multi-Agent Development Loop

Every significant feature or release change must pass an iterative **Implementer -> Multi-Agent Review Council -> Cold-Context Final Judge** loop until the Judge issues a clean **PASS**:

1. **Implementer:** Designs clean modular abstractions (e.g., isolated `progress.py` domain logic), updates CrossPoint plugin manifests/sidecars, and adds thorough tests.
2. **Multi-Agent Review Council (run independently / in parallel):**
   - **Edge-Case & Security Fuzzer:** Fuzzes path traversal, malformed filenames, corrupt JSON/state recovery, out-of-order/duplicate CrossPoint events, integer boundary inputs, and concurrent sync/download races.
   - **Adversarial Test & Gap Auditor:** Audits all tests to eliminate vacuous assertions, weak mocks, untested error branches, and firmware-contract mismatches.
   - **Code Architecture & Entropy Auditor:** Continuously guards against codebase degradation into spaghetti—flagging heuristic creep, deeply nested conditionals, duplicated state/endpoint logic, locking gaps, oversized handlers, async event-loop blocking I/O, and drift across manifests/tests, recommending concrete structural simplifications before merge.
3. **Cold-Context Final Judge:** Runs in a fresh zero-history context after all council findings are fixed, executes the full CI verification suite, audits `git status` and `git diff`, and issues a strict **PASS / FAIL** gate.

---

## 3. Testing Doctrine

Tests in `tests/` must verify:
1. **Chapter-Progress & Volume-Change Semantics:** Exact GCC 32-bit `libstdc++` MurmurHash2 & `progress.bin` binary format, `percent`/`bp` inversion, append-only preservation, layout-change revert to `start_page` of active chapter, cross-volume chapter re-chunking, deleted-chapter fallback, and `event.id` deduplication.
2. **Crash Consistency & Resilience:** Corrupt `state.json` / `.volumes.json` recovery, atomic write durability, interrupted/partial streaming download NOT marking volume synced, and Suwayomi transient failure preserving existing library.
3. **Security & Path Fuzzing:** Traversal attempts (`..`, URL-encoded `%2e%2e`, backslashes, NUL bytes), auth/token rejection, and header injection sanitization.
4. **CrossPoint Plugin Contract:** Valid `manifest.json`, `device.json` (`browse`, `download.bundle`, `events`, `require_meta`), sibling `.meta.json` sidecars, companion `plugin.js`, and valid `.zip` archive structure.

---

## 4. Required Verification Gate Before Commit / Tag

Every commit or release tag must pass all 8 CI gates cleanly:

1. Code architecture, 4-layer DAG, complexity & hygiene gate (`make arch` / `python scripts/check_architecture.py`)
2. Static lint & type check (`make lint` / `ruff check src tests benchmarks scripts` & `mypy src`)
3. Full test & protocol fuzz suite across Python 3.11–3.13 (`make test` / `pytest -v`)
4. CrossPoint plugin manifest/contract & Node JS syntax check (`make plugin-check` / `node --check`)
5. Wheel & sdist packaging + clean sdist install smoke test (`make build`)
6. Performance, complexity-scaling & peak-memory benchmark gate (`make bench` / `python benchmarks/bench_ci.py --check`)
7. Live Playwright Chromium Dashboard E2E (`node tests/e2e/test_dashboard.spec.mjs`)
8. Docker image build & health smoke check (when `Dockerfile` or dependencies change)
