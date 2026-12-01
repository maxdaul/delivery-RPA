import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta
from enum import Enum
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

from preflight import PreflightError
from secret_store import SecretError
from state import Store


class StartResult(Enum):
    STARTED = "Запуск принят."
    BUSY = "Расчёт уже выполняется."
    UNAVAILABLE = "Адаптер 1С ещё не подключён."


class Coordinator:
    def __init__(
        self, process_orders: Callable[[str], None] | None = None, *,
        process_selection: Callable[[str, str | None, Event], None] | None = None,
    ):
        self._process_orders = process_orders
        self._process_selection = process_selection
        self._worker: Thread | None = None
        self._lock = Lock()
        self._failure = ""
        self._stop = Event()

    @property
    def status(self) -> str:
        with self._lock:
            if self._process_orders is None and self._process_selection is None:
                return StartResult.UNAVAILABLE.value
            if self._worker and self._stop.is_set():
                return "Остановка после текущего заказа запрошена."
            return "Выполняется расчёт." if self._worker else self._failure or "Готов к запуску."

    def start(self, trigger: str = "manual", *, selected_job: str | None = None) -> StartResult:
        with self._lock:
            if self._process_orders is None and self._process_selection is None:
                return StartResult.UNAVAILABLE
            if self._worker is not None:
                return StartResult.BUSY
            self._stop.clear()
            worker = Thread(target=self._run, args=(trigger, selected_job), name="rpa-worker")
            self._worker = worker
            try:
                worker.start()
            except RuntimeError:
                self._worker = None
                raise
            return StartResult.STARTED

    def stop_after_current(self) -> None:
        with self._lock:
            if self._worker is not None:
                self._stop.set()

    def close(self) -> None:
        self.stop_after_current()
        with self._lock:
            worker = self._worker
        if worker is not None:
            worker.join()

    def _run(self, trigger: str, selected_job: str | None) -> None:
        failure = ""
        try:
            if self._process_selection:
                self._process_selection(trigger, selected_job, self._stop)
            else:
                self._process_orders(trigger)
        except (PreflightError, SecretError) as error:
            failure = str(error)
            logging.warning("%s", failure)
        except Exception as error:
            failure = "Запуск завершился с ошибкой."
            logging.error("Сбой координатора (%s).", type(error).__name__)
        finally:
            with self._lock:
                self._failure = failure
                self._worker = None


class Scheduler:
    def __init__(self, coordinator: Coordinator, schedule_time: time, timezone: ZoneInfo, store: Store | None = None):
        self._coordinator = coordinator
        self._schedule_time = schedule_time
        self._timezone = timezone
        self._store = store
        self._started_at = datetime.now(timezone)
        self._last_slot = None
        self._status = "Ожидает времени запуска."
        self._stopped = Event()
        self._thread = Thread(target=self._run, name="rpa-scheduler", daemon=True)

    @property
    def status(self) -> str:
        return self._status

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stopped.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stopped.is_set():
            self.check(datetime.now(self._timezone))
            self._stopped.wait(5)

    def check(self, now: datetime) -> None:
        today = now.date()
        slot = datetime.combine(today, self._schedule_time, self._timezone)
        if now < slot or (self._last_slot is not None and today <= self._last_slot):
            return

        self._last_slot = today
        day_start = datetime.combine(today, time.min, self._timezone)
        if self._store and self._store.has_scheduled_run(day_start, day_start + timedelta(days=1)):
            self._status = f"{today:%d.%m.%Y}. Запуск по расписанию зарегистрирован."
            return
        if self._started_at > slot or now - slot >= timedelta(minutes=1):
            self._status = f"{today:%d.%m.%Y}. Запуск по расписанию пропущен."
            return

        result = self._coordinator.start("scheduled")
        self._status = f"{today:%d.%m.%Y}. {result.value}"
