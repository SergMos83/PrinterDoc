# config/settings.py
"""Глобальные константы проекта PrinterDoc."""

from pathlib import Path

# Базовый каталог проекта (корень репозитория)
APP_DIR: Path = Path(__file__).resolve().parent.parent

# Таймаут HTTP-запросов к встроенному веб-серверу (EWS) принтера, секунды
EWS_TIMEOUT: int = 10

# Карта известных эндпоинтов EWS (заполняется на следующих этапах)
SNAPSHOT_ENDPOINTS: dict[str, str] = {}

# Справочник известных кодов событий/ошибок (заполняется на следующих этапах)
KNOWN_CODES: dict[str, str] = {}

# Начальный последний октет диапазона поиска принтеров в подсети офиса
PRINTER_START_OCTET: int = 50

# Количество последовательных IP-адресов для опроса (по умолчанию .50–.53)
PRINTER_SCAN_COUNT: int = 4

# Путь к таблице локаций (реестру офисов) по умолчанию
OFFICES_FILE_PATH: Path = Path("data/offices.csv")

# Путь к файлу базы данных парка принтеров (SQLite) по умолчанию
DB_FILE_PATH: Path = APP_DIR / "data" / "printdoctor.db"

# Каталог текстовых отчётов диагностики по умолчанию
REPORTS_DIR: Path = APP_DIR / "reports"

# Путь к файлу пользовательских настроек (правится окном «Настройки»).
# Файл лежит в каталоге приложения, поэтому настройки сохраняются и в
# исходном дереве проекта, и в сборке PyInstaller `--onedir`.
USER_SETTINGS_FILE: Path = APP_DIR / "data" / "user_settings.json"
