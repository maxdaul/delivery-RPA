import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, async_playwright

from execution_log import RunLog
from settings import Settings
from shipment import Shipment
from state import Store, utc_now
from tariffs import CARRIERS, Quote, Reply


@dataclass(frozen=True)
class CarrierRequest:
    job_id: str
    version: int
    calculation_id: str
    shipment: Shipment

    def reply(self, carrier: str, state: Reply, reason: str = "", **kwargs) -> Quote:
        return Quote(carrier, self.job_id, self.version, self.calculation_id, state, reason, **kwargs)


class NeedManager(RuntimeError):
    def __init__(self, message: str, raw: dict | None = None):
        super().__init__(message)
        self.raw = raw or {}


class ChangedForm(RuntimeError):
    pass


class NetworkError(RuntimeError):
    pass


Adapter = Callable[..., Awaitable[tuple[Quote, dict]]]
RETRYABLE = {"NETWORK", "TIMEOUT"}


def public_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


async def open_calculator(page, url: str, hosts: set[str]):
    try:
        response = await page.goto(url, wait_until="domcontentloaded")
    except BrowserTimeout as error:
        raise asyncio.TimeoutError from error
    except BrowserError as error:
        if "net::ERR_" in str(error):
            raise NetworkError from None
        raise ChangedForm from None
    target = urlsplit(page.url)
    if target.scheme != "https" or target.hostname not in hosts:
        raise NeedManager("Калькулятор перенаправил на другой сайт.")
    if response is None:
        raise NetworkError
    if response.status in {401, 403, 429}:
        raise NeedManager(f"Доступ к форме требует участия менеджера (HTTP {response.status}).")
    if response.status >= 500:
        raise NetworkError
    if response.status >= 400:
        raise ChangedForm
    return response


async def require_human(page) -> None:
    restriction = page.get_by_text(
        re.compile(r"Доступ к ресурсу ограничен|Подтвердите, что вы человек|Я не робот", re.I),
    )
    security_frame = page.locator(
        'iframe[src*="blocked.botfaqtor.ru"]:visible, iframe[title*="captcha" i]:visible',
    )
    if await restriction.count() or await security_frame.count():
        raise NeedManager("Калькулятор запросил интерактивное подтверждение доступа.")


class CarrierRunner:
    def __init__(self, settings: Settings, store: Store, adapters: dict[str, Adapter]):
        if set(adapters) != set(CARRIERS):
            raise ValueError("Нужны обработчики DL, PEK и BAIKAL.")
        self.settings = settings
        self.store = store
        self.adapters = adapters

    async def preflight(self) -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True, timeout=10000)
            await browser.close()

    async def calculate(self, request: CarrierRequest, log: RunLog) -> list[Quote]:
        previous = self.store.attempts(request.calculation_id)
        urls = {"DL": self.settings.dl_url, "PEK": self.settings.pek_url, "BAIKAL": self.settings.baikal_url}
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True, timeout=10000)
            tasks = {
                carrier: asyncio.create_task(self._carrier(
                    browser, carrier, urls[carrier], request, log,
                    [attempt for attempt in previous if attempt["carrier"] == carrier],
                ))
                for carrier in CARRIERS
            }
            pulse = asyncio.create_task(self._heartbeat(request.calculation_id))
            try:
                _, pending = await asyncio.wait(tasks.values(), timeout=self.settings.carrier_group_timeout_seconds)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*tasks.values(), return_exceptions=True)
                replies = []
                for carrier, task in tasks.items():
                    if task.cancelled():
                        stored = [attempt for attempt in self.store.attempts(request.calculation_id)
                                  if attempt["carrier"] == carrier and attempt["normalized_response"]]
                        if stored and stored[-1]["error_code"] not in RETRYABLE:
                            replies.append(Quote.from_record(stored[-1]["normalized_response"]))
                        else:
                            replies.append(request.reply(carrier, Reply.TIMEOUT, "Истёк общий срок ожидания."))
                    elif task.exception():
                        raise task.exception()
                    else:
                        replies.append(task.result())
                return replies
            finally:
                pulse.cancel()
                with suppress(asyncio.CancelledError):
                    await pulse
                await browser.close()

    async def _heartbeat(self, calculation_id: str) -> None:
        while True:
            await asyncio.sleep(30)
            self.store.touch_job(calculation_id)

    async def _carrier(self, browser, carrier, url, request, log, previous) -> Quote:
        last = previous[-1] if previous else None
        next_attempt = 1 if last is None else last["attempt"] + 1
        if last and last["normalized_response"] and (last["error_code"] not in RETRYABLE or next_attempt > 2):
            return Quote.from_record(last["normalized_response"])
        if next_attempt > 2:
            return request.reply(carrier, Reply.ERROR, "Обе попытки уже были начаты перед прерыванием.")
        for attempt in range(next_attempt, 3):
            quote, code = await self._attempt(browser, carrier, url, request, log, attempt)
            if code not in RETRYABLE or attempt == 2:
                return quote
            await asyncio.sleep(self.settings.carrier_retry_delay_seconds)

    async def _attempt(self, browser, carrier, url, request, log, attempt) -> tuple[Quote, str]:
        started = monotonic()
        self.store.begin_attempt(request.calculation_id, carrier, attempt)
        fields = {"calculation_id": request.calculation_id, "job_id": request.job_id,
                  "version": request.version, "attempt": attempt, "carrier": carrier}
        log.event("CARRIER", "started", elapsed=0, **fields)
        context = None

        async def collect():
            nonlocal context
            context = await browser.new_context(locale="ru-RU", accept_downloads=False)
            page = await context.new_page()
            page.set_default_timeout(12000)
            if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", key) for key in (request.job_id, request.calculation_id)):
                raise ChangedForm
            evidence = (self.settings.result_root / request.job_id / f"v{request.version}" / request.calculation_id
                        / f"{carrier}-{attempt}.png")
            return await self.adapters[carrier](page, url, request, evidence)

        try:
            return await self._collect_attempt(collect, request, carrier, url, attempt, started, fields, log)
        finally:
            if context is not None:
                with suppress(BrowserError, asyncio.TimeoutError):
                    await asyncio.wait_for(context.close(), timeout=5)

    async def _collect_attempt(self, collect, request, carrier, url, attempt, started, fields, log):
        error_code, raw = "", {}
        cancel = False
        try:
            quote, raw = await asyncio.wait_for(collect(), timeout=self.settings.carrier_timeout_seconds)
            if (quote.carrier, quote.job_id, quote.version, quote.calculation_id) != (
                carrier, request.job_id, request.version, request.calculation_id,
            ):
                raise ChangedForm
        except NeedManager as error:
            error_code = "MANAGER"
            raw = error.raw
            quote = request.reply(carrier, Reply.MANAGER, str(error))
        except (asyncio.TimeoutError, BrowserTimeout):
            error_code = "TIMEOUT"
            quote = request.reply(carrier, Reply.TIMEOUT, "Не получен новый расчёт за отведённое время.")
        except NetworkError:
            error_code = "NETWORK"
            quote = request.reply(carrier, Reply.ERROR, "Не удалось подключиться к калькулятору.")
        except asyncio.CancelledError:
            cancel = True
            error_code = "GROUP_TIMEOUT"
            quote = request.reply(carrier, Reply.TIMEOUT, "Истёк общий срок ожидания.")
        except (ChangedForm, BrowserError, OSError):
            error_code = "FORM"
            quote = request.reply(carrier, Reply.ERROR, "Поля или ответ калькулятора не распознаны.")
        quote = replace(quote, received_at=quote.received_at or utc_now(), url=public_url(quote.url or url))
        self.store.finish_attempt(request.calculation_id, carrier, attempt, quote.state.value, error_code, raw, quote.record())
        log.event("CARRIER", quote.state.value, error_code, elapsed=monotonic() - started, **fields)
        if cancel:
            raise asyncio.CancelledError
        return quote, error_code
