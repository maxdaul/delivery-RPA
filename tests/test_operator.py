import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch

from execution_log import RunLog
from main import create_app
from orders import run_orders
from outputs import ReportError, deliver_pending
from runtime import Coordinator, Scheduler
from settings import load_settings
from shipment import validate_shipment
from state import Store
from tariffs import CARRIERS, Quote, Reply, compare_tariffs
from test_orders import FIXTURE_DATE, T001
from writeback import build_packet
from workflow import run_delivery


class OperatorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "state.sqlite")
        self.settings = load_settings(Path(".env.example").resolve())
        self.store.start_run("a" * 32, "manual")

    def replies(self, shipment, *, partial=False, calculation_id="calculation"):
        replies = [
            Quote(carrier, "job", 1, calculation_id, Reply.QUOTE, amount=Decimal(amount), currency="RUB",
                  days_from=days, days_unit="календарные дни", tax_confirmed=True, tax_note="Налог учтён",
                  shipment_fingerprint=shipment.fingerprint())
            for carrier, (amount, days) in zip(CARRIERS, (("1800", 5), ("1650", 6), ("1700", 4)))
        ]
        if partial:
            replies[1] = replace(replies[1], state=Reply.TIMEOUT, amount=None, days_from=None, reason="Тайм-аут ПЭК.")
        return replies

    def comparison(self, partial=False, calculation_id="calculation"):
        shipment = validate_shipment(T001, today=FIXTURE_DATE)
        return compare_tariffs(shipment, "job", 1, calculation_id,
                               self.replies(shipment, partial=partial, calculation_id=calculation_id))

    def test_result_page_serves_the_same_saved_packet_after_restart(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                calc = f"result-{partial}"
                result = self.comparison(partial, calc)
                packet = build_packet(dict(T001, calculation_id=calc), result)
                self.store.capture("a" * 32, packet["order_id"], packet["job_id"], packet["version"], calc,
                                   "РоботRPA", T001)
                self.store.save_writeback(calc, packet)
                self.store.record_writeback(calc, "SAVED", confirmed=True)
                coordinator = Coordinator()
                schedule = Scheduler(coordinator, self.settings.schedule_time, self.settings.timezone)
                app = create_app(self.settings, coordinator, schedule, Store(self.store.path))
                client = app.test_client()
                page = client.get(f"/results/{calc}")
                self.assertEqual(page.status_code, 200)
                body = page.get_data(as_text=True)
                for carrier in CARRIERS.values():
                    self.assertIn(carrier, body)
                self.assertIn("Частичный расчёт" if partial else "1650,00", body)
                self.assertIn("Тайм-аут ПЭК." if partial else "Запись в 1С подтверждена.", body)
                self.assertEqual(client.get(f"/results/{calc}").get_data(), page.get_data())

    def test_protected_operator_endpoints(self):
        coordinator = Coordinator()
        schedule = Scheduler(coordinator, self.settings.schedule_time, self.settings.timezone)
        client = create_app(self.settings, coordinator, schedule, self.store).test_client()
        page = client.get("/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        self.assertIn("Остановить после текущего заказа", page)
        self.assertEqual(client.post("/runs/stop").status_code, 403)
        self.assertEqual(client.post("/runs/stop", data={"csrf_token": token}).status_code, 303)
        self.assertEqual(client.post("/jobs/missing/repeat", data={"csrf_token": token}).status_code, 404)

    def test_schedule_remembers_a_recorded_slot_after_restart(self):
        self.store.start_run("scheduled", "scheduled")
        coordinator = Coordinator()
        scheduler = Scheduler(coordinator, self.settings.schedule_time, self.settings.timezone, Store(self.store.path))
        evening = datetime.combine(datetime.now(self.settings.timezone).date(), time(23, 59), self.settings.timezone)
        scheduler.check(evening)
        self.assertIn("зарегистрирован", scheduler.status)

    def test_repeat_addressed_to_the_saved_job(self):
        snapshot = dict(T001, calculation_id="calculation")
        self.store.capture("a" * 32, "ТЗ-T001", "job", 1, "calculation", "РоботRPA", snapshot)
        self.store.finish_job("calculation", "needs_clarification")
        seen = []
        done = Event()
        def run(trigger, selected, stop):
            seen.append((trigger, selected))
            done.set()
        coordinator = Coordinator(process_selection=run)
        self.addCleanup(coordinator.close)
        scheduler = Scheduler(coordinator, self.settings.schedule_time, self.settings.timezone)
        client = create_app(self.settings, coordinator, scheduler, self.store).test_client()
        body = client.get("/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', body).group(1)
        response = client.post("/jobs/job/repeat", data={"csrf_token": token})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(done.wait(2))
        self.assertEqual(seen, [("repeat", "job")])

    def test_stop_after_first_order_prevents_next_claim(self):
        stop = Event()
        sample = dict(T001, shipping_date=datetime.now(self.settings.timezone).date().isoformat())
        with patch("orders.OneC") as factory, RunLog(self.root, FIXTURE_DATE, "a" * 32) as log:
            client = factory.return_value.__enter__.return_value
            client.owned_jobs.return_value = []
            client.claim.return_value = ("OK", sample)
            def finish_order(*args):
                stop.set()
                return "complete"
            summary = run_orders(self.settings, self.store, "", log, finish_order, stop=stop.is_set)
            client.claim.assert_called_once()
            self.assertEqual(summary["complete"], 1)
            self.assertIn("Остановлен", summary["message"])

    def test_smtp_retries_only_the_refused_recipient(self):
        settings = replace(self.settings, smtp_host="smtp.test", smtp_from="robot@test.invalid",
                           smtp_recipients=("a@test.invalid", "b@test.invalid"))
        self.store.enqueue_notice("notice", "a" * 32, None, {"status": "Частичный расчёт"})
        with patch("outputs._send", side_effect=[{"b@test.invalid": (450, b"busy")}, {}]) as send:
            self.assertEqual(deliver_pending(settings, self.store), 0)
            self.assertEqual(deliver_pending(settings, self.store), 1)
            second = send.call_args.args[1]
            self.assertEqual(str(second["To"]), "b@test.invalid")
            self.assertEqual(second.get_content().strip(), "Частичный расчёт")
        self.assertFalse(self.store.pending_notices())

    def test_delivery_keeps_saved_result_when_excel_fails(self):
        sample = dict(T001, shipping_date=datetime.now(self.settings.timezone).date().isoformat())
        settings = replace(self.settings, result_root=self.root, smtp_host="")
        with (
            patch("orders.OneC") as factory,
            patch("workflow.CarrierRunner") as browser,
            patch("workflow.export_excel", side_effect=ReportError("Excel недоступен.")),
            RunLog(self.root, FIXTURE_DATE, "a" * 32) as log,
        ):
            client = factory.return_value.__enter__.return_value
            client.owned_jobs.return_value = []
            client.claim.side_effect = [("OK", sample), ("NO_TASKS", None)]
            client.write_result.return_value = "SAVED"
            browser.return_value.preflight = AsyncMock()
            browser.return_value.calculate = AsyncMock(side_effect=lambda request, _: self.replies(request.shipment))
            summary = run_delivery(settings, self.store, "", log, Event(), None)
            client.write_run_summary.assert_called_once()
        self.assertEqual(summary["complete"], 1)
        result = self.store.result("calculation")
        self.assertEqual(result["code"], "SAVED")
        self.assertEqual(result["payload"]["recommendation"], "ПЭК")
        self.assertIn("Сравнение доставки.xlsx", result["report_error"])
        self.assertTrue(any("Excel" in entry["payload"]["status"] for entry in self.store.pending_notices()))
