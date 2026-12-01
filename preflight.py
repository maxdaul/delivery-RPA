from tempfile import TemporaryFile

from secret_store import SecretError, SecretStore
from settings import Settings


class PreflightError(RuntimeError):
    pass


def check_resources(settings: Settings, secrets: SecretStore) -> str:
    if settings.onec_client is None or not settings.onec_client.is_file():
        raise PreflightError("RPA_ONEC_CLIENT: укажите существующий файл тонкого клиента 1С.")
    if settings.onec_base is None or not (settings.onec_base / "1Cv8.1CD").is_file():
        raise PreflightError("RPA_ONEC_BASE: укажите каталог восстановленной файловой базы 1С.")
    if settings.result_root is None or not settings.result_root.is_dir():
        raise PreflightError("RPA_RESULT_ROOT: нужен доступный защищённый каталог результатов.")
    try:
        with TemporaryFile(dir=settings.result_root) as probe:
            probe.write(b"RPA")
            probe.flush()
    except OSError:
        raise PreflightError("RPA_RESULT_ROOT: нет доступа для записи в каталог результатов.") from None
    try:
        return secrets.read(settings.onec_secret_id)
    except SecretError as error:
        raise PreflightError(f"Вход в 1С отклонён. {error}") from None
