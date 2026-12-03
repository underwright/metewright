import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from metewright.security import sanitize_observation


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class IdempotencyConflictError(ValueError):
    pass


class ObservationStore:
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

    def close(self):
        self.connection.close()
