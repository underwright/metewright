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

    Callers depend on this interface, not on SQLite/Postgres details.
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


def _normalize_table_prefix(prefix: str) -> str:
    if prefix == "":
        return ""
    if not prefix.replace("_", "").isalnum() or not prefix[0].isalpha():
        raise ValueError("table_prefix must be alphanumeric/underscore and start with a letter")
    return prefix


def _lease_row(row) -> dict:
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


def _format_time(value) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _lease_status(lease: dict, now) -> str:
    if lease["released_at"]:
        return "released"
    return "active" if lease["expires_at"] > _format_time(now) else "expired"


class SqliteStore(Store):
    """SQLite implementation of the Store ABC (local/default)."""

    def __init__(self, path: str | Path, *, table_prefix: str = "metewright_"):
        raw_path = str(path)
        self.path = raw_path if raw_path == ":memory:" else Path(path).expanduser()
        requested = _normalize_table_prefix(table_prefix)
        if self.path != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        # Backward compat: existing unprefixed DBs keep working when default prefix is requested.
        self.table_prefix = self._resolve_prefix(requested)
        self._p = self.table_prefix
        self.initialize()

    def _resolve_prefix(self, requested: str) -> str:
        if requested == "":
            return ""
        if self.path == ":memory:":
            return requested
        rows = self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?)",
            ("observations", f"{requested}observations"),
        ).fetchall()
        names = {row["name"] for row in rows}
        if "observations" in names and f"{requested}observations" not in names:
            return ""
        return requested

    def _t(self, name: str) -> str:
        return f"{self._p}{name}"

    def initialize(self):
        p = self._p
        self.connection.executescript(
            f"""
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS {p}observations (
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
            CREATE INDEX IF NOT EXISTS {p}observations_identity_idx
            ON {p}observations(provider, account, seat, observed_at);
            CREATE INDEX IF NOT EXISTS {p}observations_observed_at_idx
            ON {p}observations(observed_at);
            CREATE TRIGGER IF NOT EXISTS {p}observations_no_update
            BEFORE UPDATE ON {p}observations
            BEGIN
                SELECT RAISE(ABORT, 'observation journal is append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS {p}observations_no_delete
            BEFORE DELETE ON {p}observations
            BEGIN
                SELECT RAISE(ABORT, 'observation journal is append-only');
            END;
            CREATE TABLE IF NOT EXISTS {p}allocations (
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
            CREATE INDEX IF NOT EXISTS {p}allocations_seat_idx
            ON {p}allocations(provider, account, seat, expires_at);
            CREATE TABLE IF NOT EXISTS {p}allocation_consumption_reports (
                report_id TEXT PRIMARY KEY,
                allocation_id TEXT NOT NULL REFERENCES {p}allocations(allocation_id),
                reported_at TEXT NOT NULL,
                unit TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount >= 0),
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS {p}allocation_consumption_allocation_idx
            ON {p}allocation_consumption_reports(allocation_id, reported_at);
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
            f"""
                INSERT OR IGNORE INTO {self._t("observations")} (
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
            f"SELECT sequence, ingested_at, payload FROM {self._t('observations')} WHERE idempotency_key = ?",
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
        rows = self.connection.execute(
            f"SELECT DISTINCT provider, account, seat FROM {self._t('observations')}"
        ).fetchall()
        return {(row["provider"], row["account"], row["seat"]) for row in rows}

    def observations_for_identity(self, provider: str, account: str | None, seat: str) -> list[dict]:
        rows = self.connection.execute(
            f"""
            SELECT payload FROM {self._t("observations")}
            WHERE provider = ? AND seat = ? AND ((account IS NULL AND ? IS NULL) OR account = ?)
            ORDER BY observed_at, sequence
            """,
            (provider, seat, account, account),
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def journal(self) -> list[dict]:
        rows = self.connection.execute(
            f"SELECT sequence, ingested_at, payload FROM {self._t('observations')} ORDER BY sequence"
        ).fetchall()
        return [
            {"sequence": row["sequence"], "ingested_at": row["ingested_at"], "observation": json.loads(row["payload"])}
            for row in rows
        ]

    def observation_count(self) -> int:
        return self.connection.execute(f"SELECT COUNT(*) FROM {self._t('observations')}").fetchone()[0]

    def seat_observations(self) -> dict[tuple[str, str | None, str], dict]:
        rows = self.connection.execute(
            f"""
            SELECT provider, account, seat, COUNT(*) AS count, MAX(observed_at) AS latest_observed_at
            FROM {self._t("observations")}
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

    def active_leases(self, now) -> list[dict]:
        now_iso = _format_time(now)
        rows = self.connection.execute(
            f"""
            SELECT * FROM {self._t("allocations")}
            WHERE released_at IS NULL AND expires_at > ?
            ORDER BY issued_at, allocation_id
            """,
            (now_iso,),
        ).fetchall()
        return [_lease_row(row) for row in rows]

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
        allocation_id = "alloc-" + uuid.uuid4().hex[:24]
        issued_at = _format_time(now)
        expires_at = _format_time(now + timedelta(seconds=ttl_seconds))
        estimated_unit = estimated_cost.get("unit") if estimated_cost else None
        estimated_amount = estimated_cost.get("amount") if estimated_cost else None
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(
                f"""
                SELECT * FROM {self._t("allocations")}
                WHERE provider = ? AND seat = ?
                  AND ((account IS NULL AND ? IS NULL) OR account = ?)
                  AND released_at IS NULL AND expires_at > ?
                """,
                (provider, seat, account, account, issued_at),
            ).fetchall()
            active = [_lease_row(row) for row in rows]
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
                f"""
                INSERT INTO {self._t("allocations")} (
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
        row = self.connection.execute(
            f"SELECT * FROM {self._t('allocations')} WHERE allocation_id = ?", (allocation_id,)
        ).fetchone()
        if row is None:
            return None
        lease = _lease_row(row)
        lease["status"] = _lease_status(lease, now)
        report_rows = self.connection.execute(
            f"""
            SELECT * FROM {self._t("allocation_consumption_reports")}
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
        released_at = _format_time(now)
        self.connection.execute(
            f"UPDATE {self._t('allocations')} SET released_at = ? WHERE allocation_id = ?",
            (released_at, allocation_id),
        )
        self.connection.commit()
        updated = self.get_allocation(allocation_id, now)["lease"]
        return {"status": "released", "duplicate": False, "lease": updated}

    def record_consumption(self, allocation_id: str, report: dict) -> dict | None:
        if (
            self.connection.execute(
                f"SELECT 1 FROM {self._t('allocations')} WHERE allocation_id = ?", (allocation_id,)
            ).fetchone()
            is None
        ):
            return None
        report_id = "report-" + uuid.uuid4().hex[:24]
        stored = dict(report)
        stored["report_id"] = report_id
        stored["allocation_id"] = allocation_id
        payload = json.dumps(stored, sort_keys=True, separators=(",", ":"))
        self.connection.execute(
            f"""
            INSERT INTO {self._t("allocation_consumption_reports")} (
                report_id, allocation_id, reported_at, unit, amount, payload
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (report_id, allocation_id, report["reported_at"], report["unit"], report["amount"], payload),
        )
        self.connection.commit()
        return {"report_id": report_id, "allocation_id": allocation_id, "accepted": True}

    def close(self):
        self.connection.close()


class PgStore(Store):  # pragma: no cover - requires a live PostgreSQL instance
    """PostgreSQL implementation of the Store ABC. Requires psycopg (v3).

    Uses a configurable table_prefix (default metewright_) so Metewright can
    coexist in a shared database (e.g. alongside Underwright) without collisions
    on tables, indexes, triggers, or views.
    """

    def __init__(self, dsn: str, *, table_prefix: str = "metewright_"):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise ImportError("PgStore requires psycopg (pip install psycopg[binary])") from exc
        self._psycopg = psycopg
        self._dict_row = dict_row
        self.table_prefix = _normalize_table_prefix(table_prefix)
        self._p = self.table_prefix
        self.dsn = dsn
        self.connection = psycopg.connect(dsn, autocommit=False, row_factory=dict_row)
        self.initialize()

    def _t(self, name: str) -> str:
        return f"{self._p}{name}"

    def _exec(self, sql, params=()):
        return self.connection.execute(sql, params)

    def initialize(self):
        p = self._p
        statements = [
            f"""CREATE TABLE IF NOT EXISTS {p}observations (
                sequence BIGSERIAL PRIMARY KEY,
                observation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                stale_after TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                payload TEXT NOT NULL
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}observations_identity_idx "
                f"ON {p}observations(provider, account, seat, observed_at)"
            ),
            f"CREATE INDEX IF NOT EXISTS {p}observations_observed_at_idx ON {p}observations(observed_at)",
            f"""CREATE OR REPLACE FUNCTION {p}observations_append_only() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'observation journal is append-only'; END;
            $$ LANGUAGE plpgsql""",
            f"DROP TRIGGER IF EXISTS {p}observations_no_update ON {p}observations",
            (
                f"CREATE TRIGGER {p}observations_no_update BEFORE UPDATE ON {p}observations "
                f"FOR EACH ROW EXECUTE FUNCTION {p}observations_append_only()"
            ),
            f"DROP TRIGGER IF EXISTS {p}observations_no_delete ON {p}observations",
            (
                f"CREATE TRIGGER {p}observations_no_delete BEFORE DELETE ON {p}observations "
                f"FOR EACH ROW EXECUTE FUNCTION {p}observations_append_only()"
            ),
            f"""CREATE TABLE IF NOT EXISTS {p}allocations (
                allocation_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                harness TEXT,
                estimated_unit TEXT,
                estimated_amount DOUBLE PRECISION,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                released_at TEXT
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}allocations_seat_idx "
                f"ON {p}allocations(provider, account, seat, expires_at)"
            ),
            f"""CREATE TABLE IF NOT EXISTS {p}allocation_consumption_reports (
                report_id TEXT PRIMARY KEY,
                allocation_id TEXT NOT NULL REFERENCES {p}allocations(allocation_id),
                reported_at TEXT NOT NULL,
                unit TEXT NOT NULL,
                amount DOUBLE PRECISION NOT NULL CHECK(amount >= 0),
                payload TEXT NOT NULL
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}allocation_consumption_allocation_idx "
                f"ON {p}allocation_consumption_reports(allocation_id, reported_at)"
            ),
        ]
        for stmt in statements:
            self._exec(stmt)
        self.connection.commit()

    def ingest(self, observation: dict) -> dict:
        ingested = sanitize_observation(observation)
        ingested_at = utc_now()
        ingested["ingested_at"] = ingested_at
        identity = observation["identity"]
        payload = json.dumps(ingested, sort_keys=True, separators=(",", ":"))
        row = self._exec(
            f"""
                INSERT INTO {self._t("observations")} (
                    observation_id, idempotency_key, provider, account, seat,
                    observed_at, stale_after, ingested_at, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING sequence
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
        ).fetchone()
        if row is not None:
            self.connection.commit()
            seq = row["sequence"] if isinstance(row, dict) else row[0]
            return {"sequence": seq, "ingested_at": ingested_at, "duplicate": False}
        existing = self._exec(
            f"SELECT sequence, ingested_at, payload FROM {self._t('observations')} WHERE idempotency_key = %s",
            (observation["idempotency_key"],),
        ).fetchone()
        stored = json.loads(existing["payload"])
        stored_comparison = dict(stored)
        new_comparison = dict(ingested)
        stored_comparison.pop("ingested_at", None)
        new_comparison.pop("ingested_at", None)
        if stored_comparison != new_comparison:
            self.connection.rollback()
            raise IdempotencyConflictError("idempotency key was already used with a different observation")
        self.connection.rollback()
        return {"sequence": existing["sequence"], "ingested_at": existing["ingested_at"], "duplicate": True}

    def identity_keys(self) -> set[tuple[str, str | None, str]]:
        rows = self._exec(f"SELECT DISTINCT provider, account, seat FROM {self._t('observations')}").fetchall()
        return {(row["provider"], row["account"], row["seat"]) for row in rows}

    def observations_for_identity(self, provider: str, account: str | None, seat: str) -> list[dict]:
        rows = self._exec(
            f"""
            SELECT payload FROM {self._t("observations")}
            WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
            ORDER BY observed_at, sequence
            """,
            (provider, seat, account, account),
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def journal(self) -> list[dict]:
        rows = self._exec(
            f"SELECT sequence, ingested_at, payload FROM {self._t('observations')} ORDER BY sequence"
        ).fetchall()
        return [
            {"sequence": row["sequence"], "ingested_at": row["ingested_at"], "observation": json.loads(row["payload"])}
            for row in rows
        ]

    def observation_count(self) -> int:
        row = self._exec(f"SELECT COUNT(*) AS n FROM {self._t('observations')}").fetchone()
        return row["n"]

    def seat_observations(self) -> dict[tuple[str, str | None, str], dict]:
        rows = self._exec(
            f"""
            SELECT provider, account, seat, COUNT(*) AS count, MAX(observed_at) AS latest_observed_at
            FROM {self._t("observations")}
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

    def active_leases(self, now) -> list[dict]:
        now_iso = _format_time(now)
        rows = self._exec(
            f"""
            SELECT * FROM {self._t("allocations")}
            WHERE released_at IS NULL AND expires_at > %s ORDER BY issued_at, allocation_id
            """,
            (now_iso,),
        ).fetchall()
        return [_lease_row(row) for row in rows]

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
        allocation_id = "alloc-" + uuid.uuid4().hex[:24]
        issued_at = _format_time(now)
        expires_at = _format_time(now + timedelta(seconds=ttl_seconds))
        estimated_unit = estimated_cost.get("unit") if estimated_cost else None
        estimated_amount = estimated_cost.get("amount") if estimated_cost else None
        try:
            rows = self._exec(
                f"""SELECT * FROM {self._t("allocations")}
                WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
                  AND released_at IS NULL AND expires_at > %s FOR UPDATE""",
                (provider, seat, account, account, issued_at),
            ).fetchall()
            active = [_lease_row(row) for row in rows]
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
            self._exec(
                f"""INSERT INTO {self._t("allocations")} (
                    allocation_id, provider, account, seat, harness,
                    estimated_unit, estimated_amount, issued_at, expires_at, released_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)""",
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
        row = self._exec(
            f"SELECT * FROM {self._t('allocations')} WHERE allocation_id = %s", (allocation_id,)
        ).fetchone()
        if row is None:
            return None
        lease = _lease_row(row)
        lease["status"] = _lease_status(lease, now)
        report_rows = self._exec(
            f"SELECT * FROM {self._t('allocation_consumption_reports')} WHERE allocation_id = %s ORDER BY reported_at, report_id",  # noqa: E501
            (allocation_id,),
        ).fetchall()
        reports = [json.loads(r["payload"]) for r in report_rows]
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
        released_at = _format_time(now)
        self._exec(
            f"UPDATE {self._t('allocations')} SET released_at = %s WHERE allocation_id = %s",
            (released_at, allocation_id),
        )
        self.connection.commit()
        updated = self.get_allocation(allocation_id, now)["lease"]
        return {"status": "released", "duplicate": False, "lease": updated}

    def record_consumption(self, allocation_id: str, report: dict) -> dict | None:
        if (
            self._exec(f"SELECT 1 FROM {self._t('allocations')} WHERE allocation_id = %s", (allocation_id,)).fetchone()
            is None
        ):
            return None
        report_id = "report-" + uuid.uuid4().hex[:24]
        stored = dict(report)
        stored["report_id"] = report_id
        stored["allocation_id"] = allocation_id
        payload = json.dumps(stored, sort_keys=True, separators=(",", ":"))
        self._exec(
            f"INSERT INTO {self._t('allocation_consumption_reports')} (report_id, allocation_id, reported_at, unit, amount, payload) VALUES (%s, %s, %s, %s, %s, %s)",  # noqa: E501
            (report_id, allocation_id, report["reported_at"], report["unit"], report["amount"], payload),
        )
        self.connection.commit()
        return {"report_id": report_id, "allocation_id": allocation_id, "accepted": True}

    def close(self):
        self.connection.close()


def open_store(config: dict | None = None, *, db_path: str | Path | None = None) -> Store:
    """Open a Store from config or explicit db_path.

    Config shape (optional):
      {"store": {"backend": "sqlite"|"postgres", "db_path": "...", "dsn": "...", "table_prefix": "metewright_"}}
    Defaults to SQLite at db_path (or DEFAULT_DB) with prefix 'metewright_'.
    """
    config = config or {}
    store_cfg = config.get("store") or {}
    backend = store_cfg.get("backend") or ("postgres" if store_cfg.get("dsn") else "sqlite")
    prefix = store_cfg.get("table_prefix", "metewright_")
    if backend == "postgres":
        dsn = store_cfg.get("dsn")
        if not dsn:
            raise ValueError("store.backend=postgres requires store.dsn")
        return PgStore(dsn, table_prefix=prefix)
    if backend != "sqlite":
        raise ValueError(f"unsupported store backend: {backend}")
    path = db_path if db_path is not None else store_cfg.get("db_path", "~/.metewright/metewright.db")
    return SqliteStore(path, table_prefix=prefix)


# Naming parity with Underwright (IStore/SqliteStore).
ObservationStore = SqliteStore
