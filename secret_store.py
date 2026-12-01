import argparse
import getpass
import os
import re
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

import pywintypes
import win32api
import win32con
import win32crypt
import win32cryptcon
import win32file
import win32security
import winerror


class SecretError(RuntimeError):
    pass


def valid_secret_id(value: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value)) and not Path(f"{value}.dpapi").is_reserved()


class SecretStore:
    def __init__(self, directory: Path):
        self.directory = directory

    @classmethod
    def for_current_user(cls) -> "SecretStore":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise SecretError("Не найден локальный профиль Windows учётной записи робота.")
        return cls(Path(local) / "DeliveryRPA-Secrets")

    def _file(self, identifier: str) -> Path:
        if not valid_secret_id(identifier):
            raise SecretError("Некорректный идентификатор секрета.")
        return self.directory / f"{identifier}.dpapi"

    def _check_permissions(self, path: Path, allowed: set[str], *, directory: bool = False) -> None:
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise SecretError("Хранилище секретов содержит ссылку или точку подключения.")
        descriptor = win32security.GetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT,
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        )
        owner = win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        dacl = descriptor.GetSecurityDescriptorDacl()
        if owner not in allowed or dacl is None:
            raise SecretError("Права хранилища секретов не ограничены учётной записью робота.")
        control, _ = descriptor.GetSecurityDescriptorControl()
        if directory and not control & win32security.SE_DACL_PROTECTED:
            raise SecretError("Хранилище секретов наследует права родительского каталога.")
        for index in range(dacl.GetAceCount()):
            sid = dacl.GetAce(index)[-1]
            if win32security.ConvertSidToStringSid(sid) not in allowed:
                raise SecretError("Обнаружена посторонняя запись в правах хранилища секретов.")

    def _user_sid(self) -> str:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        finally:
            token.Close()
        return win32security.ConvertSidToStringSid(sid)

    def read(self, identifier: str) -> str:
        path = self._file(identifier)
        try:
            allowed = {self._user_sid(), "S-1-5-18"}
            self._check_permissions(self.directory, allowed, directory=True)
            self._check_permissions(path, allowed)
            _, value = win32crypt.CryptUnprotectData(
                path.read_bytes(), identifier.encode("ascii"), None, None, win32cryptcon.CRYPTPROTECT_UI_FORBIDDEN,
            )
            return value.decode("utf-8")
        except FileNotFoundError:
            raise SecretError("Не найдено хранилище или запись секрета для текущей учётной записи.") from None
        except (OSError, pywintypes.error, UnicodeError):
            raise SecretError("Не удалось прочитать секрет через DPAPI текущей учётной записи.") from None

    def write(self, identifier: str, secret: str) -> None:
        path = self._file(identifier)
        temporary = None
        try:
            sid = self._user_sid()
            allowed = {sid, "S-1-5-18"}
            attributes = pywintypes.SECURITY_ATTRIBUTES()
            attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})", win32security.SDDL_REVISION_1,
            )
            try:
                win32file.CreateDirectory(str(self.directory), attributes)
            except pywintypes.error as error:
                if error.winerror != winerror.ERROR_ALREADY_EXISTS:
                    raise
            self._check_permissions(self.directory, allowed, directory=True)
            encrypted = win32crypt.CryptProtectData(
                secret.encode("utf-8"), "Delivery RPA", identifier.encode("ascii"), None, None,
                win32cryptcon.CRYPTPROTECT_UI_FORBIDDEN,
            )
            with NamedTemporaryFile(dir=self.directory, delete=False) as file:
                temporary = Path(file.name)
                file.write(encrypted)
                file.flush()
                os.fsync(file.fileno())
            self._check_permissions(temporary, allowed)
            temporary.replace(path)
        except (OSError, pywintypes.error):
            raise SecretError("Не удалось сохранить секрет через DPAPI текущей учётной записи.") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Сохранить или заменить секрет Windows DPAPI.")
    parser.add_argument("identifier", help="Идентификатор из .env")
    args = parser.parse_args()
    if not valid_secret_id(args.identifier):
        parser.error("Укажите допустимый идентификатор секрета.")
    try:
        if not sys.stdin.isatty():
            raise SecretError("Откройте интерактивную консоль учётной записи робота.")
        first = getpass.getpass("Секрет: ")
        if first != getpass.getpass("Повторите секрет: "):
            raise SecretError("Значения не совпадают.")
        SecretStore.for_current_user().write(args.identifier, first)
    except (SecretError, EOFError, KeyboardInterrupt) as error:
        print(str(error) or "Ввод секрета прерван.", file=sys.stderr)
        return 2
    print("Секрет сохранён.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
