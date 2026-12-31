import functools
import hashlib
import json
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path

from metewright.portfolio import DEFAULT_MEMBER_ID, DEFAULT_TENANT_ID, stable_id
from metewright.security import sanitize_observation


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Sentinel for list_allocations: do not filter on account (None means "account IS NULL").
ANY_ACCOUNT = object()


class IdempotencyConflictError(ValueError):
    pass


class LeaseUnavailableError(ValueError):
    pass


def _check_lease_admission(active, estimated_cost, remaining_capacity, max_concurrency):
    """Raise LeaseUnavailableError when a new lease would double-book the seat.

    Runs inside the issuing transaction against the seat's live allocations.
    A declared session ceiling (`max_concurrency`) is checked first: a full
    seat refuses regardless of quota. With a ceiling, cost-less leases count
    session slots rather than being exclusive; quantified leases still go
    through the cost reservation checks.
    """
    if max_concurrency is not None and len(active) >= max_concurrency:
        raise LeaseUnavailableError(f"session ceiling reached ({len(active)}/{max_concurrency} active leases)")
    estimated_unit = estimated_cost.get("unit") if estimated_cost else None
    if estimated_cost is None and max_concurrency is not None:
        return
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
        if reserved + estimated_cost["amount"] > remaining_capacity:
            raise LeaseUnavailableError("active leases already reserve the remaining capacity")


def _synchronized_method(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._store_lock:
            return method(self, *args, **kwargs)

    return wrapper


def _serialize_store_methods(cls=None, *, skip=()):
    """Serialize a Store implementation's public methods behind its instance RLock.

    Several store methods are transaction-granular — check-then-act lease
    issuance, upserts, multi-row writes — so concurrent use of one instance
    must serialize whole methods, not individual SQL statements: otherwise a
    commit in one thread could commit another thread's half-finished write
    sequence. Internal cross-calls stay safe because the lock is re-entrant.
    Methods in `skip` manage their own finer-grained locking: big reads fetch
    under the lock but decode JSON outside it, so concurrent readers never
    queue behind another thread's payload parsing.
    """

    def apply(cls):
        for name, member in list(vars(cls).items()):
            if name.startswith("_") or name in skip or not callable(member):
                continue
            setattr(cls, name, _synchronized_method(member))
        return cls

    if cls is not None:
        return apply(cls)
    return apply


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
        consumer: str | None = None,
        max_concurrency: int | None = None,
    ) -> dict:
        raise NotImplementedError

    @abstractmethod
    def get_allocation(self, allocation_id: str, now) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def allocation_documents(
        self,
        now,
        provider: str | None = None,
        account=ANY_ACCOUNT,
        seat: str | None = None,
        consumer: str | None = None,
    ) -> list[dict]:
        """Allocation documents (lease + consumption) filtered by seat/consumer, oldest first.

        ``account`` defaults to ANY_ACCOUNT (no filter); ``None`` matches only
        account-less seats, so an identity lookup never mixes accounts.
        """
        raise NotImplementedError

    @abstractmethod
    def release_lease(self, allocation_id: str, now) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def record_consumption(self, allocation_id: str, report: dict) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def record_decision_event(self, event: dict) -> dict:
        raise NotImplementedError

    @abstractmethod
    def decision_events(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def list_allocations(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def list_consumption_reports(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def latest_seat_state(self, provider: str, account: str | None, seat: str) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def alert_marker(self, provider: str, account: str | None, seat: str) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def upsert_alert_marker(
        self, provider: str, account: str | None, seat: str, to_state: str, alerted_at: str
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def add_pending_alert(self, alert_key: str, payload: dict, sinks: list[str]) -> None:
        raise NotImplementedError

    @abstractmethod
    def pending_alerts(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def update_pending_alert(self, alert_key: str, sinks: list[str], attempts: int, last_attempt_at: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def delete_pending_alert(self, alert_key: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def db_bytes(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def rollup_count(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def rollups_for_identity(
        self, provider: str, account: str | None, seat: str, from_day: str | None = None, to_day: str | None = None
    ) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def upsert_seat(
        self,
        provider: str,
        account: str | None,
        seat: str,
        capabilities: dict | None = None,
        plan: dict | None = None,
        now: str | None = None,
    ) -> dict:
        """Register or update a seat in the mutable registry; returns the stored row."""
        raise NotImplementedError

    @abstractmethod
    def registry_seats(self) -> list[dict]:
        """All registry rows (including disabled), keys normalized to (provider, account|None, seat)."""
        raise NotImplementedError

    @abstractmethod
    def set_seat_disabled(self, provider: str, account: str | None, seat: str, disabled: bool) -> bool:
        raise NotImplementedError

    @abstractmethod
    def delete_seat(self, provider: str, account: str | None, seat: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def annotate_observation(self, observation_id: str, note: str, now: str | None = None) -> bool:
        """Attach an operator note to an existing observation. False when unknown id."""
        raise NotImplementedError

    @abstractmethod
    def observation_annotations(self) -> dict:
        """{observation_id: [{"note": str, "created_at": str}, ...]}"""
        raise NotImplementedError

    @abstractmethod
    def prune(
        self,
        *,
        health_days: int,
        observation_days: int,
        rollup_days: int,
        dry_run: bool = False,
        export_path: str | None = None,
    ) -> dict:
        raise NotImplementedError

    @abstractmethod
    def ship_high_water(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def ship_cursor(self, sink: str) -> int:
        raise NotImplementedError

    @abstractmethod
    def advance_ship_cursor(self, sink: str, sequence: int) -> None:
        raise NotImplementedError

    @abstractmethod
    def unshipped_observations(self, after_sequence: int, limit: int) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def count_canary_observations(self, provider: str, account: str | None, seat: str, hours: int = 24) -> int:
        raise NotImplementedError

    @abstractmethod
    def upsert_portfolio_member(self, document: dict, actor_member_id: str | None = None) -> dict:
        raise NotImplementedError

    @abstractmethod
    def get_portfolio_member(self, tenant_id: str, member_id: str) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def portfolio_members(self, tenant_id: str | None = None) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def upsert_portfolio_entitlement(self, document: dict, actor_member_id: str | None = None) -> dict:
        raise NotImplementedError

    @abstractmethod
    def get_portfolio_entitlement(self, tenant_id: str, entitlement_id: str) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def portfolio_entitlements(self, tenant_id: str | None = None) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def portfolio_entitlement_for_seat(
        self, tenant_id: str, provider: str, account: str | None, seat: str
    ) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def revoke_portfolio_entitlement(
        self, tenant_id: str, entitlement_id: str, actor_member_id: str | None = None
    ) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def ensure_portfolio_seat(self, provider: str, account: str | None, seat: str, _commit: bool = True) -> dict:
        raise NotImplementedError

    @abstractmethod
    def ensure_portfolio_seats(self, seats: list[dict]) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def portfolio_events(self, tenant_id: str | None = None) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def import_catalog(self, document: dict) -> dict:
        raise NotImplementedError

    @abstractmethod
    def catalog_snapshot(self, snapshot_id: str) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def latest_catalog_snapshot(self) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def catalog_snapshots(self) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def catalog_candidates(self, snapshot_id: str | None = None) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def catalog_candidate_exists(self, candidate_key: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def append_catalog_override(self, document: dict) -> dict:
        raise NotImplementedError

    @abstractmethod
    def catalog_overrides(self, tenant_id: str | None = None) -> list[dict]:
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


def _seat_registry_row(row) -> dict:
    capabilities = row["capabilities"]
    plan = row["plan"]
    if isinstance(capabilities, str):
        capabilities = json.loads(capabilities)
    if isinstance(plan, str):
        plan = json.loads(plan)
    return {
        "provider": row["provider"],
        "account": row["account_key"] or None,
        "seat": row["seat"],
        "capabilities": capabilities,
        "plan": plan,
        "disabled": bool(row["disabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _lease_row(row) -> dict:
    lease = {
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
    consumer = row["consumer"] if "consumer" in row.keys() else None
    if consumer is not None:
        lease["consumer"] = consumer
    return lease


def _allocation_document(lease: dict, reports: list[dict]) -> dict:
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


def _allocation_filters(provider, account, seat, consumer, placeholder: str, alias: str = "") -> tuple[str, list]:
    clauses, params = [], []
    if account is None:
        clauses.append(f"{alias}account IS NULL")
    elif account is not ANY_ACCOUNT:
        clauses.append(f"{alias}account = {placeholder}")
        params.append(account)
    for column, value in (("provider", provider), ("seat", seat), ("consumer", consumer)):
        if value is not None:
            clauses.append(f"{alias}{column} = {placeholder}")
            params.append(value)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _format_time(value) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _lease_status(lease: dict, now) -> str:
    if lease["released_at"]:
        return "released"
    return "active" if lease["expires_at"] > _format_time(now) else "expired"


class PortfolioConflictError(ValueError):
    pass


class PortfolioStoreMixin:
    """Shared portfolio-registry implementation for SQLite and PostgreSQL stores.

    The relational tables are the authoritative migration/scoping shape. Each
    row also stores the normalized JSON document so additive entitlement fields
    can evolve without destructive migrations; index columns cover the lookup
    and privacy paths required by the registry API.
    """

    def _portfolio_sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if hasattr(self, "_psycopg") else sql

    def _portfolio_execute(self, sql: str, params=()):
        return self.connection.execute(self._portfolio_sql(sql), params)

    @staticmethod
    def _json_payload(document: dict) -> str:
        return json.dumps(document, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _load_payload(value) -> dict:
        return value if isinstance(value, dict) else json.loads(value)

    @staticmethod
    def _member_document(row) -> dict:
        document = PortfolioStoreMixin._load_payload(row["payload"])
        document.update({"created_at": row["created_at"], "updated_at": row["updated_at"]})
        return document

    @staticmethod
    def _entitlement_document(row) -> dict:
        document = PortfolioStoreMixin._load_payload(row["payload"])
        document.update({"created_at": row["created_at"], "updated_at": row["updated_at"]})
        return document

    def _record_portfolio_event(
        self,
        tenant_id: str,
        event_type: str,
        entity_id: str,
        actor_member_id: str | None,
        payload: dict,
        at: str | None = None,
    ) -> None:
        self._portfolio_execute(
            f"""
            INSERT INTO {self._t("portfolio_events")}
            (tenant_id, event_type, entity_id, actor_member_id, at, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id,
                event_type,
                entity_id,
                actor_member_id or "system",
                at or utc_now(),
                self._json_payload(payload),
            ),
        )

    def upsert_portfolio_member(self, document: dict, actor_member_id: str | None = None, _commit: bool = True) -> dict:
        with self._store_lock:
            stamp = utc_now()
            payload = self._json_payload(document)
            try:
                self._portfolio_execute(
                    f"""
                    INSERT INTO {self._t("portfolio_members")}
                    (tenant_id, member_id, kind, display_name, status, payload, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, member_id)
                    DO UPDATE SET
                        kind = excluded.kind,
                        display_name = excluded.display_name,
                        status = excluded.status,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (
                        document["tenant_id"],
                        document["member_id"],
                        document.get("kind", "member"),
                        document.get("display_name"),
                        document.get("status", "active"),
                        payload,
                        stamp,
                        stamp,
                    ),
                )
                self._record_portfolio_event(
                    document["tenant_id"],
                    "member_upserted",
                    document["member_id"],
                    actor_member_id,
                    {"member": document},
                    stamp,
                )
                if _commit:
                    self.connection.commit()
            except Exception as exc:
                self.connection.rollback()
                detail = str(exc).lower()
                if "unique constraint" in detail or "duplicate key" in detail:
                    raise PortfolioConflictError(f"portfolio member upsert failed: {exc}") from exc
                raise
            return self.get_portfolio_member(document["tenant_id"], document["member_id"])

    def get_portfolio_member(self, tenant_id: str, member_id: str) -> dict | None:
        with self._store_lock:
            row = self._portfolio_execute(
                f"SELECT * FROM {self._t('portfolio_members')} WHERE tenant_id = ? AND member_id = ?",
                (tenant_id, member_id),
            ).fetchone()
            return self._member_document(row) if row else None

    def portfolio_members(self, tenant_id: str | None = None) -> list[dict]:
        with self._store_lock:
            if tenant_id is None:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_members')} ORDER BY tenant_id, member_id"
                ).fetchall()
            else:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_members')} WHERE tenant_id = ? ORDER BY member_id",
                    (tenant_id,),
                ).fetchall()
            return [self._member_document(row) for row in rows]

    def upsert_portfolio_entitlement(
        self, document: dict, actor_member_id: str | None = None, _commit: bool = True
    ) -> dict:
        with self._store_lock:
            stamp = utc_now()
            payload = self._json_payload(document)
            account_key = document.get("account") or ""
            try:
                self._portfolio_execute(
                    f"""
                    INSERT INTO {self._t("portfolio_entitlements")}
                    (tenant_id, entitlement_id, owner_member_id, provider, account_key, seat,
                     ownership_type, status, payload, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, entitlement_id)
                    DO UPDATE SET
                        owner_member_id = excluded.owner_member_id,
                        provider = excluded.provider,
                        account_key = excluded.account_key,
                        seat = excluded.seat,
                        ownership_type = excluded.ownership_type,
                        status = excluded.status,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (
                        document["tenant_id"],
                        document["entitlement_id"],
                        document["owner_member_id"],
                        document["provider"],
                        account_key,
                        document["seat"],
                        document.get("ownership_type", "personal"),
                        document.get("status", "active"),
                        payload,
                        stamp,
                        stamp,
                    ),
                )
                self._portfolio_execute(
                    f"DELETE FROM {self._t('portfolio_pools')} WHERE tenant_id = ? AND entitlement_id = ?",
                    (document["tenant_id"], document["entitlement_id"]),
                )
                for pool in document.get("pools", []):
                    pool_payload = self._json_payload(pool)
                    self._portfolio_execute(
                        f"""
                        INSERT INTO {self._t("portfolio_pools")}
                        (tenant_id, pool_id, entitlement_id, scope, provider, account_key, seat,
                         windows, payload, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            document["tenant_id"],
                            pool["pool_id"],
                            document["entitlement_id"],
                            pool.get("scope", "account"),
                            document["provider"],
                            account_key,
                            document["seat"],
                            self._json_payload(pool.get("windows", [])),
                            pool_payload,
                            stamp,
                            stamp,
                        ),
                    )
                policy = document.get("policy") or {}
                self._portfolio_execute(
                    f"""
                    INSERT INTO {self._t("portfolio_policies")}
                    (tenant_id, entitlement_id, mode, state, payload, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, entitlement_id)
                    DO UPDATE SET
                        mode = excluded.mode,
                        state = excluded.state,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (
                        document["tenant_id"],
                        document["entitlement_id"],
                        policy.get("mode", "private"),
                        policy.get("state", "enabled"),
                        self._json_payload(policy),
                        stamp,
                        stamp,
                    ),
                )
                self._portfolio_execute(
                    f"DELETE FROM {self._t('portfolio_collectors')} WHERE tenant_id = ? AND entitlement_id = ?",
                    (document["tenant_id"], document["entitlement_id"]),
                )
                for collector in document.get("collectors", []):
                    self._portfolio_execute(
                        f"""
                        INSERT INTO {self._t("portfolio_collectors")}
                        (tenant_id, registration_id, owner_member_id, entitlement_id, node, harness, probe,
                         status, payload, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            document["tenant_id"],
                            collector["registration_id"],
                            collector.get("owner_member_id") or document["owner_member_id"],
                            document["entitlement_id"],
                            collector.get("node"),
                            collector.get("harness"),
                            collector.get("probe"),
                            collector.get("status", "active"),
                            self._json_payload(collector),
                            stamp,
                            stamp,
                        ),
                    )
                self._record_portfolio_event(
                    document["tenant_id"],
                    "entitlement_upserted",
                    document["entitlement_id"],
                    actor_member_id,
                    {"entitlement": document},
                    stamp,
                )
                if _commit:
                    self.connection.commit()
            except Exception as exc:
                self.connection.rollback()
                detail = str(exc).lower()
                if "unique constraint" in detail or "duplicate key" in detail:
                    raise PortfolioConflictError(f"portfolio entitlement upsert failed: {exc}") from exc
                raise
            return self.get_portfolio_entitlement(document["tenant_id"], document["entitlement_id"])

    def get_portfolio_entitlement(self, tenant_id: str, entitlement_id: str) -> dict | None:
        with self._store_lock:
            row = self._portfolio_execute(
                f"SELECT * FROM {self._t('portfolio_entitlements')} WHERE tenant_id = ? AND entitlement_id = ?",
                (tenant_id, entitlement_id),
            ).fetchone()
            return self._entitlement_document(row) if row else None

    def portfolio_entitlements(self, tenant_id: str | None = None) -> list[dict]:
        with self._store_lock:
            if tenant_id is None:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_entitlements')} ORDER BY tenant_id, entitlement_id"
                ).fetchall()
            else:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_entitlements')} WHERE tenant_id = ? ORDER BY entitlement_id",
                    (tenant_id,),
                ).fetchall()
            return [self._entitlement_document(row) for row in rows]

    def portfolio_entitlement_for_seat(
        self, tenant_id: str, provider: str, account: str | None, seat: str
    ) -> dict | None:
        with self._store_lock:
            row = self._portfolio_execute(
                f"""
                SELECT * FROM {self._t("portfolio_entitlements")}
                WHERE tenant_id = ? AND provider = ? AND account_key = ? AND seat = ?
                """,
                (tenant_id, provider, account or "", seat),
            ).fetchone()
            return self._entitlement_document(row) if row else None

    def revoke_portfolio_entitlement(
        self, tenant_id: str, entitlement_id: str, actor_member_id: str | None = None
    ) -> dict | None:
        with self._store_lock:
            existing = self.get_portfolio_entitlement(tenant_id, entitlement_id)
            if existing is None:
                return None
            stamp = utc_now()
            updated = json.loads(json.dumps(existing))
            updated.pop("created_at", None)
            updated.pop("updated_at", None)
            updated["status"] = "revoked"
            policy = dict(updated.get("policy") or {})
            policy["state"] = "revoked"
            updated["policy"] = policy
            payload = self._json_payload(updated)
            try:
                self._portfolio_execute(
                    f"""
                    UPDATE {self._t("portfolio_entitlements")}
                    SET status = ?, payload = ?, updated_at = ?
                    WHERE tenant_id = ? AND entitlement_id = ?
                    """,
                    ("revoked", payload, stamp, tenant_id, entitlement_id),
                )
                self._portfolio_execute(
                    f"""
                    UPDATE {self._t("portfolio_policies")}
                    SET state = ?, payload = ?, updated_at = ?
                    WHERE tenant_id = ? AND entitlement_id = ?
                    """,
                    ("revoked", self._json_payload(policy), stamp, tenant_id, entitlement_id),
                )
                self._record_portfolio_event(
                    tenant_id,
                    "entitlement_revoked",
                    entitlement_id,
                    actor_member_id,
                    {"entitlement": updated},
                    stamp,
                )
                self.connection.commit()
            except Exception as exc:
                self.connection.rollback()
                detail = str(exc).lower()
                if "unique constraint" in detail or "duplicate key" in detail:
                    raise PortfolioConflictError(f"portfolio entitlement revocation failed: {exc}") from exc
                raise
            return self.get_portfolio_entitlement(tenant_id, entitlement_id)

    def ensure_portfolio_seat(self, provider: str, account: str | None, seat: str, _commit: bool = True) -> dict:
        """Map one legacy/config seat into the implicit single-user portfolio.

        The mapping is idempotent and keyed by the canonical seat identity, so
        duplicate devices reporting the same account converge on the same
        entitlement and account-scope pool instead of double-counting capacity.
        """
        with self._store_lock:
            existing = self.portfolio_entitlement_for_seat(DEFAULT_TENANT_ID, provider, account, seat)
            if existing is not None:
                return existing
            if self.get_portfolio_member(DEFAULT_TENANT_ID, DEFAULT_MEMBER_ID) is None:
                self.upsert_portfolio_member(
                    {
                        "schema_version": "metewright.portfolio-member.v1",
                        "tenant_id": DEFAULT_TENANT_ID,
                        "member_id": DEFAULT_MEMBER_ID,
                        "kind": "member",
                        "display_name": "Implicit single-user operator",
                        "status": "active",
                        "metadata": {"implicit": True},
                    },
                    actor_member_id="system",
                    _commit=False,
                )
            pool_id = stable_id("pool", DEFAULT_TENANT_ID, provider, account, seat, "account")
            document = {
                "schema_version": "metewright.entitlement.v1",
                "tenant_id": DEFAULT_TENANT_ID,
                "entitlement_id": stable_id("ent", DEFAULT_TENANT_ID, provider, account, seat),
                "owner_member_id": DEFAULT_MEMBER_ID,
                "provider": provider,
                "account": account,
                "seat": seat,
                "plan": {},
                "ownership_type": "personal",
                "status": "active",
                "authorized_scope": {},
                "permitted_execution_identities": [],
                "model_harness_mappings": [],
                "collection_source": {"kind": "legacy-seat-migration"},
                "windows": [],
                "renewal": None,
                "declared_cost": None,
                "pools": [
                    {
                        "pool_id": pool_id,
                        "scope": "account",
                        "windows": [],
                        "renewal": None,
                        "declared_cost": None,
                    }
                ],
                "collectors": [],
                "policy": {
                    "mode": "private",
                    "state": "enabled",
                    "human_only": False,
                    "advisory_only": False,
                    "personal_reserved_percent": 0,
                    "personal_reserved_schedule": None,
                    "shared_with_member_ids": [],
                },
                "metadata": {"implicit": True, "migrated_from": "seat-registry-or-config"},
            }
            row = self.upsert_portfolio_entitlement(document, actor_member_id="system", _commit=False)
            if _commit:
                self.connection.commit()
            return row

    def ensure_portfolio_seats(self, seats: list[dict]) -> list[dict]:
        """Batch idempotent legacy/config-seat migration in one transaction."""
        with self._store_lock:
            rows = []
            try:
                for seat in seats:
                    rows.append(
                        self.ensure_portfolio_seat(seat["provider"], seat.get("account"), seat["seat"], _commit=False)
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
            return rows

    def portfolio_events(self, tenant_id: str | None = None) -> list[dict]:
        with self._store_lock:
            if tenant_id is None:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_events')} ORDER BY sequence"
                ).fetchall()
            else:
                rows = self._portfolio_execute(
                    f"SELECT * FROM {self._t('portfolio_events')} WHERE tenant_id = ? ORDER BY sequence",
                    (tenant_id,),
                ).fetchall()
            return [
                {
                    "sequence": row["sequence"],
                    "tenant_id": row["tenant_id"],
                    "event_type": row["event_type"],
                    "entity_id": row["entity_id"],
                    "actor_member_id": row["actor_member_id"],
                    "at": row["at"],
                    "payload": self._load_payload(row["payload"]),
                }
                for row in rows
            ]


class CatalogStoreMixin:
    """Shared immutable model-catalog implementation for SQLite and PostgreSQL.

    Public catalog imports are immutable snapshots. Tenant/org overrides are
    append-versioned separately so a public refresh can never overwrite them and
    a historical snapshot can be interpreted with the override state visible at
    that snapshot's import time.
    """

    def _catalog_execute(self, sql: str, params=()):
        return self._portfolio_execute(sql, params)

    @staticmethod
    def _catalog_document(row) -> dict:
        return PortfolioStoreMixin._load_payload(row["payload"])

    def import_catalog(self, document: dict) -> dict:
        with self._store_lock:
            existing = self.catalog_snapshot(document["snapshot_id"])
            if existing is not None:
                result = dict(existing)
                result["imported"] = False
                result["duplicate"] = True
                return result
            created_at = utc_now()
            snapshot = {
                "schema_version": "metewright.model-catalog-snapshot.v1",
                "snapshot_id": document["snapshot_id"],
                "created_at": created_at,
                "source": document["source"],
                "candidate_count": len(document["candidates"]),
            }
            payload = PortfolioStoreMixin._json_payload(snapshot)
            try:
                self._catalog_execute(
                    f"""
                    INSERT INTO {self._t("catalog_snapshots")}
                    (snapshot_id, created_at, candidate_count, payload)
                    VALUES (?, ?, ?, ?)
                    """,
                    (snapshot["snapshot_id"], created_at, snapshot["candidate_count"], payload),
                )
                for candidate in document["candidates"]:
                    stored = dict(candidate)
                    stored["snapshot_id"] = snapshot["snapshot_id"]
                    self._catalog_execute(
                        f"""
                        INSERT INTO {self._t("catalog_candidates")}
                        (snapshot_id, candidate_key, provider, route, model_id, harness_id, lifecycle, payload)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            snapshot["snapshot_id"],
                            candidate["candidate_key"],
                            candidate["provider"],
                            candidate["route"],
                            candidate["model"]["id"],
                            candidate["harness"]["id"],
                            candidate.get("lifecycle", "current"),
                            PortfolioStoreMixin._json_payload(stored),
                        ),
                    )
                self.connection.commit()
            except Exception as exc:
                self.connection.rollback()
                detail = str(exc).lower()
                if "unique constraint" in detail or "duplicate key" in detail:
                    existing = self.catalog_snapshot(document["snapshot_id"])
                    if existing is not None:
                        result = dict(existing)
                        result["imported"] = False
                        result["duplicate"] = True
                        return result
                raise
            result = dict(snapshot)
            result["imported"] = True
            result["duplicate"] = False
            return result

    def catalog_snapshot(self, snapshot_id: str) -> dict | None:
        with self._store_lock:
            row = self._catalog_execute(
                f"SELECT * FROM {self._t('catalog_snapshots')} WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            return self._catalog_document(row) if row else None

    def latest_catalog_snapshot(self) -> dict | None:
        with self._store_lock:
            row = self._catalog_execute(
                f"SELECT * FROM {self._t('catalog_snapshots')} ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            return self._catalog_document(row) if row else None

    def catalog_snapshots(self) -> list[dict]:
        with self._store_lock:
            rows = self._catalog_execute(f"SELECT * FROM {self._t('catalog_snapshots')} ORDER BY sequence").fetchall()
            return [self._catalog_document(row) for row in rows]

    def catalog_candidates(self, snapshot_id: str | None = None) -> list[dict]:
        with self._store_lock:
            if snapshot_id is None:
                latest = self.latest_catalog_snapshot()
                if latest is None:
                    return []
                snapshot_id = latest["snapshot_id"]
            rows = self._catalog_execute(
                f"""
                SELECT * FROM {self._t("catalog_candidates")}
                WHERE snapshot_id = ?
                ORDER BY provider, route, model_id, harness_id, candidate_key
                """,
                (snapshot_id,),
            ).fetchall()
            return [self._catalog_document(row) for row in rows]

    def catalog_candidate_exists(self, candidate_key: str) -> bool:
        with self._store_lock:
            row = self._catalog_execute(
                f"SELECT 1 FROM {self._t('catalog_candidates')} WHERE candidate_key = ? LIMIT 1",
                (candidate_key,),
            ).fetchone()
            return row is not None

    def append_catalog_override(self, document: dict) -> dict:
        with self._store_lock:
            stored = dict(document)
            stored["created_at"] = utc_now()
            payload = PortfolioStoreMixin._json_payload(stored)
            try:
                self._catalog_execute(
                    f"""
                    INSERT INTO {self._t("catalog_overrides")}
                    (tenant_id, candidate_key, created_at, payload)
                    VALUES (?, ?, ?, ?)
                    """,
                    (stored["tenant_id"], stored["candidate_key"], stored["created_at"], payload),
                )
                row = self._catalog_execute(
                    f"""
                    SELECT * FROM {self._t("catalog_overrides")}
                    WHERE tenant_id = ? AND candidate_key = ?
                    ORDER BY sequence DESC LIMIT 1
                    """,
                    (stored["tenant_id"], stored["candidate_key"]),
                ).fetchone()
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
            result = self._catalog_document(row)
            result["sequence"] = row["sequence"]
            return result

    def catalog_overrides(self, tenant_id: str | None = None) -> list[dict]:
        with self._store_lock:
            if tenant_id is None:
                rows = self._catalog_execute(
                    f"SELECT * FROM {self._t('catalog_overrides')} ORDER BY sequence"
                ).fetchall()
            else:
                rows = self._catalog_execute(
                    f"SELECT * FROM {self._t('catalog_overrides')} WHERE tenant_id = ? ORDER BY sequence",
                    (tenant_id,),
                ).fetchall()
            results = []
            for row in rows:
                document = self._catalog_document(row)
                document["sequence"] = row["sequence"]
                results.append(document)
            return results


@_serialize_store_methods(skip=("journal", "observations_for_identity"))
class SqliteStore(CatalogStoreMixin, PortfolioStoreMixin, Store):
    """SQLite implementation of the Store ABC (local/default)."""

    def __init__(self, path: str | Path, *, table_prefix: str = "metewright_"):
        # The RLock must exist before initialize() runs: public methods (which
        # initialize is) serialize behind it. check_same_thread=False because
        # the HTTP service is multi-threaded; the lock is what serializes use.
        self._store_lock = threading.RLock()
        # Parsed-payload cache keyed by journal sequence. Observation payloads
        # are immutable — the schema-enforced no-update trigger on the
        # observations table makes updates impossible — so a parsed row can
        # never go stale. Large journals otherwise pay full JSON-decoding cost
        # on every status/metrics/history read, which was the dominant CPU
        # cost of the service at scale. Entries are dropped by prune(); memory
        # therefore scales with the live journal exactly as retention policy
        # bounds it.
        self._payload_cache = {}
        raw_path = str(path)
        self.path = raw_path if raw_path == ":memory:" else Path(path).expanduser()
        requested = _normalize_table_prefix(table_prefix)
        if self.path != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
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
            CREATE TABLE IF NOT EXISTS {p}decision_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                freshness TEXT NOT NULL CHECK (freshness IN ('fresh','stale','unknown')),
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS {p}decision_events_at_idx
            ON {p}decision_events(at);
            CREATE TABLE IF NOT EXISTS {p}alert_markers (
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                to_state TEXT NOT NULL,
                alerted_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_key, seat)
            );
            CREATE TABLE IF NOT EXISTS {p}alert_pending (
                alert_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                sinks TEXT NOT NULL CHECK (json_valid(sinks)),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS {p}observation_rollups (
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
            CREATE INDEX IF NOT EXISTS {p}observation_rollups_identity_idx
            ON {p}observation_rollups(provider, account, seat, day);
            CREATE TABLE IF NOT EXISTS {p}seats (
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                capabilities TEXT,
                plan TEXT,
                disabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_key, seat)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_members (
                tenant_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                display_name TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, member_id)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_entitlements (
                tenant_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                owner_member_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                ownership_type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, entitlement_id),
                UNIQUE (tenant_id, provider, account_key, seat)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_pools (
                tenant_id TEXT NOT NULL,
                pool_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                windows TEXT NOT NULL CHECK (json_valid(windows)),
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, pool_id, entitlement_id),
                UNIQUE (tenant_id, provider, account_key, seat, scope)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_collectors (
                tenant_id TEXT NOT NULL,
                registration_id TEXT NOT NULL,
                owner_member_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                node TEXT,
                harness TEXT,
                probe TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, registration_id)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_policies (
                tenant_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                state TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, entitlement_id)
            );
            CREATE TABLE IF NOT EXISTS {p}portfolio_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                actor_member_id TEXT NOT NULL,
                at TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS {p}portfolio_events_tenant_idx
            ON {p}portfolio_events(tenant_id, at);
            CREATE TABLE IF NOT EXISTS {p}catalog_snapshots (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                candidate_count INTEGER NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE TABLE IF NOT EXISTS {p}catalog_candidates (
                snapshot_id TEXT NOT NULL REFERENCES {p}catalog_snapshots(snapshot_id),
                candidate_key TEXT NOT NULL,
                provider TEXT NOT NULL,
                route TEXT NOT NULL,
                model_id TEXT NOT NULL,
                harness_id TEXT NOT NULL,
                lifecycle TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload)),
                PRIMARY KEY (snapshot_id, candidate_key)
            );
            CREATE INDEX IF NOT EXISTS {p}catalog_candidates_lookup_idx
            ON {p}catalog_candidates(snapshot_id, provider, route, model_id, harness_id);
            CREATE INDEX IF NOT EXISTS {p}catalog_candidates_key_idx
            ON {p}catalog_candidates(candidate_key);
            CREATE TABLE IF NOT EXISTS {p}catalog_overrides (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                candidate_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload TEXT NOT NULL CHECK (json_valid(payload))
            );
            CREATE INDEX IF NOT EXISTS {p}catalog_overrides_lookup_idx
            ON {p}catalog_overrides(tenant_id, candidate_key, sequence);
            CREATE TABLE IF NOT EXISTS {p}observation_annotations (
                observation_id TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (observation_id, created_at)
            );
            CREATE TABLE IF NOT EXISTS {p}ship_state (
                sink TEXT PRIMARY KEY,
                last_sequence INTEGER NOT NULL,
                shipped_at TEXT NOT NULL
            );
            """
        )
        allocation_columns = {
            row["name"] for row in self.connection.execute(f"PRAGMA table_info({p}allocations)").fetchall()
        }
        if "consumer" not in allocation_columns:
            # gh-161: optional per-consumer attribution on leases (additive migration).
            self.connection.execute(f"ALTER TABLE {p}allocations ADD COLUMN consumer TEXT")
        self.connection.commit()
        # gh-195: existing registry seats belong to the implicit single-user portfolio.
        rows = self.connection.execute(f"SELECT provider, account_key, seat FROM {p}seats").fetchall()
        self.ensure_portfolio_seats(
            [{"provider": row["provider"], "account": row["account_key"] or None, "seat": row["seat"]} for row in rows]
        )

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
        # Two-phase read (gh-178): journal order comes from a slim sequence
        # listing satisfied by the identity index, then payload text is fetched
        # only for sequences missing from the decode cache — steady-state
        # requests transfer ~no payload bytes instead of the whole journal.
        with self._store_lock:
            rows = self.connection.execute(
                f"""
                SELECT sequence FROM {self._t("observations")}
                WHERE provider = ? AND seat = ? AND account IS ?
                ORDER BY observed_at, sequence
                """,
                (provider, seat, account),
            ).fetchall()
            cache = self._payload_cache
            missing = [row["sequence"] for row in rows if row["sequence"] not in cache]
            for start in range(0, len(missing), 500):
                chunk = missing[start : start + 500]
                placeholders = ", ".join("?" * len(chunk))
                fetched = self.connection.execute(
                    f"SELECT sequence, payload FROM {self._t('observations')} WHERE sequence IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in fetched:
                    cache[row["sequence"]] = json.loads(row["payload"])
        return [cache[row["sequence"]] for row in rows]

    def latest_seat_state(self, provider: str, account: str | None, seat: str) -> dict | None:
        rows = self.connection.execute(
            f"""
            SELECT payload FROM {self._t("observations")}
            WHERE provider = ? AND seat = ? AND account IS ?
            ORDER BY observed_at DESC, sequence DESC
            """,
            (provider, seat, account),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload["signal"].get("type") == "seat_state":
                return payload
        return None

    def alert_marker(self, provider: str, account: str | None, seat: str) -> dict | None:
        row = self.connection.execute(
            f"SELECT to_state, alerted_at FROM {self._t('alert_markers')} "
            "WHERE provider = ? AND account_key = ? AND seat = ?",
            (provider, account or "", seat),
        ).fetchone()
        return dict(row) if row else None

    def upsert_alert_marker(
        self, provider: str, account: str | None, seat: str, to_state: str, alerted_at: str
    ) -> None:
        self.connection.execute(
            f"""
            INSERT INTO {self._t("alert_markers")} (provider, account_key, seat, to_state, alerted_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (provider, account_key, seat)
            DO UPDATE SET to_state = excluded.to_state, alerted_at = excluded.alerted_at
            """,
            (provider, account or "", seat, to_state, alerted_at),
        )
        self.connection.commit()

    def add_pending_alert(self, alert_key: str, payload: dict, sinks: list[str]) -> None:
        self.connection.execute(
            f"""
            INSERT INTO {self._t("alert_pending")} (alert_key, payload, sinks, attempts, last_attempt_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT (alert_key) DO UPDATE SET sinks = excluded.sinks
            """,
            (alert_key, json.dumps(payload, sort_keys=True), json.dumps(sinks), utc_now()),
        )
        self.connection.commit()

    def pending_alerts(self) -> list[dict]:
        rows = self.connection.execute(
            f"SELECT alert_key, payload, sinks, attempts, last_attempt_at FROM {self._t('alert_pending')}"
        ).fetchall()
        return [dict(row) for row in rows]

    def update_pending_alert(self, alert_key: str, sinks: list[str], attempts: int, last_attempt_at: str) -> None:
        self.connection.execute(
            f"UPDATE {self._t('alert_pending')} SET sinks = ?, attempts = ?, last_attempt_at = ? WHERE alert_key = ?",
            (json.dumps(sinks), attempts, last_attempt_at, alert_key),
        )
        self.connection.commit()

    def delete_pending_alert(self, alert_key: str) -> None:
        self.connection.execute(f"DELETE FROM {self._t('alert_pending')} WHERE alert_key = ?", (alert_key,))
        self.connection.commit()

    def db_bytes(self) -> int:
        if self.path == ":memory:":
            return 0
        try:
            return Path(self.path).stat().st_size
        except OSError:
            return 0

    def rollup_count(self) -> int:
        return self.connection.execute(f"SELECT COUNT(*) AS n FROM {self._t('observation_rollups')}").fetchone()["n"]

    def rollups_for_identity(
        self, provider: str, account: str | None, seat: str, from_day: str | None = None, to_day: str | None = None
    ) -> list[dict]:
        query = f"""
            SELECT provider, account, seat, unit, window_kind, day,
                   min_used, max_used, last_used, last_observed_at, limit_value,
                   observation_count, rolled_at
            FROM {self._t("observation_rollups")}
            WHERE provider = ? AND seat = ? AND account IS ?
        """
        params = [provider, seat, account]
        if from_day is not None:
            query += " AND day >= ?"
            params.append(from_day)
        if to_day is not None:
            query += " AND day <= ?"
            params.append(to_day)
        query += " ORDER BY day"
        rows = self.connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def _get_seat_row(self, provider: str, account: str | None, seat: str):
        return self.connection.execute(
            f"SELECT * FROM {self._t('seats')} WHERE provider = ? AND account_key = ? AND seat = ?",
            (provider, account or "", seat),
        ).fetchone()

    def upsert_seat(
        self,
        provider: str,
        account: str | None,
        seat: str,
        capabilities: dict | None = None,
        plan: dict | None = None,
        now: str | None = None,
    ) -> dict:
        stamp = now or utc_now()
        capabilities_json = json.dumps(capabilities, sort_keys=True) if capabilities is not None else None
        plan_json = json.dumps(plan, sort_keys=True) if plan is not None else None
        self.connection.execute(
            f"""
            INSERT INTO {self._t("seats")}
            (provider, account_key, seat, capabilities, plan, disabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT (provider, account_key, seat)
            DO UPDATE SET
                capabilities = COALESCE(excluded.capabilities, {self._t("seats")}.capabilities),
                plan = COALESCE(excluded.plan, {self._t("seats")}.plan),
                updated_at = excluded.updated_at
            """,
            (provider, account or "", seat, capabilities_json, plan_json, stamp, stamp),
        )
        self.connection.commit()
        self.ensure_portfolio_seat(provider, account, seat)
        return _seat_registry_row(self._get_seat_row(provider, account, seat))

    def registry_seats(self) -> list[dict]:
        rows = self.connection.execute(
            f"SELECT * FROM {self._t('seats')} ORDER BY provider, account_key, seat"
        ).fetchall()
        return [_seat_registry_row(row) for row in rows]

    def set_seat_disabled(self, provider: str, account: str | None, seat: str, disabled: bool) -> bool:
        cursor = self.connection.execute(
            f"UPDATE {self._t('seats')} SET disabled = ?, updated_at = ? "
            "WHERE provider = ? AND account_key = ? AND seat = ?",
            (1 if disabled else 0, utc_now(), provider, account or "", seat),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def delete_seat(self, provider: str, account: str | None, seat: str) -> bool:
        cursor = self.connection.execute(
            f"DELETE FROM {self._t('seats')} WHERE provider = ? AND account_key = ? AND seat = ?",
            (provider, account or "", seat),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def annotate_observation(self, observation_id: str, note: str, now: str | None = None) -> bool:
        exists = self.connection.execute(
            f"SELECT 1 FROM {self._t('observations')} WHERE observation_id = ? LIMIT 1", (observation_id,)
        ).fetchone()
        if exists is None:
            return False
        self.connection.execute(
            f"INSERT INTO {self._t('observation_annotations')} (observation_id, note, created_at) VALUES (?, ?, ?)",
            (observation_id, note, now or utc_now()),
        )
        self.connection.commit()
        return True

    def observation_annotations(self) -> dict:
        rows = self.connection.execute(
            f"SELECT observation_id, note, created_at FROM {self._t('observation_annotations')} "
            "ORDER BY observation_id, created_at"
        ).fetchall()
        annotations = {}
        for row in rows:
            annotations.setdefault(row["observation_id"], []).append(
                {"note": row["note"], "created_at": row["created_at"]}
            )
        return annotations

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
            f"""
            SELECT COUNT(*) AS n FROM {self._t("observations")}
            WHERE json_extract(payload, '$.signal.type') = 'collector_health' AND observed_at < ?
            """,
            (health_cutoff,),
        ).fetchone()["n"]
        old_rows = self.connection.execute(
            f"SELECT payload FROM {self._t('observations')} WHERE observed_at < ?", (obs_cutoff,)
        ).fetchall()
        expired = [json.loads(row["payload"]) for row in old_rows]

        rollup_sources = self.connection.execute(
            f"""
            SELECT payload FROM {self._t("observations")} WHERE observed_at < ?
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
        self.connection.execute(f"DROP TRIGGER IF EXISTS {self._t('observations_no_delete')}")
        try:
            for (provider, account, seat, unit, wkind, day), group in groups.items():
                rollup_id = hashlib.sha256(
                    json.dumps([provider, account, seat, unit, wkind, day]).encode()
                ).hexdigest()[:24]
                self.connection.execute(
                    f"""
                    INSERT INTO {self._t("observation_rollups")} (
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
                f"""
                DELETE FROM {self._t("observations")}
                WHERE json_extract(payload, '$.signal.type') = 'collector_health' AND observed_at < ?
                """,
                (health_cutoff,),
            )
            summary["health_deleted"] = cursor.rowcount
            cursor = self.connection.execute(
                f"DELETE FROM {self._t('observations')} WHERE observed_at < ?", (obs_cutoff,)
            )
            summary["observations_deleted"] = max(cursor.rowcount, 0)
            if summary["observations_deleted"] or summary["health_deleted"]:
                # Deleted rows can never be re-read, so their cache entries are
                # harmless — but dropping them reclaims the memory retention
                # policy intends to free.
                self._payload_cache.clear()
            self.connection.commit()
        finally:
            self.connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS {self._t("observations_no_delete")}
                BEFORE DELETE ON {self._t("observations")}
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

    def ship_high_water(self) -> int:
        row = self.connection.execute(f"SELECT MAX(last_sequence) AS n FROM {self._t('ship_state')}").fetchone()
        return row["n"] or 0

    def ship_cursor(self, sink: str) -> int:
        row = self.connection.execute(
            f"SELECT last_sequence FROM {self._t('ship_state')} WHERE sink = ?", (sink,)
        ).fetchone()
        return row["last_sequence"] if row else 0

    def advance_ship_cursor(self, sink: str, sequence: int) -> None:
        self.connection.execute(
            f"""
            INSERT INTO {self._t("ship_state")} (sink, last_sequence, shipped_at) VALUES (?, ?, ?)
            ON CONFLICT (sink) DO UPDATE SET last_sequence = excluded.last_sequence,
                shipped_at = excluded.shipped_at
            """,
            (sink, sequence, utc_now()),
        )
        self.connection.commit()

    def unshipped_observations(self, after_sequence: int, limit: int) -> list[dict]:
        rows = self.connection.execute(
            f"SELECT sequence, payload FROM {self._t('observations')} WHERE sequence > ? ORDER BY sequence LIMIT ?",
            (after_sequence, limit),
        ).fetchall()
        return [{"sequence": row["sequence"], "payload": json.loads(row["payload"])} for row in rows]

    def count_canary_observations(self, provider: str, account: str | None, seat: str, hours: int = 24) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        row = self.connection.execute(
            f"""
            SELECT COUNT(*) AS n FROM {self._t("observations")}
            WHERE provider = ? AND seat = ? AND account IS ?
              AND observed_at >= ? AND payload LIKE '%"kind":"functional"%'
            """,
            (provider, seat, account, since),
        ).fetchone()
        return row["n"]

    def journal(self) -> list[dict]:
        with self._store_lock:
            rows = self.connection.execute(
                f"SELECT sequence, ingested_at, payload FROM {self._t('observations')} ORDER BY sequence"
            ).fetchall()
        # Payload decoding dominates wall time on large journals and touches no
        # connection state, so it runs outside the lock: concurrent readers
        # (status, pick) never queue behind another thread's JSON parsing.
        # Immutable payloads are decoded once per process and cached by sequence.
        cache = self._payload_cache
        entries = []
        for row in rows:
            sequence = row["sequence"]
            observation = cache.get(sequence)
            if observation is None:
                observation = json.loads(row["payload"])
                cache[sequence] = observation
            entries.append({"sequence": sequence, "ingested_at": row["ingested_at"], "observation": observation})
        return entries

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
        consumer: str | None = None,
        max_concurrency: int | None = None,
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
                  AND account IS ?
                  AND released_at IS NULL AND expires_at > ?
                """,
                (provider, seat, account, issued_at),
            ).fetchall()
            _check_lease_admission(
                [_lease_row(row) for row in rows], estimated_cost, remaining_capacity, max_concurrency
            )
            self.connection.execute(
                f"""
                INSERT INTO {self._t("allocations")} (
                    allocation_id, provider, account, seat, harness,
                    estimated_unit, estimated_amount, issued_at, expires_at, released_at, consumer
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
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
                    consumer,
                ),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        result = {
            "allocation_id": allocation_id,
            "identity": {"provider": provider, "account": account, "seat": seat},
            "harness": harness,
            "estimated_cost": estimated_cost,
            "status": "active",
            "issued_at": issued_at,
            "expires_at": expires_at,
            "advisory": True,
        }
        if consumer is not None:
            result["consumer"] = consumer
        return result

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
        return _allocation_document(lease, reports)

    def allocation_documents(self, now, provider=None, account=ANY_ACCOUNT, seat=None, consumer=None) -> list[dict]:
        where, params = _allocation_filters(provider, account, seat, consumer, "?")
        rows = self.connection.execute(
            f"SELECT * FROM {self._t('allocations')}{where} ORDER BY issued_at, allocation_id", params
        ).fetchall()
        if not rows:
            return []
        by_allocation = {}
        joined_where, _ = _allocation_filters(provider, account, seat, consumer, "?", alias="a.")
        report_rows = self.connection.execute(
            f"""
            SELECT r.allocation_id, r.payload FROM {self._t("allocation_consumption_reports")} r
            JOIN {self._t("allocations")} a ON a.allocation_id = r.allocation_id{joined_where}
            ORDER BY r.reported_at, r.report_id
            """,
            params,
        ).fetchall()
        for row in report_rows:
            by_allocation.setdefault(row["allocation_id"], []).append(json.loads(row["payload"]))
        documents = []
        for row in rows:
            lease = _lease_row(row)
            lease["status"] = _lease_status(lease, now)
            documents.append(_allocation_document(lease, by_allocation.get(lease["allocation_id"], [])))
        return documents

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
        consumer = self.connection.execute(
            f"SELECT consumer FROM {self._t('allocations')} WHERE allocation_id = ?", (allocation_id,)
        ).fetchone()["consumer"]
        report_id = "report-" + uuid.uuid4().hex[:24]
        stored = dict(report)
        stored["report_id"] = report_id
        stored["allocation_id"] = allocation_id
        if consumer is not None:
            stored["consumer"] = consumer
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
        result = {"report_id": report_id, "allocation_id": allocation_id, "accepted": True}
        if consumer is not None:
            result["consumer"] = consumer
        return result

    def record_decision_event(self, event: dict) -> dict:
        payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
        cursor = self.connection.execute(
            f"""
            INSERT INTO {self._t("decision_events")} (at, endpoint, freshness, payload)
            VALUES (?, ?, ?, ?)
            """,
            (event["at"], event["endpoint"], event["freshness"], payload),
        )
        self.connection.commit()
        return {"sequence": cursor.lastrowid, "recorded": True}

    def decision_events(self) -> list[dict]:
        rows = self.connection.execute(f"SELECT payload FROM {self._t('decision_events')} ORDER BY sequence").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_allocations(self) -> list[dict]:
        rows = self.connection.execute(
            f"SELECT * FROM {self._t('allocations')} ORDER BY issued_at, allocation_id"
        ).fetchall()
        return [_lease_row(row) for row in rows]

    def list_consumption_reports(self) -> list[dict]:
        rows = self.connection.execute(
            f"""
            SELECT payload FROM {self._t("allocation_consumption_reports")}
            ORDER BY reported_at, report_id
            """
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def close(self):
        self.connection.close()


@_serialize_store_methods(skip=("journal", "observations_for_identity"))
class PgStore(CatalogStoreMixin, PortfolioStoreMixin, Store):  # pragma: no cover - requires a live PostgreSQL instance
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
        self._store_lock = threading.RLock()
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
            f"ALTER TABLE {p}allocations ADD COLUMN IF NOT EXISTS consumer TEXT",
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
            f"""CREATE TABLE IF NOT EXISTS {p}decision_events (
                sequence BIGSERIAL PRIMARY KEY,
                at TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                freshness TEXT NOT NULL CHECK (freshness IN ('fresh','stale','unknown')),
                payload TEXT NOT NULL
            )""",
            f"CREATE INDEX IF NOT EXISTS {p}decision_events_at_idx ON {p}decision_events(at)",
            f"""CREATE TABLE IF NOT EXISTS {p}alert_markers (
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                to_state TEXT NOT NULL,
                alerted_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_key, seat)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}alert_pending (
                alert_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                sinks TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}observation_rollups (
                rollup_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                account TEXT,
                seat TEXT NOT NULL,
                unit TEXT,
                window_kind TEXT,
                day TEXT NOT NULL,
                min_used DOUBLE PRECISION,
                max_used DOUBLE PRECISION,
                last_used DOUBLE PRECISION,
                last_observed_at TEXT,
                limit_value DOUBLE PRECISION,
                observation_count INTEGER NOT NULL,
                rolled_at TEXT NOT NULL
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}observation_rollups_identity_idx "
                f"ON {p}observation_rollups(provider, account, seat, day)"
            ),
            f"""CREATE TABLE IF NOT EXISTS {p}seats (
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                capabilities TEXT,
                plan TEXT,
                disabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_key, seat)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_members (
                tenant_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                display_name TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, member_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_entitlements (
                tenant_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                owner_member_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                ownership_type TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, entitlement_id),
                UNIQUE (tenant_id, provider, account_key, seat)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_pools (
                tenant_id TEXT NOT NULL,
                pool_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                provider TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT '',
                seat TEXT NOT NULL,
                windows TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, pool_id, entitlement_id),
                UNIQUE (tenant_id, provider, account_key, seat, scope)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_collectors (
                tenant_id TEXT NOT NULL,
                registration_id TEXT NOT NULL,
                owner_member_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                node TEXT,
                harness TEXT,
                probe TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, registration_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_policies (
                tenant_id TEXT NOT NULL,
                entitlement_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                state TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, entitlement_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}portfolio_events (
                sequence BIGSERIAL PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                actor_member_id TEXT NOT NULL,
                at TEXT NOT NULL,
                payload TEXT NOT NULL
            )""",
            f"CREATE INDEX IF NOT EXISTS {p}portfolio_events_tenant_idx ON {p}portfolio_events(tenant_id, at)",
            f"""CREATE TABLE IF NOT EXISTS {p}catalog_snapshots (
                sequence BIGSERIAL PRIMARY KEY,
                snapshot_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                candidate_count INTEGER NOT NULL,
                payload TEXT NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}catalog_candidates (
                snapshot_id TEXT NOT NULL REFERENCES {p}catalog_snapshots(snapshot_id),
                candidate_key TEXT NOT NULL,
                provider TEXT NOT NULL,
                route TEXT NOT NULL,
                model_id TEXT NOT NULL,
                harness_id TEXT NOT NULL,
                lifecycle TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, candidate_key)
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}catalog_candidates_lookup_idx "
                f"ON {p}catalog_candidates(snapshot_id, provider, route, model_id, harness_id)"
            ),
            f"CREATE INDEX IF NOT EXISTS {p}catalog_candidates_key_idx ON {p}catalog_candidates(candidate_key)",
            f"""CREATE TABLE IF NOT EXISTS {p}catalog_overrides (
                sequence BIGSERIAL PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                candidate_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload TEXT NOT NULL
            )""",
            (
                f"CREATE INDEX IF NOT EXISTS {p}catalog_overrides_lookup_idx "
                f"ON {p}catalog_overrides(tenant_id, candidate_key, sequence)"
            ),
            f"""CREATE TABLE IF NOT EXISTS {p}observation_annotations (
                observation_id TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (observation_id, created_at)
            )""",
            f"""CREATE TABLE IF NOT EXISTS {p}ship_state (
                sink TEXT PRIMARY KEY,
                last_sequence BIGINT NOT NULL,
                shipped_at TEXT NOT NULL
            )""",
        ]
        for stmt in statements:
            self._exec(stmt)
        self.connection.commit()
        # gh-195: existing registry seats belong to the implicit single-user portfolio.
        rows = self._exec(f"SELECT provider, account_key, seat FROM {p}seats").fetchall()
        self.ensure_portfolio_seats(
            [{"provider": row["provider"], "account": row["account_key"] or None, "seat": row["seat"]} for row in rows]
        )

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
        with self._store_lock:
            rows = self._exec(
                f"""
                SELECT payload FROM {self._t("observations")}
                WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
                ORDER BY observed_at, sequence
                """,
                (provider, seat, account),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def journal(self) -> list[dict]:
        with self._store_lock:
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
        consumer: str | None = None,
        max_concurrency: int | None = None,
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
            _check_lease_admission(
                [_lease_row(row) for row in rows], estimated_cost, remaining_capacity, max_concurrency
            )
            self._exec(
                f"""INSERT INTO {self._t("allocations")} (
                    allocation_id, provider, account, seat, harness,
                    estimated_unit, estimated_amount, issued_at, expires_at, released_at, consumer
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s)""",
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
                    consumer,
                ),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        result = {
            "allocation_id": allocation_id,
            "identity": {"provider": provider, "account": account, "seat": seat},
            "harness": harness,
            "estimated_cost": estimated_cost,
            "status": "active",
            "issued_at": issued_at,
            "expires_at": expires_at,
            "advisory": True,
        }
        if consumer is not None:
            result["consumer"] = consumer
        return result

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
        return _allocation_document(lease, reports)

    def allocation_documents(self, now, provider=None, account=ANY_ACCOUNT, seat=None, consumer=None) -> list[dict]:
        where, params = _allocation_filters(provider, account, seat, consumer, "%s")
        rows = self._exec(
            f"SELECT * FROM {self._t('allocations')}{where} ORDER BY issued_at, allocation_id", params
        ).fetchall()
        documents = []
        for row in rows:
            lease = _lease_row(row)
            lease["status"] = _lease_status(lease, now)
            report_rows = self._exec(
                f"SELECT payload FROM {self._t('allocation_consumption_reports')} WHERE allocation_id = %s ORDER BY reported_at, report_id",  # noqa: E501
                (lease["allocation_id"],),
            ).fetchall()
            documents.append(_allocation_document(lease, [json.loads(r["payload"]) for r in report_rows]))
        return documents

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
        consumer = self._exec(
            f"SELECT consumer FROM {self._t('allocations')} WHERE allocation_id = %s", (allocation_id,)
        ).fetchone()["consumer"]
        report_id = "report-" + uuid.uuid4().hex[:24]
        stored = dict(report)
        stored["report_id"] = report_id
        stored["allocation_id"] = allocation_id
        if consumer is not None:
            stored["consumer"] = consumer
        payload = json.dumps(stored, sort_keys=True, separators=(",", ":"))
        self._exec(
            f"INSERT INTO {self._t('allocation_consumption_reports')} (report_id, allocation_id, reported_at, unit, amount, payload) VALUES (%s, %s, %s, %s, %s, %s)",  # noqa: E501
            (report_id, allocation_id, report["reported_at"], report["unit"], report["amount"], payload),
        )
        self.connection.commit()
        result = {"report_id": report_id, "allocation_id": allocation_id, "accepted": True}
        if consumer is not None:
            result["consumer"] = consumer
        return result

    def record_decision_event(self, event: dict) -> dict:
        payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
        row = self._exec(
            (
                f"INSERT INTO {self._t('decision_events')} (at, endpoint, freshness, payload)"
                " VALUES (%s, %s, %s, %s) RETURNING sequence"
            ),
            (event["at"], event["endpoint"], event["freshness"], payload),
        ).fetchone()
        self.connection.commit()
        return {"sequence": row["sequence"], "recorded": True}

    def decision_events(self) -> list[dict]:
        rows = self._exec(f"SELECT payload FROM {self._t('decision_events')} ORDER BY sequence").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_allocations(self) -> list[dict]:
        rows = self._exec(f"SELECT * FROM {self._t('allocations')} ORDER BY issued_at, allocation_id").fetchall()
        return [_lease_row(row) for row in rows]

    def list_consumption_reports(self) -> list[dict]:
        rows = self._exec(
            f"SELECT payload FROM {self._t('allocation_consumption_reports')} ORDER BY reported_at, report_id"
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def latest_seat_state(self, provider: str, account: str | None, seat: str) -> dict | None:
        rows = self._exec(
            f"""
            SELECT payload FROM {self._t("observations")}
            WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
            ORDER BY observed_at DESC, sequence DESC
            """,
            (provider, seat, account),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload["signal"].get("type") == "seat_state":
                return payload
        return None

    def alert_marker(self, provider: str, account: str | None, seat: str) -> dict | None:
        row = self._exec(
            f"SELECT to_state, alerted_at FROM {self._t('alert_markers')} "
            "WHERE provider = %s AND account_key = %s AND seat = %s",
            (provider, account or "", seat),
        ).fetchone()
        return dict(row) if row else None

    def upsert_alert_marker(
        self, provider: str, account: str | None, seat: str, to_state: str, alerted_at: str
    ) -> None:
        self._exec(
            f"""
            INSERT INTO {self._t("alert_markers")} (provider, account_key, seat, to_state, alerted_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (provider, account_key, seat)
            DO UPDATE SET to_state = excluded.to_state, alerted_at = excluded.alerted_at
            """,
            (provider, account or "", seat, to_state, alerted_at),
        )
        self.connection.commit()

    def add_pending_alert(self, alert_key: str, payload: dict, sinks: list[str]) -> None:
        self._exec(
            f"""
            INSERT INTO {self._t("alert_pending")} (alert_key, payload, sinks, attempts, last_attempt_at)
            VALUES (%s, %s, %s, 0, %s)
            ON CONFLICT (alert_key) DO UPDATE SET sinks = excluded.sinks
            """,
            (alert_key, json.dumps(payload, sort_keys=True), json.dumps(sinks), utc_now()),
        )
        self.connection.commit()

    def pending_alerts(self) -> list[dict]:
        rows = self._exec(
            f"SELECT alert_key, payload, sinks, attempts, last_attempt_at FROM {self._t('alert_pending')}"
        ).fetchall()
        return [dict(row) for row in rows]

    def update_pending_alert(self, alert_key: str, sinks: list[str], attempts: int, last_attempt_at: str) -> None:
        self._exec(
            f"UPDATE {self._t('alert_pending')} SET sinks = %s, attempts = %s, last_attempt_at = %s "
            "WHERE alert_key = %s",
            (json.dumps(sinks), attempts, last_attempt_at, alert_key),
        )
        self.connection.commit()

    def delete_pending_alert(self, alert_key: str) -> None:
        self._exec(f"DELETE FROM {self._t('alert_pending')} WHERE alert_key = %s", (alert_key,))
        self.connection.commit()

    def db_bytes(self) -> int:
        row = self._exec(
            """
            SELECT COALESCE(SUM(pg_total_relation_size(
                quote_ident(schemaname) || '.' || quote_ident(tablename))), 0) AS n
            FROM pg_tables WHERE tablename LIKE %s
            """,
            (f"{self._p}%",),
        ).fetchone()
        return int(row["n"])

    def rollup_count(self) -> int:
        return self._exec(f"SELECT COUNT(*) AS n FROM {self._t('observation_rollups')}").fetchone()["n"]

    def rollups_for_identity(
        self, provider: str, account: str | None, seat: str, from_day: str | None = None, to_day: str | None = None
    ) -> list[dict]:
        query = f"""
            SELECT provider, account, seat, unit, window_kind, day,
                   min_used, max_used, last_used, last_observed_at, limit_value,
                   observation_count, rolled_at
            FROM {self._t("observation_rollups")}
            WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
        """
        params = [provider, seat, account, account]
        if from_day is not None:
            query += " AND day >= %s"
            params.append(from_day)
        if to_day is not None:
            query += " AND day <= %s"
            params.append(to_day)
        query += " ORDER BY day"
        rows = self._exec(query, params).fetchall()
        return [dict(row) for row in rows]

    def _get_seat_row(self, provider: str, account: str | None, seat: str):
        return self._exec(
            f"SELECT * FROM {self._t('seats')} WHERE provider = %s AND account_key = %s AND seat = %s",
            (provider, account or "", seat),
        ).fetchone()

    def upsert_seat(
        self,
        provider: str,
        account: str | None,
        seat: str,
        capabilities: dict | None = None,
        plan: dict | None = None,
        now: str | None = None,
    ) -> dict:
        stamp = now or utc_now()
        capabilities_json = json.dumps(capabilities, sort_keys=True) if capabilities is not None else None
        plan_json = json.dumps(plan, sort_keys=True) if plan is not None else None
        self._exec(
            f"""
            INSERT INTO {self._t("seats")}
            (provider, account_key, seat, capabilities, plan, disabled, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, 0, %s, %s)
            ON CONFLICT (provider, account_key, seat)
            DO UPDATE SET
                capabilities = COALESCE(excluded.capabilities, {self._t("seats")}.capabilities),
                plan = COALESCE(excluded.plan, {self._t("seats")}.plan),
                updated_at = excluded.updated_at
            """,
            (provider, account or "", seat, capabilities_json, plan_json, stamp, stamp),
        )
        self.connection.commit()
        self.ensure_portfolio_seat(provider, account, seat)
        return _seat_registry_row(self._get_seat_row(provider, account, seat))

    def registry_seats(self) -> list[dict]:
        rows = self._exec(f"SELECT * FROM {self._t('seats')} ORDER BY provider, account_key, seat").fetchall()
        return [_seat_registry_row(row) for row in rows]

    def set_seat_disabled(self, provider: str, account: str | None, seat: str, disabled: bool) -> bool:
        cursor = self._exec(
            f"UPDATE {self._t('seats')} SET disabled = %s, updated_at = %s "
            "WHERE provider = %s AND account_key = %s AND seat = %s",
            (1 if disabled else 0, utc_now(), provider, account or "", seat),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def delete_seat(self, provider: str, account: str | None, seat: str) -> bool:
        cursor = self._exec(
            f"DELETE FROM {self._t('seats')} WHERE provider = %s AND account_key = %s AND seat = %s",
            (provider, account or "", seat),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def annotate_observation(self, observation_id: str, note: str, now: str | None = None) -> bool:
        exists = self._exec(
            f"SELECT 1 FROM {self._t('observations')} WHERE observation_id = %s LIMIT 1", (observation_id,)
        ).fetchone()
        if exists is None:
            return False
        self._exec(
            f"INSERT INTO {self._t('observation_annotations')} (observation_id, note, created_at) VALUES (%s, %s, %s)",
            (observation_id, note, now or utc_now()),
        )
        self.connection.commit()
        return True

    def observation_annotations(self) -> dict:
        rows = self._exec(
            f"SELECT observation_id, note, created_at FROM {self._t('observation_annotations')} "
            "ORDER BY observation_id, created_at"
        ).fetchall()
        annotations = {}
        for row in rows:
            annotations.setdefault(row["observation_id"], []).append(
                {"note": row["note"], "created_at": row["created_at"]}
            )
        return annotations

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

        health_old = self._exec(
            f"""
            SELECT COUNT(*) AS n FROM {self._t("observations")}
            WHERE payload::jsonb #>> '{{signal,type}}' = 'collector_health' AND observed_at < %s
            """,
            (health_cutoff,),
        ).fetchone()["n"]
        old_rows = self._exec(
            f"SELECT payload FROM {self._t('observations')} WHERE observed_at < %s", (obs_cutoff,)
        ).fetchall()
        expired = [json.loads(row["payload"]) for row in old_rows]

        rollup_sources = self._exec(
            f"""
            SELECT payload FROM {self._t("observations")} WHERE observed_at < %s
            AND payload::jsonb #>> '{{signal,type}}' = 'quota_usage'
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
        self._exec(f"DROP TRIGGER IF EXISTS {self._t('observations_no_delete')} ON {self._t('observations')}")
        try:
            for (provider, account, seat, unit, wkind, day), group in groups.items():
                rollup_id = hashlib.sha256(
                    json.dumps([provider, account, seat, unit, wkind, day]).encode()
                ).hexdigest()[:24]
                self._exec(
                    f"""
                    INSERT INTO {self._t("observation_rollups")} (
                        rollup_id, provider, account, seat, unit, window_kind, day,
                        min_used, max_used, last_used, last_observed_at, limit_value,
                        observation_count, rolled_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
            cursor = self._exec(
                f"""
                DELETE FROM {self._t("observations")}
                WHERE payload::jsonb #>> '{{signal,type}}' = 'collector_health' AND observed_at < %s
                """,
                (health_cutoff,),
            )
            summary["health_deleted"] = max(cursor.rowcount, 0)
            cursor = self._exec(f"DELETE FROM {self._t('observations')} WHERE observed_at < %s", (obs_cutoff,))
            summary["observations_deleted"] = max(cursor.rowcount, 0)
            self.connection.commit()
        finally:
            self._exec(
                f"CREATE TRIGGER {self._t('observations_no_delete')} BEFORE DELETE ON {self._t('observations')} "
                f"FOR EACH ROW EXECUTE FUNCTION {self._t('observations_append_only')}()"
            )
            self.connection.commit()
        if summary["health_deleted"] + summary["observations_deleted"] > 100:
            self.connection.commit()
            self._exec(f"ANALYZE {self._t('observations')}")
            self.connection.commit()
        return summary

    def ship_high_water(self) -> int:
        row = self._exec(f"SELECT MAX(last_sequence) AS n FROM {self._t('ship_state')}").fetchone()
        return row["n"] or 0

    def ship_cursor(self, sink: str) -> int:
        row = self._exec(f"SELECT last_sequence FROM {self._t('ship_state')} WHERE sink = %s", (sink,)).fetchone()
        return row["last_sequence"] if row else 0

    def advance_ship_cursor(self, sink: str, sequence: int) -> None:
        self._exec(
            f"""
            INSERT INTO {self._t("ship_state")} (sink, last_sequence, shipped_at) VALUES (%s, %s, %s)
            ON CONFLICT (sink) DO UPDATE SET last_sequence = excluded.last_sequence,
                shipped_at = excluded.shipped_at
            """,
            (sink, sequence, utc_now()),
        )
        self.connection.commit()

    def unshipped_observations(self, after_sequence: int, limit: int) -> list[dict]:
        rows = self._exec(
            f"SELECT sequence, payload FROM {self._t('observations')} WHERE sequence > %s ORDER BY sequence LIMIT %s",
            (after_sequence, limit),
        ).fetchall()
        return [{"sequence": row["sequence"], "payload": json.loads(row["payload"])} for row in rows]

    def count_canary_observations(self, provider: str, account: str | None, seat: str, hours: int = 24) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        row = self._exec(
            f"""
            SELECT COUNT(*) AS n FROM {self._t("observations")}
            WHERE provider = %s AND seat = %s AND ((account IS NULL AND %s IS NULL) OR account = %s)
              AND observed_at >= %s AND payload LIKE '%"kind":"functional"%'
            """,
            (provider, seat, account, account, since),
        ).fetchone()
        return row["n"]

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
        store = PgStore(dsn, table_prefix=prefix)
    else:
        if backend != "sqlite":
            raise ValueError(f"unsupported store backend: {backend}")
        path = db_path if db_path is not None else store_cfg.get("db_path", "~/.metewright/metewright.db")
        store = SqliteStore(path, table_prefix=prefix)
    # gh-195: config-only seats are part of the implicit default portfolio even
    # before an operator edits them through the mutable seat registry.
    portfolio_seats = [
        seat for seat in config.get("seats", []) if isinstance(seat, dict) and seat.get("provider") and seat.get("seat")
    ]
    if portfolio_seats:
        store.ensure_portfolio_seats(portfolio_seats)
    return store


# Naming parity with Underwright (IStore/SqliteStore).
ObservationStore = SqliteStore
