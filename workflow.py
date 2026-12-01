import asyncio
from datetime import datetime
from threading import Event
from time import monotonic

from playwright.async_api import Error as BrowserError

from calculator_forms import ADAPTERS
from carriers import CarrierRequest, CarrierRunner
from execution_log import RunLog
from orders import calculation_key, run_orders
from outputs import ReportError, deliver_pending, export_excel
from preflight import PreflightError
from settings import Settings
from state import Store
from tariffs import compare_tariffs
from writeback import CONFIRMED, build_packet, send_packet


def run_delivery(
    settings: Settings, store: Store, password: str, log: RunLog, stop: Event, selected_job: str | None,
) -> dict:
    runner = CarrierRunner(settings, store, ADAPTERS)
    started = datetime.now(settings.timezone)
    start_clock = monotonic()
    if stop.is_set():
        return {"message": "Остановлен до захвата заказа."}
    try:
        asyncio.run(runner.preflight())
    except (OSError, BrowserError):
        raise PreflightError("Проверьте доступность Google Chrome перед запуском.") from None

    def notify(packet: dict, status: str, suffix: str) -> None:
        calculation_id = packet["calculation_id"]
        store.enqueue_notice(
            f"{calculation_id}-{suffix}", log.run_id, calculation_id,
            {"order_id": packet["order_number"], "status": status,
             "result_link": f"http://127.0.0.1:{settings.port}/results/{calculation_id}"},
        )

    def write_and_export(client, packet: dict, *, recovery: bool = False) -> str:
        code = send_packet(store, client, log, packet, recovery=recovery)
        if code not in CONFIRMED:
            notify(packet, "Результат ожидает записи в 1С.", "write-error")
            return "pending"
        if code in {"ORDER_CANCELLED", "STALE_VERSION"}:
            notify(packet, "Результат сохранён в истории прежней версии.", "historical")
            return "error"
        report_started = monotonic()
        try:
            path = export_excel(settings.result_root, packet)
            store.record_report(packet["calculation_id"], str(path), None)
        except (OSError, ReportError):
            store.record_report(packet["calculation_id"], None, "Файл «Сравнение доставки.xlsx» недоступен.")
            log.event("EXCEL", "error", "EXCEL_FAILED", elapsed=monotonic() - report_started,
                      calculation_id=packet["calculation_id"], job_id=packet["job_id"], version=packet["version"])
            notify(packet, "Результат сохранён в 1С. Сравнение в Excel недоступно.", "excel-error")
        if packet["status"] == "Частичный расчёт":
            notify(packet, packet["status"], "partial")
            return "partial"
        return "complete"

    def process(client, snapshot, shipment, journal):
        request = CarrierRequest(snapshot["job_id"], snapshot["version"], snapshot["calculation_id"], shipment)
        replies = asyncio.run(runner.calculate(request, journal))
        result = compare_tariffs(shipment, request.job_id, request.version, request.calculation_id, replies)
        return write_and_export(client, build_packet(snapshot, result))

    def finish(client, summary):
        ended = datetime.now(settings.timezone)
        try:
            client.write_run_summary(log.run_id, started, ended, summary, log.path)
        except Exception:
            log.event("ONEC_SUMMARY", "error", "SUMMARY_FAILED", elapsed=monotonic() - start_clock)
            summary["message"] += " Сводка в 1С не подтверждена."

    try:
        summary = run_orders(
            settings, store, password, log, process,
            recover=lambda client, packet: write_and_export(client, packet, recovery=True) != "pending",
            finish=finish, stop=stop.is_set, selected_job=selected_job,
        )
        store.enqueue_notice(
            f"{log.run_id}-run", log.run_id, None,
            {"run_id": log.run_id, "status": summary["message"],
             "counts": f'Обработано {summary["processed"]}, полных {summary["complete"]}, '
                       f'частичных {summary["partial"]}, ошибок {summary["error"]}.',
             "result_link": f"http://127.0.0.1:{settings.port}/"},
        )
        return summary
    finally:
        deliver_pending(settings, store)
