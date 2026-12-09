# storage/db.py
"""Постоянное хранилище парка принтеров PrintDoctor в SQLite.

Модуль реализует слой хранения этапа 2.3: текущее состояние известных
аппаратов (`devices`), историю успешных опросов (`snapshots`),
дедуплицированный журнал ошибок (`device_events`) и учёт пропущенных
сканирований для аппаратов, которые перестали отвечать.

Устройство идентифицируется в порядке приоритета: серийный номер →
MAC-адрес → IP (`sn:` / `mac:` / `ip:`). Если аппарат раньше был известен
только по MAC или IP, при появлении серийного номера история переносится
на постоянный ключ, поэтому смена адреса не разрывает статистику.

Путь к базе по умолчанию берётся из пользовательских настроек
(`config.user_settings.load_user_settings`), поэтому окно «Настройки»
переключает файл базы для всех вызовов хранилища. Для файлов на сетевых
ресурсах (UNC-путь или подключённый сетевой диск) журнал SQLite
переключается с `WAL` на `DELETE`, а таймаут блокировки повышается до
15 секунд — база остаётся работоспособной в общей папке SMB.

Схема версионируется через `PRAGMA user_version` (`_SCHEMA_VERSION`):
миграции и перенос старой схемы выполняются один раз, а при совпадении
версии `_ensure_schema` сразу возвращает управление. Дописывание колонок
через `ALTER TABLE ... ADD COLUMN` терпимо к ошибке «duplicate column»,
если миграцию одновременно запустили два рабочих места, а откат и
закрытие соединения в `_session` защищены от `sqlite3.Error`: недоступный
сетевой файл не превращает исходную ошибку операции в ошибку очистки.

Признак `devices.is_supported` вычисляется функцией
`evaluate_model_support`: он помечает модели, для которых парсер EWS
получил неполную телеметрию, чтобы их можно было отфильтровать в окне
«База принтеров» и в сводке Excel.

Колонка `devices.notes` хранит комментарий инженера к аппарату (правится
кнопкой «Комментарий» окна базы, `update_device_notes`), а
`devices.is_archived` — автоматический архив: аппарат, пропустивший
`ARCHIVE_MISSED_THRESHOLD` (10) сканирований подряд, скрывается из
`list_devices`, но возвращается в список сразу после успешного опроса.

Если модель не распознана, но аппарат прислал телеметрию или оставил
журнал `device_events`, в списке устройств и рейтинге «Топ-5»
показывается `UNKNOWN_MODEL` («Неизвестная модель») — строки без названия
не выпадают из интерфейса. При пустом или нулевом `last_page_count`
общий пробег (`total_pages`) берётся как максимум `event_page_count` из
`device_events`.

Не-принтеры (IP-камеры, видеорегистраторы, сетевое оборудование —
`NON_PRINTER_KEYWORDS`) удаляются из базы функцией
`purge_non_printer_devices`, которая вызывается при инициализации файла и
при каждом чтении списка аппаратов: записи вида «NETSurveillance WEB» не
остаются ни в таблице, ни в истории.

Аналитика периода (`get_period_analytics`) исключает информационные коды
`IGNORED_ERROR_PREFIXES` (`10.` — расходники, `41.03` — несовпадение
формата бумаги) и считает плотность аппаратных ошибок «Ошибок /
1 000 стр.» (`errors_per_1k`) для аппаратов с пробегом от 200 страниц;
коды расшифровываются русскими названиями узлов из `HP_ERROR_CATEGORIES`.

Виртуальный счётчик печки хранится в колонках `devices.fuser_reset_pages`
и `devices.fuser_limit`: процедура `record_fuser_maintenance` фиксирует
выполненное ТО (обнуляет счётчик и дописывает дату в комментарий), а
`compute_device_health_metrics` считает остаток ресурса печки, прогноз
месячной нагрузки `load_ratio` и подсказку о ротации парка по нормативам
модели из `config.model_specs`.

Светофор филиалов (`get_branch_traffic_light`) группирует активные
аппараты по коду офиса и выставляет `RED` (`КРИТИЧНО`) при пропусках
сканирований, критичных ошибках `50./51./52.` и высокой плотности ошибок,
`YELLOW` (`ВНИМАНИЕ`) — при перегрузе, низком ресурсе печки или тонера и
замятиях лотка, `GREEN` (`НОРМА`) — когда проблем нет.

Счётчик страниц защищён от обнуления (v1.2.3). Коннекторы отдают `None`,
когда OID/XML-тег пробега отсутствует, недоступен или аппарат отвечает
только по TCP 9100 (глубокий сон), поэтому запись `devices.last_page_count`
не затирается нулём: `_keep_known_page_count` сохраняет прежнее
положительное значение, если серийный номер не изменился. В историю
`snapshots` не попадают строки с `page_count <= 0` — неизвестное показание
пишется как `NULL`. Дельта `+Δ` считается только между двумя валидными
положительными показаниями (`compute_page_delta`) и не бывает ни
отрицательной (`-22 606`), ни ложновысокой (`+1 998` после сброса в ноль).
Одноразовая процедура `_repair_page_count_anomalies` (версия схемы 2)
восстанавливает последний известный положительный пробег на записях
аппаратов и обнуляет нулевые точки истории; повторный запуск безопасен.

Все операции потокобезопасны: записи сериализуются модульной блокировкой,
каждый вызов открывает короткоживущее соединение. `print()` и `input()`
не используются — модуль ничего не выводит, результаты возвращаются
вызывающему коду.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from config.model_specs import get_or_register_model_spec
from config.settings import (
    ARCHIVE_MISSED_THRESHOLD,
    DB_FILE_PATH,
    HP_ERROR_CATEGORIES,
    IGNORED_ERROR_PREFIXES,
    NON_PRINTER_KEYWORDS,
)
from config.user_settings import load_user_settings

if TYPE_CHECKING:
    from connectors.registry import PrinterScanResult

# Путь к базе данных по умолчанию (алиас Этапа 1.x для внешних вызовов).
DEFAULT_DB_PATH: Path = DB_FILE_PATH

# Статусы устройства в таблице `devices`.
STATUS_ONLINE: str = "ONLINE"
STATUS_OFFLINE: str = "OFFLINE"

# Название модели, которую парсер EWS не смог распознать.
UNKNOWN_MODEL: str = "Неизвестная модель"

# Известные частично поддержанные модели: EWS не отдаёт им счётчик страниц.
_PARTIAL_MODELS: tuple[str, ...] = ("137fnw", "135w", "135a", "107a")

# Префиксы ключей устройства в порядке приоритета идентификации.
_SN_PREFIX: str = "sn:"
_MAC_PREFIX: str = "mac:"
_IP_PREFIX: str = "ip:"

# Нулевые плейсхолдеры MAC, которые не идентифицируют устройство.
_ZERO_MACS: frozenset[str] = frozenset(
    {"00:00:00:00:00:00", "00-00-00-00-00-00", "000000000000"}
)

# Таймаут ожидания освобождения файла базы другим соединением, секунды.
_BUSY_TIMEOUT_SECONDS: float = 5.0

# Таймаут ожидания для базы на сетевом ресурсе (SMB/UNC), секунды.
_NETWORK_BUSY_TIMEOUT_SECONDS: float = 15.0

# Признак сетевого диска Windows (`DRIVE_REMOTE`).
_DRIVE_TYPE_REMOTE: int = 4

# Идентификаторы чёрного картриджа в снимке состояния (ключи тонера).
_BLACK_CONSUMABLE_KEYS: tuple[str, ...] = ("black", "k", "blk")

# Префикс информационных кодов расходных материалов (не аппаратные ошибки).
_CONSUMABLE_CODE_PREFIX: str = "10."

# Минимальный пробег аппарата в периоде (страниц), при котором считается
# плотность аппаратных ошибок «Ошибок / 1 000 стр.». Для меньших значений
# метрика не показательна и в окне «История и Дельта» выводится прочерк.
_DENSITY_MIN_PAGES: int = 200

# Текст отметки в комментарии аппарата при выполненном ТО печки.
_FUSER_NOTE_TEXT: str = "Выполнено ТО / замена печки"

# Формат даты в отметке о выполненном ТО (`[ДД.ММ.ГГГГ]`).
_NOTE_DATE_FORMAT: str = "%d.%m.%Y"

# Префиксы критичных кодов ошибок, переводящих филиал в состояние «КРИТИЧНО».
_CRITICAL_ERROR_PREFIXES: tuple[str, ...] = ("50.", "51.", "52.")

# Коды замятий лотка подачи (жёлтый уровень светофора филиалов).
_TRAY_JAM_CODES: tuple[str, ...] = ("13.01", "13.B2")

# Порог пропущенных сканирований для красного уровня светофора.
_TRAFFIC_RED_MISSED_SCANS: int = 3

# Порог плотности аппаратных ошибок «Ошибок / 1 000 стр.» для красного уровня.
_TRAFFIC_RED_DENSITY: float = 5.0

# Порог перегрузки (прогноз нагрузки к рекомендованному объёму) — жёлтый.
_TRAFFIC_YELLOW_LOAD_RATIO: float = 1.5

# Порог остатка ресурса печки (%), ниже которого филиал получает «ВНИМАНИЕ».
_TRAFFIC_YELLOW_FUSER_PCT: float = 15.0

# Порог остатка чёрного тонера (%), ниже которого филиал получает «ВНИМАНИЕ».
_TRAFFIC_YELLOW_TONER: int = 15

# Русские подписи цветов светофора филиалов.
_TRAFFIC_LABELS: dict[str, str] = {
    "RED": "КРИТИЧНО",
    "YELLOW": "ВНИМАНИЕ",
    "GREEN": "НОРМА",
}

# Порядок сортировки светофора: критичные филиалы выводятся первыми.
_TRAFFIC_ORDER: dict[str, int] = {"RED": 0, "YELLOW": 1, "GREEN": 2}

# Условный код офиса для аппаратов без локации.
_NO_OFFICE_CODE: str = "БЕЗ ОФИСА"

# Подпись филиала, у которого не обнаружено проблем.
_TRAFFIC_OK_TEXT: str = "Проблем не выявлено"

# Версия схемы базы в `PRAGMA user_version`. Повышается при каждом
# изменении набора колонок: при совпадении версии `_ensure_schema`
# возвращается сразу, без повторного создания таблиц и миграций.
# Версия 2 (v1.2.3) добавила одноразовую очистку аномальных нулевых
# показаний счётчика страниц (`_repair_page_count_anomalies`).
_SCHEMA_VERSION: int = 2

# SQL создания таблиц и индексов (выполняется при каждом открытии базы).
_SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS devices (
        device_key TEXT PRIMARY KEY,
        serial_number TEXT,
        mac_address TEXT,
        model TEXT,
        product_number TEXT,
        firmware TEXT,
        hostname TEXT,
        last_office_code TEXT,
        last_ip TEXT,
        last_status TEXT NOT NULL,
        last_online_at TEXT NOT NULL,
        missed_scans INTEGER NOT NULL DEFAULT 0,
        last_new_events INTEGER NOT NULL DEFAULT 0,
        last_page_count INTEGER,
        last_toner_black INTEGER,
        last_jams_total INTEGER,
        is_supported INTEGER NOT NULL DEFAULT 1,
        notes TEXT NOT NULL DEFAULT '',
        is_archived INTEGER NOT NULL DEFAULT 0,
        fuser_reset_pages INTEGER NOT NULL DEFAULT 0,
        fuser_limit INTEGER NOT NULL DEFAULT 0,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_key TEXT NOT NULL,
        office_code TEXT,
        ip TEXT NOT NULL,
        scanned_at TEXT NOT NULL,
        page_count INTEGER,
        duplex_sheets INTEGER,
        copy_pages INTEGER,
        scan_total INTEGER,
        toner_black INTEGER,
        jams_total INTEGER,
        raw_json TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS device_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_key TEXT NOT NULL,
        event_code TEXT NOT NULL,
        event_page_count INTEGER NOT NULL DEFAULT 0,
        office_code TEXT,
        ip TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        UNIQUE(device_key, event_code, event_page_count)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_snapshots_device "
    "ON snapshots(device_key, scanned_at)",
    "CREATE INDEX IF NOT EXISTS idx_devices_ip ON devices(last_ip)",
    "CREATE INDEX IF NOT EXISTS idx_events_device "
    "ON device_events(device_key)",
)

# Обновление строки устройства при ONLINE-опросе. Счётчик страниц
# обновляется только положительным показанием: вызывающий код
# (`_keep_known_page_count`) передаёт `None`, если аппарат не отдал пробег,
# и `COALESCE` сохраняет накопленное значение. Единственное исключение —
# смена серийного номера (по адресу работает другой аппарат): тогда
# `last_page_count` записывается из ответа как есть.
_DEVICE_UPSERT_SQL: str = """
INSERT INTO devices (
    device_key, serial_number, mac_address, model, product_number, firmware,
    hostname, last_office_code, last_ip, last_status, last_online_at,
    missed_scans, last_page_count, last_toner_black, last_jams_total,
    is_supported, first_seen_at, last_seen_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
ON CONFLICT(device_key) DO UPDATE SET
    serial_number = COALESCE(excluded.serial_number, devices.serial_number),
    mac_address = COALESCE(excluded.mac_address, devices.mac_address),
    model = COALESCE(excluded.model, devices.model),
    product_number = COALESCE(excluded.product_number, devices.product_number),
    firmware = COALESCE(excluded.firmware, devices.firmware),
    hostname = COALESCE(excluded.hostname, devices.hostname),
    last_office_code = COALESCE(
        excluded.last_office_code, devices.last_office_code
    ),
    last_ip = excluded.last_ip,
    last_status = excluded.last_status,
    last_online_at = excluded.last_online_at,
    missed_scans = 0,
    last_page_count = CASE
        WHEN excluded.serial_number IS NOT NULL
            AND devices.serial_number IS NOT NULL
            AND UPPER(TRIM(excluded.serial_number))
                <> UPPER(TRIM(devices.serial_number))
        THEN excluded.last_page_count
        ELSE COALESCE(excluded.last_page_count, devices.last_page_count)
    END,
    last_toner_black = COALESCE(
        excluded.last_toner_black, devices.last_toner_black
    ),
    last_jams_total = COALESCE(
        excluded.last_jams_total, devices.last_jams_total
    ),
    is_supported = excluded.is_supported,
    is_archived = 0,
    last_seen_at = excluded.last_seen_at
"""

# Блокировка: SQLite не разделяет соединения между потоками, поэтому
# чтение и запись сериализуются внутри модуля.
_LOCK: threading.RLock = threading.RLock()


@dataclass(slots=True)
class DbSaveSummary:
    """Сводка сохранения результатов опроса в базу данных."""

    devices_updated: int = 0
    offline_marked: int = 0
    new_events: int = 0
    relocated_devices: list[str] = field(default_factory=list)


def _now_iso() -> str:
    """Вернуть текущее локальное время в ISO-8601 с точностью до секунд."""
    return datetime.now().isoformat(timespec="seconds")


def _text_or_none(value: Any) -> str | None:
    """Привести значение к строке, пустое или отсутствующее — к `None`."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int_or_none(value: Any) -> int | None:
    """Привести значение к целому числу, нечисловые значения — к `None`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _positive_int_or_none(value: Any) -> int | None:
    """Привести значение к положительному целому числу.

    Ноль, отрицательные значения и нечисловые данные означают отсутствие
    показания счётчика страниц: глубокий сон аппарата (открыт только порт
    9100), закрытый паролем EWS или отсутствующий OID/XML-тег пробега.
    Такие значения возвращаются как `None`, чтобы не обнулять накопленный
    пробег и не создавать аномальных точек истории.
    """
    number = _int_or_none(value)
    if number is None or number <= 0:
        return None
    return number


def compute_page_delta(previous_pages: Any, current_pages: Any) -> int:
    """Посчитать безопасную дельту пробега между двумя показаниями.

    Прирост считается только между двумя валидными положительными
    показаниями счётчика (`previous_pages > 0`). Если предыдущее показание
    пустое или нулевое (первый валидный опрос после глубокого сна либо
    пустой строки истории) или текущее показание недоступно, переход даёт
    `0` — так не появляются ложные всплески `+1 998` после нуля и падения
    `-22 606` при обнулении счётчика. Если `0 < current_pages <
    previous_pages` (редкая замена платы форматтера), дельта тоже
    обнуляется вместо отрицательного числа.
    """
    previous = _positive_int_or_none(previous_pages)
    current = _positive_int_or_none(current_pages)
    if previous is None or current is None:
        return 0
    return max(0, current - previous)


def _row_value(row: Any, key: str, fallback: Any = None) -> Any:
    """Прочитать поле строки `devices` из `dict` или `sqlite3.Row`.

    Унифицирует доступ к строке в функциях, которые получают как словарь
    из `list_devices`, так и `sqlite3.Row` из запроса: отсутствующее поле
    возвращает значение `fallback`, а не выбрасывает исключение.
    """
    if isinstance(row, dict):
        return row.get(key, fallback)
    if isinstance(row, sqlite3.Row):
        keys = row.keys()
        return row[key] if key in keys else fallback
    return fallback


def _device_model_label(
    model: Any,
    has_events: bool,
    has_telemetry: bool,
) -> str | None:
    """Вернуть подпись модели аппарата, заполнив пустое название.

    Если модель не распознана, но аппарат оставил журнал событий
    (`device_events`) или телеметрию опроса, вместо пустой строки
    возвращается `UNKNOWN_MODEL` («Неизвестная модель»): строка списка
    устройств и рейтинга «Топ-5» всегда остаётся подписанной. Для записи
    без единого признака опроса возвращается `None` — интерфейс показывает
    прочерк.
    """
    text = _text_or_none(model)
    if text is not None:
        return text
    if has_events or has_telemetry:
        return UNKNOWN_MODEL
    return None


def _device_has_telemetry(device: Any) -> bool:
    """Проверить, что аппарат отдал телеметрию при успешном опросе.

    Признаками телеметрии считаются заполненные счётчики
    (`last_page_count`, `last_toner_black`, `last_jams_total`) и поля
    идентификации из EWS (`serial_number`, `firmware`, `product_number`,
    `hostname`). Функция нужна для подстановки `UNKNOWN_MODEL` в списке
    устройств и в рейтинге «Топ-5».
    """
    for key in ("last_page_count", "last_toner_black", "last_jams_total"):
        if _int_or_none(_row_value(device, key)) is not None:
            return True
    for key in ("serial_number", "firmware", "product_number", "hostname"):
        if _text_or_none(_row_value(device, key)) is not None:
            return True
    return False


def _toner_black(snapshot: dict[str, Any]) -> int | None:
    """Достать уровень чёрного картриджа (в процентах) из снимка состояния.

    Поддерживаются ключи `black`, `k`, `blk`; значение берётся из поля
    `level` словаря расходного материала либо из самого значения.
    """
    toner = snapshot.get("toner") or {}
    if not isinstance(toner, dict):
        return None

    for key in _BLACK_CONSUMABLE_KEYS:
        for consumable_id, info in toner.items():
            if str(consumable_id).strip().lower() != key:
                continue
            if isinstance(info, dict):
                level = _int_or_none(info.get("level"))
            else:
                level = _int_or_none(info)
            if level is not None:
                return level
    return None


def _normalize_mac(mac_address: Any) -> str | None:
    """Нормализовать MAC-адрес и отбросить нулевые плейсхолдеры.

    Значение приводится к верхнему регистру, разделители сохраняются как
    есть. Адреса из одних нулей (`00:00:00:00:00:00` и его варианты) не
    идентифицируют устройство и возвращают `None`.
    """
    text = _text_or_none(mac_address)
    if text is None:
        return None
    upper = text.upper()
    digits = upper.replace(":", "").replace("-", "")
    if upper in _ZERO_MACS or not digits.strip("0"):
        return None
    return upper


def resolve_device_key(
    serial_number: Any,
    mac_address: Any,
    ip: Any,
) -> str | None:
    """Определить ключ устройства по приоритету S/N → MAC → IP.

    Серийный номер нормализуется в верхний регистр и даёт постоянный ключ
    `sn:...`. При его отсутствии используется MAC-адрес (`mac:...`), а для
    аппаратов без этих данных — IP-адрес (`ip:...`). Если ни одно поле не
    заполнено, возвращается `None`.
    """
    serial = _text_or_none(serial_number)
    if serial is not None:
        return f"{_SN_PREFIX}{serial.upper()}"
    mac = _normalize_mac(mac_address)
    if mac is not None:
        return f"{_MAC_PREFIX}{mac}"
    address = _text_or_none(ip)
    if address is not None:
        return f"{_IP_PREFIX}{address}"
    return None


def resolve_db_path(db_path: Path | str | None = None) -> Path:
    """Вернуть активный путь к базе принтеров.

    Если явный путь не передан, используется `db_path` из
    пользовательских настроек (`data/user_settings.json`), поэтому смена
    расположения базы в окне «Настройки» сразу действует во всех вызовах
    хранилища. Явный аргумент всегда имеет приоритет.
    """
    if db_path is None:
        return Path(load_user_settings().db_path)
    return Path(db_path)


def _drive_is_remote(drive: str) -> bool:
    """Проверить, что диск подключён как сетевой ресурс Windows.

    Используется `GetDriveTypeW`: значение `DRIVE_REMOTE` (4) означает
    подключённый сетевой диск (`Z:` → `\\\\server\\share`). На платформах
    без Win32 API и при любой ошибке вызова возвращается `False`.
    """
    if not hasattr(ctypes, "windll"):
        return False
    try:
        root = drive if drive.endswith("\\") else f"{drive}\\"
        return int(ctypes.windll.kernel32.GetDriveTypeW(root)) == (
            _DRIVE_TYPE_REMOTE
        )
    except (AttributeError, OSError, ValueError):
        return False


def _is_network_path(db_path: Path) -> bool:
    """Определить, лежит ли файл базы на сетевом ресурсе (SMB/UNC).

    Сетевым считается путь, начинающийся с `\\\\` или `//`, путь, который
    после разрешения (`resolve`) превращается в UNC-адрес, а также файл
    на подключённом сетевом диске Windows (`DRIVE_REMOTE`).
    """
    text = str(db_path)
    if text.startswith(("\\\\", "//")):
        return True
    try:
        resolved = str(Path(db_path).resolve())
    except (OSError, RuntimeError):
        resolved = text
    if resolved.startswith(("\\\\", "//")):
        return True
    drive, _rest = os.path.splitdrive(resolved or text)
    if not drive:
        return False
    return _drive_is_remote(drive)


def _connect(db_path: Path) -> sqlite3.Connection:
    """Открыть соединение с базой, создав каталог `data/` при необходимости.

    Для локального файла база работает в режиме WAL (рядом появляются
    файлы `*.db-wal` и `*.db-shm`), ожидание снятия блокировки ограничено
    `_BUSY_TIMEOUT_SECONDS`. Для сетевой папки (SMB/UNC) WAL не
    используется: журнал переключается в `DELETE`, а таймаут ожидания
    блокировки поднимается до `_NETWORK_BUSY_TIMEOUT_SECONDS`, чтобы
    несколько рабочих мест могли безопасно писать в общий файл базы.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    network = _is_network_path(path)
    timeout = (
        _NETWORK_BUSY_TIMEOUT_SECONDS if network else _BUSY_TIMEOUT_SECONDS
    )
    connection = sqlite3.connect(path, timeout=timeout)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    connection.execute(
        "PRAGMA journal_mode = " + ("DELETE" if network else "WAL")
    )
    return connection


@contextmanager
def _session(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть соединение с актуальной схемой и управлять транзакцией.

    Схема создаётся (и при необходимости мигрируется со старой версии)
    перед выполнением операции. Изменения фиксируются при успешном
    завершении блока, при любой ошибке выполняется откат. Откат и
    закрытие соединения обёрнуты в `try/except sqlite3.Error`: на сетевом
    файле (SMB/UNC) соединение может быть уже разорвано, и ошибка очистки
    не должна подменять исходное исключение операции.
    """
    connection = _connect(db_path)
    try:
        _ensure_schema(connection)
        yield connection
        connection.commit()
    except Exception:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    """Вернуть имена колонок таблицы (пустое множество, если её нет)."""
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


def _add_device_column(
    connection: sqlite3.Connection,
    definition: str,
) -> None:
    """Дописать колонку в таблицу `devices`, игнорируя её дубликат.

    `definition` — описание колонки без `ALTER TABLE` (например,
    `notes TEXT NOT NULL DEFAULT ''`). Если колонка уже существует
    (миграцию одновременно выполнило второе рабочее место на общем
    SMB-файле либо версия схемы ещё не повышена), SQLite отвечает ошибкой
    «duplicate column name» — она подавляется. Остальные
    `sqlite3.OperationalError` (битый файл, нет прав, блокировка)
    пробрасываются вызывающему коду.
    """
    try:
        connection.execute(
            f"ALTER TABLE devices ADD COLUMN {definition}"
        )
    except sqlite3.OperationalError as exc:
        if "duplicate column" in str(exc).lower():
            return
        raise


def _migrate_devices_columns(connection: sqlite3.Connection) -> None:
    """Дополнить таблицу `devices` колонками новых этапов без потери данных.

    Проверка безопасна для существующих файлов `printdoctor.db`: если
    колонки ещё нет, она добавляется через `ALTER TABLE ... ADD COLUMN`
    со значением по умолчанию, поэтому накопленная история устройств и
    снимков сохраняется. `last_new_events` помечает количество новых
    ошибок последнего опроса, `is_supported` — полную поддержку модели
    парсером EWS (по умолчанию `1`, чтобы старые записи не отбрасывались),
    `notes` — комментарий инженера к аппарату (пустая строка по умолчанию),
    `is_archived` — автоматический архив после
    `ARCHIVE_MISSED_THRESHOLD` пропущенных сканирований (по умолчанию `0`),
    `fuser_reset_pages` — пробег на момент последнего ТО печки,
    `fuser_limit` — индивидуальный ресурс печки аппарата (страниц).

    Дубликаты колонок не считаются ошибкой (`_add_device_column`): на
    общем SMB-файле два рабочих места могут выполнить миграцию
    одновременно.
    """
    if not _table_columns(connection, "devices"):
        return
    _add_device_column(
        connection, "last_new_events INTEGER NOT NULL DEFAULT 0"
    )
    _add_device_column(
        connection, "is_supported INTEGER NOT NULL DEFAULT 1"
    )
    _add_device_column(
        connection, "notes TEXT NOT NULL DEFAULT ''"
    )
    _add_device_column(
        connection, "is_archived INTEGER NOT NULL DEFAULT 0"
    )
    _add_device_column(
        connection, "fuser_reset_pages INTEGER NOT NULL DEFAULT 0"
    )
    _add_device_column(
        connection, "fuser_limit INTEGER NOT NULL DEFAULT 0"
    )


def _rename_legacy_snapshots(connection: sqlite3.Connection) -> None:
    """Переименовать таблицу снимков старой схемы перед миграцией.

    На Этапе 1.x таблица `snapshots` хранила `timestamp`/`events_json` и не
    содержала ключа устройства. Если обнаружена такая схема, таблица
    переименовывается в `snapshots_legacy`, а её данные затем переносятся
    в новые таблицы `devices`, `snapshots` и `device_events`.
    """
    columns = _table_columns(connection, "snapshots")
    if not columns or "device_key" in columns:
        return
    if _table_columns(connection, "snapshots_legacy"):
        connection.execute("DROP TABLE snapshots_legacy")
    connection.execute("ALTER TABLE snapshots RENAME TO snapshots_legacy")


def _repair_page_count_anomalies(connection: sqlite3.Connection) -> int:
    """Починить историю и записи аппаратов с обнулённым пробегом.

    Процедура идемпотентна: повторный запуск не находит работы и ничего не
    меняет. Выполняется один раз при миграции схемы до версии 2
    (`_ensure_schema`), чтобы накопленные ранее «нулевые» записи не
    продолжали ломать дельту `+Δ`:

    1. строки `snapshots` с `page_count <= 0` (аномальные нулевые точки,
       записанные после валидного показания) обнуляются в `NULL` — в
       расчёте дельты они больше не участвуют, а остальная телеметрия
       опроса остаётся на месте;
    2. если у аппарата `devices.last_page_count` пуст или равен нулю, а в
       истории снимков либо в журнале `device_events` есть положительный
       пробег, восстанавливается последнее известное положительное
       значение `total_pages` — счётчик парка не остаётся нулевым.

    Возвращает число восстановленных записей аппаратов.
    """
    connection.execute(
        "UPDATE snapshots SET page_count = NULL "
        "WHERE page_count IS NOT NULL AND page_count <= 0"
    )

    restored: int = 0
    rows = connection.execute(
        "SELECT device_key, last_page_count FROM devices"
    ).fetchall()
    for row in rows:
        if _positive_int_or_none(row["last_page_count"]) is not None:
            continue
        device_key = str(row["device_key"])
        # Последнее валидное показание истории снимков.
        snapshot = connection.execute(
            "SELECT page_count FROM snapshots WHERE device_key = ? "
            "AND page_count > 0 ORDER BY id DESC LIMIT 1",
            (device_key,),
        ).fetchone()
        pages = (
            _positive_int_or_none(snapshot["page_count"])
            if snapshot is not None
            else None
        )
        if pages is None:
            # Резерв — максимальный пробег из журнала ошибок: счётчик на
            # момент ошибки не меньше фактического пробега аппарата.
            event = connection.execute(
                "SELECT MAX(event_page_count) AS pages FROM device_events "
                "WHERE device_key = ? AND event_page_count > 0",
                (device_key,),
            ).fetchone()
            pages = (
                _positive_int_or_none(event["pages"])
                if event is not None
                else None
            )
        if pages is None:
            continue
        connection.execute(
            "UPDATE devices SET last_page_count = ? WHERE device_key = ?",
            (pages, device_key),
        )
        restored += 1
    return restored


def repair_page_count_anomalies(db_path: Path | None = None) -> int:
    """Восстановить пробег аппаратов и вычистить нулевые точки истории.

    Публичная обёртка одноразовой миграции
    `_repair_page_count_anomalies`: вызывается автоматически при
    инициализации базы версии 2, но может быть запущена повторно вручную
    (например, после восстановления файла базы из резервной копии) —
    повторный запуск безопасен. Путь к базе берётся из аргумента либо из
    пользовательских настроек. Возвращает число восстановленных записей
    аппаратов.
    """
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        return _repair_page_count_anomalies(connection)


def _ensure_schema(connection: sqlite3.Connection) -> None:
    """Создать таблицы и индексы, при необходимости перенести старую схему.

    Быстрый путь: если `PRAGMA user_version` уже равен `_SCHEMA_VERSION`,
    функция сразу возвращает управление — повторное выполнение
    `CREATE TABLE IF NOT EXISTS`, проверка колонок и перенос старой схемы
    при каждом открытии базы (в том числе в общей папке SMB) не нужны.
    При несовпадении версии выполняется полная инициализация, после чего
    версия схемы записывается в заголовок файла базы. В версии 2 в
    медленном пути один раз выполняется очистка аномальных нулевых
    показаний счётчика страниц (`_repair_page_count_anomalies`).
    """
    version = int(
        connection.execute("PRAGMA user_version").fetchone()[0] or 0
    )
    if version == _SCHEMA_VERSION:
        return

    _rename_legacy_snapshots(connection)
    for statement in _SCHEMA_SQL:
        connection.execute(statement)
    _migrate_devices_columns(connection)
    _import_legacy_snapshots(connection)
    # Одноразовая очистка аномальных нулевых показаний счётчика страниц
    # (v1.2.3): восстановление пробега на записях аппаратов и удаление
    # нулевых точек истории, из-за которых дельта давала `-22 606` и
    # ложные всплески `+1 998`.
    _repair_page_count_anomalies(connection)
    connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _events_from_json(raw: Any) -> list[dict[str, Any]]:
    """Разобрать JSON-строку журнала событий в список словарей."""
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _upsert_event(
    connection: sqlite3.Connection,
    device_key: str,
    code: str,
    page_count: int,
    office_code: str | None,
    ip: str | None,
    seen_at: str,
) -> bool:
    """Добавить событие в журнал ошибок или обновить отметку времени.

    Уникальность определяется парой «код + счётчик страниц»: повторное
    появление того же события не создаёт новую запись, а лишь обновляет
    `last_seen_at`, офис и IP. Возвращает `True`, если событие появилось
    впервые.
    """
    total_before = connection.total_changes
    connection.execute(
        "INSERT INTO device_events ("
        "device_key, event_code, event_page_count, office_code, ip, "
        "first_seen_at, last_seen_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(device_key, event_code, event_page_count) DO NOTHING",
        (device_key, code, page_count, office_code, ip, seen_at, seen_at),
    )
    if connection.total_changes > total_before:
        return True
    connection.execute(
        "UPDATE device_events SET last_seen_at = ?, "
        "office_code = COALESCE(?, office_code), ip = COALESCE(?, ip) "
        "WHERE device_key = ? AND event_code = ? AND event_page_count = ?",
        (seen_at, office_code, ip, device_key, code, page_count),
    )
    return False


def _import_legacy_snapshots(connection: sqlite3.Connection) -> None:
    """Перенести историю старой схемы в `devices`, `snapshots` и события.

    Строки `snapshots_legacy` получают ключ устройства по серийному номеру
    или IP, из них восстанавливается текущее состояние аппаратов и журнал
    ошибок из `events_json`. После успешного переноса временная таблица
    удаляется, поэтому миграция выполняется ровно один раз.
    """
    if not _table_columns(connection, "snapshots_legacy"):
        return

    rows = connection.execute(
        "SELECT id, timestamp, serial_number, ip, office_code, model, "
        "page_count, toner_black, events_json FROM snapshots_legacy "
        "ORDER BY id"
    ).fetchall()

    devices: dict[str, dict[str, Any]] = {}
    for row in rows:
        ip = _text_or_none(row["ip"])
        if ip is None:
            continue
        serial_number = _text_or_none(row["serial_number"])
        device_key = resolve_device_key(serial_number, None, ip)
        if device_key is None:
            continue

        scanned_at = _text_or_none(row["timestamp"]) or _now_iso()
        office_code = _text_or_none(row["office_code"])
        model = _text_or_none(row["model"])
        page_count = _positive_int_or_none(row["page_count"])
        toner_black = _int_or_none(row["toner_black"])

        connection.execute(
            "INSERT INTO snapshots ("
            "device_key, office_code, ip, scanned_at, page_count, toner_black"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (device_key, office_code, ip, scanned_at, page_count, toner_black),
        )

        legacy = devices.get(device_key)
        if legacy is None:
            devices[device_key] = {
                "serial_number": serial_number,
                "model": model,
                "last_office_code": office_code,
                "last_ip": ip,
                "last_online_at": scanned_at,
                "last_page_count": page_count,
                "last_toner_black": toner_black,
                "first_seen_at": scanned_at,
                "last_seen_at": scanned_at,
            }
        else:
            legacy["model"] = model or legacy["model"]
            legacy["last_office_code"] = (
                office_code or legacy["last_office_code"]
            )
            legacy["last_ip"] = ip
            legacy["last_online_at"] = scanned_at
            legacy["last_page_count"] = page_count
            legacy["last_toner_black"] = toner_black
            legacy["last_seen_at"] = scanned_at

        for event in _events_from_json(row["events_json"]):
            code = _text_or_none(event.get("code"))
            if code is None:
                continue
            _upsert_event(
                connection,
                device_key,
                code,
                _int_or_none(event.get("page_count")) or 0,
                office_code,
                ip,
                scanned_at,
            )

    for device_key, legacy in devices.items():
        connection.execute(
            "INSERT OR IGNORE INTO devices ("
            "device_key, serial_number, model, last_office_code, last_ip, "
            "last_status, last_online_at, missed_scans, last_page_count, "
            "last_toner_black, first_seen_at, last_seen_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (
                device_key,
                legacy["serial_number"],
                legacy["model"],
                legacy["last_office_code"],
                legacy["last_ip"],
                STATUS_ONLINE,
                legacy["last_online_at"],
                legacy["last_page_count"],
                legacy["last_toner_black"],
                legacy["first_seen_at"],
                legacy["last_seen_at"],
            ),
        )

    connection.execute("DROP TABLE snapshots_legacy")


def _supported_flag(
    previous: sqlite3.Row | None,
    model: str | None,
    data: dict[str, Any] | None,
) -> int:
    """Определить значение `devices.is_supported` для ONLINE-опроса.

    Если снимок явно сообщает признак поддержки (`is_supported`), он имеет
    приоритет: `False` приходит от закрытого паролем EWS (`401`/`403`).
    Для минимальных снимков без модели (глубокий сон, когда открыт только
    порт 9100) сохраняется прежний признак аппарата — сон не переводит
    поддерживаемую модель в «требует доработки». В остальных случаях
    признак вычисляет `evaluate_model_support`.
    """
    explicit = (data or {}).get("is_supported")
    if isinstance(explicit, bool):
        return 1 if explicit else 0
    if model is None and previous is not None:
        stored = _int_or_none(previous["is_supported"])
        if stored is not None:
            return stored
    return 1 if evaluate_model_support(model, data) else 0


def _snapshot_payload(data: dict[str, Any] | None) -> dict[str, Any]:
    """Извлечь из снимка состояния поля для `devices` и `snapshots`.

    Пустые и отсутствующие значения приводятся к `None`, поэтому в базе
    не появляются строки-заглушки и нулевые MAC-адреса. Счётчик страниц
    берётся только положительным (`_snapshot_page_count`): ноль от
    глубокого сна или закрытого EWS не попадает ни в `devices`, ни в
    историю `snapshots`.
    """
    snapshot = data or {}
    device_info = snapshot.get("device_info")
    info = device_info if isinstance(device_info, dict) else {}
    usage = snapshot.get("usage")
    counters = usage if isinstance(usage, dict) else {}
    jams = snapshot.get("jams")
    jam_info = jams if isinstance(jams, dict) else {}

    return {
        "serial_number": _text_or_none(info.get("serial_number")),
        "mac_address": _normalize_mac(info.get("mac_address")),
        "model": _text_or_none(snapshot.get("model")),
        "product_number": _text_or_none(info.get("product_number")),
        "firmware": _text_or_none(info.get("firmware")),
        "hostname": _text_or_none(info.get("hostname")),
        "page_count": _snapshot_page_count(snapshot),
        "duplex_sheets": _int_or_none(counters.get("duplex_sheets")),
        "copy_pages": _int_or_none(counters.get("copy_pages")),
        "scan_total": _int_or_none(counters.get("scan_total")),
        "toner_black": _toner_black(snapshot),
        "jams_total": _int_or_none(jam_info.get("total")),
    }


def _snapshot_page_count(snapshot: dict[str, Any]) -> int | None:
    """Достать счётчик страниц из снимка напрямую или из `usage.total_pages`.

    Возвращается только положительное показание: ноль и отрицательные
    значения означают, что тег/OID пробега не пришёл (глубокий сон,
    закрытый EWS), и трактуются как отсутствие данных (`None`), а не как
    реальный пробег аппарата.
    """
    page_count = _positive_int_or_none(snapshot.get("page_count"))
    if page_count is not None:
        return page_count
    usage = snapshot.get("usage")
    if isinstance(usage, dict):
        return _positive_int_or_none(usage.get("total_pages"))
    return None


def _model_is_partial(model: str) -> bool:
    """Проверить, относится ли модель к частично поддержанным (137fnw и т. п.)."""
    compact = re.sub(r"[^0-9a-z]", "", model.lower())
    return any(token in compact for token in _PARTIAL_MODELS)


def evaluate_model_support(
    model: str | None, snapshot: dict[str, Any] | None
) -> bool:
    """Оценить, полностью ли поддержана модель принтера парсером EWS.

    Возвращает `False`, если:

    1. модель пуста или равна `Неизвестная модель` — аппарат не опознан;
    2. в снимке нет критичной телеметрии одновременно: счётчика страниц,
       серийного номера и уровней тонера (значит, страницы EWS разобраны
       не полностью);
    3. модель входит в список известных частично поддержанных
       (`137fnw`, `135w`, `135a`, `107a`), а счётчик страниц отсутствует.

    Если снимок явно сообщает признак поддержки (`is_supported`), он имеет
    приоритет: `False` возвращается, когда EWS закрыт паролем (401/403) и
    телеметрия недоступна. Минимальные снимки глубокого сна такого ключа
    не содержат, поэтому прежний признак аппарата в базе сохраняется.

    В остальных случаях модель считается поддержанной и возвращается
    `True`. Результат сохраняется в `devices.is_supported` и выводится в
    колонке «Поддержка» окон базы и сводки Excel.
    """
    text = _text_or_none(model)
    if text is None or text.casefold() == UNKNOWN_MODEL.casefold():
        return False

    data = snapshot or {}
    explicit = data.get("is_supported")
    if isinstance(explicit, bool) and not explicit:
        return False

    page_count = _snapshot_page_count(data)
    info = data.get("device_info")
    serial = (
        _text_or_none(info.get("serial_number"))
        if isinstance(info, dict)
        else None
    )
    toner = data.get("toner")
    has_toner = isinstance(toner, dict) and bool(toner)

    if not page_count and serial is None and not has_toner:
        return False
    if _model_is_partial(text) and not page_count:
        return False
    return True


def _migrate_device_key(
    connection: sqlite3.Connection,
    target_key: str,
    source_key: str,
    serial_number: str | None,
) -> None:
    """Перенести историю временного ключа (`mac:`/`ip:`) в постоянный `sn:`.

    Переносятся снимки, события и строка текущего состояния, после чего
    временная запись удаляется. Если у найденного устройства уже известен
    другой серийный номер, перенос пропускается: по этому адресу или MAC
    работает другой аппарат, и его история не должна «переехать».
    """
    if source_key == target_key:
        return

    source = connection.execute(
        "SELECT * FROM devices WHERE device_key = ?", (source_key,)
    ).fetchone()
    if source is not None:
        source_serial = _text_or_none(source["serial_number"])
        if (
            source_serial is not None
            and serial_number is not None
            and source_serial.upper() != serial_number.upper()
        ):
            return

    target = connection.execute(
        "SELECT device_key FROM devices WHERE device_key = ?", (target_key,)
    ).fetchone()

    connection.execute(
        "UPDATE snapshots SET device_key = ? WHERE device_key = ?",
        (target_key, source_key),
    )

    for event in connection.execute(
        "SELECT event_code, event_page_count, office_code, ip, "
        "first_seen_at, last_seen_at FROM device_events "
        "WHERE device_key = ?",
        (source_key,),
    ).fetchall():
        connection.execute(
            "INSERT INTO device_events ("
            "device_key, event_code, event_page_count, office_code, ip, "
            "first_seen_at, last_seen_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(device_key, event_code, event_page_count) DO UPDATE "
            "SET office_code = COALESCE(excluded.office_code, office_code), "
            "ip = COALESCE(excluded.ip, ip), "
            "first_seen_at = MIN(first_seen_at, excluded.first_seen_at), "
            "last_seen_at = MAX(last_seen_at, excluded.last_seen_at)",
            (
                target_key,
                event["event_code"],
                event["event_page_count"],
                event["office_code"],
                event["ip"],
                event["first_seen_at"],
                event["last_seen_at"],
            ),
        )
    connection.execute(
        "DELETE FROM device_events WHERE device_key = ?", (source_key,)
    )

    if source is None:
        return
    if target is None:
        connection.execute(
            "UPDATE devices SET device_key = ? WHERE device_key = ?",
            (target_key, source_key),
        )
        return

    connection.execute(
        "UPDATE devices SET "
        "mac_address = COALESCE(mac_address, ?), "
        "last_page_count = CASE "
        "WHEN COALESCE(last_page_count, 0) > 0 THEN last_page_count "
        "ELSE COALESCE(?, last_page_count) END, "
        "last_toner_black = COALESCE(last_toner_black, ?), "
        "last_jams_total = COALESCE(last_jams_total, ?), "
        "notes = CASE WHEN TRIM(notes) = '' "
        "THEN COALESCE(?, '') ELSE notes END, "
        "first_seen_at = MIN(first_seen_at, ?), "
        "last_seen_at = MAX(last_seen_at, ?) "
        "WHERE device_key = ?",
        (
            source["mac_address"],
            source["last_page_count"],
            source["last_toner_black"],
            source["last_jams_total"],
            _text_or_none(source["notes"]),
            source["first_seen_at"],
            source["last_seen_at"],
            target_key,
        ),
    )
    connection.execute(
        "DELETE FROM devices WHERE device_key = ?", (source_key,)
    )


def _keep_known_page_count(
    previous: sqlite3.Row | None,
    serial_number: str | None,
    page_count: int | None,
) -> int | None:
    """Не затирать известный положительный пробег пустым или нулевым ответом.

    Глубокий сон (открыт только порт 9100), закрытый паролем EWS и
    отсутствующий тег/OID счётчика дают `None`: такое значение не должно
    обнулять ранее накопленный `devices.last_page_count` (`22 606` → `0`).
    Сохранённое положительное показание возвращается вместо пустого, если
    серийный номер аппарата не изменился. Смена S/N означает, что по этому
    адресу или MAC работает другой аппарат — тогда пробег записывается как
    есть (в том числе `None`), иначе новый аппарат унаследовал бы чужой
    счётчик.
    """
    valid_pages = _positive_int_or_none(page_count)
    if valid_pages is not None:
        return valid_pages
    if previous is None:
        return None
    stored_pages = _positive_int_or_none(previous["last_page_count"])
    if stored_pages is None:
        return None
    previous_serial = _text_or_none(previous["serial_number"])
    if (
        serial_number is not None
        and previous_serial is not None
        and serial_number.upper() != previous_serial.upper()
    ):
        return None
    return stored_pages


def _save_online_result(
    connection: sqlite3.Connection,
    ip: str,
    office_code: str | None,
    data: dict[str, Any] | None,
    events: list[dict[str, Any]],
    now: str,
    summary: DbSaveSummary,
) -> str | None:
    """Записать результат ONLINE-опроса в базу и вернуть ключ устройства.

    Выполняет определение ключа, смарт-слияние временных ключей `mac:`/`ip:`
    с постоянным `sn:`, обновление строки `devices`, добавление снимка в
    `snapshots` и запись журнала событий. Смена кода офиса (когда известны
    оба значения) фиксируется в `summary.relocated_devices`. Количество
    новых для аппарата событий сохраняется в `devices.last_new_events`,
    чтобы окно «База принтеров» показывало дельту последнего опроса.

    Счётчик страниц защищён от обнуления: пустое или нулевое показание
    (глубокий сон по TCP 9100, закрытый EWS) не затирает известный
    положительный `devices.last_page_count` (`_keep_known_page_count`), а в
    `snapshots` пишется только положительное показание — неизвестное
    остаётся `NULL`, поэтому дельта `+Δ` считается между двумя валидными
    точками (`compute_page_delta`).
    """
    payload = _snapshot_payload(data)
    device_key = resolve_device_key(
        payload["serial_number"], payload["mac_address"], ip
    )
    if device_key is None:
        return None

    serial_number = payload["serial_number"]
    if serial_number is not None:
        sources: list[str] = [f"{_IP_PREFIX}{ip}"]
        if payload["mac_address"] is not None:
            sources.insert(0, f"{_MAC_PREFIX}{payload['mac_address']}")
        for source_key in sources:
            _migrate_device_key(
                connection, device_key, source_key, serial_number
            )

    previous = connection.execute(
        "SELECT last_office_code, is_supported, serial_number, "
        "last_page_count FROM devices WHERE device_key = ?",
        (device_key,),
    ).fetchone()
    if previous is not None and office_code is not None:
        previous_office = _text_or_none(previous["last_office_code"])
        if (
            previous_office is not None
            and previous_office != office_code
            and device_key not in summary.relocated_devices
        ):
            summary.relocated_devices.append(device_key)

    # Счётчик страниц, записываемый в `devices`: пустой или нулевой ответ
    # (глубокий сон, закрытый EWS) не затирает известный положительный
    # пробег, пока серийный номер аппарата не изменился.
    page_count = _keep_known_page_count(
        previous, serial_number, payload["page_count"]
    )

    connection.execute(
        _DEVICE_UPSERT_SQL,
        (
            device_key,
            serial_number,
            payload["mac_address"],
            payload["model"],
            payload["product_number"],
            payload["firmware"],
            payload["hostname"],
            office_code,
            ip,
            STATUS_ONLINE,
            now,
            page_count,
            payload["toner_black"],
            payload["jams_total"],
            _supported_flag(previous, payload["model"], data),
            now,
            now,
        ),
    )

    # В историю `snapshots` пишется только фактически полученное показание:
    # `payload["page_count"]` уже отфильтрован (`> 0`), поэтому строк с
    # `page_count <= 0` не появляется, а неизвестный счётчик сохраняется
    # как `NULL` — остальная телеметрия опроса при этом не теряется.
    connection.execute(
        "INSERT INTO snapshots ("
        "device_key, office_code, ip, scanned_at, page_count, duplex_sheets, "
        "copy_pages, scan_total, toner_black, jams_total, raw_json"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            device_key,
            office_code,
            ip,
            now,
            payload["page_count"],
            payload["duplex_sheets"],
            payload["copy_pages"],
            payload["scan_total"],
            payload["toner_black"],
            payload["jams_total"],
            json.dumps(data or {}, ensure_ascii=False, default=str),
        ),
    )

    new_events: int = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        code = _text_or_none(event.get("code"))
        if code is None:
            continue
        if _upsert_event(
            connection,
            device_key,
            code,
            _int_or_none(event.get("page_count")) or 0,
            office_code,
            ip,
            now,
        ):
            new_events += 1

    summary.new_events += new_events
    connection.execute(
        "UPDATE devices SET last_new_events = ? WHERE device_key = ?",
        (new_events, device_key),
    )
    summary.devices_updated += 1
    return device_key


def init_db(db_path: Path | None = None) -> None:
    """Создать файл базы, таблицы и индексы, если их ещё нет.

    Путь берётся из аргумента либо из пользовательских настроек
    (`load_user_settings().db_path`). Каталог `data/` создаётся
    автоматически; если обнаружена схема Этапа 1.x, история автоматически
    переносится в новые таблицы, а отсутствующие колонки (включая
    `is_supported`) добавляются миграцией без потери данных. После
    миграции выполняется очистка не-принтеров
    (`purge_non_printer_devices`): IP-камеры и видеорегистраторы, попавшие
    в базу раньше, удаляются вместе с историей.

    При переходе схемы на версию 2 (v1.2.3) здесь же один раз выполняется
    `_repair_page_count_anomalies`: восстанавливается последний известный
    положительный пробег аппаратов, обнулённый глубоким сном, и чинятся
    нулевые точки истории (`snapshots.page_count`, `0` → `NULL`).
    """
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        _purge_non_printer_devices(connection)


def save_scan_results(
    results: list[PrinterScanResult],
    events_by_ip: dict[str, list[dict[str, Any]]] | None = None,
    db_path: Path | None = None,
) -> DbSaveSummary:
    """Сохранить результаты опроса в базу и вернуть сводку изменений.

    Путь к базе берётся из аргумента либо из пользовательских настроек.
    Сначала обрабатываются ONLINE-результаты: определяется ключ устройства,
    выполняется смарт-слияние временных ключей, обновляется строка
    `devices` (статус `ONLINE`, сброс пропусков, вычисленный признак
    `is_supported`), добавляется снимок в `snapshots` и события из
    `events_by_ip` в `device_events`.

    Затем обрабатываются OFFLINE-результаты (кроме `NO_ROUTE`): если IP
    совпадает с последним адресом известного устройства и оно не было
    ONLINE в этом пакете, статус меняется на `OFFLINE`, а `missed_scans`
    увеличивается на единицу. Как только число пропусков достигает
    `ARCHIVE_MISSED_THRESHOLD` (10), аппарат автоматически архивируется
    (`is_archived = 1`) и скрывается из окна «База принтеров», пока не
    включён флажок «Показать архив». Снимки для оффлайн-аппаратов не
    пишутся. Успешный ONLINE-опрос всегда сбрасывает `missed_scans` и
    `is_archived`, поэтому вернувшийся в сеть аппарат разархивируется сам.

    Счётчик страниц сохраняется только положительным: пустое или нулевое
    показание (глубокий сон по TCP 9100, закрытый паролем EWS) не затирает
    известный `devices.last_page_count` и не попадает в историю
    `snapshots` нулём (`_keep_known_page_count`).
    """
    summary = DbSaveSummary()
    online_keys: set[str] = set()
    events_map = events_by_ip or {}
    now = _now_iso()

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        for result in results:
            if result.status != STATUS_ONLINE:
                continue
            ip = _text_or_none(result.target.ip)
            if ip is None:
                continue
            office = getattr(result.target, "office", None)
            office_code = _text_or_none(getattr(office, "code", None))
            device_key = _save_online_result(
                connection,
                ip,
                office_code,
                result.data,
                events_map.get(ip) or [],
                now,
                summary,
            )
            if device_key is not None:
                online_keys.add(device_key)

        for result in results:
            if result.status != STATUS_OFFLINE:
                continue
            ip = _text_or_none(result.target.ip)
            if ip is None:
                continue
            rows = connection.execute(
                "SELECT device_key FROM devices WHERE last_ip = ?", (ip,)
            ).fetchall()
            for row in rows:
                device_key = str(row["device_key"])
                if device_key in online_keys:
                    continue
                cursor = connection.execute(
                    "UPDATE devices SET last_status = ?, "
                    "missed_scans = missed_scans + 1, "
                    "is_archived = CASE WHEN missed_scans + 1 >= ? "
                    "THEN 1 ELSE is_archived END, "
                    "last_seen_at = ? WHERE device_key = ?",
                    (
                        STATUS_OFFLINE,
                        ARCHIVE_MISSED_THRESHOLD,
                        now,
                        device_key,
                    ),
                )
                if cursor.rowcount > 0:
                    summary.offline_marked += 1

    return summary


def _page_deltas(connection: sqlite3.Connection) -> dict[str, int | None]:
    """Посчитать Δ пробега по двум последним валидным снимкам устройства.

    Для каждого `device_key` берутся два последних по порядку вставки
    снимка с положительным `page_count`: строки с `NULL` и `0` (глубокий
    сон, отсутствующий тег счётчика, старые аномальные точки) в расчёт не
    попадают, поэтому сброс счётчика в ноль не даёт падения `-22 606`, а
    следующий за ним опрос — ложного всплеска `+1 998`. Дельта считается
    функцией `compute_page_delta` и не бывает отрицательной. Если валидных
    показаний два и больше, прирост считается между ними; единственное
    валидное показание в истории из нескольких строк (первый опрос после
    пустой точки) даёт `0` — переход от неизвестного значения не является
    приростом. Для аппарата с одной-единственной строкой истории значение
    остаётся `None`: дельта не вычисляется.
    """
    rows = connection.execute(
        "SELECT device_key, page_count FROM snapshots "
        "ORDER BY device_key, id DESC"
    ).fetchall()

    readings: dict[str, list[int]] = {}
    totals: dict[str, int] = {}
    for row in rows:
        device_key = str(row["device_key"])
        totals[device_key] = totals.get(device_key, 0) + 1
        page_count = _positive_int_or_none(row["page_count"])
        if page_count is None:
            continue
        counts = readings.setdefault(device_key, [])
        if len(counts) < 2:
            counts.append(page_count)

    deltas: dict[str, int | None] = {}
    for device_key, total in totals.items():
        counts = readings.get(device_key) or []
        if len(counts) >= 2:
            deltas[device_key] = compute_page_delta(counts[1], counts[0])
        elif counts and total >= 2:
            deltas[device_key] = 0
        else:
            deltas[device_key] = None
    return deltas


def _event_summary(
    connection: sqlite3.Connection,
) -> tuple[set[str], dict[str, int]]:
    """Собрать ключи аппаратов с журналом ошибок и их счётчики страниц.

    Возвращает пару «множество ключей с событиями» и «максимальный
    `event_page_count` по каждому аппарату». Второй словарь служит
    резервом общего пробега (`total_pages`), когда
    `devices.last_page_count` пуст или равен нулю: счётчик страниц на
    момент ошибки не меньше фактического пробега аппарата.
    """
    rows = connection.execute(
        "SELECT device_key, MAX(event_page_count) AS pages "
        "FROM device_events GROUP BY device_key"
    ).fetchall()

    with_events: set[str] = set()
    pages: dict[str, int] = {}
    for row in rows:
        device_key = str(row["device_key"])
        with_events.add(device_key)
        value = _int_or_none(row["pages"])
        if value is not None and value > 0:
            pages[device_key] = value
    return with_events, pages


def is_consumable_event(code: str) -> bool:
    """Проверить, относится ли код журнала к расходным материалам.

    Информационные коды картриджей и тонера начинаются с «10.»:
    неоригинальный картридж (`10.4000`), ошибка памяти или чипа
    (`10.1000`, `10.3100`), неподдерживаемый картридж (`10.3300`),
    низкий уровень тонера (`10.9200`). Аппаратные ошибки — замятия
    `13.xxxx`, сканер `30.xxxx`, критические `49.xxxx` / `50.xxxx`,
    `52.xxxx`, `99.xxxx` и другие — возвращают `False`, поэтому в
    аналитике учитываются отдельно как аппаратные.
    """
    return str(code or "").strip().startswith(_CONSUMABLE_CODE_PREFIX)


def is_ignored_error(code: str) -> bool:
    """Проверить, что код журнала исключается из аппаратных ошибок.

    Исключаются информационные коды расходных материалов (`10.`) и
    несовпадение формата бумаги (`41.03`) — список `IGNORED_ERROR_PREFIXES`
    из `config.settings`. Сравнение идёт по началу кода без учёта регистра,
    поэтому `41.0300` тоже не считается аппаратной ошибкой.
    """
    text = str(code or "").strip().upper()
    if not text:
        return False
    return any(
        text.startswith(prefix.upper()) for prefix in IGNORED_ERROR_PREFIXES
    )


def error_category(code: str | None) -> str | None:
    """Вернуть русское название узла по коду аппаратной ошибки HP.

    Названия берутся из `HP_ERROR_CATEGORIES` (`config.settings`): подходит
    самый длинный префикс кода (`13.B2` важнее `13.`), регистр не
    учитывается. Для неизвестных кодов (например, `49.xxxx`) возвращается
    `None`, и в отчёте остаётся только сам код.
    """
    text = str(code or "").strip().upper()
    if not text:
        return None

    matched: str | None = None
    for prefix in HP_ERROR_CATEGORIES:
        if not text.startswith(prefix.upper()):
            continue
        if matched is None or len(prefix) > len(matched):
            matched = prefix
    return HP_ERROR_CATEGORIES[matched] if matched is not None else None


def _parse_period_date(value: str, field: str) -> datetime:
    """Разобрать дату периода в формате `ГГГГ-ММ-ДД`.

    При некорректном значении выбрасывается `ValueError` с понятным
    русским текстом, чтобы окно аналитики показало его пользователю.
    """
    text = str(value).strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"{field} должна быть в формате ГГГГ-ММ-ДД: {text!r}"
        ) from exc


def _resolve_period_bounds(
    days: int | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str | None, str | None, bool]:
    """Определить границы периода аналитики и режим «с прошлого скана».

    Возвращает кортеж `(нижняя_граница, верхняя_граница, только_два_снимка)`.
    Произвольный диапазон (`date_from` и/или `date_to`) включает полные
    сутки: с `00:00:00` даты начала по `23:59:59` даты окончания. Для
    `days=0` границы не задаются, а признак `только_два_снимка` включает
    сравнение двух последних снимков каждого аппарата. `days=None`
    означает всё время, положительное число — последние `days` дней.
    """
    lower: str | None = None
    upper: str | None = None
    previous_only: bool = False

    if date_from is not None or date_to is not None:
        if date_from is not None:
            start = _parse_period_date(date_from, "Дата начала")
            lower = start.replace(
                hour=0, minute=0, second=0, microsecond=0
            ).isoformat(timespec="seconds")
        if date_to is not None:
            end = _parse_period_date(date_to, "Дата окончания")
            upper = end.replace(
                hour=23, minute=59, second=59, microsecond=0
            ).isoformat(timespec="seconds")
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("Дата начала периода позже даты окончания")
        return lower, upper, False

    if days is None:
        return None, None, False
    if isinstance(days, bool) or not isinstance(days, int):
        raise ValueError("Количество дней периода должно быть целым числом")
    if days == 0:
        return None, None, True
    if days < 0:
        raise ValueError("Количество дней периода не может быть отрицательным")

    moment = datetime.now() - timedelta(days=days)
    return moment.isoformat(timespec="seconds"), None, False


def _load_period_snapshots(
    connection: sqlite3.Connection,
    lower: str | None,
    upper: str | None,
    previous_only: bool,
) -> dict[str, list[sqlite3.Row]]:
    """Загрузить снимки периода, сгруппированные по ключу устройства.

    В обычном режиме учитываются снимки в границах `lower`/`upper`, для
    режима «с прошлого скана» (`previous_only`) читаются все снимки, а из
    каждой группы остаются только два последних по порядку вставки.
    """
    query = (
        "SELECT device_key, office_code, ip, scanned_at, page_count "
        "FROM snapshots"
    )
    conditions: list[str] = []
    params: list[str] = []
    if not previous_only:
        if lower is not None:
            conditions.append("scanned_at >= ?")
            params.append(lower)
        if upper is not None:
            conditions.append("scanned_at <= ?")
            params.append(upper)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    if previous_only:
        query += " ORDER BY device_key, id"
    else:
        query += " ORDER BY device_key, scanned_at, id"

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in connection.execute(query, tuple(params)).fetchall():
        grouped.setdefault(str(row["device_key"]), []).append(row)

    if previous_only:
        return {key: items[-2:] for key, items in grouped.items() if items}
    return grouped


def _load_period_events(
    connection: sqlite3.Connection,
    lower: str | None,
    upper: str | None,
) -> dict[str, list[sqlite3.Row]]:
    """Загрузить события периода, сгруппированные по ключу устройства.

    Событие относится к периоду по времени последнего появления
    (`last_seen_at`): учитываются ошибки, актуальные в выбранном
    интервале, а давно исправленные в дельту не попадают.
    """
    query = (
        "SELECT device_key, event_code, office_code, last_seen_at "
        "FROM device_events"
    )
    conditions: list[str] = []
    params: list[str] = []
    if lower is not None:
        conditions.append("last_seen_at >= ?")
        params.append(lower)
    if upper is not None:
        conditions.append("last_seen_at <= ?")
        params.append(upper)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY device_key, id"

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in connection.execute(query, tuple(params)).fetchall():
        grouped.setdefault(str(row["device_key"]), []).append(row)
    return grouped


def _events_in_range(
    rows: list[sqlite3.Row],
    lower: str | None,
    upper: str | None,
) -> list[sqlite3.Row]:
    """Отфильтровать события устройства по границам его периода."""
    selected: list[sqlite3.Row] = []
    for row in rows:
        seen_at = _text_or_none(row["last_seen_at"])
        if seen_at is None:
            continue
        if lower is not None and seen_at < lower:
            continue
        if upper is not None and seen_at > upper:
            continue
        selected.append(row)
    return selected


def _top_hardware_code(codes: list[str]) -> str | None:
    """Вернуть самый частый аппаратный код; при равенстве — меньший."""
    if not codes:
        return None
    counts: dict[str, int] = {}
    for code in codes:
        counts[code] = counts.get(code, 0) + 1
    return min(counts.items(), key=lambda item: (-item[1], item[0]))[0]


def _period_days_between(
    days: int | None,
    start_row: sqlite3.Row,
    end_row: sqlite3.Row,
) -> int:
    """Определить длину периода аппарата в днях для прогнозов нагрузки.

    Для предустановленных окон (`days` > 0) используется длина окна. Для
    произвольного диапазона, режима «с прошлого скана» и «за всё время»
    берётся интервал между первым и последним снимком аппарата, но не
    меньше одних суток — иначе дневная нагрузка делилась бы на ноль.
    """
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        return days

    start_at = _text_or_none(start_row["scanned_at"])
    end_at = _text_or_none(end_row["scanned_at"])
    if start_at is None or end_at is None:
        return 1
    try:
        start = datetime.fromisoformat(start_at)
        end = datetime.fromisoformat(end_at)
    except ValueError:
        return 1
    return max(1, (end - start).days)


def get_period_analytics(
    days: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Посчитать дельту пробега и ошибки парка за выбранный период.

    Поддерживаются режимы:

    1. Произвольный диапазон — когда задан `date_from` и/или `date_to`
       (ISO-даты `ГГГГ-ММ-ДД`, включительно с `00:00:00` даты начала по
       `23:59:59` даты окончания). Для каждого аппарата сравниваются
       самый ранний и самый поздний снимок внутри диапазона.
    2. Предустановленные окна: `days=None` — всё время, `days=7` или
       `30` — последние `days` дней, `days=0` — «с прошлого скана»
       (сравниваются два последних снимка каждого аппарата).

    Коды `10.xxxx` (расходные материалы) не считаются аппаратными
    ошибками и вынесены в отдельный счётчик (`is_consumable_event`), а
    префиксы `IGNORED_ERROR_PREFIXES` (`41.03` — несовпадение формата
    бумаги) исключаются полностью (`is_ignored_error`). Для каждого
    аппарата дополнительно считается плотность аппаратных ошибок
    `errors_per_1k` — «Ошибок / 1 000 стр.», — но только при пробеге за
    период от 200 страниц (`_DENSITY_MIN_PAGES`), иначе значение `None`.
    Самый частый код расшифровывается русским названием узла из
    `HP_ERROR_CATEGORIES` (`top_hardware_category`, функция `error_category`).
    Дополнительно для каждого аппарата считаются метрики
    `compute_device_health_metrics`: `load_ratio`, `fuser_remaining_pct`,
    `fuser_days_left`, `tier` и `rotation_hint` (плюс длина периода
    `period_days`) — они выводятся в колонках «Нагрузка / Ротация» окна
    «История и Дельта».

    Дельта пробега считается только между двумя валидными положительными
    показаниями (`compute_page_delta`) и не бывает ни отрицательной (замена
    платы форматтера, сброс прошивки), ни ложновысокой: нулевые и пустые
    точки истории (глубокий сон, отсутствующий тег счётчика) из расчёта
    исключаются, поэтому первый опрос после сброса в ноль даёт `0`, а не
    `+1 998`. Если `devices.last_page_count` пуст
    или равен нулю, общий пробег для метрик нагрузки и ресурса печки
    берётся как максимум `event_page_count` из `device_events` — так же,
    как в `list_devices`.

    Возвращает словарь с ключами `devices` (полная статистика по каждому
    аппарату), `top_usage` (до пяти аппаратов с наибольшим приростом
    страниц) и `top_errors` (до пяти аппаратов с наибольшим числом
    аппаратных ошибок, без кодов `10.xxxx` и `41.03`). Если модель не
    распознана, но аппарат прислал телеметрию или оставил журнал ошибок
    `device_events`, в поле `model` показывается `UNKNOWN_MODEL`
    («Неизвестная модель»): записи без названия больше не выпадают из
    списка устройств и рейтинга «Топ-5».
    """
    lower, upper, previous_only = _resolve_period_bounds(
        days, date_from, date_to
    )

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        snapshots = _load_period_snapshots(
            connection, lower, upper, previous_only
        )
        event_lower = None if previous_only else lower
        event_upper = None if previous_only else upper
        events = _load_period_events(connection, event_lower, event_upper)
        _event_keys, event_pages = _event_summary(connection)
        device_rows = connection.execute(
            "SELECT device_key, serial_number, model, last_office_code, "
            "last_ip, last_page_count, fuser_reset_pages, fuser_limit "
            "FROM devices"
        ).fetchall()

    devices_meta: dict[str, dict[str, Any]] = {
        str(row["device_key"]): dict(row) for row in device_rows
    }

    devices: list[dict[str, Any]] = []
    for device_key, rows in snapshots.items():
        if not rows:
            continue

        start_row = rows[0]
        end_row = rows[-1]
        start_pages = _int_or_none(start_row["page_count"])
        end_pages = _int_or_none(end_row["page_count"])
        # Валидные показания периода: нулевые и пустые точки истории
        # (глубокий сон, отсутствующий тег счётчика) игнорируются, иначе
        # первый опрос после сброса давал бы ложный всплеск `+1 998`.
        valid_pages = [
            value
            for value in (_int_or_none(row["page_count"]) for row in rows)
            if value is not None and value > 0
        ]
        page_delta: int | None
        if len(rows) < 2:
            page_delta = (
                None
                if previous_only
                else (0 if valid_pages else None)
            )
        elif len(valid_pages) >= 2:
            # Дельта считается только между двумя валидными
            # положительными показаниями и не бывает отрицательной
            # (замена платы форматтера, сброс прошивки).
            page_delta = compute_page_delta(valid_pages[0], valid_pages[-1])
        elif valid_pages:
            # За период получено единственное валидное показание: прирост
            # посчитать не с чем, поэтому переход считается нулевым.
            page_delta = 0
        else:
            page_delta = None

        meta = devices_meta.get(device_key) or {}
        # Резерв общего пробега (как в `list_devices`): при пустом или
        # нулевом `last_page_count` берётся максимум `event_page_count` из
        # журнала `device_events`, иначе нагрузка и ресурс печки считались
        # бы от нуля.
        if not _int_or_none(meta.get("last_page_count")):
            fallback_pages = event_pages.get(device_key)
            if fallback_pages is not None:
                meta["last_page_count"] = fallback_pages
        office_code = _text_or_none(meta.get("last_office_code"))
        if office_code is None:
            office_code = _text_or_none(end_row["office_code"])
        ip = _text_or_none(meta.get("last_ip"))
        if ip is None:
            ip = _text_or_none(end_row["ip"])

        seen_lower = lower
        seen_upper = upper
        if previous_only:
            seen_lower = _text_or_none(start_row["scanned_at"])
            seen_upper = _text_or_none(end_row["scanned_at"])
        device_events = _events_in_range(
            events.get(device_key, []), seen_lower, seen_upper
        )

        hardware_codes: list[str] = []
        consumable_events_count: int = 0
        locations: dict[str, None] = {}
        for row in rows:
            snapshot_office = _text_or_none(row["office_code"])
            if snapshot_office is not None:
                locations.setdefault(snapshot_office, None)
        for event in device_events:
            code = _text_or_none(event["event_code"]) or ""
            event_office = _text_or_none(event["office_code"])
            if event_office is not None:
                locations.setdefault(event_office, None)
            if is_consumable_event(code):
                consumable_events_count += 1
            elif is_ignored_error(code):
                # 41.03 — несовпадение формата бумаги: это не аппаратная
                # ошибка и не расходный материал, в статистике не участвует.
                continue
            else:
                hardware_codes.append(code)

        hardware_errors_count = len(hardware_codes)
        top_hardware_code = _top_hardware_code(hardware_codes)
        errors_per_1k: float | None = None
        if page_delta is not None and page_delta >= _DENSITY_MIN_PAGES:
            errors_per_1k = round(
                (hardware_errors_count / page_delta) * 1000, 2
            )

        # Нагрузка на аппарат и остаток ресурса печки: нормативы модели
        # берутся из реестра `config.model_specs` (неизвестные модели
        # регистрируются автоматически), поэтому в окне «История и Дельта»
        # появляется блок «Нагрузка / Ротация».
        period_days = _period_days_between(days, start_row, end_row)
        health = compute_device_health_metrics(
            meta,
            page_delta,
            period_days,
            hardware_errors_count,
        )

        # Пустая модель у опрошенного аппарата подписывается «Неизвестная
        # модель», чтобы строка списка и рейтинга «Топ-5» не оставалась
        # без названия.
        model_label = _device_model_label(
            meta.get("model"),
            bool(device_events),
            bool(rows),
        )

        devices.append(
            {
                "device_key": device_key,
                "office_code": office_code,
                "ip": ip,
                "model": model_label,
                "serial_number": _text_or_none(meta.get("serial_number")),
                "start_pages": start_pages,
                "end_pages": end_pages,
                "page_delta": page_delta,
                "hardware_errors_count": hardware_errors_count,
                "consumable_events_count": consumable_events_count,
                "errors_per_1k": errors_per_1k,
                "top_hardware_code": top_hardware_code,
                "top_hardware_category": error_category(top_hardware_code),
                "location_history": list(locations),
                "period_days": period_days,
                **health,
            }
        )

    devices.sort(
        key=lambda item: (
            str(item["office_code"] or ""),
            str(item["ip"] or ""),
        )
    )

    usage = [
        item
        for item in devices
        if isinstance(item["page_delta"], int)
        and item["page_delta"] > 0
        and _text_or_none(item.get("model")) is not None
    ]
    usage.sort(key=lambda item: int(item["page_delta"]), reverse=True)

    errors = [
        item
        for item in devices
        if int(item["hardware_errors_count"]) > 0
        and _text_or_none(item.get("model")) is not None
    ]
    errors.sort(
        key=lambda item: int(item["hardware_errors_count"]), reverse=True
    )

    return {
        "devices": devices,
        "top_usage": usage[:5],
        "top_errors": errors[:5],
    }


def _unique_reasons(reasons: list[str]) -> list[str]:
    """Убрать повторы причин филиала, сохранив порядок их обнаружения."""
    return list(dict.fromkeys(reason for reason in reasons if reason))


def get_branch_traffic_light(
    days: int = 30,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Построить «Светофор по филиалам» по активным аппаратам парка.

    Аппараты с `is_archived = 1` в оценку не попадают. Данные периода
    (пробег, плотность ошибок, нагрузка и ресурс печки) берутся из
    `get_period_analytics(days)`, журнал ошибок — из `device_events` с
    отсечкой по `last_seen_at` внутри окна, состояние аппарата — из
    `devices`.

    Уровни филиала:

    * `RED` (`КРИТИЧНО`) — пропущено `missed_scans >= 3` сканирований,
      есть актуальная критичная ошибка `50./51./52.` или плотность
      ошибок `errors_per_1k > 5.0` при пробеге от 200 страниц;
    * `YELLOW` (`ВНИМАНИЕ`) — критичных причин нет, но есть аппарат
      оффлайн, перегруз (`load_ratio > 1.5`), остаток печки меньше 15 %,
      тонер ниже 15 % или замятие лотка (`13.01`, `13.B2`);
    * `GREEN` (`НОРМА`) — все активные аппараты онлайн без причин
      `RED`/`YELLOW`.

    Каждый элемент результата содержит `office_code`, `status_color`,
    `status_label`, `device_count`, `offline_count`, `issues_summary`
    (краткий русский перечень причин) и `total_pages_30d` (пробег филиала
    за окно оценки). Список отсортирован: `RED`, затем `YELLOW`, затем
    `GREEN`, внутри уровня — по коду офиса.
    """
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        days = 30

    analytics = get_period_analytics(days=days, db_path=db_path)
    stats: dict[str, dict[str, Any]] = {
        str(item["device_key"]): item
        for item in analytics.get("devices") or []
    }

    lower = (datetime.now() - timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        device_rows = connection.execute(
            "SELECT device_key, last_office_code, last_status, "
            "last_toner_black, missed_scans FROM devices "
            "WHERE is_archived = 0 ORDER BY last_office_code, last_ip"
        ).fetchall()
        event_rows = connection.execute(
            "SELECT device_key, event_code FROM device_events "
            "WHERE last_seen_at >= ?",
            (lower,),
        ).fetchall()

    codes_by_key: dict[str, set[str]] = {}
    for row in event_rows:
        code = _text_or_none(row["event_code"])
        if code is None:
            continue
        codes_by_key.setdefault(str(row["device_key"]), set()).add(code)

    branches: dict[str, dict[str, Any]] = {}
    for row in device_rows:
        device_key = str(row["device_key"])
        office = _text_or_none(row["last_office_code"]) or _NO_OFFICE_CODE
        branch = branches.setdefault(
            office,
            {
                "device_count": 0,
                "offline_count": 0,
                "total_pages": 0,
                "red": [],
                "yellow": [],
            },
        )
        branch["device_count"] += 1

        online = str(row["last_status"] or "") == STATUS_ONLINE
        if not online:
            branch["offline_count"] += 1

        stat = stats.get(device_key) or {}
        page_delta = _int_or_none(stat.get("page_delta")) or 0
        if page_delta > 0:
            branch["total_pages"] += page_delta

        codes = codes_by_key.get(device_key) or set()
        missed_scans = _int_or_none(row["missed_scans"]) or 0
        toner_black = _int_or_none(row["last_toner_black"])
        load_ratio = float(stat.get("load_ratio") or 0.0)
        fuser_remaining = stat.get("fuser_remaining_pct")
        density = stat.get("errors_per_1k")

        upper_codes = {code.upper() for code in codes}
        critical_codes = sorted(
            code
            for code in upper_codes
            if code.startswith(_CRITICAL_ERROR_PREFIXES)
        )
        tray_jams = sorted(
            code for code in upper_codes if code in _TRAY_JAM_CODES
        )

        if missed_scans >= _TRAFFIC_RED_MISSED_SCANS:
            branch["red"].append(f"пропуски сканирований: {missed_scans}")
        if critical_codes:
            branch["red"].append(
                f"критичная ошибка: {', '.join(critical_codes)}"
            )
        if (
            isinstance(density, (int, float))
            and not isinstance(density, bool)
            and float(density) > _TRAFFIC_RED_DENSITY
        ):
            density_text = f"{float(density):.2f}".replace(".", ",")
            branch["red"].append(
                f"плотность ошибок {density_text} / 1 000 стр."
            )

        if not online:
            branch["yellow"].append("аппарат оффлайн")
        if load_ratio > _TRAFFIC_YELLOW_LOAD_RATIO:
            load_text = f"{load_ratio:.2f}".replace(".", ",")
            branch["yellow"].append(f"перегруз, нагрузка ×{load_text}")
        if (
            isinstance(fuser_remaining, (int, float))
            and not isinstance(fuser_remaining, bool)
            and float(fuser_remaining) < _TRAFFIC_YELLOW_FUSER_PCT
        ):
            fuser_text = f"{float(fuser_remaining):.1f}".replace(".", ",")
            branch["yellow"].append(f"ресурс печки {fuser_text} %")
        if toner_black is not None and toner_black < _TRAFFIC_YELLOW_TONER:
            branch["yellow"].append(f"тонер {toner_black} %")
        if tray_jams:
            branch["yellow"].append(f"замятия лотка: {', '.join(tray_jams)}")

    result: list[dict[str, Any]] = []
    for office, branch in branches.items():
        reasons = _unique_reasons(branch["red"]) + _unique_reasons(
            branch["yellow"]
        )
        if branch["red"]:
            status_color = "RED"
        elif branch["yellow"]:
            status_color = "YELLOW"
        else:
            status_color = "GREEN"
        result.append(
            {
                "office_code": office,
                "status_color": status_color,
                "status_label": _TRAFFIC_LABELS[status_color],
                "device_count": int(branch["device_count"]),
                "offline_count": int(branch["offline_count"]),
                "issues_summary": "; ".join(reasons) or _TRAFFIC_OK_TEXT,
                "total_pages_30d": int(branch["total_pages"]),
            }
        )

    result.sort(
        key=lambda item: (
            _TRAFFIC_ORDER.get(str(item["status_color"]), 3),
            str(item["office_code"]),
        )
    )
    return result


def list_devices(
    include_archived: bool = False,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Вернуть текущее состояние известных устройств из базы.

    Строки упорядочены по коду офиса и IP-адресу, каждая представлена
    словарём с колонками таблицы `devices` (включая `is_supported` —
    признак полной поддержки модели парсером, `notes` — комментарий
    инженера и `is_archived` — автоматический архив). Дополнительно
    вычисляются ключи `page_delta` (прирост между двумя последними
    валидными положительными показаниями счётчика, либо `None`) и
    `last_new_events` (количество новых ошибок последнего опроса).
    Нулевые и пустые точки истории в дельте не участвуют, поэтому сброс
    счётчика не даёт падений `-22 606` и ложных всплесков `+1 998`.

    Пустая модель опрошенного аппарата заменяется текстом
    `UNKNOWN_MODEL` («Неизвестная модель»), если у него есть журнал
    `device_events` или телеметрия: список устройств не теряет строку без
    подписи. Если `last_page_count` пуст или равен нулю, а в журнале
    событий есть `event_page_count > 0`, в качестве общего пробега
    (`total_pages`) подставляется максимум `page_count` из `device_events`.

    Аппараты с `is_archived = 1` (10 и более пропущенных сканирований
    подряд) по умолчанию скрываются: они возвращаются только при
    `include_archived=True` — этот режим включает флажок «Показать архив»
    в окне «База принтеров». Путь к базе берётся из аргумента либо из
    пользовательских настроек.
    """
    query = "SELECT * FROM devices"
    if not include_archived:
        query += " WHERE is_archived = 0"
    query += " ORDER BY last_office_code, last_ip"

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        # Не-принтеры (IP-камеры, видеорегистраторы, сетевое оборудование)
        # удаляются при каждом чтении списка, поэтому «мусорные» записи,
        # попавшие в базу на предыдущих этапах, не показываются в окне.
        _purge_non_printer_devices(connection)
        rows = connection.execute(query).fetchall()
        deltas = _page_deltas(connection)
        event_keys, event_pages = _event_summary(connection)

    devices: list[dict[str, Any]] = []
    for row in rows:
        device = dict(row)
        device_key = str(device.get("device_key") or "")
        device["page_delta"] = deltas.get(device_key)
        device["last_new_events"] = int(device.get("last_new_events") or 0)
        device["is_supported"] = _int_or_none(device.get("is_supported"))
        device["is_archived"] = _int_or_none(device.get("is_archived")) or 0
        device["notes"] = str(device.get("notes") or "")
        device["model"] = _device_model_label(
            device.get("model"),
            device_key in event_keys,
            _device_has_telemetry(device),
        )
        # Резерв общего пробега: при пустом или нулевом счётчике страниц
        # берётся максимум `page_count` из журнала аппаратных событий.
        if not _int_or_none(device.get("last_page_count")):
            fallback_pages = event_pages.get(device_key)
            if fallback_pages is not None:
                device["last_page_count"] = fallback_pages
        devices.append(device)
    return devices


def _is_non_printer_model(model: str | None) -> bool:
    """Проверить, что модель принадлежит не-принтеру (камера, регистратор).

    Используется общий список `NON_PRINTER_KEYWORDS` из `config.settings`,
    поэтому новые категории сетевого оборудования добавляются в одном
    месте и сразу действуют и в коннекторах, и при очистке базы.
    """
    text = str(model or "").casefold()
    return any(keyword in text for keyword in NON_PRINTER_KEYWORDS)


def _purge_non_printer_devices(connection: sqlite3.Connection) -> int:
    """Удалить из открытой базы устройства, опознанные как не-принтеры.

    Удаляются строка `devices`, история `snapshots` и журнал
    `device_events`; возвращается число удалённых аппаратов. Фильтр
    применяется к текущей модели аппарата (`devices.model`), поэтому
    записи вида «NETSurveillance WEB», попавшие в базу на предыдущих
    этапах, исчезают из окна «База принтеров», сводок и аналитики.
    """
    rows = connection.execute(
        "SELECT device_key, model FROM devices WHERE model IS NOT NULL"
    ).fetchall()
    keys = [
        str(row["device_key"])
        for row in rows
        if _is_non_printer_model(row["model"])
    ]
    if not keys:
        return 0

    for device_key in keys:
        connection.execute(
            "DELETE FROM snapshots WHERE device_key = ?", (device_key,)
        )
        connection.execute(
            "DELETE FROM device_events WHERE device_key = ?", (device_key,)
        )
        connection.execute(
            "DELETE FROM devices WHERE device_key = ?", (device_key,)
        )
    return len(keys)


def purge_non_printer_devices(db_path: Path | None = None) -> int:
    """Удалить не-принтеры из базы принтеров и вернуть их количество.

    Очистка выполняется при инициализации файла (`init_db`) и при каждом
    чтении списка аппаратов (`list_devices`), поэтому IP-камеры,
    видеорегистраторы и сетевое оборудование не остаются в базе даже если
    попали туда раньше. Путь к базе берётся из аргумента либо из
    пользовательских настроек (`load_user_settings().db_path`).
    """
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        return _purge_non_printer_devices(connection)


def update_device_notes(
    device_key: str,
    notes: str,
    db_path: Path | None = None,
) -> None:
    """Сохранить комментарий инженера к устройству в таблицу `devices`.

    Комментарий обрезается по краям и записывается в колонку `notes`
    (пустая строка очищает комментарий). Ключ устройства сравнивается как
    есть: несуществующий ключ просто ничего не меняет. Путь к базе берётся
    из аргумента либо из пользовательских настроек; ошибки чтения и записи
    (`OSError`, `sqlite3.Error`) пробрасываются в окно «База принтеров»,
    чтобы пользователь увидел причину.
    """
    key = _text_or_none(device_key)
    if key is None:
        return

    text = str(notes or "").strip()
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        connection.execute(
            "UPDATE devices SET notes = ? WHERE device_key = ?",
            (text, key),
        )


def record_fuser_maintenance(
    device_key: str,
    db_path: Path | None = None,
) -> bool:
    """Отметить выполненное ТО печки и обнулить её виртуальный счётчик.

    `devices.fuser_reset_pages` приравнивается к последнему известному
    пробегу аппарата (`devices.last_page_count`, резерв — последний снимок
    в `snapshots`), поэтому `compute_device_health_metrics` снова считает
    ресурс печки с нуля. Общий пробег аппарата (`devices.last_page_count`,
    «Общий пробег (с завода)») при этом не изменяется. В комментарий
    `devices.notes` добавляется строка
    `[ДД.ММ.ГГГГ] Выполнено ТО / замена печки`.

    Возвращает `True`, если запись обновлена, и `False` для неизвестного
    ключа устройства. Путь к базе берётся из аргумента либо из
    пользовательских настроек (`load_user_settings().db_path`).
    """
    key = _text_or_none(device_key)
    if key is None:
        return False

    stamp = datetime.now().strftime(_NOTE_DATE_FORMAT)
    note_line = f"[{stamp}] {_FUSER_NOTE_TEXT}"

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        device = connection.execute(
            "SELECT last_page_count, notes FROM devices WHERE device_key = ?",
            (key,),
        ).fetchone()
        if device is None:
            return False

        latest_total_pages = _int_or_none(device["last_page_count"])
        if latest_total_pages is None:
            snapshot = connection.execute(
                "SELECT page_count FROM snapshots WHERE device_key = ? "
                "AND page_count IS NOT NULL AND page_count > 0 "
                "ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if snapshot is not None:
                latest_total_pages = _int_or_none(snapshot["page_count"])

        notes = str(device["notes"] or "").strip()
        updated_notes = f"{notes}\n{note_line}" if notes else note_line
        # `last_page_count` (общий пробег с завода) сознательно не
        # обновляется: отметка ТО обнуляет только виртуальный счётчик
        # печки `fuser_reset_pages`, поэтому общий пробег сохраняется.
        connection.execute(
            "UPDATE devices SET fuser_reset_pages = ?, notes = ? "
            "WHERE device_key = ?",
            (latest_total_pages or 0, updated_notes, key),
        )
    return True


def compute_device_health_metrics(
    device_row: Any,
    period_pages: int | None,
    period_days: int | None,
    hardware_errors: int | None,
) -> dict[str, Any]:
    """Посчитать нагрузку аппарата и остаток ресурса печки.

    Нормативы модели берутся из реестра `config.model_specs`
    (`get_or_register_model_spec`), поэтому неизвестные модели
    регистрируются автоматически. Индивидуальный ресурс печки
    (`devices.fuser_limit`) имеет приоритет над нормативом модели, а
    остаток считается от счётчика `devices.fuser_reset_pages`, который
    обновляет процедура `record_fuser_maintenance`.

    Возвращаемый словарь:

    * `tier` — уровень техники (`entry`/`mid`/`enterprise`);
    * `rec_monthly_pages` — рекомендованный месячный объём печати;
    * `fuser_limit` — фактически используемый ресурс печки (страниц);
    * `fuser_used` — пробег с момента последнего ТО печки;
    * `fuser_remaining_pct` — остаток ресурса печки в процентах;
    * `fuser_days_left` — прогноз дней до ТО печки (только при средней
      нагрузке от 5 страниц в день, иначе `None`);
    * `daily_pages` — средний дневной пробег за период;
    * `monthly_est` — прогноз месячного объёма печати;
    * `load_ratio` — отношение прогноза к рекомендованному объёму;
    * `rotation_hint` — русская подсказка о ротации парка;
    * `hardware_errors` — число аппаратных ошибок периода (для отчётов).
    """
    pages = _int_or_none(period_pages) or 0
    pages = max(pages, 0)
    days = _int_or_none(period_days) or 0
    days = max(days, 1)
    errors = _int_or_none(hardware_errors) or 0

    spec = get_or_register_model_spec(
        str(_row_value(device_row, "model", "") or "")
    )
    model_limit = _int_or_none(spec.get("fuser_limit")) or 0
    device_limit = _int_or_none(_row_value(device_row, "fuser_limit", 0)) or 0
    effective_fuser_limit = device_limit if device_limit > 0 else model_limit
    if effective_fuser_limit <= 0:
        # Защита от деления на ноль: без норматива ресурс считается равным
        # одной странице, поэтому остаток печки не выходит за границы.
        effective_fuser_limit = 1

    latest_total_pages = _int_or_none(_row_value(device_row, "last_page_count"))
    reset_pages = _int_or_none(_row_value(device_row, "fuser_reset_pages")) or 0
    fuser_used = max(0, (latest_total_pages or 0) - reset_pages)
    fuser_remaining_pct = round(
        max(0.0, 100.0 * (1.0 - fuser_used / effective_fuser_limit)), 1
    )

    daily_pages = pages / max(1, days)
    fuser_days_left: int | None = None
    if daily_pages >= 5:
        remaining_days = int(
            (effective_fuser_limit - fuser_used) / daily_pages
        )
        fuser_days_left = max(0, remaining_days)

    monthly_est = daily_pages * 30.0
    rec_monthly_pages = _int_or_none(spec.get("rec_monthly_pages")) or 0
    load_ratio = (
        round(monthly_est / rec_monthly_pages, 2)
        if rec_monthly_pages > 0
        else 0.0
    )
    tier = str(spec.get("tier") or "mid")

    rotation_hint = ""
    if load_ratio > 1.5:
        rotation_hint = "Перегруз (рекомендуется ротация)"
    elif tier == "enterprise" and load_ratio < 0.25 and days >= 14:
        rotation_hint = "Недогруз (кандидат на перенос)"

    return {
        "tier": tier,
        "rec_monthly_pages": rec_monthly_pages,
        "fuser_limit": effective_fuser_limit,
        "fuser_used": fuser_used,
        "fuser_remaining_pct": fuser_remaining_pct,
        "fuser_days_left": fuser_days_left,
        "daily_pages": round(daily_pages, 1),
        "monthly_est": round(monthly_est, 1),
        "load_ratio": load_ratio,
        "rotation_hint": rotation_hint,
        "hardware_errors": errors,
    }


def get_device_latest_report_data(
    device_key: str,
    db_path: Path | None = None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]] | None:
    """Вернуть последний снимок, IP и журнал ошибок выбранного устройства.

    Используется переходом «Открыть в диагностике» из окна «База
    принтеров»: первый элемент результата — последний известный IP-адрес,
    второй — разобранный `snapshots.raw_json`, третий — дедуплицированный
    журнал `device_events` в формате `{"code", "page_count", "timestamp"}`.
    Если устройства или его снимка в базе нет, возвращается `None`.
    """
    key = _text_or_none(device_key)
    if key is None:
        return None

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        device = connection.execute(
            "SELECT last_ip FROM devices WHERE device_key = ?", (key,)
        ).fetchone()
        snapshot_row = connection.execute(
            "SELECT ip, raw_json FROM snapshots WHERE device_key = ? "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        if snapshot_row is None:
            return None
        event_rows = connection.execute(
            "SELECT event_code, event_page_count, last_seen_at "
            "FROM device_events WHERE device_key = ? ORDER BY id",
            (key,),
        ).fetchall()

    ip = _text_or_none(snapshot_row["ip"])
    if ip is None and device is not None:
        ip = _text_or_none(device["last_ip"])
    if ip is None:
        return None

    snapshot: dict[str, Any] = {}
    raw_json = snapshot_row["raw_json"]
    if raw_json:
        try:
            parsed = json.loads(str(raw_json))
        except (TypeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            snapshot = parsed

    events = [
        {
            "code": event["event_code"],
            "page_count": event["event_page_count"],
            "timestamp": event["last_seen_at"],
        }
        for event in event_rows
    ]
    return ip, snapshot, events


def delete_device(
    device_key: str, db_path: Path | None = None
) -> bool:
    """Удалить устройство и всю его историю одной транзакцией.

    Запись удаляется из `devices`, `snapshots` и `device_events`.
    Возвращает `True`, если в базе были удалены какие-либо записи.
    Путь к базе берётся из аргумента либо из пользовательских настроек.
    """
    key = _text_or_none(device_key)
    if key is None:
        return False

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        deleted = connection.execute(
            "DELETE FROM devices WHERE device_key = ?", (key,)
        ).rowcount
        deleted += connection.execute(
            "DELETE FROM snapshots WHERE device_key = ?", (key,)
        ).rowcount
        deleted += connection.execute(
            "DELETE FROM device_events WHERE device_key = ?", (key,)
        ).rowcount
    return deleted > 0


def save_snapshot(
    ip: str,
    office_code: str,
    snapshot: dict[str, Any],
    events: list[dict[str, Any]],
    db_path: Path | None = None,
) -> None:
    """Сохранить снимок одного ONLINE-принтера (совместимость с Этапом 1.x).

    Штатное сохранение выполняется пакетно через `save_scan_results`.
    Функция оставлена для существующих вызовов: она добавляет строку в
    `snapshots`, обновляет текущее состояние в `devices` и журнал
    `device_events`, выполняя смарт-слияние ключей устройства. Путь к базе
    берётся из аргумента либо из пользовательских настроек.
    """
    address = _text_or_none(ip)
    if address is None:
        return
    summary = DbSaveSummary()
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        _save_online_result(
            connection,
            address,
            _text_or_none(office_code),
            snapshot,
            events,
            _now_iso(),
            summary,
        )


def get_latest_snapshot(
    serial_number: str | None,
    ip: str,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Вернуть последний сохранённый снимок аппарата в формате Этапа 1.x.

    Ключ устройства определяется по серийному номеру, затем по IP (резерв
    для аппаратов без серийного номера). События возвращаются из
    дедуплицированного журнала `device_events`, поэтому известные ошибки
    не считаются новыми повторно. Если истории нет, возвращается `None`.
    Путь к базе берётся из аргумента либо из пользовательских настроек.
    """
    address = _text_or_none(ip)
    if address is None:
        return None

    device_key = resolve_device_key(serial_number, None, address)
    if device_key is None:
        return None

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        row = connection.execute(
            "SELECT * FROM snapshots WHERE device_key = ? "
            "ORDER BY id DESC LIMIT 1",
            (device_key,),
        ).fetchone()
        if row is None and device_key != f"{_IP_PREFIX}{address}":
            device_key = f"{_IP_PREFIX}{address}"
            row = connection.execute(
                "SELECT * FROM snapshots WHERE device_key = ? "
                "ORDER BY id DESC LIMIT 1",
                (device_key,),
            ).fetchone()
        if row is None:
            return None

        stored_key = str(row["device_key"])
        device = connection.execute(
            "SELECT * FROM devices WHERE device_key = ?", (stored_key,)
        ).fetchone()
        event_rows = connection.execute(
            "SELECT event_code, event_page_count, last_seen_at "
            "FROM device_events WHERE device_key = ? ORDER BY id",
            (stored_key,),
        ).fetchall()

    return {
        "id": row["id"],
        "timestamp": row["scanned_at"],
        "serial_number": (
            device["serial_number"] if device is not None else None
        ),
        "ip": row["ip"],
        "office_code": row["office_code"],
        "model": device["model"] if device is not None else None,
        "page_count": row["page_count"],
        "toner_black": row["toner_black"],
        "events": [
            {
                "code": event["event_code"],
                "page_count": event["event_page_count"],
                "timestamp": event["last_seen_at"],
            }
            for event in event_rows
        ],
    }


def get_known_ips(db_path: Path | None = None) -> set[str]:
    """Вернуть IP-адреса, которые уже известны базе принтеров.

    Объединяются последние адреса устройств, адреса из истории снимков и
    IP из журнала ошибок. Помогает отличить реальный принтер, который
    сейчас недоступен, от несуществующего адреса в диапазоне офиса. Путь
    к базе берётся из аргумента либо из пользовательских настроек.
    """
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        rows = connection.execute(
            "SELECT last_ip AS ip FROM devices "
            "UNION SELECT ip FROM snapshots "
            "UNION SELECT ip FROM device_events"
        ).fetchall()

    known: set[str] = set()
    for row in rows:
        text = _text_or_none(row["ip"])
        if text is not None:
            known.add(text)
    return known


def _ip_sort_key(address: str) -> tuple[int, int, int, int]:
    """Вернуть ключ сортировки IPv4-адреса по числовым октетам.

    Адрес вида `192.168.10.80` превращается в `(192, 168, 10, 80)`, поэтому
    `.80` идёт раньше `.151`. Некорректная строка получает нулевой ключ и
    не мешает сортировке остальных адресов.
    """
    parts = address.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return (0, 0, 0, 0)
    first, second, third, fourth = (int(part) for part in parts)
    return (first, second, third, fourth)


def get_known_ips_for_office(
    office_code: str,
    db_path: Path | None = None,
) -> list[str]:
    """Вернуть последние IP-адреса принтеров, найденных в указанном офисе.

    Из таблицы `devices` читаются непустые `last_ip` аппаратов, у которых
    `last_office_code` совпадает с кодом офиса без учёта регистра. Так
    DHCP-принтеры с нестандартными адресами (`.80`, `.81`, `.151`) всегда
    попадают в обычный опрос диапазона `.50–.5x` и не теряются после
    смены адреса. Дубликаты удаляются, результат сортируется по возрастанию
    октетов. Путь к базе берётся из аргумента либо из пользовательских
    настроек.
    """
    code = _text_or_none(office_code)
    if code is None:
        return []

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        rows = connection.execute(
            "SELECT DISTINCT last_ip FROM devices "
            "WHERE UPPER(last_office_code) = UPPER(?) "
            "AND last_ip IS NOT NULL AND TRIM(last_ip) <> ''",
            (code,),
        ).fetchall()

    addresses: list[str] = []
    for row in rows:
        text = _text_or_none(row["last_ip"])
        if text is not None and text not in addresses:
            addresses.append(text)
    addresses.sort(key=_ip_sort_key)
    return addresses


def _event_signature(event: dict[str, Any]) -> tuple[str, str]:
    """Собрать подпись события журнала: код и счётчик страниц либо время.

    Подпись позволяет отличить повторную запись того же кода от нового
    появления ошибки: у нового события меняется счётчик страниц (или
    отметка времени, если счётчик недоступен).
    """
    code = _text_or_none(event.get("code")) or ""
    page_count = _int_or_none(event.get("page_count"))
    if page_count:
        return (code, f"page:{page_count}")
    timestamp = _text_or_none(event.get("timestamp"))
    return (code, f"time:{timestamp}" if timestamp else "time:")


def compute_new_errors(
    current_events: list[dict[str, Any]],
    previous_snapshot: dict[str, Any] | None,
) -> list[str]:
    """Найти коды ошибок, которых не было в предыдущем сохранённом снимке.

    Текущие события сравниваются с `previous_snapshot["events"]` по подписи
    «код + счётчик страниц или отметка времени». Возвращается список кодов
    новых ошибок в порядке появления в журнале без повторов, например
    `["13.0000", "10.3300"]`. Если предыдущего снимка нет, возвращается
    пустой список: дельта считается только при наличии истории.
    """
    if previous_snapshot is None:
        return []

    previous_events = previous_snapshot.get("events") or []
    previous_signatures: set[tuple[str, str]] = {
        _event_signature(event)
        for event in previous_events
        if isinstance(event, dict)
    }

    new_codes: list[str] = []
    seen_codes: set[str] = set()
    for event in current_events:
        if not isinstance(event, dict):
            continue
        signature = _event_signature(event)
        code = signature[0]
        if not code or signature in previous_signatures or code in seen_codes:
            continue
        seen_codes.add(code)
        new_codes.append(code)

    return new_codes
