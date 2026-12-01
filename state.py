import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    activity_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    summary TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    calculation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    order_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    owner TEXT NOT NULL,
    status TEXT NOT NULL,
    activity_at TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    normalized TEXT,
    fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS jobs_order_version ON jobs (order_id, version, calculation_id);
CREATE TABLE IF NOT EXISTS carrier_attempts (
    calculation_id TEXT NOT NULL REFERENCES jobs(calculation_id),
    carrier TEXT NOT NULL CHECK (carrier IN ('DL', 'PEK', 'BAIKAL')),
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT,
    error_code TEXT,
    raw_response TEXT,
    normalized_response TEXT,
    PRIMARY KEY (calculation_id, carrier, attempt)
);
CREATE TABLE IF NOT EXISTS writebacks (
    calculation_id TEXT PRIMARY KEY REFERENCES jobs(calculation_id),
    payload TEXT NOT NULL,
    code TEXT,
    activity_at TEXT NOT NULL,
    confirmed_at TEXT,
    report_path TEXT,
    report_error TEXT
);
CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    calculation_id TEXT REFERENCES jobs(calculation_id),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT,
    error_code TEXT
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=2;\nCOMMIT;")
            elif version == 1:
                connection.executescript("""
                    BEGIN IMMEDIATE;
                    ALTER TABLE writebacks ADD COLUMN report_path TEXT;
                    ALTER TABLE writebacks ADD COLUMN report_error TEXT;
                    PRAGMA user_version=2;
                    COMMIT;
                """)
            elif version != 2:
                raise ValueError("Неподдерживаемая версия схемы SQLite.")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection

    def start_run(self, run_id: str, trigger: str) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO runs (id, trigger, started_at, activity_at, status) VALUES (?, ?, ?, ?, 'running')",
                (run_id, trigger, now, now),
            )

    def finish_run(self, run_id: str, status: str, summary: dict) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute(
                "UPDATE runs SET status=?, summary=?, activity_at=?, ended_at=? WHERE id=? AND ended_at IS NULL",
                (status, encode(summary), now, now, run_id),
            )

    def interrupt_open_runs(self) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute(
                "UPDATE runs SET status='interrupted', activity_at=?, ended_at=? WHERE ended_at IS NULL",
                (now, now),
            )

    def last_run(self) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
        if row is None:
            return None
        result = dict(row)
        result["summary"] = json.loads(result["summary"]) if result["summary"] else None
        return result

    def has_scheduled_run(self, start: datetime, end: datetime) -> bool:
        day = start.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        next_day = end.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM runs WHERE trigger='scheduled' AND started_at>=? AND started_at<? LIMIT 1",
                (day, next_day),
            ).fetchone()
        return row is not None

    def list_jobs(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT j.calculation_id, j.job_id, j.order_id, j.version, j.status,
                          w.calculation_id IS NOT NULL AS has_result
                   FROM jobs AS j LEFT JOIN writebacks AS w USING (calculation_id)
                   ORDER BY j.activity_at DESC LIMIT 100""",
            ).fetchall()
        return [dict(row) for row in rows]

    def result(self, calculation_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT payload, code, confirmed_at, report_path, report_error FROM writebacks WHERE calculation_id=?",
                (calculation_id,),
            ).fetchone()
        return {**dict(row), "payload": json.loads(row["payload"])} if row else None

    def capture(
        self, run_id: str, order_id: str, job_id: str, version: int,
        calculation_id: str, owner: str, snapshot: dict,
    ) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO jobs (
                       calculation_id, run_id, order_id, job_id, version, owner, status, activity_at, snapshot
                   ) VALUES (?, ?, ?, ?, ?, ?, 'captured', ?, ?)""",
                (calculation_id, run_id, order_id, job_id, version, owner, now, encode(snapshot)),
            )
            db.execute("UPDATE runs SET activity_at=? WHERE id=?", (now, run_id))

    def normalize(self, calculation_id: str, snapshot: dict, fingerprint: str) -> None:
        with self._connect() as db:
            result = db.execute(
                """UPDATE jobs SET normalized=?, fingerprint=?, activity_at=?, status='validated'
                   WHERE calculation_id=? AND status='captured'""",
                (encode(snapshot), fingerprint, utc_now(), calculation_id),
            )
            if result.rowcount == 0:
                raise ValueError("Снимок уже проверен или задание не найдено.")

    def finish_job(self, calculation_id: str, status: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE jobs SET status=?, activity_at=? WHERE calculation_id=?",
                (status, utc_now(), calculation_id),
            )

    def touch_job(self, calculation_id: str) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute("UPDATE jobs SET activity_at=? WHERE calculation_id=?", (now, calculation_id))
            db.execute(
                "UPDATE runs SET activity_at=? WHERE id=(SELECT run_id FROM jobs WHERE calculation_id=?)",
                (now, calculation_id),
            )

    def unfinished_jobs(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT j.*, w.payload AS writeback FROM jobs AS j
                   LEFT JOIN writebacks AS w USING (calculation_id)
                   WHERE j.status IN ('captured', 'validated', 'pending_write')
                   ORDER BY j.activity_at, j.calculation_id""",
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for field in ("snapshot", "normalized", "writeback"):
                if item[field] is not None:
                    item[field] = json.loads(item[field])
            result.append(item)
        return result

    def begin_attempt(self, calculation_id: str, carrier: str, attempt: int) -> None:
        now = utc_now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO carrier_attempts (calculation_id, carrier, attempt, started_at) VALUES (?, ?, ?, ?)",
                (calculation_id, carrier, attempt, now),
            )
            db.execute("UPDATE jobs SET activity_at=? WHERE calculation_id=?", (now, calculation_id))

    def finish_attempt(
        self, calculation_id: str, carrier: str, attempt: int,
        status: str, error_code: str, raw: dict, normalized: dict,
    ) -> None:
        now = utc_now()
        with self._connect() as db:
            result = db.execute(
                """UPDATE carrier_attempts SET ended_at=?, status=?, error_code=?, raw_response=?, normalized_response=?
                   WHERE calculation_id=? AND carrier=? AND attempt=? AND ended_at IS NULL""",
                (now, status, error_code, encode(raw), encode(normalized), calculation_id, carrier, attempt),
            )
            if result.rowcount == 0:
                raise ValueError("Попытка не найдена или уже завершена.")
            db.execute("UPDATE jobs SET activity_at=? WHERE calculation_id=?", (now, calculation_id))

    def attempts(self, calculation_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM carrier_attempts WHERE calculation_id=? ORDER BY carrier, attempt",
                (calculation_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for field in ("raw_response", "normalized_response"):
                item[field] = json.loads(item[field]) if item[field] is not None else None
            result.append(item)
        return result

    def save_writeback(self, calculation_id: str, packet: dict) -> None:
        payload, now = encode(packet), utc_now()
        with self._connect() as db:
            inserted = db.execute(
                """INSERT INTO writebacks (calculation_id, payload, activity_at) VALUES (?, ?, ?)
                   ON CONFLICT (calculation_id) DO NOTHING""",
                (calculation_id, payload, now),
            )
            if inserted.rowcount:
                db.execute(
                    "UPDATE jobs SET status='pending_write', activity_at=? WHERE calculation_id=?", (now, calculation_id),
                )
            else:
                stored = db.execute(
                    "SELECT payload FROM writebacks WHERE calculation_id=?", (calculation_id,),
                ).fetchone()
                if stored["payload"] != payload:
                    raise ValueError("Пакет записи для этого расчёта уже сохранён с другим содержимым.")

    def record_writeback(self, calculation_id: str, code: str, *, confirmed: bool) -> None:
        now = utc_now()
        with self._connect() as db:
            changed = db.execute(
                """UPDATE writebacks SET code=?, activity_at=?, confirmed_at=?
                   WHERE calculation_id=? AND confirmed_at IS NULL""",
                (code, now, now if confirmed else None, calculation_id),
            )
            if confirmed and changed.rowcount:
                db.execute(
                    "UPDATE jobs SET status='written', activity_at=? WHERE calculation_id=?", (now, calculation_id),
                )

    def record_report(self, calculation_id: str, path: str | None, error: str | None) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE writebacks SET report_path=?, report_error=? WHERE calculation_id=? AND confirmed_at IS NOT NULL",
                (path, error, calculation_id),
            )

    def enqueue_notice(self, notice_id: str, run_id: str, calculation_id: str | None, payload: dict) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO notices (id, run_id, calculation_id, payload, created_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO NOTHING""",
                (notice_id, run_id, calculation_id, encode(payload), utc_now()),
            )

    def pending_notices(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM notices WHERE sent_at IS NULL ORDER BY created_at, id").fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def record_notice(self, notice_id: str, error_code: str | None = None, *, payload: dict | None = None) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE notices SET attempts=attempts+1, error_code=?, sent_at=?, payload=COALESCE(?, payload)
                   WHERE id=? AND sent_at IS NULL""",
                (error_code, utc_now() if error_code is None else None,
                 encode(payload) if payload is not None else None, notice_id),
            )
