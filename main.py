import secrets
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4

from flask import Flask, abort, redirect, render_template, request, session, url_for
from werkzeug.serving import make_server

from execution_log import RunLog
from outputs import deliver_pending
from preflight import PreflightError, check_resources
from queue_guard import QueueBusy, queue_guard
from runtime import Coordinator, Scheduler, StartResult
from secret_store import SecretError, SecretStore
from settings import ConfigurationError, Settings, load_settings
from state import Store
from shipment import SERVICES
from tariffs import CARRIERS
from workflow import run_delivery


LOCAL_HOST = "127.0.0.1"
ENV_FILE = Path(__file__).resolve().with_name(".env")


def configured_coordinator(
    settings: Settings,
    store: Store,
    process_orders: Callable[[str, RunLog, Event, str | None], dict] | None = None,
) -> Coordinator:
    if process_orders is None:
        return Coordinator()

    def run(trigger: str, selected_job: str | None, stop: Event) -> None:
        run_id = uuid4().hex
        day = datetime.now(settings.timezone).date()
        started = monotonic()
        store.start_run(run_id, trigger)

        try:
            password = check_resources(settings, SecretStore.for_current_user())
        except (PreflightError, SecretError) as error:
            store.finish_run(run_id, "error", {"error_code": "PREFLIGHT", "message": str(error)})
            with RunLog(store.path.parent / "logs", day, run_id) as journal:
                journal.event("PREFLIGHT", "error", "PREFLIGHT", elapsed=monotonic() - started)
            raise error

        try:
            with RunLog(settings.result_root / "logs", day, run_id) as journal:
                journal.event("PREFLIGHT", "ok", elapsed=monotonic() - started)
                try:
                    summary = process_orders(password, journal, stop, selected_job)
                except Exception:
                    journal.event("RUN", "error", "RUN_ERROR", elapsed=monotonic() - started)
                    raise
                journal.event("RUN", "ok", elapsed=monotonic() - started)
                store.finish_run(run_id, "completed", summary)
        except Exception:
            store.finish_run(run_id, "error", {"error_code": "RUN_ERROR", "message": "Запуск завершился с ошибкой."})
            raise

    return Coordinator(process_selection=run)


def create_app(settings: Settings, coordinator: Coordinator, scheduler: Scheduler, store: Store | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        TRUSTED_HOSTS=[LOCAL_HOST, "localhost"],
        SESSION_COOKIE_SAMESITE="Strict",
    )

    def check_token() -> None:
        expected = session.get("csrf_token", "")
        supplied = request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
            abort(403)

    def operator_page(message: str = "", status: int = 200):
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return render_template(
            "operator.html",
            coordinator_status=coordinator.status,
            schedule_status=scheduler.status,
            schedule_time=settings.schedule_time.strftime("%H:%M"),
            timezone=settings.timezone.key,
            last_run=store.last_run() if store else None,
            jobs=store.list_jobs() if store else [],
            pending_notices=len(store.pending_notices()) if store else 0,
            missing=[name for name, value in (
                ("RPA_ONEC_CLIENT", settings.onec_client),
                ("RPA_ONEC_BASE", settings.onec_base),
                ("RPA_RESULT_ROOT", settings.result_root),
            ) if value is None],
            csrf_token=session["csrf_token"],
            message=message,
        ), status, {"Cache-Control": "no-store"}

    @app.get("/")
    def index():
        return operator_page()

    @app.get("/status")
    def status():
        return {
            "coordinator": coordinator.status,
            "schedule": scheduler.status,
            "last_run": store.last_run() if store else None,
        }, 200, {"Cache-Control": "no-store"}

    @app.post("/runs")
    def start_run():
        check_token()
        return start_response(coordinator.start())

    def start_response(result: StartResult):
        if result is StartResult.UNAVAILABLE:
            return operator_page(result.value, 503)
        if result is StartResult.BUSY:
            return operator_page(result.value, 409)
        return redirect(url_for("index"), code=303)

    @app.post("/runs/stop")
    def stop_run():
        check_token()
        coordinator.stop_after_current()
        return redirect(url_for("index"), code=303)

    @app.post("/jobs/<job_id>/repeat")
    def repeat_job(job_id: str):
        check_token()
        if store is None or not any(
            job["job_id"] == job_id and job["status"] in {"written", "needs_clarification"} for job in store.list_jobs()
        ):
            abort(404)
        return start_response(coordinator.start("repeat", selected_job=job_id))

    @app.post("/notices/retry")
    def retry_notices():
        check_token()
        if store is None:
            abort(404)
        sent = deliver_pending(settings, store)
        return operator_page(f"Отправлено уведомлений: {sent}.")

    @app.get("/results/<calculation_id>")
    def result(calculation_id: str):
        item = store.result(calculation_id) if store else None
        if item is None:
            abort(404)
        return render_template("result.html", item=item, carriers=CARRIERS, services=SERVICES), 200, {"Cache-Control": "no-store"}

    return app


def main() -> int:
    try:
        settings = load_settings(ENV_FILE)
    except ConfigurationError as error:
        print(error, file=sys.stderr)
        return 2

    try:
        with queue_guard(settings.onec_base), queue_guard(settings.sqlite_path, resource="SQLite"):
            serve(settings)
    except QueueBusy as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print("RPA_SQLITE_PATH: не удалось открыть локальное хранилище состояния.", file=sys.stderr)
        return 2
    return 0


def serve(settings: Settings) -> None:
    store = Store(settings.sqlite_path)
    store.interrupt_open_runs()
    coordinator = configured_coordinator(
        settings, store,
        lambda password, log, stop, selected_job: run_delivery(settings, store, password, log, stop, selected_job),
    )
    scheduler = Scheduler(coordinator, settings.schedule_time, settings.timezone, store)
    app = create_app(settings, coordinator, scheduler, store)
    server = make_server(LOCAL_HOST, settings.port, app, threaded=True)
    scheduler.start()
    try:
        print(f"Панель оператора доступна на http://{LOCAL_HOST}:{settings.port}", flush=True)
        server.serve_forever()
    finally:
        scheduler.close()
        coordinator.close()


if __name__ == "__main__":
    sys.exit(main())
