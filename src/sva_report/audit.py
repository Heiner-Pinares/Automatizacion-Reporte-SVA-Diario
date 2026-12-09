from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sqlite3

from .errors import DuplicateOperationError, AutomationError


@contextmanager
def operation_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "operacion.lock"
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise AutomationError("ALCANCE_BLOQUEADO: hay otra ejecucion o un bloqueo residual") from exc
    try:
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        os.close(descriptor)
        yield
    finally:
        path.unlink(missing_ok=True)


class AuditStore:
    def __init__(self, output_dir: Path):
        output_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(output_dir / "auditoria.sqlite")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs(
                run_id TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS runs_window ON runs(period_start, period_end, created_at);
            CREATE TABLE IF NOT EXISTS events(
                run_id TEXT,
                at TEXT NOT NULL,
                stage TEXT NOT NULL,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS mail_operations(
                idempotency_key TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                status TEXT NOT NULL,
                message_id TEXT,
                updated_at TEXT NOT NULL,
                detail TEXT
            );
            """
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def register_run(self, run_id: str, path: Path, period_start: str, period_end: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            "INSERT INTO runs VALUES(?,?,?,?,?,?)",
            (run_id, str(path), period_start, period_end, "STARTED", now),
        )
        self.db.commit()

    def event(self, run_id: str, stage: str, detail: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("UPDATE runs SET state=? WHERE run_id=?", (stage, run_id))
            self.db.execute(
                "INSERT INTO events VALUES(?,?,?,?)",
                (run_id, now, stage, json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
            )

    def run(self, run_id: str) -> tuple[Path, str]:
        row = self.db.execute("SELECT path,state FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise AutomationError("CORRIDA_NO_ENCONTRADA")
        return Path(row[0]), row[1]

    def latest_complete(self, period_start: str, period_end: str) -> str | None:
        row = self.db.execute(
            """
            SELECT run_id FROM runs
             WHERE period_start=? AND period_end=?
               AND state IN ('COMPLETE','NO_DATA','ACCEPTED_BY_RELAY','MAIL_FAILED','MAIL_UNCERTAIN')
             ORDER BY created_at DESC LIMIT 1
            """,
            (period_start, period_end),
        ).fetchone()
        return row[0] if row else None

    def reserve_mail(
        self,
        idempotency_key: str,
        run_id: str,
        message_id: str,
        allow_retry_failed: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self.db:
                current = self.db.execute(
                    "SELECT status FROM mail_operations WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if current:
                    if current[0] != "failed" or not allow_retry_failed:
                        raise DuplicateOperationError(
                            f"CORREO_NO_REENVIADO: estado previo {current[0]}"
                        )
                    self.db.execute(
                        "UPDATE mail_operations SET run_id=?,status='processing',message_id=?,updated_at=?,detail=NULL WHERE idempotency_key=?",
                        (run_id, message_id, now, idempotency_key),
                    )
                else:
                    self.db.execute(
                        "INSERT INTO mail_operations VALUES(?,?,?,?,?,?)",
                        (idempotency_key, run_id, "processing", message_id, now, None),
                    )
        except sqlite3.IntegrityError as exc:
            raise DuplicateOperationError("CORREO_NO_REENVIADO: operacion duplicada") from exc

    def update_mail(self, idempotency_key: str, status: str, detail: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute(
                "UPDATE mail_operations SET status=?,updated_at=?,detail=? WHERE idempotency_key=?",
                (status, now, json.dumps(detail or {}, ensure_ascii=False), idempotency_key),
            )

