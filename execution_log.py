import json
import logging
import re
from datetime import date, timedelta
from pathlib import Path

from state import utc_now


LOG_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})_[0-9a-f]{32}\.jsonl")


def prune_logs(directory: Path, today: date) -> None:
    cutoff = today - timedelta(days=90)
    for path in directory.iterdir():
        match = LOG_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            try:
                day = date.fromisoformat(match[1])
            except ValueError:
                continue
            if day <= cutoff:
                path.unlink(missing_ok=True)


class RunLog:
    def __init__(self, directory: Path, day: date, run_id: str):
        self.run_id = run_id
        self.path = directory / f"{day.isoformat()}_{run_id}.jsonl"
        if not LOG_NAME.fullmatch(self.path.name):
            raise ValueError("Некорректный идентификатор журнала запуска.")
        directory.mkdir(parents=True, exist_ok=True)
        prune_logs(directory, day)
        self._file = logging.FileHandler(self.path, mode="a", encoding="utf-8")
        self._logger = logging.Logger("rpa.execution")
        self._logger.addHandler(self._file)

    def __enter__(self) -> "RunLog":
        return self

    def __exit__(self, *error) -> None:
        self._logger.removeHandler(self._file)
        self._file.close()

    def event(
        self, step: str, outcome: str, code: str = "", *, elapsed: float,
        order_id: str = "", job_id: str = "", version: int | None = None,
        calculation_id: str = "", carrier: str = "", attempt: int | None = None,
    ) -> None:
        record = {
            "run_id": self.run_id,
            "time": utc_now(),
            "duration_seconds": round(elapsed, 3),
            "step": step,
            "outcome": outcome,
            "error_code": code,
            "order_id": order_id,
            "job_id": job_id,
            "version": version,
            "calculation_id": calculation_id,
            "carrier": carrier,
            "attempt": attempt,
        }
        self._logger.info(json.dumps(record, ensure_ascii=False))
