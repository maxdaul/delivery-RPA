import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

from state import encode


SERVICES = {
    "packaging": "упаковка",
    "pickup": "забор груза",
    "delivery": "адресная доставка",
    "loading": "погрузка",
    "return_documents": "возврат документов",
}
MODES = {"терминал", "адрес"}
INSURANCE = {"не требуется", "обязательное", "по оценочной стоимости"}
MASS_IN_KG = {"кг": Decimal("1"), "г": Decimal(".001"), "т": Decimal("1000")}
LENGTH_IN_M = {"м": Decimal("1"), "см": Decimal(".01"), "мм": Decimal(".001")}


class ShipmentError(ValueError):
    def __init__(self, reasons: list[str]):
        self.reasons = tuple(reasons)
        super().__init__(". ".join(reasons))


@dataclass(frozen=True)
class Endpoint:
    city: str
    region: str
    place: str
    mode: str


@dataclass(frozen=True)
class Place:
    kind: str
    quantity: int
    mass_kg: Decimal
    length_m: Decimal
    width_m: Decimal
    height_m: Decimal


@dataclass(frozen=True)
class Shipment:
    origin: Endpoint
    destination: Endpoint
    shipping_date: date
    places: tuple[Place, ...]
    cargo_kind: str
    fragile: bool
    special_conditions: str
    cargo_value: Decimal
    insurance: str
    services: tuple[str, ...]
    max_days: int | None
    responsible: str
    email: str
    quantity: int
    mass_kg: Decimal
    volume_m3: Decimal

    def record(self) -> dict:
        values = asdict(self)
        for field in ("cargo_value", "mass_kg", "volume_m3"):
            values[field] = format(values[field], "f")
        for place in values["places"]:
            for field in ("mass_kg", "length_m", "width_m", "height_m"):
                place[field] = format(place[field], "f")
        values["shipping_date"] = self.shipping_date.isoformat()
        return values

    def fingerprint(self) -> str:
        return sha256(encode(self.record()).encode("utf-8")).hexdigest()


def decimal_number(value: object) -> Decimal:
    raw = str(value).strip().replace("\u00a0", " ").replace("\u202f", " ")
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[,.][0-9]+)?", raw):
        raise ValueError("ожидается число")
    return Decimal(raw.replace(" ", "").replace(",", "."))


def validate_shipment(raw: dict, *, today: date, fallback_email: str = "") -> Shipment:
    errors = []

    def text(key: str, label: str, *, required: bool = True) -> str:
        value = raw.get(key)
        value = value.strip() if isinstance(value, str) else ""
        if required and not value:
            errors.append(f"{label}: поле не заполнено")
        return value

    def boolean(key: str, label: str) -> bool:
        value = raw.get(key)
        if type(value) is not bool:
            errors.append(f"{label}: укажите да или нет")
            return False
        return value

    def number(value: object, label: str, *, integer: bool = False, zero: bool = False) -> Decimal | None:
        try:
            result = decimal_number(value)
        except ValueError:
            errors.append(f"{label}: ожидается число")
            return None
        if result < 0 or (result == 0 and not zero):
            errors.append(f"{label}: значение должно быть {'неотрицательным' if zero else 'положительным'}")
            return None
        if integer and result != result.to_integral_value():
            errors.append(f"{label}: ожидается целое число")
            return None
        return result

    def endpoint(prefix: str, name: str) -> Endpoint:
        city = text(f"{prefix}_city", f"{name}, населённый пункт")
        region = text(f"{prefix}_region", f"{name}, регион")
        place = text(f"{prefix}_place", f"{name}, адрес или терминал")
        mode = text(f"{prefix}_mode", f"{name}, режим").lower()
        if mode and mode not in MODES:
            errors.append(f"{name}, режим: ожидается «Терминал» или «Адрес»")
        return Endpoint(city, region, place, mode)

    origin = endpoint("origin", "Отправление")
    destination = endpoint("destination", "Получение")
    declared_mode = text("mode", "Режим доставки").lower()
    declared_mode = re.split(r"\s+[—–-]\s+", declared_mode)
    if all(mode in MODES for mode in (origin.mode, destination.mode)) and declared_mode != [
        origin.mode, destination.mode,
    ]:
        errors.append("Режим доставки расходится с режимами отправления и получения")

    raw_date = text("shipping_date", "Плановая дата отправки")
    shipment_date = None
    for form in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            shipment_date = datetime.strptime(raw_date, form).date()
            break
        except ValueError:
            continue
    if shipment_date is None or shipment_date < today:
        errors.append("Плановая дата отправки: нужна сегодняшняя или будущая дата")

    cargo_kind = text("cargo_kind", "Характер груза")
    fragile = boolean("fragile", "Хрупкость")
    special = text("special_conditions", "Особые условия", required=False)
    insurance = text("insurance", "Режим страхования").lower()
    if insurance and insurance not in INSURANCE:
        errors.append("Режим страхования: выберите значение из 1С")
    requires_value = insurance in {"обязательное", "по оценочной стоимости"}
    raw_value = raw.get("cargo_value")
    value = number(raw_value, "Оценочная стоимость", zero=not requires_value) if (
        requires_value or raw_value not in (None, "")
    ) else Decimal(0)
    if value is not None and value != value.quantize(Decimal(".01")):
        errors.append("Оценочная стоимость: укажите сумму с точностью до копейки")

    services = tuple(key for key, label in SERVICES.items() if boolean(key, label.capitalize()))
    no_deadline = boolean("no_deadline", "Срок не задан")
    max_days = None if no_deadline else number(raw.get("max_days"), "Предельный срок", integer=True)
    responsible = text("responsible", "Ответственный")
    email = text("email", "Email ответственного", required=False) or fallback_email
    if not re.fullmatch(r"[^\s@,<>]+@[^\s@,<>]+", email):
        errors.append("Email ответственного: нужен корректный адрес")

    places = []
    volume = Decimal(0)
    known_volume = True
    raw_places = raw.get("places")
    if not isinstance(raw_places, (list, tuple)) or not raw_places:
        errors.append("Грузовые места: нужна хотя бы одна строка")
        raw_places = ()
        known_volume = False
    for index, row in enumerate(raw_places, 1):
        prefix = f"Место {index}"
        if not isinstance(row, dict):
            errors.append(f"{prefix}: строка недоступна")
            known_volume = False
            continue
        quantity = number(row.get("quantity"), f"{prefix}, количество", integer=True)
        mass = number(row.get("mass"), f"{prefix}, масса брутто")
        dimensions = [
            number(row.get(key), f"{prefix}, {label}")
            for key, label in (("length", "длина"), ("width", "ширина"), ("height", "высота"))
        ]
        mass_factor = MASS_IN_KG.get(str(row.get("mass_unit", "кг")).lower())
        length_factor = LENGTH_IN_M.get(str(row.get("length_unit", "м")).lower())
        if mass_factor is None:
            errors.append(f"{prefix}: неизвестная единица массы")
        if length_factor is None:
            errors.append(f"{prefix}: неизвестная единица размеров")
        if quantity is None or length_factor is None or any(item is None for item in dimensions):
            known_volume = False
            continue
        length, width, height = (item * length_factor for item in dimensions)
        volume += quantity * length * width * height
        if mass is not None and mass_factor is not None:
            places.append(Place(str(row.get("kind") or "").strip(), int(quantity), mass * mass_factor, length, width, height))

    stored_raw = raw.get("stored_volume")
    stored = number(stored_raw, "Сохранённый объём", zero=True) if stored_raw not in (None, "") else None
    if known_volume and stored is not None and abs(stored - volume) * 100 > volume:
        errors.append("Сохранённый объём расходится с вычисленным более чем на 1 %")

    if errors:
        raise ShipmentError(errors)
    return Shipment(
        origin, destination, shipment_date, tuple(places), cargo_kind, fragile, special, value, insurance,
        services, int(max_days) if max_days is not None else None, responsible, email,
        sum(place.quantity for place in places), sum((place.quantity * place.mass_kg for place in places), Decimal(0)),
        volume,
    )
