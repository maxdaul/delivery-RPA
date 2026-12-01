from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum

from shipment import Shipment


CARRIERS = {"DL": "Деловые Линии", "PEK": "ПЭК", "BAIKAL": "Байкал Сервис"}
KNOWN_CALENDAR_UNITS = {"календарные дни"}
KOPECK = Decimal("0.01")
# Денежные поля конфигурации 1С имеют 15 разрядов, включая 2 дробных.
MONEY_LIMIT = Decimal("10000000000000")


class Reply(str, Enum):
    QUOTE = "Тариф получен"
    REFUSAL = "Подтверждённый отказ"
    INCOMPARABLE = "Несопоставимые условия"
    TIMEOUT = "Тайм-аут"
    MANAGER = "Требуется участие менеджера"
    ERROR = "Ошибка"


UNKNOWN = {Reply.TIMEOUT, Reply.MANAGER, Reply.ERROR}


@dataclass(frozen=True)
class PricePart:
    name: str
    amount: Decimal | None
    covers: tuple[str, ...]


@dataclass(frozen=True)
class Quote:
    carrier: str
    job_id: str
    version: int
    calculation_id: str
    state: Reply
    reason: str = ""
    tariff: str = ""
    amount: Decimal | None = None
    currency: str = ""
    tax_note: str = ""
    tax_confirmed: bool = False
    services: tuple[str, ...] = ()
    parts: tuple[PricePart, ...] = ()
    parts_complete: bool = False
    unknown_fee: bool = False
    days_from: int | None = None
    days_to: int | None = None
    days_unit: str = ""
    verified_calendar_days: int | None = None
    route: str = ""
    shipment_fingerprint: str = ""
    received_at: str = ""
    url: str = ""
    evidence_path: str = ""

    def calendar_days(self) -> int | None:
        if self.verified_calendar_days is not None:
            return self.verified_calendar_days if self.verified_calendar_days > 0 else None
        if self.days_unit.lower() not in KNOWN_CALENDAR_UNITS:
            return None
        if self.days_to is not None and (self.days_to <= 0 or (self.days_from or 1) > self.days_to):
            return None
        return self.days_to or (self.days_from if self.days_from and self.days_from > 0 else None)

    def record(self) -> dict:
        return {
            "carrier": self.carrier,
            "job_id": self.job_id,
            "version": self.version,
            "calculation_id": self.calculation_id,
            "state": self.state.value,
            "reason": self.reason,
            "tariff": self.tariff,
            "amount": str(self.amount) if self.amount is not None else None,
            "currency": self.currency,
            "tax_note": self.tax_note,
            "tax_confirmed": self.tax_confirmed,
            "services": self.services,
            "parts": [
                {"name": part.name, "amount": str(part.amount) if part.amount is not None else None, "covers": part.covers}
                for part in self.parts
            ],
            "parts_complete": self.parts_complete,
            "unknown_fee": self.unknown_fee,
            "days_from": self.days_from,
            "days_to": self.days_to,
            "days_unit": self.days_unit,
            "verified_calendar_days": self.verified_calendar_days,
            "route": self.route,
            "shipment_fingerprint": self.shipment_fingerprint,
            "received_at": self.received_at,
            "url": self.url,
            "evidence_path": self.evidence_path,
        }

    @classmethod
    def from_record(cls, record: dict) -> "Quote":
        values = dict(record)
        values["state"] = Reply(values["state"])
        if values["amount"] is not None:
            values["amount"] = Decimal(values["amount"])
        values["services"] = tuple(values["services"])
        values["parts"] = tuple(
            PricePart(part["name"], Decimal(part["amount"]) if part["amount"] is not None else None, tuple(part["covers"]))
            for part in values["parts"]
        )
        return cls(**values)


@dataclass(frozen=True)
class Comparison:
    status: str
    rows: tuple[Quote, ...]
    best: Quote | None
    explanation: str
    incomplete_reason: str


def _is_money(amount: Decimal | None) -> bool:
    return bool(amount is not None and amount.is_finite() and 0 <= amount < MONEY_LIMIT and amount % KOPECK == 0)


def _total(quote: Quote) -> Decimal | None:
    if quote.amount is not None:
        return quote.amount if _is_money(quote.amount) else None
    if not quote.parts_complete:
        return None
    seen = set()
    total = Decimal(0)
    for part in quote.parts:
        if not part.covers or not seen.isdisjoint(part.covers) or not _is_money(part.amount):
            return None
        seen.update(part.covers)
        total += part.amount
    return total if _is_money(total) else None


def _check(quote: Quote, shipment: Shipment, fingerprint: str) -> Quote:
    if quote.state is not Reply.QUOTE:
        return quote
    reason = ""
    amount = _total(quote)
    days = quote.calendar_days()
    if not quote.shipment_fingerprint or quote.shipment_fingerprint != fingerprint:
        reason = "Не подтверждено совпадение маршрута, груза, даты и режима."
    elif set(quote.services) != set(shipment.services):
        reason = "Состав включённых услуг расходится с условиями заказа."
    elif quote.currency != "RUB" or not quote.tax_note.strip() or not quote.tax_confirmed:
        reason = "Не подтверждён итог в рублях с учётом указанных налогов и сборов."
    elif quote.unknown_fee:
        reason = "Стоимость обязательной доплаты неизвестна."
    elif amount is None or amount <= 0:
        reason = "Не получен положительный итог к оплате до копейки."
    elif shipment.max_days is not None and (days is None or days > shipment.max_days):
        reason = ("Не подтверждён срок в календарных днях." if days is None
                  else f"Срок {days} дн. превышает ограничение {shipment.max_days} дн.")
    if reason:
        return replace(quote, state=Reply.INCOMPARABLE, reason=reason, amount=amount if amount and amount > 0 else None)
    return replace(quote, amount=amount.quantize(KOPECK), reason="Срок не подтверждён." if days is None else "")


def compare_tariffs(
    shipment: Shipment, job_id: str, version: int, calculation_id: str, replies: list[Quote],
) -> Comparison:
    key = (job_id, version, calculation_id)
    fingerprint = shipment.fingerprint()
    rows = []
    for carrier in CARRIERS:
        own = [quote for quote in replies if quote.carrier == carrier and
               (quote.job_id, quote.version, quote.calculation_id) == key]
        if len(own) == 1:
            rows.append(_check(own[0], shipment, fingerprint))
        else:
            reason = "Не получен ответ для текущего расчёта." if not own else "Получено несколько ответов для текущего расчёта."
            rows.append(Quote(carrier, *key, Reply.ERROR, reason))

    def rank(row: Quote):
        days = row.calendar_days()
        return row.amount, days is None, days or 0

    best = min((row for row in rows if row.state is Reply.QUOTE), key=rank, default=None)
    unknown = [row for row in rows if row.state in UNKNOWN]
    if unknown:
        status = "Частичный расчёт"
    else:
        status = "Рассчитано" if best else "Нет подходящих вариантов"
    reason = " ".join(f"{CARRIERS[row.carrier]} — {row.reason or row.state.value}" for row in unknown)
    if best:
        term = best.calendar_days()
        heading = "Минимум среди полученных предложений" if unknown else "Минимальная допустимая стоимость"
        sum_rub = f"{best.amount:,.2f}".replace(",", " ").replace(".", ",")
        explanation = f"{heading} — {CARRIERS[best.carrier]}, {sum_rub} руб."
        explanation += f" Срок — {term} календарных дн." if term is not None else " Срок не подтверждён."
    else:
        explanation = "Допустимый тариф не получен."
    return Comparison(status, tuple(rows), best, explanation, reason)
