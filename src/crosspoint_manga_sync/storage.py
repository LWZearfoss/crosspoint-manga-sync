"""ACID SQLite WAL persistence with automatic legacy state.json migration and corruption quarantine."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("crosspoint-manga-sync")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracked_series (slug TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS untracked_overrides (slug TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS synced_volumes (rel_path TEXT PRIMARY KEY, signature TEXT NOT NULL, snapshot_json TEXT);
CREATE TABLE IF NOT EXISTS reading_progress (
    rel_path TEXT PRIMARY KEY, volume_signature TEXT NOT NULL, chapter_name TEXT NOT NULL,
    chapter_label TEXT NOT NULL, chapter_index INTEGER NOT NULL, page_in_volume INTEGER NOT NULL,
    page_in_chapter INTEGER NOT NULL, total_pages INTEGER NOT NULL, updated_at REAL NOT NULL,
    source_event TEXT NOT NULL, ts_is_rtc INTEGER NOT NULL DEFAULT 1,
    rtc_updated_at REAL NOT NULL DEFAULT 0.0, suwayomi_chapter_id INTEGER
);
CREATE TABLE IF NOT EXISTS pending_progress_resets (
    rel_path TEXT PRIMARY KEY, volume_signature TEXT NOT NULL, target_page INTEGER NOT NULL,
    target_chapter TEXT NOT NULL, target_chapter_label TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL, is_new_volume INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_event_ids (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending_suwayomi_writebacks (
    rel_path TEXT PRIMARY KEY, payload_json TEXT NOT NULL, created_at REAL NOT NULL
);
"""


def _empty_payload() -> dict[str, Any]:
    return {
        "tracked_series": [], "untracked_overrides": [], "synced_volumes": {},
        "synced_volume_snapshots": {}, "reading_progress": {}, "pending_progress_resets": {},
        "pending_suwayomi_writebacks": {}, "seen_event_ids": [], "last_receipt_ts": 0.0,
    }


def _quarantine_file(path: Path) -> None:
    """Move a corrupt state file out of the way (`<stem>.corrupt.<ns>`) and clear SQLite WAL sidecars."""
    if path.exists():
        with contextlib.suppress(OSError):
            os.replace(path, path.with_suffix(f".corrupt.{time.time_ns()}"))
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        with contextlib.suppress(OSError):
            if sidecar.exists():
                sidecar.unlink()


def _finite_float(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return int(f) if math.isfinite(f) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _ensure_columns(conn: sqlite3.Connection) -> None:
    for stmt in (
        "ALTER TABLE reading_progress ADD COLUMN ts_is_rtc INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE reading_progress ADD COLUMN rtc_updated_at REAL NOT NULL DEFAULT 0.0",
        "ALTER TABLE reading_progress ADD COLUMN suwayomi_chapter_id INTEGER",
    ):
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute(stmt)


class SQLiteStateStore:
    """Crash-safe SQLite WAL backend for SyncState with seamless one-shot state.json migration."""

    def __init__(self, state_path: Path) -> None:
        if state_path.suffix.lower() == ".db":
            self.db_path = state_path
            self.legacy_json_path = state_path.with_suffix(".json")
        else:
            self.db_path = state_path.with_suffix(".db")
            self.legacy_json_path = state_path
        self._schema_ready = False

    def _connect(self, *, configure_wal: bool = False) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not self.db_path.exists()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        if is_new:
            conn.execute("PRAGMA page_size = 4096;")
        if is_new or configure_wal:
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _ensure_healthy_schema(self) -> bool:
        """Validate existing DB integrity (quarantining if corrupt/0-byte with WAL) and create schema if needed."""
        if self.db_path.exists():
            if self.db_path.stat().st_size == 0 and (Path(f"{self.db_path}-wal").exists() or Path(f"{self.db_path}-shm").exists()):
                log.warning("Zero-byte %s with lingering WAL/SHM sidecars; quarantining", self.db_path)
                _quarantine_file(self.db_path)
            elif self.db_path.stat().st_size > 0:
                try:
                    with contextlib.closing(self._connect(configure_wal=True)) as conn:
                        row = conn.execute("PRAGMA quick_check;").fetchone()
                        if not row or str(row[0]).lower() != "ok":
                            raise sqlite3.DatabaseError(f"quick_check failed: {row!r}")
                        conn.executescript(_SCHEMA_SQL)
                        _ensure_columns(conn)
                        self._schema_ready = True
                        return conn.execute("SELECT 1 FROM meta_kv WHERE key = 'initialized'").fetchone() is not None
                except (sqlite3.DatabaseError, OSError) as exc:
                    log.warning("Could not load corrupt %s (%s); quarantining and resetting SQLite DB", self.db_path, exc)
                    _quarantine_file(self.db_path)

        with contextlib.closing(self._connect(configure_wal=True)) as conn:
            conn.executescript(_SCHEMA_SQL)
            _ensure_columns(conn)
        self._schema_ready = True
        return False

    def get_journal_mode(self) -> str:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def load_payload(self) -> dict[str, Any]:
        """Load state from SQLite WAL, migrating legacy `state.json` on first boot if present."""
        already_init = self._ensure_healthy_schema()
        if not already_init and self.legacy_json_path.exists():
            migrated = self._migrate_legacy_json()
            return migrated if migrated is not None else _empty_payload()
        try:
            return self._read_db_payload()
        except (sqlite3.DatabaseError, OSError) as exc:
            log.warning("Failed reading %s (%s); quarantining and resetting SQLite DB", self.db_path, exc)
            _quarantine_file(self.db_path)
            with contextlib.closing(self._connect(configure_wal=True)) as conn:
                conn.executescript(_SCHEMA_SQL)
            self._schema_ready = True
            return _empty_payload()

    def _migrate_legacy_json(self) -> dict[str, Any] | None:
        """One-shot atomic migration of legacy `state.json` into SQLite WAL (quarantining corrupt JSON)."""
        try:
            def _reject_nan(tok: str) -> Any:
                raise ValueError(f"Non-standard JSON token {tok!r}")
            raw = json.loads(self.legacy_json_path.read_text(encoding="utf-8"), parse_constant=_reject_nan)
            if not isinstance(raw, dict):
                raise ValueError("state.json root must be a JSON object")
            payload = _empty_payload()
            for lk in ("tracked_series", "untracked_overrides"):
                lv = raw.get(lk)
                payload[lk] = sorted({str(x) for x in lv if isinstance(x, str)}) if isinstance(lv, list) else []
            if isinstance(raw.get("synced_volumes"), dict):
                payload["synced_volumes"] = {
                    str(k): str(v) for k, v in raw["synced_volumes"].items() if v is not None
                }
            for dict_key in (
                "synced_volume_snapshots",
                "reading_progress",
                "pending_progress_resets",
                "pending_suwayomi_writebacks",
            ):
                val = raw.get(dict_key)
                if isinstance(val, dict):
                    payload[dict_key] = {str(k): v for k, v in val.items() if isinstance(v, dict)}
            if isinstance(raw.get("seen_event_ids"), list):
                payload["seen_event_ids"] = [str(x) for x in raw["seen_event_ids"] if isinstance(x, str)]
            if raw.get("last_receipt_ts") is not None:
                payload["last_receipt_ts"] = max(0.0, _finite_float(raw.get("last_receipt_ts"), 0.0))
        except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
            log.warning("Could not parse legacy %s (%s); quarantining and resetting state", self.legacy_json_path, exc)
            _quarantine_file(self.legacy_json_path)
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute("INSERT OR REPLACE INTO meta_kv(key, value) VALUES ('schema_version', '1'), ('initialized', '1')")
                    conn.execute("COMMIT;")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            return None

        # Persist outside the JSON-quarantine handler so transient SQLite lock/IO errors never
        # misclassify a valid `state.json` as corrupt or mark an empty DB as initialized!
        self.save_payload(payload, migrated_from_json=True)
        with contextlib.suppress(OSError):
            backup = self.legacy_json_path.with_suffix(".json.migrated")
            if not backup.exists():
                os.replace(self.legacy_json_path, backup)
        log.info("Migrated legacy %s into SQLite WAL store %s", self.legacy_json_path, self.db_path)
        return self._read_db_payload()

    def _read_db_payload(self) -> dict[str, Any]:
        payload = _empty_payload()
        with contextlib.closing(self._connect()) as conn:
            payload["tracked_series"] = [str(r[0]) for r in conn.execute("SELECT slug FROM tracked_series ORDER BY slug")]
            payload["untracked_overrides"] = [
                str(r[0]) for r in conn.execute("SELECT slug FROM untracked_overrides ORDER BY slug")
            ]
            sv: dict[str, str] = {}
            snaps: dict[str, dict[str, Any]] = {}
            for rel_path, sig, snap_json in conn.execute("SELECT rel_path, signature, snapshot_json FROM synced_volumes"):
                rp = str(rel_path)
                sv[rp] = str(sig)
                if snap_json:
                    try:
                        parsed = json.loads(snap_json)
                        if isinstance(parsed, dict):
                            snaps[rp] = parsed
                    except (ValueError, TypeError) as exc:
                        log.warning("Skipping corrupt snapshot_json row for %s (%s)", rp, exc)
            payload["synced_volumes"], payload["synced_volume_snapshots"] = sv, snaps

            prog_cols = (
                "rel_path", "volume_signature", "chapter_name", "chapter_label", "chapter_index",
                "page_in_volume", "page_in_chapter", "total_pages", "updated_at", "source_event",
                "ts_is_rtc", "rtc_updated_at", "suwayomi_chapter_id",
            )
            payload["reading_progress"] = {
                str(row[0]): {
                    **dict(zip(prog_cols, row, strict=True)),
                    "ts_is_rtc": bool(row[10]),
                    "rtc_updated_at": _finite_float(row[11], 0.0),
                    "suwayomi_chapter_id": _safe_int(row[12], 0) or None,
                }
                for row in conn.execute(f"SELECT {', '.join(prog_cols)} FROM reading_progress")
            }
            reset_cols = (
                "rel_path", "volume_signature", "target_page", "target_chapter",
                "target_chapter_label", "reason", "created_at", "is_new_volume",
            )
            payload["pending_progress_resets"] = {
                str(row[0]): {**dict(zip(reset_cols, row, strict=True)), "is_new_volume": bool(row[7])}
                for row in conn.execute(f"SELECT {', '.join(reset_cols)} FROM pending_progress_resets")
            }
            wb_out: dict[str, dict[str, Any]] = {}
            for rp_wb, p_json, c_at in conn.execute(
                "SELECT rel_path, payload_json, created_at FROM pending_suwayomi_writebacks"
            ):
                try:
                    p_obj = json.loads(p_json)
                    if isinstance(p_obj, dict):
                        wb_out[str(rp_wb)] = {**p_obj, "created_at": _finite_float(c_at)}
                except (ValueError, TypeError) as exc:
                    log.warning("Skipping corrupt pending_suwayomi_writebacks row for %s (%s)", rp_wb, exc)
            payload["pending_suwayomi_writebacks"] = wb_out
            payload["seen_event_ids"] = [
                str(r[0]) for r in conn.execute("SELECT event_id FROM seen_event_ids ORDER BY seq ASC")
            ]
            row_ts = conn.execute("SELECT value FROM meta_kv WHERE key = 'last_receipt_ts'").fetchone()
            if row_ts is not None:
                payload["last_receipt_ts"] = max(0.0, _finite_float(row_ts[0]))
        return payload

    def save_payload(self, payload: dict[str, Any], *, migrated_from_json: bool = False) -> None:
        """Atomically persist the full SyncState snapshot inside a single SQLite WAL transaction."""
        need_init = not self._schema_ready or not self.db_path.exists()
        with contextlib.closing(self._connect(configure_wal=need_init)) as conn:
            if need_init:
                conn.executescript(_SCHEMA_SQL)
                _ensure_columns(conn)
                self._schema_ready = True
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM tracked_series")
                conn.executemany("INSERT OR IGNORE INTO tracked_series(slug) VALUES (?)", [(str(s),) for s in payload.get("tracked_series", [])])
                conn.execute("DELETE FROM untracked_overrides")
                conn.executemany("INSERT OR IGNORE INTO untracked_overrides(slug) VALUES (?)", [(str(s),) for s in payload.get("untracked_overrides", [])])

                synced_vols: dict[str, str] = payload.get("synced_volumes", {})
                snaps: dict[str, dict[str, Any]] = payload.get("synced_volume_snapshots", {})
                conn.execute("DELETE FROM synced_volumes")
                conn.executemany(
                    "INSERT OR REPLACE INTO synced_volumes(rel_path, signature, snapshot_json) VALUES (?, ?, ?)",
                    [
                        (
                            rp,
                            str(synced_vols.get(rp, snaps[rp].get("signature", "") if rp in snaps else "")),
                            json.dumps(snaps[rp], separators=(",", ":"), allow_nan=False) if rp in snaps else None,
                        )
                        for rp in sorted(set(synced_vols) | set(snaps))
                    ],
                )

                conn.execute("DELETE FROM reading_progress")
                prog_rows = []
                for rp, rec in payload.get("reading_progress", {}).items():
                    if not isinstance(rec, dict):
                        continue
                    upd = _finite_float(rec.get("updated_at", 0.0))
                    raw_rtc = rec.get("ts_is_rtc")
                    ts_rtc_i = (1 if raw_rtc else 0) if raw_rtc is not None else (1 if upd > 0.0 else 0)
                    rtc_ts = _finite_float(rec.get("rtc_updated_at"), upd if ts_rtc_i else 0.0)
                    if rtc_ts <= 0.0 and ts_rtc_i and upd > 0.0:
                        rtc_ts = upd
                    raw_sid = rec.get("suwayomi_chapter_id")
                    sid_i = _safe_int(raw_sid, 0)
                    prog_rows.append((
                        str(rp), str(rec.get("volume_signature", "")), str(rec.get("chapter_name", "")),
                        str(rec.get("chapter_label", "")), _safe_int(rec.get("chapter_index", 0)),
                        _safe_int(rec.get("page_in_volume", 0)), _safe_int(rec.get("page_in_chapter", 0)),
                        _safe_int(rec.get("total_pages", 0)), upd,
                        str(rec.get("source_event", "reader.exit")), ts_rtc_i, rtc_ts,
                        sid_i if sid_i > 0 else None,
                    ))
                conn.executemany(
                    "INSERT OR REPLACE INTO reading_progress("
                    "rel_path, volume_signature, chapter_name, chapter_label, chapter_index, "
                    "page_in_volume, page_in_chapter, total_pages, updated_at, source_event, "
                    "ts_is_rtc, rtc_updated_at, suwayomi_chapter_id"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    prog_rows,
                )

                conn.execute("DELETE FROM pending_progress_resets")
                conn.executemany(
                    "INSERT OR REPLACE INTO pending_progress_resets("
                    "rel_path, volume_signature, target_page, target_chapter, target_chapter_label, "
                    "reason, created_at, is_new_volume"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            str(rp), str(p.get("volume_signature", "")), _safe_int(p.get("target_page", 0)),
                            str(p.get("target_chapter", "")), str(p.get("target_chapter_label", "")),
                            str(p.get("reason", "")), _finite_float(p.get("created_at", 0.0)), 1 if p.get("is_new_volume") else 0,
                        )
                        for rp, p in payload.get("pending_progress_resets", {}).items()
                        if isinstance(p, dict)
                    ],
                )

                conn.execute("DELETE FROM pending_suwayomi_writebacks")
                conn.executemany(
                    "INSERT OR REPLACE INTO pending_suwayomi_writebacks(rel_path, payload_json, created_at) VALUES (?, ?, ?)",
                    [
                        (str(rp), json.dumps(wb, separators=(",", ":"), allow_nan=False), _finite_float(wb.get("created_at", 0.0)))
                        for rp, wb in payload.get("pending_suwayomi_writebacks", {}).items() if isinstance(wb, dict)
                    ],
                )
                conn.execute("DELETE FROM seen_event_ids")
                conn.executemany("INSERT INTO seen_event_ids(event_id) VALUES (?)", [(str(eid),) for eid in payload.get("seen_event_ids", [])])

                last_rcpt = max(0.0, _finite_float(payload.get("last_receipt_ts", 0.0)))
                kv_rows = [("schema_version", "1"), ("initialized", "1"), ("last_receipt_ts", f"{last_rcpt:.6f}")]
                if migrated_from_json:
                    kv_rows.append(("migrated_from_json", "1"))
                conn.executemany("INSERT OR REPLACE INTO meta_kv(key, value) VALUES (?, ?)", kv_rows)
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @contextlib.contextmanager
    def _write_tx(self):
        """Open a single crash-safe `BEGIN IMMEDIATE` WAL transaction, initializing schema once if needed."""
        need_init = not self._schema_ready or not self.db_path.exists()
        with contextlib.closing(self._connect(configure_wal=need_init)) as conn:
            if need_init:
                conn.executescript(_SCHEMA_SQL)
                _ensure_columns(conn)
                self._schema_ready = True
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("INSERT OR IGNORE INTO meta_kv(key, value) VALUES ('schema_version', '1'), ('initialized', '1')")
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _progress_row_tuple(rel_path: str, rec: dict[str, Any]) -> tuple[Any, ...]:
        upd = _finite_float(rec.get("updated_at", 0.0))
        raw_rtc = rec.get("ts_is_rtc")
        ts_rtc_i = (1 if raw_rtc else 0) if raw_rtc is not None else (1 if upd > 0.0 else 0)
        rtc_ts = _finite_float(rec.get("rtc_updated_at"), upd if ts_rtc_i else 0.0)
        if rtc_ts <= 0.0 and ts_rtc_i and upd > 0.0:
            rtc_ts = upd
        sid_i = _safe_int(rec.get("suwayomi_chapter_id"), 0)
        return (
            str(rel_path), str(rec.get("volume_signature", "")), str(rec.get("chapter_name", "")),
            str(rec.get("chapter_label", "")), _safe_int(rec.get("chapter_index", 0)),
            _safe_int(rec.get("page_in_volume", 0)), _safe_int(rec.get("page_in_chapter", 0)),
            _safe_int(rec.get("total_pages", 0)), upd,
            str(rec.get("source_event", "reader.exit")), ts_rtc_i, rtc_ts,
            sid_i if sid_i > 0 else None,
        )

    @staticmethod
    def _insert_seen_event_tx(conn: sqlite3.Connection, event_id: str, max_seen: int) -> None:
        if not event_id:
            return
        conn.execute("INSERT INTO seen_event_ids(event_id) VALUES (?)", (str(event_id),))
        conn.execute(
            "DELETE FROM seen_event_ids WHERE seq NOT IN "
            "(SELECT seq FROM seen_event_ids ORDER BY seq DESC LIMIT ?)",
            (max(1, int(max_seen)),),
        )

    def append_seen_event_id(self, event_id: str, *, max_seen: int = 512) -> None:
        """O(1) atomic insert of a deduped event_id."""
        if not event_id:
            return
        with self._write_tx() as conn:
            self._insert_seen_event_tx(conn, event_id, max_seen)

    def upsert_reading_progress(
        self,
        rel_path: str,
        rec: dict[str, Any],
        *,
        clear_pending_reset: bool = True,
        writeback_entry: dict[str, Any] | None = None,
        event_id: str = "",
        max_seen: int = 512,
        last_receipt_ts: float = 0.0,
    ) -> None:
        """O(1) atomic WAL transaction for a reading-progress webhook (+ transactional outbox + dedup id)."""
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO reading_progress("
                "rel_path, volume_signature, chapter_name, chapter_label, chapter_index, "
                "page_in_volume, page_in_chapter, total_pages, updated_at, source_event, "
                "ts_is_rtc, rtc_updated_at, suwayomi_chapter_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._progress_row_tuple(rel_path, rec),
            )
            if clear_pending_reset:
                conn.execute("DELETE FROM pending_progress_resets WHERE rel_path = ?", (rel_path,))
            if writeback_entry is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO pending_suwayomi_writebacks(rel_path, payload_json, created_at) VALUES (?, ?, ?)",
                    (
                        rel_path,
                        json.dumps(writeback_entry, separators=(",", ":"), allow_nan=False),
                        _finite_float(writeback_entry.get("created_at", 0.0)),
                    ),
                )
            self._insert_seen_event_tx(conn, event_id, max_seen)
            safe_rcpt = max(0.0, _finite_float(last_receipt_ts))
            conn.execute(
                "INSERT OR REPLACE INTO meta_kv(key, value) VALUES ('last_receipt_ts', ?)",
                (f"{safe_rcpt:.6f}",),
            )

    def seed_reading_progress(
        self,
        rel_path: str,
        rec: dict[str, Any],
        pending_reset: dict[str, Any] | None = None,
    ) -> None:
        """O(1) atomic WAL upsert for Suwayomi initial progress seeding."""
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO reading_progress("
                "rel_path, volume_signature, chapter_name, chapter_label, chapter_index, "
                "page_in_volume, page_in_chapter, total_pages, updated_at, source_event, "
                "ts_is_rtc, rtc_updated_at, suwayomi_chapter_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._progress_row_tuple(rel_path, rec),
            )
            if pending_reset is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO pending_progress_resets("
                    "rel_path, volume_signature, target_page, target_chapter, target_chapter_label, "
                    "reason, created_at, is_new_volume"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rel_path,
                        str(pending_reset.get("volume_signature", "")),
                        _safe_int(pending_reset.get("target_page", 0)),
                        str(pending_reset.get("target_chapter", "")),
                        str(pending_reset.get("target_chapter_label", "")),
                        str(pending_reset.get("reason", "")),
                        _finite_float(pending_reset.get("created_at", 0.0)),
                        1 if pending_reset.get("is_new_volume") else 0,
                    ),
                )

    def upsert_writeback(self, rel_path: str, wb_entry: dict[str, Any]) -> None:
        """O(1) atomic upsert of a single pending Suwayomi writeback row."""
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pending_suwayomi_writebacks(rel_path, payload_json, created_at) VALUES (?, ?, ?)",
                (
                    rel_path,
                    json.dumps(wb_entry, separators=(",", ":"), allow_nan=False),
                    _finite_float(wb_entry.get("created_at", 0.0)),
                ),
            )

    def delete_writeback(self, rel_path: str) -> None:
        """O(1) atomic delete of a cleared pending Suwayomi writeback row."""
        with self._write_tx() as conn:
            conn.execute("DELETE FROM pending_suwayomi_writebacks WHERE rel_path = ?", (rel_path,))

    def delete_pending_reset(self, rel_path: str) -> None:
        """O(1) atomic delete of an acknowledged pending progress reset."""
        with self._write_tx() as conn:
            conn.execute("DELETE FROM pending_progress_resets WHERE rel_path = ?", (rel_path,))

    def set_tracked_slug(self, slug: str, tracked: bool, *, remove_rel_paths: list[str] | None = None) -> None:
        """O(1) atomic toggle of tracked/untracked state for a single series."""
        with self._write_tx() as conn:
            if tracked:
                conn.execute("INSERT OR IGNORE INTO tracked_series(slug) VALUES (?)", (slug,))
                conn.execute("DELETE FROM untracked_overrides WHERE slug = ?", (slug,))
            else:
                conn.execute("DELETE FROM tracked_series WHERE slug = ?", (slug,))
                conn.execute("INSERT OR IGNORE INTO untracked_overrides(slug) VALUES (?)", (slug,))
                if remove_rel_paths:
                    conn.executemany("DELETE FROM synced_volumes WHERE rel_path = ?", [(rp,) for rp in remove_rel_paths])
                    conn.executemany("DELETE FROM pending_progress_resets WHERE rel_path = ?", [(rp,) for rp in remove_rel_paths])

