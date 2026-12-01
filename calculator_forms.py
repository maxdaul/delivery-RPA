import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import TimeoutError as BrowserTimeout

from carriers import CarrierRequest, ChangedForm, NeedManager, open_calculator, require_human
from shipment import Endpoint, decimal_number
from tariffs import PricePart, Reply


MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)


async def delovye_linii(page, url: str, request: CarrierRequest, evidence: Path):
    await open_calculator(page, url, {"www.dellin.ru", "dellin.ru"})
    await require_human(page)
    if not await page.get_by_text("Габариты (Длина × Ширина × Высота)", exact=True).count():
        raise ChangedForm
    raise NeedManager("Требуется подтверждение полей маршрута и итогового тарифа Деловых Линий.")


async def pek(page, url: str, request: CarrierRequest, evidence: Path):
    await open_calculator(page, url, {"pecom.ru", "www.pecom.ru"})
    await require_human(page)
    candidates = [
        frame for frame in page.frames
        if await frame.get_by_text("Ориентировочная стоимость:", exact=True).count()
    ]
    if len(candidates) != 1:
        raise ChangedForm
    frame = candidates[0]
    await require_human(frame)
    if not await frame.get_by_text("Параметры груза:", exact=True).count():
        raise ChangedForm
    raise NeedManager("Требуется подтвердить новый ненулевой итог, дату и комплект услуг в калькуляторе ПЭК.")


def _region(value: str) -> str:
    return re.sub(r"\bобл\.?\b", "область", value.casefold()).strip(" .")


async def _baikal_city(page, side: str, endpoint: Endpoint) -> str:
    field = page.locator(f'input[ng-model="request.{side}.cityname"]:visible')
    await field.fill(endpoint.city)
    options = page.locator("[role=option]:visible")
    await options.first.wait_for()
    match = re.compile(rf"^\s*{re.escape(endpoint.city)}(?:\s+[А-Яа-я.]+)?\s*\(([^,\)]+)", re.I)
    matches = []
    for index, text in enumerate(await options.all_text_contents()):
        parsed = match.search(text)
        if parsed and _region(parsed[1]) == _region(endpoint.region):
            matches.append(index)
    if len(matches) != 1:
        raise NeedManager("В Байкал Сервис не подтверждён единственный населённый пункт в нужном регионе.")
    await options.nth(matches[0]).click()
    selected = await field.input_value()
    checked = match.search(selected)
    if not checked or _region(checked[1]) != _region(endpoint.region):
        raise NeedManager("Форма Байкал Сервис не подтвердила выбранный город и регион.")
    return selected


async def _baikal_terminal(page, side: str, endpoint: Endpoint) -> str:
    field = page.locator(f'[affiliate-terminals="request.{side}.affiliate.terminals"]:visible')
    chosen = field.locator(".ui-select-match-text:visible")
    if await chosen.count() and (await chosen.inner_text()).strip() == endpoint.place:
        return endpoint.place
    await field.locator(".ui-select-toggle:visible").click()
    choices = field.locator(".ui-select-choices-row-inner:visible")
    await choices.first.wait_for()
    matches = []
    for index, caption in enumerate(await choices.all_text_contents()):
        if caption.strip().splitlines()[0].strip() == endpoint.place:
            matches.append(index)
    if len(matches) != 1:
        raise NeedManager("Название терминала в задании должно совпадать с доступным терминалом Байкал Сервис.")
    await choices.nth(matches[0]).click()
    if (await chosen.inner_text()).strip() != endpoint.place:
        raise NeedManager("Байкал Сервис не подтвердила выбранный терминал.")
    return endpoint.place


async def _masked_number(field, value):
    await field.click()
    await field.press("Control+a")
    await field.press_sequentially((str(value) if isinstance(value, int) else format(value, "f")).replace(".", ","))
    await field.blur()
    actual = await field.input_value()
    try:
        same = decimal_number(actual) == value
    except ValueError:
        same = False
    if not same:
        raise NeedManager("Форма Байкал Сервис изменила числовое значение после ввода.")
    return actual


async def _baikal_shipping_date(page, target: date) -> str:
    field = page.locator('input[ng-model="dd.date"]:visible')
    expected = target.strftime("%d.%m.%Y")
    current = await field.input_value()
    if current == expected:
        return current
    try:
        initial = datetime.strptime(current, "%d.%m.%Y").date()
    except ValueError:
        raise NeedManager("В Байкал Сервис не удалось прочитать доступную дату сдачи груза.") from None
    month_delta = (target.year - initial.year) * 12 + target.month - initial.month
    await field.click()
    picker = page.locator(".datepicker:visible .datepicker-days:visible")
    try:
        for _ in range(abs(month_delta)):
            direction = "next" if month_delta > 0 else "prev"
            await picker.locator(f"th.{direction}:not(.disabled):visible").click(timeout=6500)
        month = (await picker.locator(".picker-switch").inner_text(timeout=6500)).strip().casefold()
        if month != f"{MONTHS[target.month - 1]} {target.year}".casefold():
            raise NeedManager("Не подтверждён месяц отгрузки в календаре Байкал Сервис.")
        day = picker.locator(f'td.day[data-day="{expected}"]:not(.old):not(.new):not(.disabled)')
        await day.click(timeout=6500)
    except BrowserTimeout:
        raise NeedManager("Заданная дата сдачи груза недоступна в календаре Байкал Сервис.") from None
    if await field.input_value() != expected:
        raise NeedManager("Доступная дата сдачи груза Байкал Сервис отличается от заданной.")
    return expected


async def baikal(page, url: str, request: CarrierRequest, evidence: Path):
    shipment = request.shipment
    if urlsplit(url).query:
        raise NeedManager("Байкал Сервис требуется открыть по ссылке на новый расчёт.")
    await open_calculator(page, url, {"request.baikalsr.ru"})
    await require_human(page)
    if shipment.origin.mode != "терминал" or shipment.destination.mode != "терминал":
        raise NeedManager("Для адресной доставки Байкал Сервис требуется подтверждение параметров менеджером.")
    if shipment.fragile or shipment.special_conditions or set(shipment.services) - {"return_documents"}:
        raise NeedManager("Байкал Сервис требует уточнить тип упаковки или специальные услуги.")
    if len(shipment.places) != 1 or shipment.insurance == "не требуется":
        raise NeedManager("Нужно подтвердить условия оценки каждого грузоместа и страхования Байкал Сервис.")
    place, = shipment.places
    cost_per_piece = shipment.cargo_value / place.quantity
    if cost_per_piece % decimal_number("0,01"):
        raise NeedManager("Оценка заказа не делится на одинаковые места с точностью до копейки.")

    raw = {
        "origin": await _baikal_city(page, "departure", shipment.origin),
        "destination": await _baikal_city(page, "destination", shipment.destination),
        "departure_terminal": await _baikal_terminal(page, "departure", shipment.origin),
        "destination_terminal": await _baikal_terminal(page, "destination", shipment.destination),
    }
    raw["shipping_date"] = await _baikal_shipping_date(page, shipment.shipping_date)

    for key, value in (("length", place.length_m), ("width", place.width_m), ("height", place.height_m),
                       ("weight", place.mass_kg)):
        raw[key] = await _masked_number(page.locator(f'input[ng-model="place[\'{key}\']"]:visible'), value)
    raw["quantity"] = await _masked_number(page.locator('input[ng-model="numberSpinbox"]:visible'), place.quantity)
    raw["cost_per_piece"] = await _masked_number(page.locator('input[ng-model="place.estimatedcost"]:visible'), cost_per_piece)
    await _baikal_freight(page, shipment.cargo_kind, raw)
    if "return_documents" in shipment.services:
        await page.locator('label[for="cargo-docs-back"]').click()
        if not await page.locator("#cargo-docs-back").is_checked():
            raise NeedManager("Не подтверждён возврат документов Байкал Сервис.")
    await require_human(page)
    result = page.locator(".side-result__content-inner:visible")
    money = r"^\s*(?!0+(?:[.,]0+)?\s*$)(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]+)(?:[.,][0-9]{1,2})?\s*$"
    total = result.locator('[ng-bind-html="totalSumHtml()"]:visible').filter(
        has=page.locator(".currency-code.rub"),
        has_text=re.compile(money),
    )
    await total.wait_for()
    text = await result.inner_text()
    number = r"[0-9]+(?:[.,][0-9]+)?"
    cargo = re.search(rf"Мест\s+(\d+),\s+вес\s+({number})\s+кг,\s+об[ъь][её]м\s+({number})\s+м³", text, re.I)
    term = re.search(r"Срок доставки\s+(\d+)\s+суток", text)
    route = f"{shipment.origin.city} — {shipment.destination.city}"
    try:
        amount = decimal_number(await total.inner_text())
    except ValueError:
        raise ChangedForm from None
    if not cargo or not term or route not in text.splitlines() or amount <= 0 or int(term[1]) <= 0:
        raise NeedManager("Байкал Сервис не подтвердил маршрут, параметры, срок или ненулевую стоимость.", raw)
    if (int(cargo[1]), decimal_number(cargo[2]), decimal_number(cargo[3])) != (
        shipment.quantity, shipment.mass_kg, shipment.volume_m3,
    ):
        raise NeedManager("Параметры груза в предварительном итоге Байкал Сервис отличаются от задания.", raw)
    prices = re.findall(rf"^([^\n]+)\n[ \t]+({number})[ \t]*$", text, re.M)
    parts = tuple(PricePart(name.strip(), decimal_number(cost), (name.strip(),)) for name, cost in prices)
    if "return_documents" in shipment.services and not any("возврат документов" in part.name.lower() for part in parts):
        raise NeedManager("В итоговой цене Байкал Сервис не подтверждён возврат документов.", raw)
    raw.update(result=text, total=str(amount))
    evidence.parent.mkdir(parents=True, exist_ok=True)
    await result.screenshot(path=evidence, animations="disabled")
    return request.reply(
        "BAIKAL", Reply.INCOMPARABLE, "Налоговая база предварительной суммы Байкал Сервис не подтверждена.",
        tariff="Межтерминальная перевозка", amount=amount, currency="RUB", tax_note="НДС не подтверждён",
        services=shipment.services, parts=parts, days_from=int(term[1]), days_unit="календарные дни",
        route=route, shipment_fingerprint=shipment.fingerprint(), url=page.url, evidence_path=str(evidence),
    ), raw


async def _baikal_freight(page, kind: str, raw: dict) -> None:
    freight = page.locator('input[ng-model="place.typename"]:visible')
    await freight.fill(kind)
    options = page.locator("[role=option]:visible")
    cargo = options.filter(has_text=re.compile(rf"^\s*{re.escape(kind)}\s*$", re.I))
    try:
        await cargo.wait_for(timeout=6500)
    except BrowserTimeout:
        raise NeedManager("Укажите подтверждённый тип груза из списка Байкал Сервис.", raw) from None
    identity = await cargo.get_attribute("id")
    if not identity:
        raise NeedManager("Список Байкал Сервис не подтвердил точный вариант типа груза.", raw)
    for _ in range(await options.count() + 1):
        if await freight.get_attribute("aria-activedescendant") == identity:
            await freight.press("Enter")
            await freight.blur()
            try:
                await page.locator('input[ng-model="place.typename"].ng-valid-editable:not(.ng-invalid):visible').wait_for(
                    timeout=3000,
                )
            except BrowserTimeout:
                break
            if (await freight.input_value()).casefold() == kind.casefold():
                raw["cargo_kind"] = await freight.input_value()
                return
            break
        await freight.press("ArrowDown")
    raise NeedManager("Байкал Сервис не подтвердила выбранный тип груза.", raw)


ADAPTERS = {"DL": delovye_linii, "PEK": pek, "BAIKAL": baikal}
