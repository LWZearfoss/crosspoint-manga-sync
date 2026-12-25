----------------------------- MODULE MangaSync -----------------------------
(*
 * Formally verified TLA+ specification of the concurrent distributed state
 * machine in `crosspoint-manga-sync` (`state.py`, `transfers.py`,
 * `suwayomi.py`, `progress.py`, `app.py`).
 *
 * Upgraded v3.0.0 specification closing all 5 Round 2 modeling gaps:
 *   1. Splits `seriesAlive` from durable SQLite `snapPresent` (`synced_volume_snapshots`),
 *      verifying `DeletedSeriesWritebackGC` even when a deleted series still has a cached snapshot.
 *   2. Models `catalogLoaded` + `ServerRestartColdStart` + `SyncPassFailed` + `SyncPassRecover`,
 *      verifying `NoLostWriteback` across cold-start server restarts while Suwayomi is unreachable.
 *   3. Models true atomic transactional outbox enqueue inside `ReceiveOnlineProgress` and
 *      `ReceiveOfflineProgress` (zero crash-before-enqueue gap; async RPC drains from durable outbox).
 *   4. Models `bundleKnown` + `BundleExpireOrRestart` (TTL eviction / restart during bundle transfer),
 *      verifying expired bundle downloads fail closed (`410 Gone`) without breaking `AtomicBundleSafety`.
 *   5. Models `pendingResetTs` + `DelayedPreDownloadEvent` (stale pre-download RTC event arriving
 *      after layout-shifted download), verifying `SidecarResetSafety` is never clobbered.
 *)
EXTENDS Naturals, FiniteSets

CONSTANTS MaxClock

Vols == {1, 2}
Sigs == {0, 1, 2, 3}
Pos  == {0, 1, 2}
Ts   == 0..MaxClock

Max(a, b) == IF a >= b THEN a ELSE b

VARIABLES
  (* --- Server catalog & durable snapshot state --- *)
  seriesAlive,      \* BOOLEAN: series exists in Suwayomi catalog
  catalogLoaded,    \* BOOLEAN: in-memory `series_map` populated since last restart
  snapPresent,      \* BOOLEAN: durable SQLite `synced_volume_snapshots[1]` exists
  srvSig,           \* [Vols -> {1, 2, 3}]: current on-disk signature per vol
  v1ShiftedAt2,     \* BOOLEAN: whether Vol 1 rebuild 1->2 shifted chapter layout

  (* --- Device & transfer protocol state --- *)
  devSig,           \* [Vols -> Sigs]: signature of bytes stored on device
  syncedSig,        \* [Vols -> Sigs]: durable SQLite `synced_volumes`
  xferMode,         \* {"idle", "direct", "bundle"}
  directVol,        \* Vols: active volume for direct transfer
  directSnap,       \* Sigs: snapshot signature opened at direct transfer start
  bundleKnown,      \* BOOLEAN: volatile in-memory bundle token still exists (FALSE on TTL/restart)
  bundleSnap,       \* [Vols -> Sigs]: per-vol snapshot opened in active bundle
  bundleDone,       \* SUBSET Vols: bundle members whose bytes finished streaming
  bundleStartSynced,\* [Vols -> Sigs]: snapshot of syncedSig at StartBundle
  sidecarResetFor,  \* Sigs: sig for which sidecar armed a progress.bin reset on Vol 1
  pendingReset,     \* Sigs: durable SQLite `pending_progress_resets[1]` (0 = none)
  pendingResetTs,   \* Ts: logical timestamp when `pendingReset` was armed
  resetDelivered,   \* Sigs: sig for which device applied progress.bin reset on Vol 1

  (* --- Two-way reading progress & transactional Suwayomi writeback state (on Vol 1) --- *)
  clock,            \* Ts: monotonic server/RTC logical clock
  srvProgPos,       \* Pos: durable SQLite `reading_progress[1].page`
  srvProgTs,        \* Ts: durable SQLite `reading_progress[1].rtc_updated_at`
  srvProgIsRtc,     \* BOOLEAN: sticky RTC provenance flag
  lastOnlinePos,    \* Pos: ghost history of most recent online RTC event
  lastOnlineTs,     \* Ts: ghost timestamp of most recent online RTC event
  highWaterPos,     \* Pos: ghost high-water progress reached while seriesAlive
  suwUp,            \* BOOLEAN: Suwayomi GraphQL availability
  suwReadPos,       \* Pos: Suwayomi remote high-water read state
  suwHighWater,     \* Pos: ghost max of suwReadPos (verifies non-regression)
  wbQueue,          \* [active : BOOLEAN, pos : Pos, ts : Ts]: durable SQLite outbox
  wbInFlight        \* [active : BOOLEAN, pos : Pos, ts : Ts]: volatile async RPC

vars == <<
  seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
  devSig, syncedSig, xferMode, directVol, directSnap,
  bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
  sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
  clock, srvProgPos, srvProgTs, srvProgIsRtc,
  lastOnlinePos, lastOnlineTs, highWaterPos,
  suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight
>>

EmptyWb == [active |-> FALSE, pos |-> 0, ts |-> 0]

NeedsReset(oldSig, newSig) ==
  v1ShiftedAt2 /\ (oldSig = 1) /\ (newSig >= 2)

\* Component-wise join-semilattice enqueue for durable `pending_suwayomi_writebacks`
JoinWb(q, p, t) ==
  IF q.active
  THEN [active |-> TRUE, pos |-> Max(q.pos, p), ts |-> Max(q.ts, t)]
  ELSE [active |-> TRUE, pos |-> p, ts |-> t]

Init ==
  /\ seriesAlive       = TRUE
  /\ catalogLoaded     = TRUE
  /\ snapPresent       = TRUE
  /\ srvSig            = [v \in Vols |-> 1]
  /\ v1ShiftedAt2      = FALSE
  /\ devSig            = [v \in Vols |-> IF v = 1 THEN 1 ELSE 0]
  /\ syncedSig         = [v \in Vols |-> IF v = 1 THEN 1 ELSE 0]
  /\ xferMode          = "idle"
  /\ directVol         = 1
  /\ directSnap        = 0
  /\ bundleKnown       = FALSE
  /\ bundleSnap        = [v \in Vols |-> 0]
  /\ bundleDone        = {}
  /\ bundleStartSynced = [v \in Vols |-> IF v = 1 THEN 1 ELSE 0]
  /\ sidecarResetFor   = 0
  /\ pendingReset      = 0
  /\ pendingResetTs    = 0
  /\ resetDelivered    = 0
  /\ clock             = 0
  /\ srvProgPos        = 0
  /\ srvProgTs         = 0
  /\ srvProgIsRtc      = FALSE
  /\ lastOnlinePos     = 0
  /\ lastOnlineTs      = 0
  /\ highWaterPos      = 0
  /\ suwUp             = TRUE
  /\ suwReadPos        = 0
  /\ suwHighWater      = 0
  /\ wbQueue           = EmptyWb
  /\ wbInFlight        = EmptyWb

(* =========================================================================
   A. Server Catalog Rebuild, Deletion, Cold-Start Restart & Sync Recovery
   ========================================================================= *)

RebuildVol1To2(shifted) ==
  /\ seriesAlive /\ catalogLoaded
  /\ srvSig[1] = 1
  /\ srvSig' = [srvSig EXCEPT ![1] = 2]
  /\ v1ShiftedAt2' = shifted
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, devSig, syncedSig,
                 xferMode, directVol, directSnap, bundleKnown, bundleSnap,
                 bundleDone, bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

RebuildVol1To3 ==
  /\ seriesAlive /\ catalogLoaded
  /\ srvSig[1] = 2
  /\ srvSig' = [srvSig EXCEPT ![1] = 3]
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, v1ShiftedAt2, devSig,
                 syncedSig, xferMode, directVol, directSnap, bundleKnown,
                 bundleSnap, bundleDone, bundleStartSynced, sidecarResetFor,
                 pendingReset, pendingResetTs, resetDelivered, clock, srvProgPos,
                 srvProgTs, srvProgIsRtc, lastOnlinePos, lastOnlineTs,
                 highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

\* Clean full sync discovers series was deleted in Suwayomi (even while `snapPresent = TRUE`!).
\* Fixed (F2-2 & F3-5): checks `allow_gc /\ ~seriesAlive` BEFORE `snapPresent`, clearing
\* both orphaned `wbQueue` AND orphaned `snapPresent` cleanly!
DeleteSeriesCleanSync ==
  /\ seriesAlive /\ catalogLoaded /\ suwUp
  /\ xferMode = "idle"
  /\ seriesAlive' = FALSE
  /\ snapPresent' = FALSE
  /\ wbQueue' = EmptyWb
  /\ UNCHANGED <<catalogLoaded, srvSig, v1ShiftedAt2, devSig, syncedSig,
                 xferMode, directVol, directSnap, bundleKnown, bundleSnap,
                 bundleDone, bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbInFlight>>

\* Gap 2: Server restarts cold (`catalogLoaded' = FALSE`, volatile transfers/bundle/in-flight RPC lost),
\* while durable SQLite state (`syncedSig`, `snapPresent`, `pendingReset`, `wbQueue`, `srvProg*`) survives!
ServerRestartColdStart ==
  /\ catalogLoaded
  /\ catalogLoaded' = FALSE
  /\ xferMode' = "idle"
  /\ directSnap' = 0
  /\ bundleKnown' = FALSE
  /\ bundleSnap' = [v \in Vols |-> 0]
  /\ bundleDone' = {}
  /\ sidecarResetFor' = 0
  /\ wbInFlight' = EmptyWb
  /\ UNCHANGED <<seriesAlive, snapPresent, srvSig, v1ShiftedAt2, devSig,
                 syncedSig, directVol, bundleStartSynced, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue>>

\* Gap 2: Cold-start sync pass while Suwayomi is unreachable MUST leave durable `wbQueue` intact!
SyncPassFailed ==
  /\ ~catalogLoaded /\ ~suwUp
  /\ UNCHANGED vars

\* Gap 2: First clean sync pass after cold start reloads catalog (`catalogLoaded' = TRUE`)
\* and only GCs `wbQueue` if `~seriesAlive`!
SyncPassRecover ==
  /\ ~catalogLoaded /\ suwUp
  /\ catalogLoaded' = TRUE
  /\ wbQueue' = IF seriesAlive THEN wbQueue ELSE EmptyWb
  /\ snapPresent' = IF seriesAlive THEN snapPresent ELSE FALSE
  /\ UNCHANGED <<seriesAlive, srvSig, v1ShiftedAt2, devSig, syncedSig,
                 xferMode, directVol, directSnap, bundleKnown, bundleSnap,
                 bundleDone, bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbInFlight>>

(* =========================================================================
   B. Direct Single-File Download Protocol (TOCTOU-Safe)
   ========================================================================= *)

StartDirectDownload(v) ==
  /\ seriesAlive /\ catalogLoaded
  /\ xferMode = "idle"
  /\ syncedSig[v] < srvSig[v]
  /\ xferMode' = "direct"
  /\ directVol' = v
  /\ directSnap' = srvSig[v]
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, bundleKnown, bundleSnap, bundleDone,
                 bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

CompleteDirectDownload ==
  /\ xferMode = "direct"
  /\ LET v == directVol
         s == directSnap
         oldS == syncedSig[v]
         armReset == v = 1 /\ (NeedsReset(oldS, s) \/ pendingReset # 0)
     IN
     /\ devSig' = [devSig EXCEPT ![v] = s]
     /\ syncedSig' = [syncedSig EXCEPT ![v] = s]
     /\ snapPresent' = IF v = 1 THEN TRUE ELSE snapPresent
     /\ pendingReset' = IF armReset THEN s ELSE pendingReset
     /\ pendingResetTs' = IF armReset THEN clock ELSE pendingResetTs
     /\ xferMode' = "idle"
     /\ directSnap' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, srvSig, v1ShiftedAt2, directVol,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

AbortDirectDownload ==
  /\ xferMode = "direct"
  /\ xferMode' = "idle"
  /\ directSnap' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, directVol, bundleKnown, bundleSnap,
                 bundleDone, bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

(* =========================================================================
   C. Atomic Multi-Volume Bundle Protocol + Bundle Expiry + Sidecar Safety
   ========================================================================= *)

StartBundle ==
  /\ seriesAlive /\ catalogLoaded
  /\ xferMode = "idle"
  /\ \E v \in Vols : syncedSig[v] < srvSig[v]
  /\ xferMode' = "bundle"
  /\ bundleKnown' = TRUE
  /\ bundleSnap' = [v \in Vols |-> 0]
  /\ bundleDone' = {}
  /\ bundleStartSynced' = syncedSig
  /\ sidecarResetFor' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, directVol, directSnap, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

\* Gap 4: Bundle token expires (TTL / LRU eviction) mid-download!
\* Server MUST fail closed (`410 Gone`), NEVER silently fall back to non-atomic direct commit!
BundleExpireOrRestart ==
  /\ xferMode = "bundle"
  /\ bundleKnown
  /\ bundleKnown' = FALSE
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleSnap, bundleDone, bundleStartSynced, sidecarResetFor,
                 pendingReset, pendingResetTs, resetDelivered, clock, srvProgPos,
                 srvProgTs, srvProgIsRtc, lastOnlinePos, lastOnlineTs,
                 highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

DownloadBundleMember(v) ==
  /\ xferMode = "bundle"
  /\ bundleKnown
  /\ v \notin bundleDone
  /\ bundleSnap' = [bundleSnap EXCEPT ![v] = srvSig[v]]
  /\ bundleDone' = bundleDone \cup {v}
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleStartSynced, sidecarResetFor, pendingReset,
                 pendingResetTs, resetDelivered, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

FetchBundleSidecar ==
  /\ xferMode = "bundle"
  /\ bundleKnown
  /\ 1 \in bundleDone
  /\ sidecarResetFor = 0
  /\ (NeedsReset(syncedSig[1], bundleSnap[1]) \/ pendingReset # 0)
  /\ sidecarResetFor' = bundleSnap[1]
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 pendingReset, pendingResetTs, resetDelivered, clock, srvProgPos,
                 srvProgTs, srvProgIsRtc, lastOnlinePos, lastOnlineTs,
                 highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

CompleteBundle ==
  /\ xferMode = "bundle"
  /\ bundleKnown
  /\ bundleDone = Vols
  /\ LET s1 == bundleSnap[1]
         s2 == bundleSnap[2]
         old1 == syncedSig[1]
         needR == NeedsReset(old1, s1) \/ (pendingReset # 0)
         armR == needR /\ sidecarResetFor # s1
     IN
     /\ devSig' = [v \in Vols |-> IF v = 1 THEN s1 ELSE s2]
     /\ syncedSig' = [v \in Vols |-> IF v = 1 THEN s1 ELSE s2]
     /\ snapPresent' = TRUE
     /\ resetDelivered' = IF sidecarResetFor = s1 /\ needR THEN s1 ELSE resetDelivered
     /\ pendingReset' = IF armR THEN s1
                        ELSE IF sidecarResetFor = s1 /\ needR THEN 0
                        ELSE pendingReset
     /\ pendingResetTs' = IF armR THEN clock ELSE pendingResetTs
     /\ xferMode' = "idle"
     /\ bundleKnown' = FALSE
     /\ bundleSnap' = [v \in Vols |-> 0]
     /\ bundleDone' = {}
     /\ sidecarResetFor' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, srvSig, v1ShiftedAt2, directVol,
                 directSnap, bundleStartSynced, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

AbortBundle ==
  /\ xferMode = "bundle"
  /\ xferMode' = "idle"
  /\ bundleKnown' = FALSE
  /\ bundleSnap' = [v \in Vols |-> 0]
  /\ bundleDone' = {}
  /\ sidecarResetFor' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, directVol, directSnap, bundleStartSynced,
                 pendingReset, pendingResetTs, resetDelivered, clock, srvProgPos,
                 srvProgTs, srvProgIsRtc, lastOnlinePos, lastOnlineTs,
                 highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

DeliverPendingReset ==
  /\ pendingReset # 0
  /\ pendingReset = syncedSig[1]
  /\ resetDelivered' = pendingReset
  /\ pendingReset' = 0
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingResetTs, clock, srvProgPos, srvProgTs,
                 srvProgIsRtc, lastOnlinePos, lastOnlineTs, highWaterPos,
                 suwUp, suwReadPos, suwHighWater, wbQueue, wbInFlight>>

\* Gap 5: Delayed pre-download RTC event (`evTs < pendingResetTs`) arriving while
\* `pendingReset` is armed MUST be rejected without clobbering `pendingReset`!
DelayedPreDownloadEvent(p, evTs) ==
  /\ snapPresent
  /\ pendingReset # 0
  /\ evTs \in Ts
  /\ evTs < pendingResetTs
  /\ p \in Pos
  /\ UNCHANGED vars

(* =========================================================================
   D. Two-Way Progress Reporting & Transactional Outbox Suwayomi Writeback
   ========================================================================= *)

\* Gap 3 (Transactional Outbox): `ReceiveOnlineProgress` ALWAYS enqueues `wbQueue`
\* atomically in the SAME SQLite WAL transaction as `srvProgPos` (works even during
\* cold start when `~catalogLoaded /\ snapPresent`!), so server crash before async RPC
\* NEVER loses a writeback!
ReceiveOnlineProgress(p) ==
  /\ seriesAlive /\ snapPresent
  /\ clock < MaxClock
  /\ p \in Pos
  /\ p # srvProgPos
  /\ LET t == clock + 1
         hw == Max(highWaterPos, p)
     IN
     /\ clock' = t
     /\ srvProgPos' = p
     /\ srvProgTs' = t
     /\ srvProgIsRtc' = TRUE
     /\ lastOnlinePos' = p
     /\ lastOnlineTs' = t
     /\ highWaterPos' = hw
     /\ wbQueue' = JoinWb(wbQueue, p, t)
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 suwUp, suwReadPos, suwHighWater, wbInFlight>>

\* Offline/no-RTC progress event (`ts = 0`): sticky `srvProgIsRtc` & `srvProgTs` NEVER
\* regress online RTC progress, and atomically enqueues into durable `wbQueue`!
ReceiveOfflineProgress(p) ==
  /\ seriesAlive /\ snapPresent
  /\ p \in Pos
  /\ p # srvProgPos
  /\ IF srvProgIsRtc /\ p <= srvProgPos
     THEN UNCHANGED <<srvProgPos, srvProgTs, srvProgIsRtc, highWaterPos, wbQueue>>
     ELSE /\ srvProgPos' = p
          /\ srvProgTs' = srvProgTs
          /\ srvProgIsRtc' = srvProgIsRtc
          /\ highWaterPos' = Max(highWaterPos, p)
          /\ wbQueue' = JoinWb(wbQueue, p, srvProgTs)
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, lastOnlinePos, lastOnlineTs, suwUp, suwReadPos,
                 suwHighWater, wbInFlight>>

\* Async writeback worker starts RPC only when catalog is loaded (never wipes on cold start!)
StartWritebackDrain ==
  /\ seriesAlive /\ catalogLoaded
  /\ wbQueue.active
  /\ ~wbInFlight.active
  /\ wbInFlight' = wbQueue
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, srvProgPos, srvProgTs, srvProgIsRtc, lastOnlinePos,
                 lastOnlineTs, highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue>>

\* Product-order Compare-And-Clear RPC completion: only clears `wbQueue` if BOTH
\* `wbQueue.ts <= wbInFlight.ts` AND `wbQueue.pos <= newSuw`!
CompleteWritebackSuccess ==
  /\ wbInFlight.active
  /\ suwUp
  /\ LET newSuw == IF seriesAlive THEN Max(suwReadPos, wbInFlight.pos) ELSE suwReadPos
     IN
     /\ suwReadPos' = newSuw
     /\ suwHighWater' = Max(suwHighWater, newSuw)
     /\ wbQueue' = IF ~seriesAlive /\ catalogLoaded
                   THEN EmptyWb
                   ELSE IF wbQueue.active /\ wbQueue.ts <= wbInFlight.ts /\ wbQueue.pos <= newSuw
                        THEN EmptyWb
                        ELSE wbQueue
     /\ wbInFlight' = EmptyWb
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, srvProgPos, srvProgTs, srvProgIsRtc, lastOnlinePos,
                 lastOnlineTs, highWaterPos, suwUp>>

CompleteWritebackFail ==
  /\ wbInFlight.active
  /\ (~suwUp \/ ~seriesAlive)
  /\ wbInFlight' = EmptyWb
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, srvProgPos, srvProgTs, srvProgIsRtc, lastOnlinePos,
                 lastOnlineTs, highWaterPos, suwUp, suwReadPos, suwHighWater, wbQueue>>

SuwayomiDown ==
  /\ suwUp
  /\ suwUp' = FALSE
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, srvProgPos, srvProgTs, srvProgIsRtc, lastOnlinePos,
                 lastOnlineTs, highWaterPos, suwReadPos, suwHighWater,
                 wbQueue, wbInFlight>>

SuwayomiRecover ==
  /\ ~suwUp
  /\ suwUp' = TRUE
  /\ UNCHANGED <<seriesAlive, catalogLoaded, snapPresent, srvSig, v1ShiftedAt2,
                 devSig, syncedSig, xferMode, directVol, directSnap,
                 bundleKnown, bundleSnap, bundleDone, bundleStartSynced,
                 sidecarResetFor, pendingReset, pendingResetTs, resetDelivered,
                 clock, srvProgPos, srvProgTs, srvProgIsRtc, lastOnlinePos,
                 lastOnlineTs, highWaterPos, suwReadPos, suwHighWater,
                 wbQueue, wbInFlight>>

Next ==
  \/ \E sh \in BOOLEAN : RebuildVol1To2(sh)
  \/ RebuildVol1To3
  \/ DeleteSeriesCleanSync
  \/ ServerRestartColdStart
  \/ SyncPassFailed
  \/ SyncPassRecover
  \/ \E v \in Vols : StartDirectDownload(v)
  \/ CompleteDirectDownload
  \/ AbortDirectDownload
  \/ StartBundle
  \/ BundleExpireOrRestart
  \/ \E v \in Vols : DownloadBundleMember(v)
  \/ FetchBundleSidecar
  \/ CompleteBundle
  \/ AbortBundle
  \/ DeliverPendingReset
  \/ \E p \in Pos, t \in Ts : DelayedPreDownloadEvent(p, t)
  \/ \E p \in Pos : ReceiveOnlineProgress(p)
  \/ \E p \in Pos : ReceiveOfflineProgress(p)
  \/ StartWritebackDrain
  \/ CompleteWritebackSuccess
  \/ CompleteWritebackFail
  \/ SuwayomiDown
  \/ SuwayomiRecover

\* Weak fairness for recovery, catalog reload, draining, and reset delivery
Fairness ==
  /\ WF_vars(SuwayomiRecover)
  /\ WF_vars(SyncPassRecover)
  /\ WF_vars(StartWritebackDrain)
  /\ WF_vars(CompleteWritebackSuccess)
  /\ WF_vars(CompleteWritebackFail)
  /\ WF_vars(DeliverPendingReset)

Spec == Init /\ [][Next]_vars /\ Fairness

(* =========================================================================
   FORMAL SAFETY INVARIANTS (Verified across EVERY reachable state!)
   ========================================================================= *)

TypeOK ==
  /\ seriesAlive \in BOOLEAN
  /\ catalogLoaded \in BOOLEAN
  /\ snapPresent \in BOOLEAN
  /\ srvSig \in [Vols -> {1, 2, 3}]
  /\ v1ShiftedAt2 \in BOOLEAN
  /\ devSig \in [Vols -> Sigs]
  /\ syncedSig \in [Vols -> Sigs]
  /\ xferMode \in {"idle", "direct", "bundle"}
  /\ directVol \in Vols
  /\ directSnap \in Sigs
  /\ bundleKnown \in BOOLEAN
  /\ bundleSnap \in [Vols -> Sigs]
  /\ bundleDone \subseteq Vols
  /\ bundleStartSynced \in [Vols -> Sigs]
  /\ sidecarResetFor \in Sigs
  /\ pendingReset \in Sigs
  /\ pendingResetTs \in Ts
  /\ resetDelivered \in Sigs
  /\ clock \in Ts
  /\ srvProgPos \in Pos
  /\ srvProgTs \in Ts
  /\ srvProgIsRtc \in BOOLEAN
  /\ lastOnlinePos \in Pos
  /\ lastOnlineTs \in Ts
  /\ highWaterPos \in Pos
  /\ suwUp \in BOOLEAN
  /\ suwReadPos \in Pos
  /\ suwHighWater \in Pos
  /\ wbQueue \in [active : BOOLEAN, pos : Pos, ts : Ts]
  /\ wbInFlight \in [active : BOOLEAN, pos : Pos, ts : Ts]

TOCTOUCommitSafety ==
  \A v \in Vols :
    /\ devSig[v] <= srvSig[v]
    /\ syncedSig[v] = devSig[v]

AtomicBundleSafety ==
  (xferMode = "bundle") => (syncedSig = bundleStartSynced)

SidecarResetSafety ==
  (v1ShiftedAt2 /\ devSig[1] >= 2) =>
    (resetDelivered >= 2 \/ pendingReset = syncedSig[1])

OfflineNeverRegressesOnline ==
  (lastOnlineTs > 0) => (srvProgPos >= lastOnlinePos)

SuwayomiMonotonicity ==
  suwReadPos >= suwHighWater

NoLostWriteback ==
  (seriesAlive /\ highWaterPos > suwReadPos) =>
    (wbQueue.active /\ wbQueue.pos >= highWaterPos)

Safety ==
  /\ TypeOK
  /\ TOCTOUCommitSafety
  /\ AtomicBundleSafety
  /\ SidecarResetSafety
  /\ OfflineNeverRegressesOnline
  /\ SuwayomiMonotonicity
  /\ NoLostWriteback

(* =========================================================================
   FORMAL TEMPORAL LIVENESS PROPERTIES (Verified under Fairness!)
   ========================================================================= *)

\* Assuming Suwayomi stays reachable and restarts eventually stabilize (<>[]catalogLoaded),
\* every alive series's high-water read progress eventually converges in Suwayomi!
EventualWritebackConvergence ==
  (<>[]suwUp /\ <>[]catalogLoaded) =>
    []((seriesAlive /\ highWaterPos > suwReadPos) =>
        <>(~seriesAlive \/ suwReadPos >= highWaterPos))

DeletedSeriesWritebackGC ==
  [](~seriesAlive => <>(~wbQueue.active /\ ~wbInFlight.active))

EventualResetDelivery ==
  []((pendingReset # 0) => <>(pendingReset = 0))

=============================================================================
