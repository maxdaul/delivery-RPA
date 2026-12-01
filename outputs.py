import smtplib
import ssl
from contextlib import suppress
from email.message import EmailMessage
from pathlib import Path
from threading import Lock
from uuid import uuid4

import pywintypes
from win32com.client import DispatchEx

from secret_store import SecretError, SecretStore
from settings import Settings
from state import Store
from shipment import SERVICES
from tariffs import CARRIERS


_SMTP_LOCK = Lock()


class ReportError(RuntimeError):
    pass


def export_excel(result_root: Path, packet: dict) -> Path:
    directory = result_root / packet["job_id"]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "Сравнение доставки.xlsx"
    temporary = directory / f".comparison-{uuid4().hex}.xlsx"
    excel = workbook = None
    try:
        excel = DispatchEx("Excel.Application")
        excel.DisplayAlerts = False
        workbook = excel.Workbooks.Add()
        sheet = workbook.Worksheets(1)
        sheet.Name = "Сравнение доставки"
        route = packet["shipment"]
        rows = [
            ("Заказ", packet["order_number"], "Версия", str(packet["version"]), "ID расчёта", packet["calculation_id"], ""),
            ("Маршрут", route["origin"], route["destination"], route["mode"], "Отправка", route["date"], ""),
            ("Статус", packet["status"], "", "", "", "", ""),
            ("Рекомендация", packet["recommendation"], packet["amount"] or "—", str(packet["days"] or "—"), "", "", ""),
            ("Обоснование", packet["explanation"], "", "", "", "", ""),
            ("Причина неполноты", packet["incomplete_reason"], "", "", "", "", ""),
            ("Перевозчик", "Тариф", "Стоимость, руб.", "Срок", "Услуги", "Исход", "Причина"),
        ]
        for item in packet["rows"]:
            term = item["days_to"] or item["days_from"]
            if item["days_from"] and item["days_to"] and item["days_from"] != item["days_to"]:
                term = f'{item["days_from"]}–{item["days_to"]}'
            rows.append((
                CARRIERS[item["carrier"]], item["tariff"], item["amount"] or "—",
                f'{term} {item["days_unit"]}' if term else "—", ", ".join(SERVICES[service] for service in item["services"]),
                item["state"], item["reason"],
            ))
        cargo_heading = len(rows) + 2
        rows.extend([
            ("",) * 7,
            ("Тип места", "Количество", "Масса места", "Длина", "Ширина", "Высота", "Единица габаритов"),
        ])
        for place in route["places"]:
            rows.append((
                str(place["kind"]), str(place["quantity"]), f'{place["mass"]} {place.get("mass_unit", "кг")}',
                str(place["length"]), str(place["width"]), str(place["height"]), place.get("length_unit", "м"),
            ))
        cells = sheet.Range(sheet.Cells(1, 1), sheet.Cells(len(rows), len(rows[0])))
        cells.NumberFormat = "@"
        cells.Value = tuple(rows)
        sheet.Rows(7).Font.Bold = True
        sheet.Rows(cargo_heading).Font.Bold = True
        sheet.Columns("A:G").ColumnWidth = 28
        sheet.Columns("B:B").ColumnWidth = 52
        cells.WrapText = True
        sheet.Rows.AutoFit()
        workbook.SaveAs(str(temporary), FileFormat=51)
        workbook.Close(False)
        workbook = None
        temporary.replace(target)
        workbook = excel.Workbooks.Open(str(target), ReadOnly=True)
        return target
    except (OSError, pywintypes.com_error):
        raise ReportError("Сравнение в Excel создать или открыть не удалось.") from None
    finally:
        if workbook is not None:
            with suppress(pywintypes.com_error):
                workbook.Close(False)
        if excel is not None:
            with suppress(pywintypes.com_error):
                excel.Quit()
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def deliver_pending(settings: Settings, store: Store) -> int:
    if not settings.smtp_host:
        return 0
    with _SMTP_LOCK:
        return _deliver_pending(settings, store)


def _deliver_pending(settings: Settings, store: Store) -> int:
    sent = 0
    for notice in store.pending_notices():
        payload = notice["payload"]
        message = EmailMessage()
        message["Subject"] = "Расчёт доставки"
        message["From"] = settings.smtp_from
        pending = set(payload.get("remaining_recipients", settings.smtp_recipients))
        recipients = [recipient for recipient in settings.smtp_recipients if recipient in pending]
        if not recipients:
            continue
        message["To"] = ", ".join(recipients)
        message.set_content("\n".join(filter(None, (
            payload.get("order_id") or payload.get("run_id"), payload.get("status"),
            payload.get("counts"), payload.get("result_link"),
        ))))
        try:
            refused = _send(settings, message)
        except (OSError, smtplib.SMTPException, SecretError):
            store.record_notice(notice["id"], "SMTP_FAILED")
            break
        if refused:
            payload["remaining_recipients"] = [recipient for recipient in recipients if recipient in refused]
            store.record_notice(notice["id"], "SMTP_REFUSED", payload=payload)
            continue
        store.record_notice(notice["id"])
        sent += 1
    return sent


def _send(settings: Settings, message: EmailMessage) -> dict:
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        smtp = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15, context=context)
    else:
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
    try:
        if settings.smtp_port != 465:
            smtp.starttls(context=context)
        if settings.smtp_user:
            password = SecretStore.for_current_user().read(settings.smtp_secret_id)
            smtp.login(settings.smtp_user, password)
        return smtp.send_message(message)
    finally:
        with suppress(OSError, smtplib.SMTPException):
            smtp.quit()
