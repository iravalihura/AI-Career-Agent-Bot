from contextlib import contextmanager
import json
import sqlite3
from typing import Iterator


class FaultInjectionError(Exception):
    """Керована точка збою для перевірки сценаріїв відновлення."""


class TransientProcessingError(Exception):
    """Тимчасова помилка обробки (повторюється з обмеженням спроб)."""


class InvalidEventError(Exception):
    """Постійно невалідне повідомлення (іде одразу в чергу помилок)."""


class IdempotentEventStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    application_id TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    processed_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS application_audit_projections (
                    application_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    vacancy_id TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    last_event_id TEXT NOT NULL,
                    version INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS failed_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT,
                    raw_payload TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    failed_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
        except Exception:
            conn.rollback()
            conn.close()
            raise
        else:
            conn.commit()
            conn.close()

    def record_event_and_projection(
        self,
        event: dict,
        *,
        fail_before_commit: bool = False,
        stop_after_commit_before_ack: bool = False,
    ) -> str:
        """
        Повертає:
          - 'applied' — нова подія зафіксована;
          - 'duplicate' — повтор із тим самим event_id (бізнес-ефект не повторюється);
          - 'stale' — старіша версія події для того самого application_id.
        """
        event_id = event["event_id"]
        app_id = event["application_id"]
        data = event["data"]
        incoming_version = int(data.get("version", 1))

        with self._tx() as conn:
            existing = conn.execute(
                "SELECT 1 FROM processed_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                return "duplicate"

            current = conn.execute(
                "SELECT version FROM application_audit_projections WHERE application_id = ?",
                (app_id,),
            ).fetchone()
            if current is not None and int(current[0]) > incoming_version:
                conn.execute(
                    "INSERT INTO processed_events (event_id, application_id, occurred_at) VALUES (?, ?, ?)",
                    (event_id, app_id, event["occurred_at"]),
                )
                return "stale"

            if fail_before_commit:
                raise FaultInjectionError("Simulated crash BEFORE commit")

            conn.execute(
                "INSERT INTO processed_events (event_id, application_id, occurred_at) VALUES (?, ?, ?)",
                (event_id, app_id, event["occurred_at"]),
            )
            conn.execute(
                """
                INSERT INTO application_audit_projections (
                    application_id, candidate_id, vacancy_id, score, status, last_event_id, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(application_id) DO UPDATE SET
                    candidate_id = excluded.candidate_id,
                    vacancy_id = excluded.vacancy_id,
                    score = excluded.score,
                    status = excluded.status,
                    last_event_id = excluded.last_event_id,
                    version = excluded.version
                """,
                (
                    app_id,
                    data["candidate_id"],
                    data["vacancy_id"],
                    int(data["score"]),
                    data["status"],
                    event_id,
                    incoming_version,
                ),
            )

        # Транзакцію вже зафіксовано (COMMIT виконано).
        if stop_after_commit_before_ack:
            raise FaultInjectionError("Simulated crash AFTER commit, BEFORE ACK")

        return "applied"

    def save_failed_message(self, raw_payload: str, reason: str, event_id: str | None = None) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO failed_messages (event_id, raw_payload, reason) VALUES (?, ?, ?)",
                (event_id, raw_payload, reason),
            )

    def count_processed_events(self, event_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM processed_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    def get_projection(self, application_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT application_id, candidate_id, vacancy_id, score, status, last_event_id, version
                FROM application_audit_projections WHERE application_id = ?
                """,
                (application_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "application_id": row[0],
                "candidate_id": row[1],
                "vacancy_id": row[2],
                "score": row[3],
                "status": row[4],
                "last_event_id": row[5],
                "version": row[6],
            }

    def list_failed_messages(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, event_id, raw_payload, reason FROM failed_messages ORDER BY id"
            ).fetchall()
            return [
                {"id": r[0], "event_id": r[1], "raw_payload": r[2], "reason": r[3]}
                for r in rows
            ]