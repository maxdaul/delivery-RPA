import os
import re
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

from secret_store import valid_secret_id


class ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    port: int
    onec_client: Path | None
    onec_base: Path | None
    onec_user: str
    onec_secret_id: str
    sqlite_path: Path
    result_root: Path | None
    dl_url: str
    pek_url: str
    baikal_url: str
    onec_retry_delay_seconds: int
    carrier_timeout_seconds: int
    carrier_retry_delay_seconds: int
    carrier_group_timeout_seconds: int
    schedule_time: time
    timezone: ZoneInfo
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_from: str
    smtp_recipients: tuple[str, ...]
    smtp_secret_id: str


def load_settings(env_file: Path) -> Settings:
    values = {**dotenv_values(env_file, interpolate=False), **os.environ}

    def value(key: str, default: str = "") -> str:
        return (values.get(key, default) or "").strip()

    def positive_int(key: str, default: str = "", *, port: bool = False) -> int:
        raw = value(key, default)
        expected = "целое число от 1 до 65535 (1–65535)" if port else "целое число больше нуля"
        try:
            number = int(raw)
        except ValueError:
            raise ConfigurationError(f"{key}: ожидается {expected}.") from None
        if not raw.isascii() or not raw.isdecimal() or number < 1 or (port and number > 65535):
            raise ConfigurationError(f"{key}: ожидается {expected}.")
        return number

    def path(key: str, default: str = "") -> Path | None:
        raw = value(key, default)
        return env_file.parent / Path(raw).expanduser() if raw else None

    def https_url(key: str, default: str) -> str:
        raw = value(key, default)
        try:
            url = urlsplit(raw)
            valid = (
                url.scheme == "https"
                and url.hostname
                and url.username is None
                and url.password is None
                and not any(ch.isspace() for ch in raw)
            )
            # Чтение порта проверяет его синтаксис и диапазон в urlsplit.
            if valid and url.port != 0:
                return raw
        except ValueError:
            pass
        raise ConfigurationError(f"{key}: ожидается HTTPS-адрес без учётных данных.")

    def identifier(key: str, default: str) -> str:
        raw = value(key, default)
        if not valid_secret_id(raw):
            raise ConfigurationError(f"{key}: ожидается идентификатор из латинских букв, цифр, точки, дефиса или подчёркивания.")
        return raw

    port = positive_int("RPA_PORT", port=True)
    schedule = value("RPA_SCHEDULE_TIME", "09:00")
    try:
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", schedule):
            raise ValueError
        schedule_time = time.fromisoformat(schedule)
    except ValueError:
        raise ConfigurationError("RPA_SCHEDULE_TIME: ожидается время в формате ЧЧ:ММ.") from None

    try:
        timezone = ZoneInfo(value("RPA_TIMEZONE", "Asia/Irkutsk"))
    except (ValueError, ZoneInfoNotFoundError):
        raise ConfigurationError("RPA_TIMEZONE: ожидается часовой пояс IANA, например Asia/Irkutsk.") from None

    onec_user = value("RPA_ONEC_USER", "РоботRPA")
    if not onec_user:
        raise ConfigurationError("RPA_ONEC_USER: ожидается имя пользователя 1С.")
    sqlite_path = path("RPA_SQLITE_PATH", "var/state.sqlite3")
    if sqlite_path is None:
        raise ConfigurationError("RPA_SQLITE_PATH: ожидается путь к файлу SQLite.")

    smtp_host = value("RPA_SMTP_HOST")
    smtp_from = value("RPA_SMTP_FROM")
    smtp_recipients = tuple(part.strip() for part in value("RPA_SMTP_RECIPIENTS").split(",") if part.strip())
    email_pattern = r"[^\s@,<>]+@[^\s@,<>]+"
    if (smtp_host or smtp_from) and not re.fullmatch(email_pattern, smtp_from):
        raise ConfigurationError("RPA_SMTP_FROM: ожидается адрес отправителя SMTP.")
    if (smtp_host and not smtp_recipients) or any(
        not re.fullmatch(email_pattern, address) for address in smtp_recipients
    ):
        raise ConfigurationError("RPA_SMTP_RECIPIENTS: ожидается список почтовых адресов через запятую.")

    return Settings(
        port=port,
        onec_client=path("RPA_ONEC_CLIENT"),
        onec_base=path("RPA_ONEC_BASE"),
        onec_user=onec_user,
        onec_secret_id=identifier("RPA_ONEC_SECRET_ID", "onec"),
        sqlite_path=sqlite_path,
        result_root=path("RPA_RESULT_ROOT"),
        dl_url=https_url("RPA_DL_URL", "https://www.dellin.ru/products/ltl/"),
        pek_url=https_url("RPA_PEK_URL", "https://pecom.ru/services-are/shipping-request/"),
        baikal_url=https_url("RPA_BAIKAL_URL", "https://request.baikalsr.ru/calculator/"),
        onec_retry_delay_seconds=positive_int("RPA_ONEC_RETRY_DELAY_SECONDS", "30"),
        carrier_timeout_seconds=positive_int("RPA_CARRIER_TIMEOUT_SECONDS", "120"),
        carrier_retry_delay_seconds=positive_int("RPA_CARRIER_RETRY_DELAY_SECONDS", "10"),
        carrier_group_timeout_seconds=positive_int("RPA_CARRIER_GROUP_TIMEOUT_SECONDS", "260"),
        schedule_time=schedule_time,
        timezone=timezone,
        smtp_host=smtp_host,
        smtp_port=positive_int("RPA_SMTP_PORT", "587", port=True),
        smtp_user=value("RPA_SMTP_USER"),
        smtp_from=smtp_from,
        smtp_recipients=smtp_recipients,
        smtp_secret_id=identifier("RPA_SMTP_SECRET_ID", "smtp"),
    )
