# storage/db.py
"""Локальное хранилище снимков состояния принтеров в SQLite.

Модуль хранит историю опросов в файле `data/printdoctor.db` (каталог
`data/` создаётся автоматически) и позволяет посчитать дельту — коды
ошибок, которые появились в журнале событий с момента предыдущего
сохранения снимка. Используется GUI (`gui/app.py`) и пакетным опросом
`connectors.registry.check_targets_batch`; `print()` не применяется.
"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

# Путь к базе данных по умолчанию (относительно корня проекта).
DEFAULT_DB_PATH: Path = Path("data/printdoctor.db")

# Схема таблицы истории снимков состояния.
_SCHEMA_SQL: str = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    serial_number TEXT,
    ip TEXT NOT NULL,
    office_code TEXT,
    model TEXT,
    page_count INTEGER,
    toner_black INTEGER,
    events_json TEXT
)
"""

# Список колонок выборки в порядке разбора строки.
_SELECT_SQL: str = (
    "SELECT id, timestamp, serial_number, ip, office_code, model, "
    "page_count, toner_black, events_json FROM snapshots"
)

# Идентификаторы чёрного картриджа в снимке состояния (ключи тонера).
_BLACK_CONSUMABLE_KEYS: tuple[str, ...] = ("black", "k", "blk")


def _connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """
    Открыть соединение с базой и создать схему при первом обращении.

    Каталог базы (`data/`) создаётся автоматически, поэтому вызов
    `init_db` перед сохранением не обязателен.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(_SCHEMA_SQL)
    connection.commit()
    return connection


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Создать файл базы данных и таблицу `snapshots`, если их ещё нет."""
    _connect(db_path).close()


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


def _toner_black(snapshot: dict[str, Any]) -> int | None:
    """
    Достать уровень чёрного картриджа (в процентах) из снимка состояния.

    Поддерживаются ключи `black`, `k`, `blk` и любые коды расходных
    материалов, начинающиеся с `k` (например, `K` у цветных моделей).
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


def save_snapshot(
    ip: str,
    office_code: str,
    snapshot: dict[str, Any],
    events: list[dict[str, Any]],
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    """
    Сохранить снимок состояния принтера и журнал событий в историю.

    В таблицу `snapshots` пишутся модель, серийный номер, счётчик страниц,
    уровень чёрного тонера, код офиса и журнал событий в формате JSON.
    Время фиксируется локальное в ISO-8601 (`ГГГГ-ММ-ДДTЧЧ:ММ:СС`).
    """
    device_info = snapshot.get("device_info") or {}
    serial_number = (
        _text_or_none(device_info.get("serial_number"))
        if isinstance(device_info, dict)
        else None
    )
    model = _text_or_none(snapshot.get("model"))
    page_count = _int_or_none(snapshot.get("page_count"))
    toner_black = _toner_black(snapshot)
    events_json = json.dumps(events, ensure_ascii=False)
    timestamp = datetime.now().isoformat(timespec="seconds")

    with _connect(db_path) as connection:
        connection.execute(
            "INSERT INTO snapshots ("
            "timestamp, serial_number, ip, office_code, model, page_count, "
            "toner_black, events_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                timestamp,
                serial_number,
                str(ip).strip(),
                _text_or_none(office_code),
                model,
                page_count,
                toner_black,
                events_json,
            ),
        )


def _events_from_json(raw: str | None) -> list[dict[str, Any]]:
    """Разобрать JSON-строку журнала событий в список словарей."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _row_to_snapshot(row: tuple[Any, ...]) -> dict[str, Any]:
    """Преобразовать строку таблицы `snapshots` в словарь снимка."""
    return {
        "id": row[0],
        "timestamp": row[1],
        "serial_number": row[2],
        "ip": row[3],
        "office_code": row[4],
        "model": row[5],
        "page_count": row[6],
        "toner_black": row[7],
        "events": _events_from_json(row[8]),
    }


def get_latest_snapshot(
    serial_number: str | None,
    ip: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """
    Вернуть последний сохранённый снимок принтера.

    Сначала выполняется поиск по непустому серийному номеру (он однозначно
    идентифицирует аппарат даже при смене IP), затем — по IP-адресу.
    Запись выбирается по убыванию `id` (последняя сохранённая). Если в
    истории нет ни одной подходящей записи, возвращается `None`.
    Возвращаемый словарь содержит ключ `events` со списком событий.
    """
    serial = _text_or_none(serial_number)

    with _connect(db_path) as connection:
        if serial is not None:
            row = connection.execute(
                f"{_SELECT_SQL} WHERE serial_number = ? "
                "ORDER BY id DESC LIMIT 1",
                (serial,),
            ).fetchone()
            if row is not None:
                return _row_to_snapshot(row)

        row = connection.execute(
            f"{_SELECT_SQL} WHERE ip = ? ORDER BY id DESC LIMIT 1",
            (str(ip).strip(),),
        ).fetchone()

    return _row_to_snapshot(row) if row is not None else None


def get_known_ips(db_path: Path = DEFAULT_DB_PATH) -> set[str]:
    """
    Вернуть IP-адреса, которые уже встречались в истории снимков.

    Помогает отличить реальный принтер, который сейчас недоступен, от
    несуществующего адреса в диапазоне офиса: второй не показывается в
    таблице парка как `OFFLINE`. Пустые значения и `NULL` пропускаются.
    """
    with _connect(db_path) as connection:
        rows = connection.execute("SELECT DISTINCT ip FROM snapshots").fetchall()

    known: set[str] = set()
    for row in rows:
        text = _text_or_none(row[0])
        if text is not None:
            known.add(text)
    return known


def _event_signature(event: dict[str, Any]) -> tuple[str, str]:
    """
    Собрать подпись события журнала: код и счётчик страниц либо время.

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
    """
    Найти коды ошибок, которых не было в предыдущем сохранённом снимке.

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
