import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call

from execution_log import RunLog
from onec import OneC, OneCError
from state import Store
from test_orders import FIXTURE_DATE
from writeback import send_packet


PACKET = {
    "order_id": "ТЗ-T001 | 29.11.2026 0:27:02",
    "job_id": "job",
    "version": 1,
    "calculation_id": "calc",
    "status": "Рассчитано",
}


class WritebackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(root / "state.sqlite")
        self.log = RunLog(root, FIXTURE_DATE, "b" * 32)
        self.addCleanup(self.log.__exit__)
        self.store.start_run(self.log.run_id, "manual")
        self.store.capture(self.log.run_id, PACKET["order_id"], "job", 1, "calc", "robot", {})
        self.client = Mock(spec=OneC)

    def test_persists_payload_before_write_and_confirms_known_history(self):
        def disconnected(packet):
            self.assertEqual(self.store.unfinished_jobs()[0]["writeback"], PACKET)
            raise OneCError("Подтверждение потеряно.")
        self.client.write_result.side_effect = disconnected
        self.client.history_has.return_value = True
        self.assertEqual(send_packet(self.store, self.client, self.log, PACKET), "ALREADY_EXISTS")
        self.client.write_result.assert_called_once_with(PACKET)
        self.assertFalse(Store(self.store.path).unfinished_jobs())

    def test_retries_once_when_history_is_empty(self):
        self.client.write_result.side_effect = ["ERROR", "SAVED"]
        self.client.history_has.return_value = False
        self.assertEqual(send_packet(self.store, self.client, self.log, PACKET), "SAVED")
        self.assertEqual(self.client.method_calls, [
            call.write_result(PACKET), call.history_has(PACKET), call.select_job("job"), call.write_result(PACKET),
        ])

    def test_leaves_pending_when_history_is_unavailable(self):
        self.client.write_result.return_value = "ERROR"
        self.client.history_has.side_effect = OneCError("Регистр недоступен.")
        self.assertEqual(send_packet(self.store, self.client, self.log, PACKET), "HISTORY_UNAVAILABLE")
        pending, = Store(self.store.path).unfinished_jobs()
        self.assertEqual(pending["writeback"], PACKET)

    def test_handles_stale_and_cancelled_as_historical_results(self):
        for code in ("STALE_VERSION", "ORDER_CANCELLED"):
            self.client.history_has.return_value = False
            self.client.write_result.return_value = code
            self.assertEqual(send_packet(self.store, self.client, self.log, PACKET, recovery=True), code)
