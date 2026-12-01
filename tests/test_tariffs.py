import unittest
from dataclasses import replace
from decimal import Decimal

from shipment import validate_shipment
from tariffs import CARRIERS, PricePart, Quote, Reply, compare_tariffs
from test_orders import FIXTURE_DATE, T001


class TariffTests(unittest.TestCase):
    def setUp(self):
        self.shipment = validate_shipment(T001, today=FIXTURE_DATE)

    def quotes(self, values=(("1800", 5), ("1650", 6), ("1700", 4))):
        return [
            Quote(carrier, "job", 1, "calc", Reply.QUOTE, amount=Decimal(amount), currency="RUB",
                  tax_note="Итог включает начисленные налоги", tax_confirmed=True, days_from=days,
                  days_unit="календарные дни", shipment_fingerprint=self.shipment.fingerprint())
            for carrier, (amount, days) in zip(CARRIERS, values)
        ]

    def compare(self, replies):
        return compare_tariffs(self.shipment, "job", 1, "calc", replies)

    def test_t001_minimum_kopecks(self):
        report = self.compare(self.quotes())
        self.assertEqual(report.status, "Рассчитано")
        self.assertEqual((report.best.carrier, report.best.amount, report.best.calendar_days()), ("PEK", Decimal("1650.00"), 6))

    def test_t002_deadline(self):
        self.shipment = replace(self.shipment, max_days=4)
        report = self.compare(self.quotes())
        self.assertEqual(report.best.carrier, "BAIKAL")
        self.assertTrue(all("превышает" in row.reason for row in report.rows[:2]))

    def test_t003_timeout_and_reason(self):
        replies = self.quotes()
        replies[1] = replace(replies[1], state=Reply.TIMEOUT, reason="Истёк срок ответа.")
        report = self.compare(replies)
        self.assertEqual(report.status, "Частичный расчёт")
        self.assertEqual(report.best.carrier, "BAIKAL")
        self.assertIn("Минимум среди полученных предложений", report.explanation)
        self.assertIn("ПЭК", report.incomplete_reason)

    def test_tie_uses_known_shorter_term_then_carrier_order(self):
        self.shipment = replace(self.shipment, max_days=None)
        self.assertEqual(self.compare(self.quotes((("1650", None), ("1650", 5), ("1650", 5)))).best.carrier, "PEK")
        self.assertEqual(self.compare(self.quotes((("1650", 5), ("1650", 5), ("1650", 5)))).best.carrier, "DL")

    def test_all_known_but_ineligible(self):
        replies = self.quotes()
        replies[0] = replace(replies[0], state=Reply.REFUSAL, reason="Маршрут недоступен.")
        replies[1] = replace(replies[1], amount=Decimal("0"))
        replies[2] = replace(replies[2], unknown_fee=True)
        report = self.compare(replies)
        self.assertEqual(report.status, "Нет подходящих вариантов")
        self.assertIsNone(report.best)
        self.assertIn("доплаты", report.rows[2].reason)

    def test_rejects_stale_terms_and_unverified_calendar_time(self):
        replies = self.quotes()
        replies[0] = replace(replies[0], version=2)
        replies[1] = replace(replies[1], shipment_fingerprint="other terms")
        replies[2] = replace(replies[2], days_unit="рабочие дни")
        report = self.compare(replies)
        self.assertEqual(report.status, "Частичный расчёт")
        self.assertEqual([row.state for row in report.rows], [Reply.ERROR, Reply.INCOMPARABLE, Reply.INCOMPARABLE])
        self.assertIsNone(report.best)

    def test_range_uses_upper_bound_and_tax_is_required(self):
        replies = self.quotes()
        replies[0] = replace(replies[0], amount=Decimal("1200"), days_to=8)
        replies[1] = replace(replies[1], tax_confirmed=False)
        self.assertEqual(self.compare(replies).best.carrier, "BAIKAL")

    def test_parts_are_not_counted_twice(self):
        replies = self.quotes()
        parts = (PricePart("перевозка", Decimal("1250"), ("rate",)), PricePart("страхование", Decimal("200"), ("insurance",)))
        replies[0] = replace(replies[0], amount=None, parts=parts, parts_complete=True)
        report = self.compare(replies)
        self.assertEqual(report.best.amount, Decimal("1450.00"))
        self.assertEqual(Quote.from_record(report.best.record()), report.best)
        replies[0] = replace(replies[0], parts=parts + (parts[0],))
        self.assertEqual(self.compare(replies).best.carrier, "PEK")
