import hashlib
import json
import sqlite3
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path

from metewright.security import sanitize_observation


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class IdempotencyConflictError(ValueError):
    pass


class LeaseUnavailableError(ValueError):
    pass


class Store(ABC):
    """Storage contract for Metewright.

    Callers depend on this interface, not on SQLite details. Implementations may be
    in-memory, SQLite, or another backend as long as they preserve the contract.
    """

    @abstractmethod
    def initialize(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def ingest(self, observation: dict) -> dict:
        raise NotImplementedError

    @abstractmethod
    def identity_keys(self) -> set[tuple[str, str | None, str]]:
        raise NotImplementedError

    @abstractmethod
    def observations_for_identity(self, provider: str, account: str | None, seat: str) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def journal(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def observation_count(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def seat_observations(self) -> dict[tuple[str, str | None, str], dict]:
        raise NotImplementedError

    @abstractmethod
    def active_leases(self, now) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def active_lease_reservations(self, provider: str, account: str | None, seat: str, now) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def issue_lease(
        self,
        provider: str,
        account: str | None,
        seat: str,
        harness: str | None,
        estimated_cost: dict | None,
        ttl_seconds: int,
        now,
        remaining_capacity: float | None,
    ) -> dict:
        raise NotImplementedError

    @abstractmethod
    def get_allocation(self, allocation_id: str, now) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def release_lease(self, allocation_id: str, now) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def record_consumption(self, allocation_id: str, report: dict) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def close(self) -> None:
        raise NotImplementedError


class ObservationStore(Store):
    def __init__(self, path: str | Path):
        raw_path = str(path)
        self.path = raw_path if raw_path == ":memory:" else Path(path).expanduser()
        if self.path != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.initialize()

    def initialize(self):
        self.connection.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS observations (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                stale_after TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS observations_identity_idx
            ON observations(provider, account, seat, observed_at);
            CREATE INDEX IF NOT EXISTS observations_observed_at_idx
            ON observations(observed_at);
            CREATE TRIGGER IF NOT EXISTS observations_no_update
            BEFORE UPDATE ON observations
            BEGIN
                SELECT RAISE(ABORT, 'observation journal is append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS observations_no_delete
            BEFORE DELETE ON observations
            BEGIN
                SELECT RAISE(ABORT, 'observation journal is append-only');
            END;
            CREATE TABLE IF NOT EXISTS allocations (
                allocation_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                harness TEXT,
                estimated_unit TEXT,
                estimated_amount REAL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                released_at TEXT
            );
            CREATE INDEX IF NOT EXISTS allocations_seat_idx
            ON allocations(provider, account, seat, expires_at);
            CREATE TABLE IF NOT EXISTS allocation_consumption_reports (
                report_id TEXT PRIMARY KEY,
                allocation_id TEXT NOT NULL REFERENCES allocations(allocation_id),
                reported_at TEXT NOT NULL,
                unit TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount >= 0),
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS allocation_consumption_allocation_idx
            ON allocation_consumption_reports(allocation_id, reported_at);
            CREATE TABLE IF NOT EXISTS alert_markers (
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                to_state TEXT NOT NULL,
                alerted_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_key, seat)
            );
            CREATE TABLE IF NOT EXISTS alert_pending (
                alert_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                sinks TEXT NOT NULL CHECK (json_valid(sinks)),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS observation_rollups (
                rollup_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                unit TEXT,
                window_kind TEXT,
                day TEXT NOT NULL,
                min_used REAL,
                max_used REAL,
                last_used REAL,
                last_observed_at TEXT,
                limit_value REAL,
                observation_count INTEGER NOT NULL,
                rolled_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS observation_rollups_identity_idx
            ON observation_rollups(provider, account, seat, day);
            CREATE TABLE IF NOT EXISTS ship_state (
                sink TEXT PRIMARY KEY,
                last_sequence INTEGER NOT NULL,
                shipped_at TEXT NOT NULL
            );
            """
        )
        self.connection.commit()

    def ingest(self, observation: dict) -> dict:
        ingested = sanitize_observation(observation)
        ingested_at = utc_now()
        ingested["ingested_at"] = ingested_at
        identity = observation["identity"]
        payload = json.dumps(ingested, sort_keys=True, separators=(",", ":"))
        cursor = self.connection.execute(
            """
                INSERT OR IGNORE INTO observations (
                    observation_id, idempotency_key, provider, account, seat,
                    observed_at, stale_after, ingested_at, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
            (
                observation["observation_id"],
                observation["idempotency_key"],
                identity["provider"],
                identity["account"],
                identity["seat"],
                observation["observed_at"],
                observation["stale_after"],
                ingested_at,
                payload,
            ),
        )
        if cursor.rowcount == 1:
            self.connection.commit()
            return {"sequence": cursor.lastrowid, "ingested_at": ingested_at, "duplicate": False}
        row = self.connection.execute(
            "SELECT sequence, ingested_at, payload FROM observations WHERE idempotency_key = ?",
            (observation["idempotency_key"],),
        ).fetchone()
        stored = json.loads(row["payload"])
        stored_comparison = dict(stored)
        new_comparison = dict(ingested)
        stored_comparison.pop("ingested_at", None)
        new_comparison.pop("ingested_at", None)
        if stored_comparison != new_comparison:
            raise IdempotencyConflictError("idempotency key was already used with a different observation")
        return {"sequence": row["sequence"], "ingested_at": row["ingested_at"], "duplicate": True}

    def identity_keys(self) -> set[tuple[str, str | None, str]]:
        rows = self.connection.execute("SELECT DISTINCT provider, account, seat FROM observations").fetchall()
        return {(row["provider"], row["account"], row["seat"]) for row in rows}

    def observations_for_identity(self, provider: str, account: str | None, seat: str) -> list[dict]:
        rows = self.connection.execute(
            """
            SELECT payload FROM observations
            WHERE provider = ? AND seat = ? AND ((account IS NULL AND ? IS NULL) OR account = ?)
            ORDER BY observed_at, sequence
            """,
            (provider, seat, account, account),
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def latest_seat_state(self, provider: str, account: str | None, seat: str) -> dict | None:
        rows = self.connection.execute(
            """
            SELECT payload FROM observations
            WHERE provider = ? AND seat = ? AND ((account IS NULL AND ? IS NULL) OR account = ?)
            ORDER BY observed_at DESC, sequence DESC
            """,
            (provider, seat, account, account),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload["signal"].get("type") == "seat_state":
                return payload
        return None

    def alert_marker(self, provider: str, account: str | None, seat: str) -> dict | None:
        row = self.connection.execute(
            "SELECT to_state, alerted_at FROM alert_markers WHERE provider = ? AND account_key = ? AND seat = ?",
            (provider, account or "", seat),
        ).fetchone()
        return dict(row) if row else None

    def upsert_alert_marker(
        self, provider: str, account: str | None, seat: str, to_state: str, alerted_at: str
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO alert_markers (provider, account_key, seat, to_state, alerted_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (provider, account_key, seat)
            DO UPDATE SET to_state = excluded.to_state, alerted_at = excluded.alerted_at
            """,
            (provider, account or "", seat, to_state, alerted_at),
        )
        self.connection.commit()

    def add_pending_alert(self, alert_key: str, payload: dict, sinks: list[str]) -> None:
        self.connection.execute(
            """
            INSERT INTO alert_pending (alert_key, payload, sinks, attempts, last_attempt_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT (alert_key) DO UPDATE SET sinks = excluded.sinks
            """,
            (alert_key, json.dumps(payload, sort_keys=True), json.dumps(sinks), utc_now()),
        )
        self.connection.commit()

    def pending_alerts(self) -> list[dict]:
        rows = self.connection.execute(
            "SELECT alert_key, payload, sinks, attempts, last_attempt_at FROM alert_pending"
        ).fetchall()
        return [dict(row) for row in rows]

    def update_pending_alert(self, alert_key: str, sinks: list[str], attempts: int, last_attempt_at: str) -> None:
        self.connection.execute(
            "UPDATE alert_pending SET sinks = ?, attempts = ?, last_attempt_at = ? WHERE alert_key = ?",
            (json.dumps(sinks), attempts, last_attempt_at, alert_key),
        )
        self.connection.commit()

    def delete_pending_alert(self, alert_key: str) -> None:
        self.connection.execute("DELETE FROM alert_pending WHERE alert_key = ?", (alert_key,))
        self.connection.commit()

    def db_bytes(self) -> int:
        if self.path == ":memory:":
            return 0
        try:
            return Path(self.path).stat().st_size
        except OSError:
            return 0

    def rollup_count(self) -> int:
        return self.connection.execute("SELECT COUNT(*) AS n FROM observation_rollups").fetchone()["n"]

    def prune(
        self,
        *,
        health_days: int,
        observation_days: int,
        rollup_days: int,
        dry_run: bool = False,
        export_path: str | None = None,
    ) -> dict:
        now = datetime.now(timezone.utc)
        health_cutoff = (now - timedelta(days=health_days)).isoformat()
        obs_cutoff = (now - timedelta(days=observation_days)).isoformat()
        rollup_cutoff = (now - timedelta(days=rollup_days)).isoformat()

        health_old = self.connection.execute(
            """
            SELECT COUNT(*) AS n FROM observations
            WHERE json_extract(payload, '$.signal.type') = 'collector_health' AND observed_at < ?
            """,
            (health_cutoff,),
        ).fetchone()["n"]
        old_rows = self.connection.execute(
            "SELECT payload FROM observations WHERE observed_at < ?", (obs_cutoff,)
        ).fetchall()
        expired = [json.loads(row["payload"]) for row in old_rows]

        rollup_sources = self.connection.execute(
            """
            SELECT payload FROM observations WHERE observed_at < ?
            AND json_extract(payload, '$.signal.type') = 'quota_usage'
            """,
            (rollup_cutoff,),
        ).fetchall()
        groups = {}
        for row in rollup_sources:
            payload = json.loads(row["payload"])
            facts = payload["signal"].get("facts") or {}
            used = facts.get("used")
            if not isinstance(used, (int, float)):
                continue
            identity = payload["identity"]
            window = payload["signal"].get("window") or {}
            day = payload["observed_at"][:10]
            key = (
                identity["provider"],
                identity.get("account") or "",
                identity["seat"],
                str(payload["signal"].get("unit")),
                str(window.get("kind")),
                day,
            )
            group = groups.setdefault(
                key,
                {
                    "count": 0,
                    "min_used": None,
                    "max_used": None,
                    "last_used": None,
                    "last_observed_at": "",
                    "limit_value": facts.get("limit"),
                },
            )
            group["count"] += 1
            group["min_used"] = used if group["min_used"] is None else min(group["min_used"], used)
            group["max_used"] = used if group["max_used"] is None else max(group["max_used"], used)
            if payload["observed_at"] >= group["last_observed_at"]:
                group["last_observed_at"] = payload["observed_at"]
                group["last_used"] = used
                group["limit_value"] = facts.get("limit")

        summary = {
            "dry_run": dry_run,
            "health_rows_eligible": health_old,
            "observations_eligible": len(expired),
            "rollup_groups": len(groups),
            "health_deleted": 0,
            "observations_deleted": 0,
            "rollups_written": 0,
            "exported": 0,
        }
        if dry_run:
            return summary

        if export_path and expired:
            with Path(export_path).expanduser().open("a", encoding="utf-8") as handle:
                for observation in expired:
                    handle.write(json.dumps(observation, sort_keys=True) + "\n")
            summary["exported"] = len(expired)

        rolled_at = utc_now()
        self.connection.execute("DROP TRIGGER IF EXISTS observations_no_delete")
        try:
            for (provider, account, seat, unit, wkind, day), group in groups.items():
                rollup_id = hashlib.sha256(
                    json.dumps([provider, account, seat, unit, wkind, day]).encode()
                ).hexdigest()[:24]
                self.connection.execute(
                    """
                    INSERT INTO observation_rollups (
                        rollup_id, provider, account, seat, unit, window_kind, day,
                        min_used, max_used, last_used, last_observed_at, limit_value,
                        observation_count, rolled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (rollup_id) DO UPDATE SET
                        min_used = excluded.min_used, max_used = excluded.max_used,
                        last_used = excluded.last_used, last_observed_at = excluded.last_observed_at,
                        limit_value = excluded.limit_value,
                        observation_count = excluded.observation_count, rolled_at = excluded.rolled_at
                    """,
                    (
                        rollup_id,
                        provider,
                        account or None,
                        seat,
                        unit,
                        wkind,
                        day,
                        group["min_used"],
                        group["max_used"],
                        group["last_used"],
                        group["last_observed_at"],
                        group["limit_value"],
                        group["count"],
                        rolled_at,
                    ),
                )
                summary["rollups_written"] += 1
            cursor = self.connection.execute(
                """
                DELETE FROM observations
                WHERE json_extract(payload, '$.signal.type') = 'collector_health' AND observed_at < ?
                """,
                (health_cutoff,),
            )
            summary["health_deleted"] = cursor.rowcount
            cursor = self.connection.execute("DELETE FROM observations WHERE observed_at < ?", (obs_cutoff,))
            summary["observations_deleted"] = max(cursor.rowcount, 0)
            self.connection.commit()
        finally:
            self.connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS observations_no_delete
                BEFORE DELETE ON observations
                BEGIN
                    SELECT RAISE(ABORT, 'observation journal is append-only');
                END
                """
            )
            self.connection.commit()
        if summary["health_deleted"] + summary["observations_deleted"] > 100:
            self.connection.execute("VACUUM")
            self.connection.execute("ANALYZE")
        return summary

    def ship_cursor(self, sink: str) -> int:
        row = self.connection.execute("SELECT last_sequence FROM ship_state WHERE sink = ?", (sink,)).fetchone()
        return row["last_sequence"] if row else 0

    def advance_ship_cursor(self, sink: str, sequence: int) -> None:
        self.connection.execute(
            """
            INSERT INTO ship_state (sink, last_sequence, shipped_at) VALUES (?, ?, ?)
            ON CONFLICT (sink) DO UPDATE SET last_sequence = excluded.last_sequence,
                shipped_at = excluded.shipped_at
            """,
            (sink, sequence, utc_now()),
        )
        self.connection.commit()

    def unshipped_observations(self, after_sequence: int, limit: int) -> list[dict]:
        rows = self.connection.execute(
            "SELECT sequence, payload FROM observations WHERE sequence > ? ORDER BY sequence LIMIT ?",
            (after_sequence, limit),
        ).fetchall()
        return [{"sequence": row["sequence"], "payload": json.loads(row["payload"])} for row in rows]

    def count_canary_observations(self, provider: str, account: str | None, seat: str, hours: int = 24) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS n FROM observations
            WHERE provider = ? AND seat = ? AND ((account IS NULL AND ? IS NULL) OR account = ?)
              AND observed_at >= ? AND payload LIKE '%"kind":"functional"%'
            """,
            (provider, seat, account, account, since),
        ).fetchone()
        return row["n"]

    def journal(self) -> list[dict]:
        rows = self.connection.execute(
            "SELECT sequence, ingested_at, payload FROM observations ORDER BY sequence"
        ).fetchall()
        return [
            {"sequence": row["sequence"], "ingested_at": row["ingested_at"], "observation": json.loads(row["payload"])}
            for row in rows
        ]

    def observation_count(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0]

    def seat_observations(self) -> dict[tuple[str, str | None, str], dict]:
        rows = self.connection.execute(
            """
            SELECT provider, account, seat, COUNT(*) AS count, MAX(observed_at) AS latest_observed_at
            FROM observations
            GROUP BY provider, account, seat
            """
        ).fetchall()
        return {
            (row["provider"], row["account"], row["seat"]): {
                "observation_count": row["count"],
                "latest_observed_at": row["latest_observed_at"],
            }
            for row in rows
        }

    @staticmethod
    def _format_time(value) -> str:
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _lease_row(self, row) -> dict:
        return {
            "allocation_id": row["allocation_id"],
            "identity": {"provider": row["provider"], "account": row["account"], "seat": row["seat"]},
            "harness": row["harness"],
            "estimated_cost": (
                {"unit": row["estimated_unit"], "amount": row["estimated_amount"]}
                if row["estimated_unit"] is not None and row["estimated_amount"] is not None
                else None
            ),
            "issued_at": row["issued_at"],
            "expires_at": row["expires_at"],
            "released_at": row["released_at"],
        }

    @staticmethod
    def lease_status(lease: dict, now) -> str:
        if lease["released_at"]:
            return "released"
        return "active" if lease["expires_at"] > ObservationStore._format_time(now) else "expired"

    def active_leases(self, now) -> list[dict]:
        now_iso = self._format_time(now)
        rows = self.connection.execute(
            """
            SELECT * FROM allocations
            WHERE released_at IS NULL AND expires_at > ?
            ORDER BY issued_at, allocation_id
            """,
            (now_iso,),
        ).fetchall()
        return [self._lease_row(row) for row in rows]

    def active_lease_reservations(self, provider: str, account: str | None, seat: str, now) -> list[dict]:
        return [
            lease
            for lease in self.active_leases(now)
            if lease["identity"]["provider"] == provider
            and lease["identity"]["account"] == account
            and lease["identity"]["seat"] == seat
        ]

    def issue_lease(
        self,
        provider: str,
        account: str | None,
        seat: str,
        harness: str | None,
        estimated_cost: dict | None,
        ttl_seconds: int,
        now,
        remaining_capacity: float | None,
    ) -> dict:
        from datetime import timedelta

        allocation_id = "alloc-" + uuid.uuid4().hex[:24]
        issued_at = self._format_time(now)
        expires_at = self._format_time(now + timedelta(seconds=ttl_seconds))
        estimated_unit = estimated_cost.get("unit") if estimated_cost else None
        estimated_amount = estimated_cost.get("amount") if estimated_cost else None
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(
                """
                SELECT * FROM allocations
                WHERE provider = ? AND seat = ?
                  AND ((account IS NULL AND ? IS NULL) OR account = ?)
                  AND released_at IS NULL AND expires_at > ?
                """,
                (provider, seat, account, account, issued_at),
            ).fetchall()
            active = [self._lease_row(row) for row in rows]
            unquantified = [
                lease
                for lease in active
                if lease["estimated_cost"] is None
                or estimated_cost is None
                or lease["estimated_cost"]["unit"] != estimated_unit
            ]
            if unquantified:
                raise LeaseUnavailableError("seat already has an active unquantified or unit-incompatible lease")
            if estimated_cost is not None:
                reserved = sum(lease["estimated_cost"]["amount"] for lease in active)
                if remaining_capacity is None:
                    raise LeaseUnavailableError("remaining capacity is unknown; cannot issue a quantified lease safely")
                if reserved + estimated_amount > remaining_capacity:
                    raise LeaseUnavailableError("active leases already reserve the remaining capacity")
            self.connection.execute(
                """
                INSERT INTO allocations (
                    allocation_id, provider, account, seat, harness,
                    estimated_unit, estimated_amount, issued_at, expires_at, released_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    allocation_id,
                    provider,
                    account,
                    seat,
                    harness,
                    estimated_unit,
                    estimated_amount,
                    issued_at,
                    expires_at,
                ),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return {
            "allocation_id": allocation_id,
            "identity": {"provider": provider, "account": account, "seat": seat},
            "harness": harness,
            "estimated_cost": estimated_cost,
            "status": "active",
            "issued_at": issued_at,
            "expires_at": expires_at,
            "advisory": True,
        }

    def get_allocation(self, allocation_id: str, now) -> dict | None:
        row = self.connection.execute("SELECT * FROM allocations WHERE allocation_id = ?", (allocation_id,)).fetchone()
        if row is None:
            return None
        lease = self._lease_row(row)
        lease["status"] = self.lease_status(lease, now)
        report_rows = self.connection.execute(
            """
            SELECT * FROM allocation_consumption_reports
            WHERE allocation_id = ? ORDER BY reported_at, report_id
            """,
            (allocation_id,),
        ).fetchall()
        reports = [json.loads(row["payload"]) for row in report_rows]
        totals = {}
        for report in reports:
            key = report["unit"]
            totals[key] = totals.get(key, 0) + report["amount"]
        return {
            "schema_version": "metewright.allocation.v1",
            "lease": lease,
            "consumption": {
                "reports": reports,
                "totals": [{"unit": unit, "amount": amount} for unit, amount in sorted(totals.items())],
            },
        }

    def release_lease(self, allocation_id: str, now) -> dict | None:
        current = self.get_allocation(allocation_id, now)
        if current is None:
            return None
        lease = current["lease"]
        if lease["status"] == "released":
            return {"status": "released", "duplicate": True, "lease": lease}
        if lease["status"] == "expired":
            return {"status": "expired", "duplicate": False, "lease": lease}
        released_at = self._format_time(now)
        self.connection.execute(
            "UPDATE allocations SET released_at = ? WHERE allocation_id = ?",
            (released_at, allocation_id),
        )
        self.connection.commit()
        updated = self.get_allocation(allocation_id, now)["lease"]
        return {"status": "released", "duplicate": False, "lease": updated}

    def record_consumption(self, allocation_id: str, report: dict) -> dict | None:
        if (
            self.connection.execute("SELECT 1 FROM allocations WHERE allocation_id = ?", (allocation_id,)).fetchone()
            is None
        ):
            return None
        report_id = "report-" + uuid.uuid4().hex[:24]
        stored = dict(report)
        stored["report_id"] = report_id
        stored["allocation_id"] = allocation_id
        payload = json.dumps(stored, sort_keys=True, separators=(",", ":"))
        self.connection.execute(
            """
            INSERT INTO allocation_consumption_reports (report_id, allocation_id, reported_at, unit, amount, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (report_id, allocation_id, report["reported_at"], report["unit"], report["amount"], payload),
        )
        self.connection.commit()
        return {"report_id": report_id, "allocation_id": allocation_id, "accepted": True}

    def close(self):
        self.connection.close()


# Naming parity with Underwright (IStore/SqliteStore). SqliteStore is the concrete
# SQLite implementation of the Store ABC.
SqliteStore = ObservationStore
