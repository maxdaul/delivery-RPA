import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from carriers import CarrierRequest, CarrierRunner, NetworkError
from execution_log import RunLog
from settings import load_settings
from shipment import validate_shipment
from state import Store
from tariffs import CARRIERS, Reply
from test_orders import FIXTURE_DATE, T001


class ParallelCarrierTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_contexts_and_new_context_for_retry(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            settings = replace(load_settings(Path(".env.example").resolve()), result_root=root,
                               carrier_timeout_seconds=8, carrier_retry_delay_seconds=.01,
                               carrier_group_timeout_seconds=20)
            store = Store(root / "state.sqlite")
            run_id = "a" * 32
            store.start_run(run_id, "manual")
            store.capture(run_id, "order", "job", 1, "calc", "robot", {})
            request = CarrierRequest("job", 1, "calc", validate_shipment(T001, today=FIXTURE_DATE))
            seen = set()
            ready = asyncio.Event()
            attempts = {carrier: 0 for carrier in CARRIERS}

            def adapter(carrier):
                async def run(page, url, envelope, evidence):
                    attempts[carrier] += 1
                    self.assertEqual(await page.context.cookies(), [])
                    await page.context.add_cookies(
                        [{"name": "isolation", "value": carrier, "url": "https://example.test"}],
                    )
                    seen.add(carrier)
                    if seen == set(CARRIERS):
                        ready.set()
                    await ready.wait()
                    self.assertEqual([cookie["value"] for cookie in await page.context.cookies()], [carrier])
                    if carrier == "PEK" and attempts[carrier] == 1:
                        raise NetworkError
                    if carrier == "PEK":
                        return envelope.reply(carrier, Reply.MANAGER, "Требуется подтверждение."), {}
                    await page.set_content("<main>Контрольная область расчёта</main>")
                    evidence.parent.mkdir(parents=True, exist_ok=True)
                    await page.locator("main").screenshot(path=evidence)
                    return envelope.reply(carrier, Reply.REFUSAL, "Контрольный отказ.", evidence_path=str(evidence)), {}
                return run

            with RunLog(root, FIXTURE_DATE, run_id) as log:
                runner = CarrierRunner(settings, store, {carrier: adapter(carrier) for carrier in CARRIERS})
                replies = await runner.calculate(request, log)
                self.assertEqual(attempts, {"DL": 1, "PEK": 2, "BAIKAL": 1})
                second = await runner.calculate(request, log)
            self.assertEqual(replies, second)
            self.assertEqual([row.state for row in replies], [Reply.REFUSAL, Reply.MANAGER, Reply.REFUSAL])
            self.assertTrue(Path(replies[0].evidence_path).is_file())
            self.assertEqual(len(store.attempts("calc")), 4)
            first = [row for row in store.attempts("calc") if row["attempt"] == 1]
            self.assertLessEqual(max(row["started_at"] for row in first), min(row["ended_at"] for row in first))
