from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import pywintypes
import win32api
import win32event
import winerror


class QueueBusy(RuntimeError):
    pass


@contextmanager
def queue_guard(path: Path | None, *, resource: str = "базы 1С"):
    if path is None:
        yield
        return

    key = sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()
    message = f"Для файла или каталога {resource} уже запущена другая копия робота."
    try:
        handle = win32event.CreateMutex(None, False, f"Global\\DeliveryRPA-{key}")
        exists = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS
    except pywintypes.error as error:
        if error.winerror == winerror.ERROR_ACCESS_DENIED:
            raise QueueBusy(message) from None
        raise
    try:
        if exists:
            raise QueueBusy(message)
        yield
    finally:
        handle.Close()
