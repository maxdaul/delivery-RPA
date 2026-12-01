from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from time import monotonic, sleep

from execution_log import RunLog
from onec import OneC, OneCError
from settings import Settings
from shipment import Shipment, ShipmentError, validate_shipment
from state import Store


def order_key(snapshot: dict) -> str:
    return f"{snapshot['order_number']} | {snapshot['order_date']}"


def calculation_key(snapshot: dict) -> dict:
    return {
        "order_id": order_key(snapshot),
        "job_id": snapshot["job_id"],
        "version": snapshot["version"],
        "calculation_id": snapshot["calculation_id"],
    }


def validate_order(
    store: Store, client: OneC, log: RunLog, snapshot: dict, settings: Settings,
    previous: dict | None = None,
) -> Shipment | None:
    started = monotonic()
    key = calculation_key(snapshot)
    if previous is None:
        store.capture(log.run_id, key["order_id"], key["job_id"], key["version"], key["calculation_id"],
                      snapshot["owner"], snapshot)
    elif previous["version"] != snapshot["version"] or previous["job_id"] != snapshot["job_id"]:
        raise OneCError("Сохранённый ключ захвата расходится с текущей строкой 1С.")

    if snapshot["cancelled"]:
        store.finish_job(key["calculation_id"], "cancelled")
        log.event("VALIDATION", "skipped", "CANCELLED", elapsed=monotonic() - started, **key)
        return None

    try:
        shipment = validate_shipment(
            snapshot, today=datetime.now(settings.timezone).date(),
            fallback_email=next(iter(settings.smtp_recipients), ""),
        )
    except ShipmentError as error:
        code = client.release(str(error))
        log.event("VALIDATION", "rejected", code, elapsed=monotonic() - started, **key)
        if code != "RELEASED":
            raise OneCError("1С не подтвердила снятие захвата после проверки параметров.")
        store.finish_job(key["calculation_id"], "needs_clarification")
        return None
    fingerprint = shipment.fingerprint()
    if previous and previous["fingerprint"] and previous["fingerprint"] != fingerprint:
        raise OneCError("Снимок заказа не совпадает с ранее проверенными параметрами.")
    if previous is None or previous["status"] == "captured":
        store.normalize(key["calculation_id"], shipment.record(), fingerprint)
    log.event("VALIDATION", "ok", elapsed=monotonic() - started, **key)
    return shipment


def run_orders(
    settings: Settings, store: Store, password: str, log: RunLog,
    process_order: Callable[[OneC, dict, Shipment, RunLog], str],
    *, recover: Callable[[OneC, dict], bool] | None = None,
    finish: Callable[[OneC, dict], None] | None = None,
    stop: Callable[[], bool] = lambda: False,
    selected_job: str | None = None,
) -> dict:
    with ExitStack() as stack:
        for attempt in (1, 2):
            started = monotonic()
            try:
                client = stack.enter_context(OneC(settings, password))
                log.event("ONEC_LOGIN", "ok", elapsed=monotonic() - started, attempt=attempt)
                break
            except OneCError:
                log.event("ONEC_LOGIN", "error", "LOGIN_FAILED", elapsed=monotonic() - started, attempt=attempt)
                if attempt == 2:
                    store.enqueue_notice(f"{log.run_id}-login", log.run_id, None, {"status": "Ошибка входа в 1С"})
                    raise
                sleep(settings.onec_retry_delay_seconds)

        counts = {"processed": 0, "complete": 0, "partial": 0, "error": 0}

        def conclude(message: str) -> dict:
            counts["message"] = message
            if finish:
                finish(client, counts)
            return counts

        unfinished = {job["calculation_id"]: job for job in store.unfinished_jobs()}
        for job in unfinished.values():
            if job["status"] == "pending_write" and recover is not None:
                if not recover(client, job["writeback"]):
                    counts["error"] += 1
                    return conclude("Ожидается подтверждение сохранённого пакета в 1С.")
        if selected_job and not client.request_retry(selected_job):
            return conclude("Выбранное задание поставлено в очередь 1С. Перед ним есть другие задания.")

        owned = client.owned_jobs()
        for row in owned:
            if stop():
                break
            if selected_job and row["job_id"] != selected_job:
                continue
            if row.get("owner") != settings.onec_user:
                continue
            client.select_job(row["job_id"])
            snapshot = client.snapshot()
            if snapshot["job_id"] != row["job_id"] or snapshot["owner"] != settings.onec_user:
                raise OneCError("После выбора строки 1С не подтвердила исходный захват.")
            previous = unfinished.get(snapshot["calculation_id"])
            if previous and previous["status"] == "pending_write":
                continue
            if not _process_snapshot(settings, store, client, log, process_order, counts, snapshot, previous):
                return conclude("Результат сохранён в SQLite и ожидает записи в 1С.")
            if selected_job:
                break

        skipped = 0
        while not stop() and not (selected_job and counts["processed"]):
            started = monotonic()
            code, snapshot = client.claim()
            if code == "NO_TASKS":
                log.event("CLAIM", "empty", code, elapsed=monotonic() - started)
                break
            if code in {"BUSY", "CANCELLED"}:
                log.event("CLAIM", "skipped", code, elapsed=monotonic() - started)
                skipped += 1
                if skipped >= 80:
                    raise OneCError("Очередь 1С многократно вернула занятые или отменённые задания.")
                continue
            if code != "OK" or snapshot is None or snapshot.get("owner") != settings.onec_user:
                log.event("CLAIM", "error", "CLAIM_ERROR", elapsed=monotonic() - started)
                raise OneCError("Не удалось подтвердить захват задания в 1С.")
            skipped = 0
            log.event("CLAIM", "ok", elapsed=monotonic() - started, **calculation_key(snapshot))
            if selected_job and snapshot["job_id"] != selected_job:
                key = calculation_key(snapshot)
                store.capture(log.run_id, key["order_id"], key["job_id"], key["version"], key["calculation_id"],
                              snapshot["owner"], snapshot)
                counts["error"] += 1
                return conclude("Очередь изменилась во время выбора задания.")
            if not _process_snapshot(settings, store, client, log, process_order, counts, snapshot):
                return conclude("Результат сохранён в SQLite и ожидает записи в 1С.")

        if stop():
            return conclude("Остановлен после текущего заказа.")
        return conclude("Обработаны задания." if counts["processed"] else "Нет заданий.")


def _process_snapshot(settings, store, client, log, process_order, counts, snapshot, previous=None):
    shipment = validate_order(store, client, log, snapshot, settings, previous)
    counts["processed"] += 1
    if shipment is None:
        counts["error"] += 1
    else:
        outcome = process_order(client, snapshot, shipment, log)
        if outcome == "pending":
            counts["error"] += 1
            return False
        if outcome in {"complete", "partial", "error"}:
            counts[outcome] += 1
    return True
