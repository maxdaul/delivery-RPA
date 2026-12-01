import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from time import monotonic, sleep

from pywinauto import Desktop, keyboard
from pywinauto.uia_defines import NoPatternInterfaceError
from comtypes import COMError
import pythoncom
import pywintypes
import win32api
import win32clipboard
import win32con
import win32gui
import win32process

from settings import Settings
from shipment import SERVICES, decimal_number


PARAMETERS_TAB = "Параметры и места выбранного / захваченного задания"
QUEUE_TAB = "Очередь заданий"
RESULTS_TAB = "Результаты расчёта и итоги запуска"
TEXT_FIELDS = {
    "job_id": "ID задания",
    "calculation_id": "ID расчёта",
    "version": "Версия параметров",
    "order_number": "Номер заказа",
    "order_date": "Дата заказа",
    "owner": "Владелец захвата",
    "claim_time": "Время захвата",
    "status": "Статус задания",
    "origin_city": "Пункт отправления",
    "origin_region": "Регион отправления",
    "origin_place": "Адрес / терминал отправления",
    "origin_mode": "Режим отправления",
    "destination_city": "Пункт получения",
    "destination_region": "Регион получения",
    "destination_place": "Адрес / терминал получения",
    "destination_mode": "Режим получения",
    "mode": "Режим доставки",
    "shipping_date": "Плановая дата отправки",
    "cargo_kind": "Характер груза",
    "special_conditions": "Спецусловия",
    "cargo_value": "Оценочная стоимость",
    "insurance": "Режим страхования",
    "max_days": "Ограничение по сроку Dmax",
    "stored_volume": "Сохранённый объём (м3)",
    "responsible": "Ответственный",
    "email": "Email ответственного",
}
CHECK_FIELDS = {
    "cancelled": "Заказ отменён",
    "fragile": "Хрупкость",
    "packaging": "Упаковка",
    "pickup": "Забор",
    "delivery": "Адресная доставка",
    "loading": "Погрузка",
    "return_documents": "Возврат документов",
    "no_deadline": "Срок не задан",
}
PLACE_COLUMNS = {
    "kind": "Тип места",
    "quantity": "Количество",
    "mass": "Масса 1 места (кг)",
    "length": "Длина (м)",
    "width": "Ширина (м)",
    "height": "Высота (м)",
}
QUEUE_COLUMNS = {
    "document": "Документ",
    "job_id": "ID задания",
    "order_number": "Номер заказа",
    "version": "Версия",
    "status": "Статус",
    "retry": "Перерасчёт",
    "origin": "Откуда",
    "destination": "Куда",
    "shipping_date": "Дата отправки",
    "carrier": "Рекомендация",
    "amount": "Сумма",
    "days": "Срок",
    "owner": "Владелец захвата",
    "cancelled": "Отменён",
}
RESULT_COLUMNS = {
    "carrier": "Код ТК", "name": "Перевозчик", "tariff": "Тариф", "amount": "Стоимость",
    "currency": "Валюта", "tax_note": "Налог", "services": "Услуги", "parts": "Составляющие",
    "days": "Срок", "days_unit": "Ед.", "route": "Режим и маршрут", "received_at": "Дата получения",
    "state": "Состояние", "reason": "Причина", "url": "URL", "evidence_path": "Снимок",
}
HISTORY_LINK = "e1cib/list/РегистрСведений.ИсторияРасчетовДоставки"
PATTERN_ERRORS = (COMError, NoPatternInterfaceError)


class OneCError(RuntimeError):
    pass


def _label(control) -> str:
    return control.element_info.name.strip().rstrip(":")


def _value(control) -> str:
    try:
        return (control.iface_value.CurrentValue or "").strip()
    except PATTERN_ERRORS:
        try:
            return (control.legacy_properties().get("Value") or "").strip()
        except PATTERN_ERRORS:
            raise OneCError("1С не предоставила значение ожидаемого поля.") from None


def _toggle(control) -> bool:
    try:
        return control.iface_toggle.CurrentToggleState == 1
    except PATTERN_ERRORS:
        try:
            return bool(control.legacy_properties()["State"] & 16)
        except PATTERN_ERRORS:
            raise OneCError("1С не предоставила состояние флажка.") from None


def _type_text(value: str) -> None:
    if any(char in value for char in "\r\n\t"):
        raise OneCError("Поле 1С требует однострочного значения.")
    literal = "".join("{" + char + "}" if char in "+^%{}()~" else char for char in value)
    if literal:
        keyboard.send_keys(literal, with_spaces=True, pause=.02)


def _matches_input(key: str, actual: str, expected: str) -> bool:
    if key in {"amount", "days"}:
        try:
            return decimal_number(actual or "0") == decimal_number(expected)
        except ValueError:
            return False
    if key in {"received_at", "order_date"} and actual and expected:
        try:
            form = "%d.%m.%Y %H:%M:%S"
            return datetime.strptime(actual, form) == datetime.strptime(expected, form)
        except ValueError:
            return False
    return actual == expected


def _wait(read: Callable, timeout: float, description: str):
    end = monotonic() + timeout
    while monotonic() < end:
        try:
            result = read()
            if result is not None:
                return result
        except PATTERN_ERRORS:
            pass
        sleep(.1)
    raise OneCError(description)


def _table_rows(table, columns: dict) -> list[tuple[dict, list]]:
    expected = tuple(columns.items())
    rows = []
    data = {}
    elements = []
    for cell in table.children():
        kind = cell.element_info.control_type
        if kind not in {"Custom", "CheckBox"}:
            continue
        key, label = expected[len(elements)]
        name = _label(cell)
        if name != label and not name.endswith(" " + label):
            raise OneCError("Столбцы таблицы 1С изменились или строка недоступна.")
        data[key] = _toggle(cell) if kind == "CheckBox" else name[:-len(label)].strip()
        elements.append(cell)
        if len(elements) == len(expected):
            rows.append((data, elements))
            data, elements = {}, []
    if elements:
        raise OneCError("В интерфейсе 1С видна неполная строка таблицы.")
    return rows


class OneC:
    def __init__(self, settings: Settings, password: str):
        self.settings = settings
        self.password = password
        self.process: subprocess.Popen | None = None
        self.window = None
        self._com_initialized = False

    def __enter__(self) -> "OneC":
        args = [str(self.settings.onec_client), "ENTERPRISE", "/F", str(self.settings.onec_base),
                "/N", self.settings.onec_user, "/DisableStartupMessages"]
        if not self.password:
            args.append("/DisableStartupDialogs")
        try:
            pythoncom.CoInitializeEx(getattr(sys, "coinit_flags", pythoncom.COINIT_MULTITHREADED))
            self._com_initialized = True
            self.process = subprocess.Popen(args)
            _wait(self._find_workplace, 18, "За отведённое время рабочее место 1С не открылось.")
        except (OSError, OneCError, COMError) as error:
            self.close()
            if isinstance(error, OneCError):
                raise
            raise OneCError("Не удалось открыть рабочее место файловой базы 1С.") from None
        return self

    def __exit__(self, *error) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._close_process()
        finally:
            self.window = None
            if self._com_initialized:
                pythoncom.CoUninitialize()
                self._com_initialized = False

    def _close_process(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        try:
            if self.window is not None:
                self.window.close()
                self.process.wait(timeout=5)
        except (OSError, COMError, subprocess.TimeoutExpired):
            pass
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)

    def _find_workplace(self):
        if self.process.poll() is not None:
            raise OneCError("Тонкий клиент завершился до открытия рабочего места.")
        for window in Desktop(backend="uia").windows(process=self.process.pid):
            for control in window.descendants(control_type="Edit"):
                if self.password and control.element_info.element.CurrentIsPassword:
                    buttons = [
                        button for button in window.descendants(control_type="Button")
                        if _label(button) in {"ОК", "OK", "Войти"} and button.is_enabled()
                    ]
                    if len(buttons) != 1:
                        raise OneCError("Не распознано окно входа в учебную базу 1С.")
                    control.click_input()
                    _, foreground_pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())
                    if foreground_pid != self.process.pid or not control.element_info.element.CurrentHasKeyboardFocus:
                        raise OneCError("Поле пароля в окне 1С не получило фокус.")
                    _type_text(self.password)
                    self.password = ""
                    buttons[0].click_input()
                    return None
            if any(_label(button) == "Взять в работу (RPA)" for button in window.descendants(control_type="Button")):
                self.window = window
                owner = self._field("Имя исполнителя (владелец захвата)")
                if _value(owner) != self.settings.onec_user:
                    raise OneCError("В рабочем месте 1С открылся другой пользователь.")
                window.set_focus()
                return window
        return None

    def _find(self, kind: str, label: str):
        matches = [item for item in self.window.descendants(control_type=kind) if _label(item) == label]
        if len(matches) > 1:
            raise OneCError("В рабочем месте 1С найдено несколько одноимённых элементов.")
        return matches[0] if matches else None

    def _field(self, label: str, kind: str = "Edit"):
        return _wait(lambda: self._find(kind, label), 3, f"Поле 1С недоступно: {label}.")

    def _scroll_form_top(self) -> None:
        rect = self.window.rectangle()
        self.window.wheel_mouse_input(coords=(rect.width() - 24, rect.height() // 3), wheel_dist=12)
        sleep(.2)

    def _tab(self, label: str) -> None:
        tab = self._field(label, "TabItem")
        try:
            if tab.iface_selection_item.CurrentIsSelected:
                return
            tab.iface_selection_item.Select()
            if self._field(label, "TabItem").iface_selection_item.CurrentIsSelected:
                return
        except PATTERN_ERRORS:
            pass
        self._scroll_form_top()
        tab = self._field(label, "TabItem")
        tab.click_input()
        try:
            selection = tab.iface_selection_item
        except PATTERN_ERRORS:
            sleep(.2)
        else:
            _wait(lambda: True if selection.CurrentIsSelected else None, 2, f"Вкладка 1С не открылась: {label}.")

    def _table(self):
        tables = self.window.descendants(control_type="Table")
        if len(tables) != 1:
            raise OneCError("Не удалось однозначно определить таблицу на вкладке 1С.")
        return tables[0]

    def _button(self, label: str) -> None:
        self._scroll_form_top()
        self._field(label, "Button").click_input()

    def _response(self) -> tuple[str, str]:
        return (
            _value(self._field("Код ответа последней операции")),
            _value(self._field("Текст ответа последней операции")),
        )

    def command(self, label: str) -> tuple[str, str]:
        before = self._response()
        self._button(label)

        def changed():
            response = self._response()
            return response if response[0] and response != before else None

        return _wait(changed, 12, "1С не подтвердила выполнение команды.")

    def refresh_queue(self) -> None:
        label = "Обновить очередь"
        if self._response()[1] != "Очередь обновлена.":
            code, _ = self.command(label)
            if code != "OK":
                raise OneCError("1С не подтвердила обновление очереди.")
        else:
            self._button(label)

    def queue(self) -> list[dict]:
        self._tab(QUEUE_TAB)
        return [row for row, _ in _table_rows(self._table(), QUEUE_COLUMNS)]

    def select_job(self, job_id: str) -> None:
        self._tab(QUEUE_TAB)
        for row, cells in _table_rows(self._table(), QUEUE_COLUMNS):
            if row["job_id"] == job_id:
                cells[1].click_input()
                return
        raise OneCError("Задание отсутствует в видимой очереди 1С.")

    def owned_jobs(self) -> list[dict]:
        self.refresh_queue()
        jobs = [row for row in self.queue() if row["owner"] == self.settings.onec_user and row["status"] == "В работе"]
        return jobs

    def snapshot(self) -> dict:
        self._tab(PARAMETERS_TAB)
        _wait(lambda: self._find("Edit", "ID расчёта"), 5, "Вкладка параметров 1С не открылась.")
        inputs = {_label(item): item for item in self.window.descendants(control_type="Edit")}
        checkboxes = {_label(item): item for item in self.window.descendants(control_type="CheckBox")}
        try:
            result = {key: _value(inputs[label]) for key, label in TEXT_FIELDS.items()}
            result.update({key: _toggle(checkboxes[label]) for key, label in CHECK_FIELDS.items()})
            result["version"] = int(result["version"])
        except (KeyError, ValueError):
            raise OneCError("Формат обязательных реквизитов снимка 1С изменился.") from None
        result["places"] = [row for row, _ in _table_rows(self._table(), PLACE_COLUMNS)]
        return result

    def claim(self) -> tuple[str, dict | None]:
        self.refresh_queue()
        code, message = self.command("Взять в работу (RPA)")
        if code != "OK":
            return code, None
        snapshot = self.snapshot()
        match = re.search(r"Захвачено задание ([\da-f-]+), версия (\d+), ID расчёта ([\da-f-]+)", message, re.I)
        if match is None or match.groups() != (
            snapshot["job_id"], str(snapshot["version"]), snapshot["calculation_id"],
        ):
            raise OneCError("Ответ команды захвата и выбранное задание в форме 1С расходятся.")
        return code, snapshot

    def fill(self, label: str, value: str) -> None:
        field = self._field(label)
        rect = self.window.rectangle()
        for _ in range(6):
            position = field.rectangle().mid_point().y
            if rect.top + 240 < position < rect.bottom - 20:
                break
            self.window.wheel_mouse_input(
                coords=(rect.width() - 24, rect.height() // 3),
                wheel_dist=5 if position <= rect.top + 240 else -5,
            )
            sleep(.12)
            field = self._field(label)
        else:
            raise OneCError("Поле формы не удалось прокрутить в видимую область.")
        field.click_input()
        self._replace_input(value)
        keyboard.send_keys("{TAB}", pause=.08)

    def _replace_input(self, value: str, *, checked_field=None) -> None:
        self._control_key(0x41)
        if not value:
            keyboard.send_keys("{BACKSPACE}", pause=.08)
            return
        # Вставка результата сохраняет текст целиком в управляемых редакторах 1С.
        # Пароль вводится отдельно и через буфер обмена не проходит.
        try:
            previous = pythoncom.OleGetClipboard()
            win32clipboard.OpenClipboard(self.window.handle)
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(value, win32con.CF_UNICODETEXT)
                sequence = win32clipboard.GetClipboardSequenceNumber()
            finally:
                win32clipboard.CloseClipboard()
            try:
                self._control_key(0x56)
                if checked_field is not None:
                    _wait(lambda: True if _value(checked_field) == value else None, 2,
                          "1С не приняла значение текстового поля.")
            finally:
                if win32clipboard.GetClipboardSequenceNumber() == sequence:
                    pythoncom.OleSetClipboard(previous)
        except pywintypes.error:
            raise OneCError("Не удалось вставить значение в редактор 1С.") from None

    @staticmethod
    def _control_key(key: int) -> None:
        # Коды виртуальных клавиш A и V работают и с русской раскладкой.
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        try:
            win32api.keybd_event(key, 0, 0, 0)
            win32api.keybd_event(key, 0, win32con.KEYEVENTF_KEYUP, 0)
        finally:
            win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        sleep(.15)

    def release(self, reason: str, status: str = "Требует уточнения") -> str:
        self._tab(RESULTS_TAB)
        self.fill("Статус при отказе/уточнении", status)
        self.fill("Причина неполноты / ошибки", reason)
        if (_value(self._field("Статус при отказе/уточнении")) != status
                or _value(self._field("Причина неполноты / ошибки")) != reason):
            raise OneCError("1С не приняла статус или причину снятия захвата.")
        code, _ = self.command("Установить статус уточнения / ошибки")
        return code

    def _check_key(self, packet: dict) -> None:
        self._tab(PARAMETERS_TAB)
        for field in ("job_id", "order_number", "order_date", "version", "calculation_id", "owner"):
            if not _matches_input(field, _value(self._field(TEXT_FIELDS[field])), str(packet[field])):
                raise OneCError("Ключ записи не совпадает с текущим захватом в 1С.")

    def _write_cells(self, carrier: str, desired: dict) -> None:
        for key, value in desired.items():
            table = self._table()
            rows = _table_rows(table, RESULT_COLUMNS)
            matches = [(data, cells) for data, cells in rows if data["carrier"] == carrier]
            if len(matches) != 1:
                raise OneCError("Строку перевозчика нельзя однозначно определить в 1С.")
            actual, cells = matches[0]
            if _matches_input(key, actual[key], value):
                continue
            column = list(RESULT_COLUMNS).index(key)
            bounds = table.rectangle()
            visible = []
            for index, cell in enumerate(cells):
                box = cell.rectangle()
                if box.width() and bounds.left <= box.mid_point().x < bounds.right:
                    visible.append(index)
            if not visible:
                raise OneCError("Ячейка перевозчика недоступна на экране 1С.")
            nearest = min(visible, key=lambda index: abs(index - column))
            cells[nearest].click_input()
            sleep(.12)
            if nearest != column:
                direction = "RIGHT" if nearest < column else "LEFT"
                keyboard.send_keys(f"{{{direction} {abs(nearest - column)}}}", pause=.12)
            keyboard.send_keys("{F2}", pause=.12)
            self._field(RESULT_COLUMNS[key])
            self._replace_input(re.sub(r"\D", "", value) if key == "received_at" else value)
            keyboard.send_keys("{ENTER}", pause=.12)
            saved = next(data for data, _ in _table_rows(self._table(), RESULT_COLUMNS) if data["carrier"] == carrier)
            if not _matches_input(key, saved[key], value):
                raise OneCError(f"1С не приняла значение в ячейке «{RESULT_COLUMNS[key]}».")

    def _result_values(self, packet: dict, row: dict) -> dict:
        received = row["received_at"]
        if received:
            received = datetime.fromisoformat(received).astimezone(self.settings.timezone).strftime("%d.%m.%Y %H:%M:%S")
        route = row["route"] or (
            f'{packet["shipment"]["origin"]} → {packet["shipment"]["destination"]}. {packet["shipment"]["mode"]}'
        )
        return {
            "tariff": row["tariff"],
            "amount": (row["amount"] or "0").replace(".", ","),
            "currency": row["currency"],
            "tax_note": row["tax_note"],
            "services": ", ".join(SERVICES[service] for service in row["services"]),
            "parts": ". ".join(f'{part["name"]}: {part["amount"]}' for part in row["parts"]),
            "days": str(row["days_to"] or row["days_from"] or 0),
            "days_unit": row["days_unit"],
            "route": route,
            "received_at": received,
            "state": row["state"],
            "reason": row["reason"],
            "url": row["url"],
            "evidence_path": row["evidence_path"],
        }

    def write_result(self, packet: dict) -> str:
        self._check_key(packet)
        self._tab(RESULTS_TAB)
        result_fields = {
            "Итоговый статус расчёта": ("status", packet["status"]),
            "Рекомендуемый перевозчик": ("recommendation", packet["recommendation"]),
            "Рекомендуемая сумма": ("amount", (packet["amount"] or "0").replace(".", ",")),
            "Рекомендуемый срок (дней)": ("days", str(packet["days"] or 0)),
            "Обоснование выбора": ("explanation", packet["explanation"]),
            "Причина неполноты / ошибки": ("incomplete_reason", packet["incomplete_reason"]),
        }
        for name, (_, value) in result_fields.items():
            self.fill(name, value)
        for name, (key, value) in result_fields.items():
            if not _matches_input(key, _value(self._field(name)), value):
                raise OneCError(f"1С не приняла итоговое значение поля «{name}».")
        for row in packet["rows"]:
            self._write_cells(row["carrier"], self._result_values(packet, row))
        code, _ = self.command("Записать результат (RPA)")
        if code == "SAVED":
            for name, (key, value) in result_fields.items():
                if not _matches_input(key, _value(self._field(name)), value):
                    raise OneCError(f"После записи итоговое поле «{name}» отличается от пакета расчёта.")
        return code

    def history_has(self, packet: dict) -> bool:
        self.window.set_focus()
        keyboard.send_keys("+{F11}", pause=0)

        def link_dialog():
            windows = Desktop(backend="uia").windows(process=self.process.pid)
            windows += self.window.descendants(control_type="Window")
            for dialog in windows:
                if "ссылк" not in _label(dialog).lower():
                    continue
                fields = dialog.descendants(control_type="Edit")
                buttons = [
                    item for item in dialog.descendants(control_type="Button") if _label(item) == "Перейти"
                ]
                if len(fields) == len(buttons) == 1:
                    return fields[0], buttons[0]
            return None

        field, go = _wait(link_dialog, 5, "Не открылось окно перехода по ссылке в 1С.")
        field.click_input()
        self._replace_input(HISTORY_LINK, checked_field=field)
        go.click_input()
        _wait(lambda: self._find("Pane", "История расчётов доставки (RPA)"), 6,
              "Не открылся регистр истории расчётов.")
        try:
            deadline = monotonic() + 3
            while monotonic() < deadline:
                order, version = "", ""
                for entry in self._table().children(control_type="Custom"):
                    name = _label(entry)
                    if name.endswith(" Заказ клиента"):
                        order = name[:-len(" Заказ клиента")]
                        version = ""
                    elif name.endswith(" Версия параметров"):
                        version = name[:-len(" Версия параметров")]
                    elif name.endswith(" Идентификатор расчёта"):
                        calculation = name[:-len(" Идентификатор расчёта")]
                        prefix = f'Заказ клиента {packet["order_number"]} от '
                        if calculation == packet["calculation_id"] and version == str(packet["version"]) and (
                            order.startswith(prefix)
                            and _matches_input("order_date", order[len(prefix):], packet["order_date"])
                        ):
                            return True
                sleep(.2)
            return False
        finally:
            rect = self.window.rectangle()
            close = [
                button for button in self.window.descendants(control_type="Button")
                if _label(button) == "Закрыть" and rect.right - 100 < button.rectangle().mid_point().x < rect.right
                and rect.top + 80 < button.rectangle().mid_point().y < rect.top + 230
            ]
            if len(close) != 1:
                raise OneCError("Не удалось закрыть представление истории 1С.")
            close[0].click_input()
            self._field("Взять в работу (RPA)", "Button")

    def show_all_jobs(self) -> None:
        self._tab(QUEUE_TAB)
        self._scroll_form_top()
        active = self._field("Только активная очередь (К расчёту / В работе / Перерасчёт)", "CheckBox")
        if _toggle(active):
            active.click_input()

    def request_retry(self, job_id: str) -> bool:
        self.show_all_jobs()
        self.select_job(job_id)
        current = self.snapshot()
        if current["job_id"] != job_id or current["cancelled"] or current["status"] == "В работе":
            raise OneCError("Выбранное задание нельзя поставить на перерасчёт.")
        code, message = self.command("Запросить перерасчёт выбранного")
        if code != "OK" or job_id not in message:
            raise OneCError("1С не подтвердила перерасчёт выбранного задания.")
        candidates = [job for job in self.queue() if not job["cancelled"] and job["status"] != "В работе"
                      and (job["status"] == "К расчёту" or job["retry"])]
        return bool(candidates and candidates[0]["job_id"] == job_id)

    def write_run_summary(self, run_id, started, ended, summary: dict, log_path) -> None:
        self._tab(RESULTS_TAB)
        values = {
            "ID запуска RPA": run_id,
            "Дата начала запуска": started.strftime("%d%m%Y%H%M%S"),
            "Дата завершения запуска": ended.strftime("%d%m%Y%H%M%S"),
            "Обработано заказов": str(summary["processed"]),
            "Полных расчётов": str(summary["complete"]),
            "Частичных расчётов": str(summary["partial"]),
            "Ошибочных расчётов": str(summary["error"]),
            "Длительность (сек)": f"{(ended - started).total_seconds():.2f}".replace(".", ","),
            "Путь к журналу": str(log_path),
            "Статус запуска": "Завершён",
            "Комментарий запуска": summary["message"],
        }
        for label, value in values.items():
            self.fill(label, value)
        code, _ = self.command("Зафиксировать итоги запуска (RPA)")
        if code != "OK":
            raise OneCError("1С не подтвердила запись итогов запуска.")
