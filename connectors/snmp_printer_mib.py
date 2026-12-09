# connectors/snmp_printer_mib.py
"""Универсальный сборщик телеметрии принтеров по стандарту RFC 3805.

Модуль опрашивает любой аппарат, поддерживающий Printer-MIB v2 (RFC 3805),
по SNMPv2c с фоллбэком на SNMPv1 и community `public`, поэтому работает без
встроенного веб-сервера (EWS) и без вендор-специфичных API: Kyocera, Brother,
Canon, Pantum, Xerox, Ricoh, HP и другие принтеры отдают одинаковый набор
стандартных OID:

* идентификация — `sysDescr` (`1.3.6.1.2.1.1.1.0`), `hrDeviceDescr`
  (`1.3.6.1.2.1.25.3.2.1.3.1`), `prtGeneralSerialNumber`
  (`1.3.6.1.2.1.43.5.1.1.17.1`) и `prtMarkerLifeCount`
  (`1.3.6.1.2.1.43.10.2.1.4`);
* MAC-адрес — таблица `ifPhysAddress` (`1.3.6.1.2.1.2.2.1.6`): берётся
  первый непустой 6-байтовый Ethernet-адрес в виде `XX:XX:XX:XX:XX:XX`;
* расходные материалы — таблица `prtMarkerSupplies`
  (`1.3.6.1.2.1.43.11.1.1`): описание (`.6`), тип (`.5`: `3` — тонер,
  `9` — фотобарабан/OPC), максимальная ёмкость (`.8`) и текущий остаток
  (`.9`). Процент считается как `round(level / max_capacity * 100)`;
  специальные значения SNMP обрабатываются отдельно: `-3` (`someRemaining`)
  даёт состояние `OK`, `-2` (`unknown`) — отсутствие данных;
* активные ошибки — таблица `prtAlert` (`1.3.6.1.2.1.43.18.1.1`):
  критичность (`.2`), группа (`.4`), код (`.7`) и описание (`.8`).
  Вендорский код (`C6000`, `J0511`, `E000`, `SC542`, `13.0000`) извлекается
  из описания регулярным выражением, а при его отсутствии событие
  подписывается `SNMP-<prtAlertCode>`.

Снимок повторяет схему `connectors.ews_hp.get_hp_snapshot`, поэтому
смарт-слияние «S/N → MAC → IP» в `storage/db.py`, журнал `device_events`,
светофор здоровья филиалов и аналитика работают без изменений. Дополнительно
в снимок попадают ключи `supplies` (все расходные материалы с процентами),
`alerts` (активные сообщения консоли) и `snmp_events` — нормализованные
события критичных ошибок: `connectors.registry` берёт их вместо HTTP-журнала
EWS, которого у не-HP аппаратов нет.

`print()` и `input()` не используются.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any

from pysnmp.error import PySnmpError
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    bulk_walk_cmd,
    get_cmd,
    walk_cmd,
)

# --- Стандартные OID Printer-MIB / HOST-RESOURCES-MIB ----------------------
SYS_DESCR_OID: str = "1.3.6.1.2.1.1.1.0"
HR_DEVICE_DESCR_OID: str = "1.3.6.1.2.1.25.3.2.1.3.1"
PRT_GENERAL_SERIAL_NUMBER_OID: str = "1.3.6.1.2.1.43.5.1.1.17.1"
IF_PHYS_ADDRESS_OID: str = "1.3.6.1.2.1.2.2.1.6"

# `prtMarkerLifeCount` (общий пробег), базовая колонка и первый её индекс.
PRT_MARKER_LIFE_COUNT_BASE_OID: str = "1.3.6.1.2.1.43.10.2.1.4"
PRT_MARKER_LIFE_COUNT_INDEX_OID: str = f"{PRT_MARKER_LIFE_COUNT_BASE_OID}.1.1"

# Таблицы расходных материалов и активных сообщений консоли.
PRT_MARKER_SUPPLIES_OID: str = "1.3.6.1.2.1.43.11.1.1"
PRT_ALERT_OID: str = "1.3.6.1.2.1.43.18.1.1"

# Колонки `prtMarkerSuppliesTable`, которые нужны снимку.
SUPPLY_TYPE_COLUMN: str = "5"
SUPPLY_DESCRIPTION_COLUMN: str = "6"
SUPPLY_MAX_CAPACITY_COLUMN: str = "8"
SUPPLY_LEVEL_COLUMN: str = "9"

# Колонки `prtAlertTable`, которые нужны снимку.
ALERT_SEVERITY_COLUMN: str = "2"
ALERT_GROUP_COLUMN: str = "4"
ALERT_CODE_COLUMN: str = "7"
ALERT_DESCRIPTION_COLUMN: str = "8"

# Типы расходных материалов RFC 3805: toner(3) и opc(9) — тонер и барабан.
SUPPLY_TYPE_TONER: int = 3
SUPPLY_TYPE_OPC: int = 9

# Русские названия типов расходных материалов для отчётов и отпечатка.
SUPPLY_TYPE_NAMES: dict[int, str] = {
    1: "Прочее",
    2: "Неизвестно",
    3: "Тонер",
    4: "Отработанный тонер",
    5: "Чернила",
    6: "Картридж с чернилами",
    7: "Красящая лента",
    8: "Отработанные чернила",
    9: "Фотобарабан (OPC)",
    10: "Девелопер",
    11: "Масло печки",
    12: "Твёрдый воск",
    13: "Воск ленты",
    14: "Отработанный воск",
    15: "Печка",
    16: "Коронный провод",
    17: "Клей",
    18: "Очиститель",
}

# Специальные значения `prtMarkerSuppliesLevel` из RFC 3805.
SNMP_LEVEL_OTHER: int = -1
SNMP_LEVEL_UNKNOWN: int = -2
SNMP_LEVEL_SOME_REMAINING: int = -3

# Состояние расходного материала при значении `someRemaining` (-3).
SNMP_STATE_OK: str = "OK"

# Критичность сообщений `prtAlertSeverityLevel`: critical(3), warning(4).
ALERT_SEVERITY_CRITICAL: int = 3
ALERT_SEVERITY_WARNING: int = 4

# Русские названия критичности сообщений консоли.
ALERT_SEVERITY_NAMES: dict[int, str] = {
    1: "Прочее",
    2: "Неизвестно",
    3: "Критично",
    4: "Предупреждение",
}

# Статус аппарата, который отвечает только по SNMP и не сообщает ошибок.
SNMP_READY_STATUS: str = "Готов (SNMP)"

# Порог остатка расходного материала, ниже которого статус предупреждает
# инженера (совпадает с порогом тонера светофора здоровья).
LOW_SUPPLY_PERCENT: int = 15

# Сколько символов описания ошибки попадает в строку статуса.
_STATUS_LIMIT: int = 120

# Community и таймаут одного SNMP-запроса по умолчанию.
SNMP_DEFAULT_COMMUNITY: str = "public"
SNMP_MIB_TIMEOUT: float = 1.5

# Версии SNMP (`mpModel`): 1 — v2c (основная, с GETBULK), 0 — v1 (GETNEXT
# для старых прошивок, которые не понимают v2c).
SNMP_MP_MODELS: tuple[int, ...] = (1, 0)
SNMP_MP_MODEL_V2C: int = 1

# Сколько строк таблицы запрашивать одним GETBULK-пакетом.
SNMP_MAX_REPETITIONS: int = 10

# Тексты ответов pysnmp об отсутствии объекта: такие значения не являются
# данными принтера и не попадают в снимок.
_SNMP_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "no such object",
    "no such instance",
    "no such name",
    "no more variables",
    "endofmibview",
    "end of mib",
)

# Признаки служебного описания прошивки в `sysDescr`: такая строка не
# является названием модели (`HP ETHERNET MULTI-ENVIRONMENT,SN:...`).
_SERVICE_DESCR_MARKERS: tuple[str, ...] = (
    "ethernet multi-environment",
    "jetdirect",
)

# Колонки таблиц, которые обходятся отдельными WALK-запросами.
_SUPPLY_COLUMNS: tuple[str, ...] = (
    SUPPLY_TYPE_COLUMN,
    SUPPLY_DESCRIPTION_COLUMN,
    SUPPLY_MAX_CAPACITY_COLUMN,
    SUPPLY_LEVEL_COLUMN,
)
_ALERT_COLUMNS: tuple[str, ...] = (
    ALERT_SEVERITY_COLUMN,
    ALERT_GROUP_COLUMN,
    ALERT_CODE_COLUMN,
    ALERT_DESCRIPTION_COLUMN,
)

# Точечные GET-запросы: идентификация аппарата и счётчик с первого маркера.
_SCALAR_OIDS: tuple[str, ...] = (
    SYS_DESCR_OID,
    HR_DEVICE_DESCR_OID,
    PRT_GENERAL_SERIAL_NUMBER_OID,
    PRT_MARKER_LIFE_COUNT_INDEX_OID,
)

# Таблицы, которые обходятся WALK-запросами (MAC, расходники, сообщения).
_TABLE_OIDS: tuple[str, ...] = (
    IF_PHYS_ADDRESS_OID,
    *(f"{PRT_MARKER_SUPPLIES_OID}.{column}" for column in _SUPPLY_COLUMNS),
    *(f"{PRT_ALERT_OID}.{column}" for column in _ALERT_COLUMNS),
)

# Вендорский код ошибки в `prtAlertDescription`: Kyocera C6000/J0511,
# Canon E000, Ricoh SC542 и коды HP с точкой (13.0000).
VENDOR_ERROR_CODE_RE: re.Pattern[str] = re.compile(
    r"\b(?:[CJ]\d{4}|E\d{3}|SC\d{3}|\d{2}\.\d{2,4})\b", re.IGNORECASE
)

# Ключевые слова категорий критичных сообщений консоли: порядок важен,
# печка и сканер проверяются раньше общего «аппаратного» отказа.
_ALERT_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "fuser",
        (
            "fuser",
            "fixing",
            "fusing",
            "печк",
            "термозакреп",
            "call service",
            "call for service",
            "service call",
        ),
    ),
    ("jam", ("jam", "paper jam", "misfeed", "замят", "застр")),
    (
        "scanner",
        (
            "scanner",
            "adf",
            "document feeder",
            "ccd",
            "сканер",
            "автоподат",
        ),
    ),
    (
        "hardware",
        (
            "laser",
            "engine",
            "hardware",
            "motor",
            "fan",
            "sensor",
            "лазер",
            "двигател",
            "вентилятор",
            "датчик",
        ),
    ),
)

# Ключевые слова, по которым сообщение консоли считается критичным, даже
# если аппарат выставил уровень `warning` (4).
_CRITICAL_ALERT_KEYWORDS: tuple[str, ...] = (
    "error",
    "failure",
    "fault",
    "jam",
    "call service",
    "call for service",
    "service call",
    "ошибк",
    "неисправ",
    "замят",
)

# Признаки чёрного картриджа в описании расходного материала.
_BLACK_SUPPLY_MARKERS: tuple[str, ...] = ("black", "чёрн", "черн", "blk")


def _snmp_oid_text(name: Any) -> str | None:
    """Вернуть числовой OID из имени переменной SNMP или `None`.

    pysnmp отдаёт имя как `ObjectName`; `prettyPrint()` возвращает
    точечную числовую запись (`1.3.6.1.2.1.1.1.0`), поэтому разбор не
    зависит от загруженных MIB-файлов.
    """
    pretty = getattr(name, "prettyPrint", None)
    if callable(pretty):
        try:
            text = str(pretty())
        except (TypeError, ValueError):
            text = str(name)
    else:
        text = str(name)
    text = text.strip()
    return text or None


def _snmp_value_text(value: Any) -> str | None:
    """Вернуть текстовое значение переменной SNMP или `None`.

    Ответы об отсутствии объекта (`No Such Object`, `No Such Instance`,
    `endOfMibView`) и пустые строки данными принтера не считаются.
    """
    if value is None:
        return None
    pretty = getattr(value, "prettyPrint", None)
    if callable(pretty):
        try:
            text = str(pretty())
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = text.strip()
    if not text:
        return None
    if any(marker in text.casefold() for marker in _SNMP_PLACEHOLDER_MARKERS):
        return None
    return text


def _oid_sort_key(oid: str) -> tuple[int, ...]:
    """Построить ключ сортировки OID: индексы таблиц сравниваются числами.

    Без числовой сортировки индекс `.10` вставал бы перед `.2`, и
    расходные материалы выводились бы в произвольном порядке.
    """
    parts: list[int] = []
    for chunk in str(oid).split("."):
        if chunk.isdigit():
            parts.append(int(chunk))
    return tuple(parts)


def _table_rows(
    values: Mapping[str, str],
    base_oid: str,
    columns: Sequence[str],
) -> dict[str, dict[str, str]]:
    """Сгруппировать значения таблицы SNMP по индексу строки.

    `values` — словарь «OID → значение» из WALK-запросов. Для каждой
    колонки из `columns` отбираются OID вида `<base_oid>.<колонка>.<индекс>`;
    индекс (`1.1`, `1.2`, ...) становится ключом строки таблицы.
    """
    rows: dict[str, dict[str, str]] = {}
    for oid, raw in values.items():
        for column in columns:
            marker = f"{base_oid}.{column}."
            if oid.startswith(marker):
                index = oid[len(marker):]
                if index:
                    rows.setdefault(index, {})[column] = raw
                break
    return rows


def _to_int(value: Any) -> int | None:
    """Привести значение SNMP к целому числу или вернуть `None`."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    match = re.search(r"-?\d+", text)
    if match is None:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def supply_type_name(type_code: int | None) -> str:
    """Вернуть русское название типа расходного материала RFC 3805."""
    if type_code is None:
        return "Расходный материал"
    return SUPPLY_TYPE_NAMES.get(type_code, "Расходный материал")


def supply_percent(
    level: int | None, max_capacity: int | None
) -> tuple[int | None, str | None]:
    """Посчитать остаток расходного материала в процентах.

    Возвращает пару `(процент, состояние)`:

    * `level = -3` (`someRemaining`) — процент неизвестен, состояние `OK`;
    * `level = -2` (`unknown`) и `-1` (`other`) — данных нет;
    * `level >= 0` при положительной ёмкости — `round(level / max * 100)`,
      ограниченный диапазоном `0..100` (прошивки иногда отдают остаток
      больше заявленной ёмкости).
    """
    if level is None:
        return None, None
    if level == SNMP_LEVEL_SOME_REMAINING:
        return None, SNMP_STATE_OK
    if level < 0:
        return None, None
    if max_capacity is None or max_capacity <= 0:
        return None, None
    percent = round(level / max_capacity * 100)
    return min(max(percent, 0), 100), None


def collect_supplies(values: Mapping[str, str]) -> list[dict[str, Any]]:
    """Разобрать таблицу `prtMarkerSuppliesTable` в список расходников.

    Каждый элемент содержит индекс строки, описание, тип (`3` — тонер,
    `9` — фотобарабан), ёмкость, текущий остаток, вычисленный процент и
    состояние. Список упорядочен по индексу таблицы, поэтому на аппаратах
    с несколькими картриджами порядок стабилен.
    """
    rows = _table_rows(values, PRT_MARKER_SUPPLIES_OID, _SUPPLY_COLUMNS)
    supplies: list[dict[str, Any]] = []
    for index in sorted(rows, key=_oid_sort_key):
        row = rows[index]
        type_code = _to_int(row.get(SUPPLY_TYPE_COLUMN))
        max_capacity = _to_int(row.get(SUPPLY_MAX_CAPACITY_COLUMN))
        level = _to_int(row.get(SUPPLY_LEVEL_COLUMN))
        percent, state = supply_percent(level, max_capacity)
        description = (row.get(SUPPLY_DESCRIPTION_COLUMN) or "").strip()
        supplies.append(
            {
                "index": index,
                "description": description or supply_type_name(type_code),
                "type": type_code,
                "type_name": supply_type_name(type_code),
                "level": level,
                "max_capacity": max_capacity,
                "percent": percent,
                "state": state,
            }
        )
    return supplies


def extract_vendor_error_code(description: str | None) -> str | None:
    """Извлечь вендорский код ошибки из описания сообщения консоли.

    Примеры: `"Call service C6000"` → `C6000`, `"Jam J0511"` → `J0511`,
    `"Error E000"` → `E000`, `"SC542"` → `SC542`, `"13.0000"` → `13.0000`.
    Возвращает код в верхнем регистре либо `None`, если текстового кода
    в описании нет.
    """
    match = VENDOR_ERROR_CODE_RE.search(str(description or ""))
    return match.group(0).upper() if match is not None else None


def classify_alert(description: str | None) -> str:
    """Отнести сообщение консоли к категории узла.

    Категории (`fuser`, `jam`, `scanner`, `hardware`) используются в
    отчётах и отпечатке устройства, а также при выборе текста статуса.
    Незнакомое сообщение считается аппаратным отказом (`hardware`).
    """
    text = str(description or "").casefold()
    for category, keywords in _ALERT_CATEGORY_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return category
    return "hardware"


def is_critical_alert(
    severity: int | None, description: str | None
) -> bool:
    """Проверить, что сообщение консоли требует вмешательства инженера.

    Критичным считается сообщение с уровнем `critical` (3), а также
    сообщение уровня `warning` (4), в тексте которого есть признаки
    отказа: замятие, ошибка печки, сканера, лазера или принтер просит
    вызвать сервис.
    """
    if severity == ALERT_SEVERITY_CRITICAL:
        return True
    text = str(description or "").casefold()
    return any(keyword in text for keyword in _CRITICAL_ALERT_KEYWORDS)


def alert_event_code(
    description: str | None, alert_code: int | None
) -> str:
    """Собрать код нормализованного события из сообщения консоли.

    Приоритет у вендорского кода из описания (`C6000`, `J0511`, `SC542`):
    именно его инженер ищет в сервис-мануале. Если текстового кода нет,
    событие подписывается `SNMP-<prtAlertCode>` (например, `SNMP-1103`).
    """
    vendor_code = extract_vendor_error_code(description)
    if vendor_code is not None:
        return vendor_code
    if alert_code is not None:
        return f"SNMP-{alert_code}"
    return "SNMP-ALERT"


def collect_alerts(values: Mapping[str, str]) -> list[dict[str, Any]]:
    """Разобрать таблицу `prtAlertTable` в список активных сообщений.

    Каждое сообщение содержит критичность, группу, код, описание,
    вендорский код, категорию узла и признак `critical`. Пустые строки
    таблицы (без кода, описания и критичности) пропускаются.
    """
    rows = _table_rows(values, PRT_ALERT_OID, _ALERT_COLUMNS)
    alerts: list[dict[str, Any]] = []
    for index in sorted(rows, key=_oid_sort_key):
        row = rows[index]
        severity = _to_int(row.get(ALERT_SEVERITY_COLUMN))
        group = _to_int(row.get(ALERT_GROUP_COLUMN))
        code = _to_int(row.get(ALERT_CODE_COLUMN))
        description = (row.get(ALERT_DESCRIPTION_COLUMN) or "").strip()
        if severity is None and code is None and not description:
            continue
        alerts.append(
            {
                "index": index,
                "severity": severity,
                "severity_name": ALERT_SEVERITY_NAMES.get(
                    severity if severity is not None else 0, "Неизвестно"
                ),
                "group": group,
                "code": code,
                "description": description,
                "vendor_code": extract_vendor_error_code(description),
                "event_code": alert_event_code(description, code),
                "category": classify_alert(description),
                "critical": is_critical_alert(severity, description),
            }
        )
    return alerts


def _mac_from_text(raw: str | None) -> str | None:
    """Привести значение `ifPhysAddress` к виду `AA:BB:CC:DD:EE:FF`.

    pysnmp отдаёт MAC как `0x001122334455`, реже — с разделителями или
    сплошной строкой из 12 hex-символов. Нулевой адрес и значения другой
    длины (например, 8 байт у туннельных интерфейсов) не принимаются.
    """
    text = str(raw or "").strip()
    if text.lower().startswith("0x"):
        # Префикс pysnmp: без его отсечения «0» из «0x» давала бы лишний
        # hex-символ и адрес не проходил проверку длины.
        text = text[2:]
    compact = re.sub(r"[^0-9A-Fa-f]", "", text)
    if len(compact) != 12:
        return None
    value = ":".join(
        compact[index: index + 2] for index in range(0, 12, 2)
    ).upper()
    if value == "00:00:00:00:00:00":
        return None
    return value


def extract_mac(values: Mapping[str, str]) -> str | None:
    """Выбрать первый непустой Ethernet-MAC из таблицы `ifPhysAddress`.

    Прошивки возвращают интерфейсы в произвольном порядке (loopback,
    туннели, Wi-Fi), поэтому перебираются все строки таблицы и берётся
    первый адрес корректной 6-байтовой длины, отсортированный по OID.
    """
    for oid in sorted(values, key=_oid_sort_key):
        if not oid.startswith(f"{IF_PHYS_ADDRESS_OID}."):
            continue
        mac = _mac_from_text(values[oid])
        if mac is not None:
            return mac
    return None


def _is_black_supply(supply: Mapping[str, Any]) -> bool:
    """Проверить, что расходный материал — чёрный (K) картридж."""
    text = str(supply.get("description") or "").casefold()
    return any(marker in text for marker in _BLACK_SUPPLY_MARKERS)


def toner_from_supplies(
    supplies: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Собрать блок `toner` снимка из расходных материалов Printer-MIB.

    Чёрный тонер (`prtMarkerSuppliesType = 3`) попадает в ключ `black`:
    именно его читают светофор здоровья, аналитика, реестр и карточка
    принтера. Фотобарабан (`9` — OPC/drum) сохраняется в ключе `drum`,
    поэтому износ барабана виден в сервисной карточке. Остальные
    расходники остаются в подробном списке `supplies` снимка.
    """
    toner: dict[str, Any] = {}

    toner_supplies = [
        supply
        for supply in supplies
        if supply.get("type") == SUPPLY_TYPE_TONER
    ]
    black = next(
        (supply for supply in toner_supplies if _is_black_supply(supply)),
        toner_supplies[0] if toner_supplies else None,
    )
    if black is not None:
        toner["black"] = {
            "level": black.get("percent"),
            "state": black.get("state"),
            "description": black.get("description"),
        }

    drum = next(
        (
            supply
            for supply in supplies
            if supply.get("type") == SUPPLY_TYPE_OPC
        ),
        None,
    )
    if drum is not None:
        toner["drum"] = {
            "level": drum.get("percent"),
            "state": drum.get("state"),
            "description": drum.get("description"),
        }
    return toner


def jams_from_alerts(alerts: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Собрать блок `jams` снимка из сообщений о замятиях бумаги.

    Printer-MIB не отдаёт накопленный счётчик замятий, поэтому значение
    `total` — число **активных** замятий: светофор здоровья и карточка
    принтера показывают аппарат требующим внимания, пока замятие не
    устранено.
    """
    active = [
        alert for alert in alerts if alert.get("category") == "jam"
    ]
    return {"total": len(active)} if active else {}


def _status_from_alerts(
    alerts: Sequence[Mapping[str, Any]],
    supplies: Sequence[Mapping[str, Any]],
) -> str:
    """Составить строку состояния аппарата по сообщениям консоли.

    Приоритет: первое критичное сообщение (обычно «Call service C6000»),
    затем любое сообщение консоли, затем предупреждение о низком остатке
    расходного материала и только потом «Готов (SNMP)».
    """
    for alert in alerts:
        description = str(alert.get("description") or "").strip()
        if alert.get("critical") and description:
            return f"SNMP: {description}"[:_STATUS_LIMIT]

    for alert in alerts:
        description = str(alert.get("description") or "").strip()
        if description:
            return f"SNMP: {description}"[:_STATUS_LIMIT]

    for supply in supplies:
        percent = supply.get("percent")
        if isinstance(percent, bool) or not isinstance(percent, int):
            continue
        if percent < LOW_SUPPLY_PERCENT:
            description = str(supply.get("description") or "").strip()
            return (
                f"Низкий уровень: {description} {percent} %"
            )[:_STATUS_LIMIT]
    return SNMP_READY_STATUS


def _model_from_sys_descr(sys_descr: str | None) -> str:
    """Извлечь модель из строки `sysDescr`.

    Локальная копия парсера `connectors.net_scan._parse_snmp_model`:
    импортировать `net_scan` отсюда нельзя — он сам импортирует
    `connectors.snmp_printer_mib` (`query_printer_mac`,
    `PRT_MARKER_LIFE_COUNT_INDEX_OID`), получилась бы циклическая
    зависимость.

    Если строка содержит фрагмент `MODEL:`, берётся значение до ближайшей
    запятой или точки с запятой. Иначе возвращается очищенная строка
    `sysDescr[:100]` — так поступают прошивки Kyocera и Brother, у которых
    название аппарата стоит в начале описания.
    """
    text = str(sys_descr or "").strip()
    if not text:
        return ""
    match = re.search(r"MODEL:\s*([^,;]+)", text, re.IGNORECASE)
    if match is not None:
        value = match.group(1).strip()
        if value:
            return value
    return text[:100].strip()


def _looks_like_model(text: str) -> bool:
    """Проверить, что текст похож на название модели, а не на описание прошивки.

    Названием считается строка с буквенно-цифровым обозначением серии
    (`M521dn`, `ECOSYS M2040dn`, `B205`) и без служебных маркеров
    `_SERVICE_DESCR_MARKERS`. Поэтому `HP ETHERNET MULTI-ENVIRONMENT,SN:...`
    моделью не считается и уступает `hrDeviceDescr`.
    """
    value = str(text or "").strip()
    if not value:
        return False
    lowered = value.casefold()
    if any(marker in lowered for marker in _SERVICE_DESCR_MARKERS):
        return False
    return re.search(r"[A-Za-zА-Яа-я]\d{2,}|\d{3,}", value) is not None


def _model_from_values(values: Mapping[str, str]) -> str:
    """Определить модель аппарата: `sysDescr`, затем `hrDeviceDescr`.

    Приоритет у `sysDescr` (`1.3.6.1.2.1.1.1.0`): производители пишут в
    него полное название аппарата (`MODEL: ...` у Kyocera, строка с
    моделью у Brother, Canon и Xerox). Если `sysDescr` оказался служебным
    описанием прошивки HP (`HP ETHERNET MULTI-ENVIRONMENT,SN:...`),
    берётся `hrDeviceDescr` (`1.3.6.1.2.1.25.3.2.1.3.1`) — у HP именно он
    содержит модель (`HP LaserJet Pro MFP M521dn`).
    """
    sys_model = _model_from_sys_descr(values.get(SYS_DESCR_OID))
    if _looks_like_model(sys_model):
        return sys_model
    hr_model = str(values.get(HR_DEVICE_DESCR_OID) or "").strip()
    if hr_model:
        return hr_model
    return sys_model


def _page_count_from_values(values: Mapping[str, str]) -> int | None:
    """Прочитать `prtMarkerLifeCount` (общий пробег) любого маркера.

    Аппараты с несколькими печатными движками отдают несколько счётчиков;
    берётся наибольший, потому что он соответствует суммарной наработке.
    """
    counters: list[int] = []
    for oid, raw in values.items():
        if not oid.startswith(f"{PRT_MARKER_LIFE_COUNT_BASE_OID}."):
            continue
        value = _to_int(raw)
        if value is not None and value > 0:
            counters.append(value)
    return max(counters) if counters else None


def alerts_to_events(
    alerts: Sequence[Mapping[str, Any]], page_count: int | None
) -> list[dict[str, Any]]:
    """Преобразовать критичные сообщения консоли в события журнала.

    Событие повторяет структуру записей `device_events`
    (`code`, `page_count`, `timestamp`), поэтому попадает в журнал
    аппарата, дельту новых ошибок «Реестра принтеров», светофор здоровья
    филиалов и аналитику без изменений в `storage/db.py`. Дополнительные
    ключи (`description`, `category`, `severity`) сохраняются для отчётов
    и отпечатка устройства.

    `page_count` — общий пробег на момент опроса: по нему `storage/db.py`
    отличает повторную запись того же кода от нового появления ошибки.
    """
    events: list[dict[str, Any]] = []
    for alert in alerts:
        if not alert.get("critical"):
            continue
        code = str(alert.get("event_code") or "").strip()
        if not code:
            continue
        events.append(
            {
                "code": code,
                "page_count": int(page_count or 0),
                "timestamp": None,
                "description": alert.get("description") or "",
                "category": alert.get("category"),
                "severity": alert.get("severity"),
            }
        )
    return events


def build_printer_mib_snapshot(
    values: Mapping[str, str],
) -> dict[str, Any] | None:
    """Собрать снимок состояния принтера из ответов Printer-MIB.

    `values` — словарь «OID → значение», полученный обходом стандартных
    таблиц RFC 3805 (например, из `query_printer_mib` либо тестовых
    наборов OID). Возвращается словарь в схеме
    `connectors.ews_hp.get_hp_snapshot`:

    * `model`, `status`, `page_count`, `toner`, `device_info`, `usage`,
      `capabilities`, `jams` — поля, которые читают `storage/db.py`,
      светофор здоровья и карточка принтера;
    * `supplies` — все расходные материалы с процентами и описаниями;
    * `alerts` — активные сообщения консоли (`prtAlertTable`);
    * `snmp_events` — нормализованные события критичных ошибок для
      журнала `device_events`.

    Возвращается `None`, если ответ не содержит признаков принтера:
    ни модели, ни серийного номера, ни пробега, ни расходных материалов.
    """
    if not values:
        return None

    model = _model_from_values(values)
    serial_number = (
        str(values.get(PRT_GENERAL_SERIAL_NUMBER_OID) or "").strip() or None
    )
    page_count = _page_count_from_values(values)
    mac_address = extract_mac(values)
    supplies = collect_supplies(values)
    alerts = collect_alerts(values)
    toner = toner_from_supplies(supplies)
    jams = jams_from_alerts(alerts)

    if not model and serial_number is None and page_count is None and not toner:
        return None

    return {
        "model": model,
        "status": _status_from_alerts(alerts, supplies),
        "toner": toner,
        # Отсутствующий `prtMarkerLifeCount` отдаётся как `None`, а не `0`:
        # в базе такое показание не должно обнулять известный пробег.
        "page_count": page_count if page_count else None,
        "device_info": {
            "serial_number": serial_number,
            "product_number": None,
            "firmware": None,
            "hostname": None,
            "mac_address": mac_address,
        },
        "usage": {
            "total_pages": page_count,
            "duplex_sheets": None,
            "copy_pages": None,
            "scan_total": None,
            "scan_flatbed": None,
            "scan_adf": None,
        },
        "capabilities": {"is_mfp": False, "has_adf": False},
        "jams": jams,
        "supplies": supplies,
        "alerts": alerts,
        "snmp_events": alerts_to_events(alerts, page_count),
    }


async def _read_scalar(
    engine: SnmpEngine,
    transport_target: UdpTransportTarget,
    community: str,
    mp_model: int,
    oid: str,
) -> dict[str, str]:
    """Прочитать один скалярный OID и вернуть пару «OID → значение».

    Ошибки сети, таймаут и ответы об отсутствии объекта дают пустой
    словарь: снимок собирается из тех OID, которые аппарат реально отдал.
    """
    try:
        (
            error_indication,
            error_status,
            _error_index,
            var_binds,
        ) = await get_cmd(
            engine,
            CommunityData(community, mpModel=mp_model),
            transport_target,
            ContextData(),
            ObjectType(ObjectIdentity(oid)),
            lookupMib=False,
        )
    except (TimeoutError, OSError, PySnmpError):
        return {}

    if error_indication or error_status or not var_binds:
        return {}

    values: dict[str, str] = {}
    for name, value in var_binds:
        oid_text = _snmp_oid_text(name)
        value_text = _snmp_value_text(value)
        if oid_text is not None and value_text is not None:
            values[oid_text] = value_text
    return values


async def _walk_values(
    engine: SnmpEngine,
    transport_target: UdpTransportTarget,
    community: str,
    mp_model: int,
    base_oid: str,
) -> dict[str, str]:
    """Обойти поддерево OID и вернуть словарь «OID → значение».

    Для SNMPv2c используется GETBULK (`bulk_walk_cmd`), для SNMPv1 —
    GETNEXT (`walk_cmd`): старые JetDirect и Kyocera не поддерживают
    GETBULK. `lexicographicMode=False` останавливает обход сразу после
    выхода за пределы запрошенной колонки, поэтому walk не уходит в конец
    дерева MIB и не тянет лишние данные.
    """
    auth = CommunityData(community, mpModel=mp_model)
    context = ContextData()
    values: dict[str, str] = {}

    try:
        if mp_model == SNMP_MP_MODEL_V2C:
            walker = bulk_walk_cmd(
                engine,
                auth,
                transport_target,
                context,
                0,
                SNMP_MAX_REPETITIONS,
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
                lookupMib=False,
            )
        else:
            walker = walk_cmd(
                engine,
                auth,
                transport_target,
                context,
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
                lookupMib=False,
            )

        async for (
            error_indication,
            error_status,
            _error_index,
            var_binds,
        ) in walker:
            if error_indication or error_status:
                break
            for name, value in var_binds:
                oid_text = _snmp_oid_text(name)
                value_text = _snmp_value_text(value)
                if oid_text is None or value_text is None:
                    continue
                if not oid_text.startswith(f"{base_oid}."):
                    continue
                values[oid_text] = value_text
    except (TimeoutError, OSError, PySnmpError):
        return values

    return values


async def _collect_values(
    ip: str,
    community: str,
    timeout: float,
    mp_model: int,
) -> dict[str, str]:
    """Прочитать все OID снимка одной версией SNMP за один таймаут.

    Скалярные GET-запросы и WALK-обходы таблиц выполняются параллельно
    одним `SnmpEngine`, поэтому опрос неготового аппарата занимает не
    больше одного таймаута. Диспетчер движка закрывается в `finally`.
    """
    results: list[dict[str, str]] = []
    engine = SnmpEngine()
    try:
        try:
            transport_target = await UdpTransportTarget.create(
                (ip, 161), timeout=timeout, retries=0
            )
        except (TimeoutError, OSError, PySnmpError):
            return {}

        results = list(
            await asyncio.gather(
                *(
                    _walk_values(
                        engine, transport_target, community, mp_model, oid
                    )
                    for oid in _TABLE_OIDS
                ),
                *(
                    _read_scalar(
                        engine, transport_target, community, mp_model, oid
                    )
                    for oid in _SCALAR_OIDS
                ),
            )
        )
    finally:
        engine.close_dispatcher()

    merged: dict[str, str] = {}
    for part in results:
        merged.update(part)
    return merged


async def query_printer_mib(
    ip: str,
    community: str = SNMP_DEFAULT_COMMUNITY,
    timeout: float = SNMP_MIB_TIMEOUT,
) -> dict[str, Any] | None:
    """Опросить принтер по RFC 3805 (Printer-MIB v2) и собрать снимок.

    Сначала выполняется SNMPv2c, при отсутствии ответа — SNMPv1
    (community `public` по умолчанию). Модель, серийный номер и пробег
    берутся из `hrDeviceDescr` / `sysDescr` / `prtGeneralSerialNumber` /
    `prtMarkerLifeCount`, MAC — из `ifPhysAddress`, тонер и барабан — из
    `prtMarkerSuppliesTable`, активные ошибки — из `prtAlertTable`.

    Возвращает словарь в схеме `connectors.ews_hp.get_hp_snapshot`
    (`model`, `status`, `toner`, `page_count`, `device_info`, `usage`,
    `capabilities`, `jams`, `supplies`, `alerts`, `snmp_events`) либо
    `None`, если аппарат не ответил ни по одной версии протокола (порт
    161/UDP закрыт, community отличается от `public`) или ответ не
    содержит признаков принтера.
    """
    address = str(ip or "").strip()
    if not address:
        return None

    for mp_model in SNMP_MP_MODELS:
        try:
            values = await _collect_values(
                address, community, timeout, mp_model
            )
        except (TimeoutError, OSError, PySnmpError):
            values = {}
        if values:
            return build_printer_mib_snapshot(values)
    return None


async def query_printer_mac(
    ip: str,
    community: str = SNMP_DEFAULT_COMMUNITY,
    timeout: float = SNMP_MIB_TIMEOUT,
) -> str | None:
    """Прочитать только MAC-адрес принтера из таблицы `ifPhysAddress`.

    Лёгкий запрос для сканера подсети (`connectors.net_scan`): один WALK
    вместо полного снимка. Возвращает адрес `XX:XX:XX:XX:XX:XX` либо
    `None`, если аппарат не ответил или не отдал корректный Ethernet-MAC.
    """
    address = str(ip or "").strip()
    if not address:
        return None

    for mp_model in SNMP_MP_MODELS:
        values: dict[str, str] = {}
        engine = SnmpEngine()
        try:
            try:
                transport_target = await UdpTransportTarget.create(
                    (address, 161), timeout=timeout, retries=0
                )
            except (TimeoutError, OSError, PySnmpError):
                return None
            values = await _walk_values(
                engine,
                transport_target,
                community,
                mp_model,
                IF_PHYS_ADDRESS_OID,
            )
        except (TimeoutError, OSError, PySnmpError):
            values = {}
        finally:
            engine.close_dispatcher()

        mac_address = extract_mac(values)
        if mac_address is not None:
            return mac_address
    return None
