# config/settings.py
"""Глобальные константы проекта PrintDoctor.

Модуль разделяет три каталога, чтобы приложение одинаково работало и из
исходного дерева, и из сборки PyInstaller:

* `RESOURCE_DIR` — встроенные read-only ресурсы (иконки и seed-справочники).
  PyInstaller распаковывает их в `sys._MEIPASS`, а в исходном дереве они
  лежат прямо в корне репозитория;
* `APP_DIR` — каталог исполняемого файла: рядом с `.exe` в замороженной
  сборке и корень репозитория при запуске из исходников. Здесь лежат
  read-only файлы дистрибутива, например предустановленный `data/offices.csv`;
* `WORK_DIR` — каталог изменяемых данных пользователя (база SQLite, файл
  настроек, реестр офисов, отчёты, папка мануалов). В портативном режиме
  он совпадает с `APP_DIR`, поэтому база и настройки не теряются при
  перезапуске программы. Если каталог программы защищён от записи (архив
  распакован в `C:\\Program Files (x86)`, на диск только для чтения или в
  чужой профиль), рабочие данные переносятся в профиль пользователя
  `%LOCALAPPDATA%\\PrintDoctor`, а `IS_FALLBACK_WORK_DIR` становится
  `True`: программа работает без прав администратора.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def _detect_app_dir() -> Path:
    """Вернуть каталог изменяемых данных приложения.

    В замороженной сборке PyInstaller (`sys.frozen`) `__file__` указывает
    внутрь временного каталога распаковки, поэтому данные пользователя
    сохраняются рядом с исполняемым файлом (`Path(sys.executable).parent`).
    При запуске из исходников возвращается корень репозитория — два уровня
    выше `config/settings.py`.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _detect_resource_dir(app_dir: Path) -> Path:
    """Вернуть каталог встроенных read-only ресурсов.

    PyInstaller складывает `datas` во временный каталог `sys._MEIPASS`,
    поэтому иконки и seed-JSON читаются оттуда. В исходном дереве ресурсы
    лежат в корне проекта, поэтому используется `app_dir`.
    """
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", app_dir))
    return app_dir


# Имя временного файла-пробника записи в каталоге данных приложения.
_WRITE_PROBE_NAME: str = ".write_probe"

# Подкаталоги рабочего каталога, которые создаются при резервном размещении
# данных в профиле пользователя.
_WORK_SUBDIRS: tuple[str, ...] = ("data", "reports", "manuals")

# Имя папки PrintDoctor в профиле пользователя (`%LOCALAPPDATA%`).
_FALLBACK_DIR_NAME: str = "PrintDoctor"

# Read-only файлы дистрибутива (относительно каталогов `APP_DIR` и
# `WORK_DIR`), которые копируются в резервный каталог при первом запуске.
_SEED_FILES: tuple[tuple[str, ...], ...] = (("data", "offices.csv"),)


def _seed_work_files(app_dir: Path, work_dir: Path) -> None:
    """Скопировать read-only файлы дистрибутива в резервный рабочий каталог.

    Копируется только отсутствующий файл: если инженер уже наполнил
    `%LOCALAPPDATA%\\PrintDoctor\\data\\offices.csv`, он не
    перезаписывается. Ошибка чтения или записи (`OSError`) не мешает
    запуску — приложение создаст пустой реестр при первом сохранении.
    """
    for parts in _SEED_FILES:
        source = app_dir.joinpath(*parts)
        target = work_dir.joinpath(*parts)
        if target.exists() or not source.is_file():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        except OSError:
            continue


def _fallback_work_dir(app_dir: Path) -> tuple[Path, bool]:
    """Создать резервный рабочий каталог в профиле пользователя.

    Используется, когда папка программы защищена от записи: создаются
    подкаталоги `data/`, `reports/` и `manuals/` в
    `%LOCALAPPDATA%\\PrintDoctor`, а read-only файлы дистрибутива
    копируются туда вызовом `_seed_work_files`.
    """
    fallback_dir = (
        Path(
            os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
        )
        / _FALLBACK_DIR_NAME
    )
    for name in _WORK_SUBDIRS:
        (fallback_dir / name).mkdir(parents=True, exist_ok=True)
    _seed_work_files(app_dir, fallback_dir)
    return fallback_dir, True


def _resolve_work_dir(app_dir: Path) -> tuple[Path, bool]:
    """Вернуть рабочий каталог данных и признак резервного размещения.

    Сначала проверяется запись в `app_dir / "data"`: каталог создаётся,
    если его нет, и в нём создаётся временный файл `.write_probe`. Пока
    запись возможна, портативный режим — локальный диск, USB-флешка и
    общая SMB-папка с правом записи — остаётся основным, и возвращается
    пара `(app_dir, False)`.

    При `PermissionError`/`OSError` (например,
    `C:\\Program Files (x86)\\PrintDoctor` или диск только для чтения)
    рабочие данные переносятся в профиль пользователя
    (`%LOCALAPPDATA%\\PrintDoctor`, `_fallback_work_dir`), поэтому готовая
    корпоративная таблица офисов из дистрибутива работает сразу после
    установки. Возвращается пара `(fallback_dir, True)`.
    """
    data_dir = app_dir / "data"
    probe = data_dir / _WRITE_PROBE_NAME
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"")
    except OSError:
        # PermissionError — частный случай OSError: каталог программы
        # защищён от записи, поэтому переключаемся на профиль пользователя.
        return _fallback_work_dir(app_dir)

    try:
        probe.unlink()
    except OSError:
        # Запись уже подтверждена: если антивирус не дал удалить пробник,
        # режим остаётся портативным, а лишний файл не влияет на данные.
        pass
    return app_dir, False


# Каталог исполняемого файла: рядом с `.exe` в замороженной сборке и корень
# репозитория при запуске из исходников. Здесь лежат read-only файлы
# дистрибутива, изменяемые данные — в `WORK_DIR`.
APP_DIR: Path = _detect_app_dir()

# Каталог встроенных read-only ресурсов (иконки и seed-справочники).
RESOURCE_DIR: Path = _detect_resource_dir(APP_DIR)

# Рабочий каталог изменяемых данных и признак резервного размещения:
# `IS_FALLBACK_WORK_DIR = True`, если каталог программы защищён от записи и
# база, настройки, отчёты и мануалы сохраняются в профиль пользователя.
WORK_DIR: Path
IS_FALLBACK_WORK_DIR: bool
WORK_DIR, IS_FALLBACK_WORK_DIR = _resolve_work_dir(APP_DIR)

# Отображаемое имя продукта и версия релиза: используются в заголовке окна,
# подписях диалогов и футере страницы «Настройки», чтобы брендинг правился
# в одном месте.
APP_NAME: str = "PrintDoctor"
APP_VERSION: str = "1.2.4"

# Таймаут HTTP-запросов к встроенному веб-серверу (EWS) принтера, секунды
EWS_TIMEOUT: int = 10

# Карта известных эндпоинтов EWS (заполняется на следующих этапах)
SNAPSHOT_ENDPOINTS: dict[str, str] = {}

# Справочник известных кодов событий/ошибок (заполняется на следующих этапах)
KNOWN_CODES: dict[str, str] = {}

# Префиксы кодов журнала, которые не считаются аппаратными ошибками:
# «10.» — расходные материалы (неоригинальный картридж, ошибка чипа,
# низкий уровень тонера), «41.03» — несовпадение формата бумаги в лотке
# и в задании печати. Такие коды исключаются из аналитики ошибок и из
# расчёта плотности «Ошибок / 1 000 стр.».
IGNORED_ERROR_PREFIXES: tuple[str, ...] = ("10.", "41.03")

# Русские названия групп аппаратных ошибок HP: префикс кода → узел.
# Используются в аналитике (`storage.db.get_period_analytics`) и в окне
# «История и Дельта», чтобы рядом с кодом показывать причину отказа.
HP_ERROR_CATEGORIES: dict[str, str] = {
    "13.01": "Замятие в лотке / ролики подачи",
    "13.B2": "Замятие в лотке / ролики подачи",
    "13.05": "Замятие в узле термозакрепления (печка)",
    "13.B9": "Замятие в узле термозакрепления (печка)",
    "13.20": "Замятие в дуплексе",
    "50.": "Ошибка печки (фьюзера)",
    "51.": "Ошибка блока лазера / сканера луча",
    "52.": "Ошибка блока лазера / сканера луча",
    "30.01": "Ошибка сканера (ADF / планшет)",
}

# Начальный последний октет диапазона поиска принтеров в подсети офиса.
# Вместе с `PRINTER_SCAN_COUNT` задаёт глубину сканирования сети: значения
# правятся на странице «Настройки» в блоке «Параметры сетевого сканера»
# (`start_octet` / `scan_count` в `data/user_settings.json`).
PRINTER_START_OCTET: int = 50

# Количество последовательных IP-адресов для опроса (по умолчанию .50–.53)
PRINTER_SCAN_COUNT: int = 4

# Очищать таблицу результатов сетевого сканера перед каждым новым сканом.
# Значение по умолчанию используется `config.user_settings.UserSettings`,
# поэтому флажок «Очищать таблицу перед новым сканом» сохраняется в
# `data/user_settings.json` под ключом `auto_clear_scan_table`; при снятом
# флажке новые строки дописываются к уже найденным устройствам.
AUTO_CLEAR_SCAN_TABLE: bool = True

# Путь к таблице локаций (реестру офисов) по умолчанию.
# Абсолютный путь от `WORK_DIR`: в портативной сборке файл лежит рядом с
# `.exe`, а при защищённом от записи каталоге программы — в профиле
# пользователя, поэтому относительный путь `data/offices.csv` не зависел бы
# от рабочего каталога процесса и терялся при запуске из ярлыка.
OFFICES_FILE_PATH: Path = WORK_DIR / "data" / "offices.csv"

# Путь к файлу базы данных парка принтеров (SQLite) по умолчанию
DB_FILE_PATH: Path = WORK_DIR / "data" / "printdoctor.db"

# Каталог PDF-сервис-мануалов (Этап 3.0). Папка лежит рядом с `.exe`
# (`WORK_DIR / "manuals"`), пополняется инженером вручную и в дистрибутив
# PyInstaller не включается: `PrintDoctor.spec` исключает её как данные
# пользователя, поэтому мануалы не попадают в `_internal/`.
MANUALS_DIR: Path = WORK_DIR / "manuals"

# Путь к полнотекстовому индексу сервис-мануалов (SQLite FTS5).
# Файл создаётся автоматически при первом индексировании папки `manuals/`
# (`storage.manuals_db.index_manuals_dir`).
MANUALS_DB_PATH: Path = WORK_DIR / "data" / "manuals.db"

# Каталог текстовых отчётов диагностики по умолчанию
REPORTS_DIR: Path = WORK_DIR / "reports"

# Путь к файлу пользовательских настроек (правится окном «Настройки»).
# Файл лежит в рабочем каталоге (`WORK_DIR`), поэтому настройки сохраняются
# и в исходном дереве проекта, и в сборке PyInstaller рядом с `.exe`, и в
# профиле пользователя, когда каталог программы защищён от записи.
USER_SETTINGS_FILE: Path = WORK_DIR / "data" / "user_settings.json"

# Каталог статических ресурсов интерфейса (иконки боковой панели, картинки).
# Ресурсы только читаются, поэтому берутся из `RESOURCE_DIR` (`sys._MEIPASS`).
ASSETS_DIR: Path = RESOURCE_DIR / "assets"

# Каталог PNG-иконок панели навигации: файлы генерируются скриптом
# `scripts/build_icons.py` в двух вариантах оформления — `*_light.png`
# (тёмный штрих для светлой темы) и `*_dark.png` (светлый штрих для тёмной).
ICONS_DIR: Path = ASSETS_DIR / "icons"

# Многослойная иконка приложения (16/32/48/256 px) для заголовка окна и
# панели задач Windows.
APP_ICON_FILE: Path = ICONS_DIR / "app_icon.ico"

# Мини-логотип 32×32 px для заголовка боковой панели.
APP_LOGO_FILE: Path = ICONS_DIR / "logo_32.png"

# Встроенный seed-справочник нормативов моделей HP (read-only ресурс).
# Локальный самообучающийся реестр `data/model_specs.json` остаётся в
# `WORK_DIR`, потому что приложение дописывает в него новые модели.
DEFAULT_MODEL_SPECS_FILE: Path = (
    RESOURCE_DIR / "config" / "default_model_specs.json"
)

# Ключевые слова заголовков веб-интерфейсов, которые НЕ являются принтерами:
# IP-камеры, видеорегистраторы, сетевое оборудование и гипервизоры. Такой
# `<title>` никогда не принимается за модель принтера, поэтому тестовые
# устройства (например, «NETSurveillance WEB» на порту 80) не попадают в базу.
NON_PRINTER_KEYWORDS: tuple[str, ...] = (
    "netsurveillance",
    "camera",
    "ipcam",
    "ipcamera",
    "dvr",
    "nvr",
    "hikvision",
    "dahua",
    "router",
    "routeros",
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
