"""SQLite time-series storage for NexBlue Zen meter & Edge charger telemetry."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


def parse_iso_utc(ts: str) -> dt.datetime:
    """Parse ISO-8601 timestamp string into a UTC-aware datetime."""
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def to_epoch(ts: str | dt.datetime) -> int:
    if isinstance(ts, str):
        ts = parse_iso_utc(ts)
    return int(ts.timestamp())


class PowerStore:
    """Thread-safe SQLite store for power samples and site metadata."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS zen_samples (
                    ts_epoch INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    power_kw REAL NOT NULL,
                    l1_a REAL NOT NULL,
                    l2_a REAL NOT NULL,
                    l3_a REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_zen_device_ts
                    ON zen_samples (device_id, ts_epoch);

                CREATE TABLE IF NOT EXISTS charger_samples (
                    ts_epoch INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    online INTEGER NOT NULL,
                    charging_state INTEGER NOT NULL,
                    power_kw REAL NOT NULL,
                    v1 REAL NOT NULL,
                    v2 REAL NOT NULL,
                    v3 REAL NOT NULL,
                    i1 REAL NOT NULL,
                    i2 REAL NOT NULL,
                    i3 REAL NOT NULL,
                    session_kwh REAL NOT NULL,
                    lifetime_kwh REAL NOT NULL,
                    current_limit_a REAL NOT NULL,
                    circuit_fuse_a REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_charger_device_ts
                    ON charger_samples (device_id, ts_epoch);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def set_meta(self, key: str, value: Any) -> None:
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        encoded = json.dumps(value)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO metadata (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, encoded, now),
            )
            self._conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def upsert_zen_samples(self, device_id: str, samples: list[dict[str, Any]]) -> int:
        if not samples:
            return 0
        rows = []
        for s in samples:
            ts = s.get("timestamp")
            if not isinstance(ts, str):
                continue
            try:
                epoch = to_epoch(ts)
                power_kw = float(s.get("power", 0.0))
                l1 = float(s.get("location_current_l1", 0.0))
                l2 = float(s.get("location_current_l2", 0.0))
                l3 = float(s.get("location_current_l3", 0.0))
            except (TypeError, ValueError):
                continue
            rows.append((epoch, parse_iso_utc(ts).isoformat(), device_id, power_kw, l1, l2, l3))

        if not rows:
            return 0

        with self._lock:
            before = self._conn.total_changes
            self._conn.executemany(
                """
                INSERT INTO zen_samples (ts_epoch, timestamp, device_id, power_kw, l1_a, l2_a, l3_a)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts_epoch) DO UPDATE SET
                    timestamp=excluded.timestamp,
                    device_id=excluded.device_id,
                    power_kw=excluded.power_kw,
                    l1_a=excluded.l1_a,
                    l2_a=excluded.l2_a,
                    l3_a=excluded.l3_a
                """,
                rows,
            )
            self._conn.commit()
            return self._conn.total_changes - before

    def insert_charger_sample(
        self,
        device_id: str,
        status: dict[str, Any],
        *,
        online: bool = True,
        sampled_at: dt.datetime | None = None,
    ) -> None:
        ts_dt = (sampled_at or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        epoch = int(ts_dt.timestamp())
        voltages = status.get("voltage_list") or [0.0, 0.0, 0.0]
        currents = status.get("current_list") or [0.0, 0.0, 0.0]
        v = [float(voltages[i]) if i < len(voltages) else 0.0 for i in range(3)]
        c = [float(currents[i]) if i < len(currents) else 0.0 for i in range(3)]

        row = (
            epoch,
            ts_dt.isoformat(),
            device_id,
            1 if online else 0,
            int(status.get("charging_state", 0)),
            float(status.get("power", 0.0)),
            v[0],
            v[1],
            v[2],
            c[0],
            c[1],
            c[2],
            float(status.get("energy", 0.0)),
            float(status.get("lifetime_energy", 0.0)),
            float(status.get("current_limit", 16.0)),
            float(status.get("circuit_fuse", 16.0)),
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO charger_samples (
                    ts_epoch, timestamp, device_id, online, charging_state, power_kw,
                    v1, v2, v3, i1, i2, i3, session_kwh, lifetime_kwh,
                    current_limit_a, circuit_fuse_a
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts_epoch) DO UPDATE SET
                    online=excluded.online,
                    charging_state=excluded.charging_state,
                    power_kw=excluded.power_kw,
                    v1=excluded.v1, v2=excluded.v2, v3=excluded.v3,
                    i1=excluded.i1, i2=excluded.i2, i3=excluded.i3,
                    session_kwh=excluded.session_kwh,
                    lifetime_kwh=excluded.lifetime_kwh,
                    current_limit_a=excluded.current_limit_a,
                    circuit_fuse_a=excluded.circuit_fuse_a
                """,
                row,
            )
            self._conn.commit()

    def get_latest_zen(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM zen_samples ORDER BY ts_epoch DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def get_latest_charger(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM charger_samples ORDER BY ts_epoch DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def get_zen_range(self, since_epoch: int, until_epoch: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if until_epoch is None:
                rows = self._conn.execute(
                    "SELECT * FROM zen_samples WHERE ts_epoch >= ? ORDER BY ts_epoch ASC",
                    (since_epoch,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM zen_samples WHERE ts_epoch >= ? AND ts_epoch <= ? ORDER BY ts_epoch ASC",
                    (since_epoch, until_epoch),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_charger_range(self, since_epoch: int, until_epoch: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if until_epoch is None:
                rows = self._conn.execute(
                    "SELECT * FROM charger_samples WHERE ts_epoch >= ? ORDER BY ts_epoch ASC",
                    (since_epoch,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM charger_samples WHERE ts_epoch >= ? AND ts_epoch <= ? ORDER BY ts_epoch ASC",
                    (since_epoch, until_epoch),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            z = self._conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(ts_epoch) AS min_ts, MAX(ts_epoch) AS max_ts FROM zen_samples"
            ).fetchone()
            c = self._conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(ts_epoch) AS min_ts, MAX(ts_epoch) AS max_ts FROM charger_samples"
            ).fetchone()
        return {
            "zen_count": z["cnt"] if z else 0,
            "zen_oldest_epoch": z["min_ts"] if z else None,
            "zen_newest_epoch": z["max_ts"] if z else None,
            "charger_count": c["cnt"] if c else 0,
            "charger_oldest_epoch": c["min_ts"] if c else None,
            "charger_newest_epoch": c["max_ts"] if c else None,
        }

    def seed_from_dump(self, dump_path: Path) -> int:
        """Seed initial samples from an existing nexblue_dump.json if database is empty."""
        if not dump_path.is_file():
            return 0
        try:
            dump = json.loads(dump_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0

        inserted = 0
        # Seed site metadata and charger status
        for cid, details in (dump.get("charger_details") or {}).items():
            info_resp = (details.get("info") or {}).get("response") or {}
            place = info_resp.get("place_data") or {}
            circuit = info_resp.get("circuit_data") or {}
            if info_resp:
                self.set_meta(
                    "site",
                    {
                        "charger_id": cid,
                        "product_name": info_resp.get("product_name", "NexBlue Charger"),
                        "main_fuse_a": float(place.get("main_fuse", 16)),
                        "circuit_fuse_a": float(circuit.get("fuse", 16)),
                        "tz_id": place.get("tz_id", "Europe/Stockholm"),
                        "currency": place.get("currency", "SEK"),
                        "country": place.get("country", "SE"),
                        "load_balance_switch": bool(place.get("load_balance_switch", 1)),
                    },
                )
            cmd_resp = (details.get("cmd_status") or {}).get("response")
            fetched_at = dump.get("fetched_at_utc")
            if isinstance(cmd_resp, dict) and fetched_at:
                self.insert_charger_sample(
                    cid,
                    cmd_resp,
                    online=bool(info_resp.get("online", True)),
                    sampled_at=parse_iso_utc(fetched_at),
                )

        # Seed Zen power samples
        for lb_id, details in (dump.get("load_balancer_details") or {}).items():
            self.set_meta("meter_id", lb_id)
            pl = (details.get("power_levels") or {}).get("response") or {}
            samples = pl.get("data") or []
            if isinstance(samples, list):
                inserted += self.upsert_zen_samples(lb_id, samples)
        return inserted
