# CrossPoint Manga Sync Formal Verification (`Lean 4` + `TLA+`)

Machine-checked formal specifications covering both the pure arithmetic progress laws and the concurrent distributed sync state machine:

- **[`ProgressModel.lean`](ProgressModel.lean)** (Lean 4 — 20 theorems, `0 sorry`, `0 axiom`, `0 native_decide`):
  1. Exact round-half-to-even `xtc_screen_to_source_page <-> source_page_to_xtc_screen` bounds, monotonicity, endpoint exactness, and the **Exact Zero-Drift Left-Inverse Theorem** whenever $2 \le P \le S$ (`galois_exact_left_inverse`).
  2. Monotonicity counterexample for branched `bp % 100` (`pageFromBpBuggy_not_monotone`) vs. the **Unified Branch-Free Galois Adjoint** $\lceil \mathrm{bp} \cdot N / 10000 \rceil - 1$ (`pageFromBpUnified_mono`, `pageFromBpUnified_matches_whole_percent`, `pageFromBp_galois_connection`, `pageFromBp_exact_roundtrip_highres`).
  3. Volume-change prefix preservation and bounded revert-to-chapter-start safety (`resolve_unchanged_preserves_page`, `resolve_append_compatible_preserves_page`, `resolve_reset_lands_in_bounds_at_chapter_start`).

- **[`MangaSync.tla`](MangaSync.tla) & [`MangaSync.cfg`](MangaSync.cfg)** (TLA+ / TLC model checking — ~5.0M states generated, ~715K distinct states, 0 errors):
  - **7 Safety Invariants:** `TypeOK`, `TOCTOUCommitSafety`, `AtomicBundleSafety`, `SidecarResetSafety`, `OfflineNeverRegressesOnline`, `SuwayomiMonotonicity`, `NoLostWriteback`.
  - **3 Temporal Liveness Properties:** `EventualWritebackConvergence`, `DeletedSeriesWritebackGC`, `EventualResetDelivery`.

## Running Verification

```bash
lean formal/ProgressModel.lean
java -cp tla2tools.jar tlc2.TLC -workers auto -config formal/MangaSync.cfg formal/MangaSync.tla
# or via Makefile:
make formal
```

Runtime invariant tests exercising the real FastAPI / SQLite WAL / Suwayomi implementation live in `tests/test_formal_invariants.py`.
