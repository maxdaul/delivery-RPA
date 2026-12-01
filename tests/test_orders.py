import tempfile
import unittest
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from execution_log import RunLog
from onec import OneCError
from orders import run_orders
from settings import load_settings
from shipment import ShipmentError, validate_shipment
from state import Store


FIXTURE_DATE = date(2026, 10, 26)
T001 = {
    "job_id": "job",
    "calculation_id": "calculation",
    "version": 1,
    "order_number": "ТЗ-T001",
    "order_date": "29.11.2026 0:27:02",
    "owner": "РоботRPA",
    "cancelled": False,
    "origin_city": "Иркутск",
    "origin_region": "Иркутская область",
    "origin_place": "Терминал Иркутск",
    "origin_mode": "Терминал",
    "destination_city": "Красноярск",
    "destination_region": "Красноярский край",
    "destination_place": "Терминал Красноярск",
    "destination_mode": "Терминал",
    "mode": "Терминал — Терминал",
    "shipping_date": "26.10.2026",
    "cargo_kind": "Обычный сборный груз",
    "fragile": False,
    "special_conditions": "",
    "cargo_value": "10 000,00",
    "insurance": "Обязательное",
    "packaging": False,
    "pickup": False,
    "delivery": False,
    "loading": False,
    "return_documents": False,
    "no_deadline": False,
    "max_days": "7",
    "responsible": "Менеджер",
    "email": "logistics@test.invalid",
    "places": [{"kind": "Короб", "quantity": "2", "mass": "10,000", "length": "0,50", "width": "0.40", "height": "0.30"}],
    "stored_volume": "0,120",
}


class ShipmentTests(unittest.TestCase):
    def test_t001(self):
        shipment = validate_shipment(T001, today=FIXTURE_DATE)
        self.assertEqual((shipment.quantity, shipment.mass_kg, shipment.volume_m3), (2, 20, Decimal(".120")))
        self.assertEqual(shipment.max_days, 7)
        self.assertEqual(shipment.fingerprint(), validate_shipment(T001, today=FIXTURE_DATE).fingerprint())

    def test_different_places_and_cm_conversion(self):
        sample = deepcopy(T001)
        sample["places"].append({"kind": "Куб", "quantity": 1, "mass": 4,
                                 "length": 50, "width": 50, "height": 50, "length_unit": "см"})
        sample["stored_volume"] = "0,245"
        shipment = validate_shipment(sample, today=FIXTURE_DATE)
        self.assertEqual(shipment.places[1].length_m, Decimal(".50"))
        self.assertEqual((shipment.quantity, shipment.mass_kg, shipment.volume_m3), (3, 24, Decimal(".245")))

    def test_boundary_and_p03(self):
        boundary = {**T001, "stored_volume": "0,1212"}
        self.assertEqual(validate_shipment(boundary, today=FIXTURE_DATE).volume_m3, Decimal(".12"))
        sample = deepcopy(T001)
        sample["places"][0]["mass"] = "-1"
        sample["stored_volume"] = "0,121201"
        with self.assertRaises(ShipmentError) as caught:
            validate_shipment(sample, today=FIXTURE_DATE)
        self.assertTrue(any("масса брутто" in reason for reason in caught.exception.reasons))
        self.assertTrue(any("более чем на 1 %" in reason for reason in caught.exception.reasons))

    def test_requires_region_all_flags_and_current_date(self):
        sample = {**T001, "loading": None, "origin_region": "", "shipping_date": "25.10.2026"}
        with self.assertRaises(ShipmentError) as caught:
            validate_shipment(sample, today=FIXTURE_DATE)
        for word in ("Погрузка", "регион", "дата"):
            self.assertTrue(any(word in reason for reason in caught.exception.reasons))


class OrderWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = load_settings(Path(".env.example").resolve())
        self.store = Store(self.root / "state.sqlite")
        self.log = RunLog(self.root, datetime.now(self.settings.timezone).date(), "a" * 32)
        self.addCleanup(self.log.__exit__)
        self.store.start_run(self.log.run_id, "manual")

    def test_release_invalid_order_without_contacting_carriers(self):
        sample = deepcopy(T001)
        sample["shipping_date"] = datetime.now(self.settings.timezone).date().isoformat()
        sample["places"][0]["mass"] = "-10"
        sample["stored_volume"] = "0,140"
        with patch("orders.OneC") as factory:
            client = factory.return_value.__enter__.return_value
            client.owned_jobs.return_value = []
            client.claim.side_effect = [("BUSY", None), ("CANCELLED", None), ("OK", sample), ("NO_TASKS", None)]
            client.release.return_value = "RELEASED"
            summary = run_orders(self.settings, self.store, "", self.log, self.fail)
            self.assertEqual(summary["processed"], 1)
            self.assertEqual(summary["error"], 1)
            reason, = client.release.call_args.args
            self.assertIn("масса брутто", reason)
            self.assertIn("более чем на 1 %", reason)
            self.assertEqual(self.store.unfinished_jobs(), [])

    def test_recover_capture_before_sqlite_write(self):
        sample = {**T001, "shipping_date": datetime.now(self.settings.timezone).date().isoformat()}
        processed = []
        with patch("orders.OneC") as factory:
            client = factory.return_value.__enter__.return_value
            client.owned_jobs.return_value = [sample]
            client.snapshot.return_value = sample
            client.claim.return_value = ("NO_TASKS", None)
            summary = run_orders(self.settings, self.store, "", self.log, lambda *args: processed.append(args) or "complete")
        self.assertEqual(summary["complete"], 1)
        job, = self.store.unfinished_jobs()
        self.assertEqual(job["snapshot"], sample)
        self.assertEqual(job["status"], "validated")
        self.assertEqual(processed[0][2].fingerprint(), job["fingerprint"])

    def test_login_retries_once_then_queues_notice(self):
        with patch("orders.OneC", side_effect=OneCError("Нет доступа к 1С")) as factory, patch("orders.sleep") as delay:
            with self.assertRaises(OneCError):
                run_orders(self.settings, self.store, "", self.log, self.fail)
        self.assertEqual(factory.call_count, 2)
        delay.assert_called_once_with(30)
        self.assertEqual(len(self.store.pending_notices()), 1)
