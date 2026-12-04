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

# Ключевые слова заголовков веб-интерфейсов, которые НЕ являются принтерами:
# IP-камеры, видеорегистраторы, сетевое оборудование и гипервизоры. Такой
# `<title>` никогда не принимается за модель принтера, поэтому тестовые
# устройства (например, «NETSurveillance WEB» на порту 80) не попадают в базу.
NON_PRINTER_KEYWORDS: tuple[str, ...] = (
    "netsurveillance",
    "camera",
    "ipcam",
    "dvr",
    "nvr",
    "hikvision",
    "dahua",
    "router",
    "mikrotik",
    "switch",
    "ubiquiti",
    "unifi",
    "keenetic",
    "tp-link",
    "proxmox",
    "esxi",
    "idrac",
)

# Ключевые слова заголовков принтеров и МФУ: список расширяется по мере
# добавления новых вендоров, поэтому фильтр не блокирует будущие модели.
PRINTER_KEYWORDS: tuple[str, ...] = (
    "hp",
    "hewlett",
    "laserjet",
    "deskjet",
    "officejet",
    "pagewide",
    "designjet",
    "mfp",
    "printer",
    "scanner",
    "copier",
    "принтер",
    "мфу",
    "kyocera",
    "ecosys",
    "taskalfa",
    "pantum",
    "canon",
    "i-sensys",
    "brother",
    "xerox",
    "ricoh",
    "samsung",
    "lexmark",
    "konica",
    "epson",
)

# Порог пропущенных сканирований, после которого устройство автоархивируется
# и скрывается из окна «База принтеров» (пока не включён флажок «Показать архив»).
ARCHIVE_MISSED_THRESHOLD: int = 10
