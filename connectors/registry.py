# connectors/registry.py
"""Реестр офисов и пакетная проверка принтеров в подсетях.

Модуль загружает таблицу локаций из CSV/TSV (файл, сохранённый из Excel),
формирует список целей для опроса в 50-м диапазоне подсети и асинхронно
диагностирует принтеры через `connectors.ews_hp`.
"""

import asyncio
import csv
import errno
import io
import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import aiohttp
from aiohpprinter import HpPrinterError

from config.settings import PRINTER_SCAN_COUNT, PRINTER_START_OCTET
from connectors.ews_hp import (
    DEEP_SLEEP_STATUS,
    get_event_log,
    get_hp_snapshot,
    is_jetdirect_open,
    minimal_online_snapshot,
)
from storage.db import compute_new_errors, get_latest_snapshot

# Коды системных ошибок Windows, означающие отсутствие маршрута до сети:
# 1231 — ERROR_NETWORK_UNREACHABLE (сеть полностью отключена),
# 10051 — ERROR_NETWORK_UNREACHABLE, 10065 — ERROR_HOST_UNREACHABLE.
_NO_ROUTE_WINERRORS: frozenset[int] = frozenset({1231, 10051, 10065})

# Коды errno (POSIX), означающие недоступность сети или хоста.
_NO_ROUTE_ERRNOS: frozenset[int] = frozenset(
    {errno.ENETUNREACH, errno.EHOSTUNREACH}
)

# Русские и английские варианты заголовков колонок таблицы локаций.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("имя", "код", "локация", "name", "code", "office"),
    "subnet": ("сеть", "подсеть", "subnet", "network"),
    "phone": ("телефон", "тел", "phone"),
    "city": ("город", "city"),
    "address": ("адрес", "address"),
}

# Код локации: 2–32 символа без пробелов и разделителей таблицы
# (например, MSK1, DELTA, SKK/SOCH, СПБ-2).
_OFFICE_CODE_RE: re.Pattern[str] = re.compile(r"^[^\s;\t\r\n]{2,32}$")

# Разделители токенов CLI-аргументов: пробелы, запятые и точки с запятой.
_TOKEN_SPLIT_RE: re.Pattern[str] = re.compile(r"[\s,;]+")

# Поддерживаемые разделители CSV/TSV.
_SEMICOLON: str = ";"
_TAB: str = "\t"

# Быстрая проверка доступности принтера: TCP-порт и таймаут в секундах.
_TCP_PROBE_PORT: int = 80
_TCP_PROBE_TIMEOUT: float = 2.0

# Одновременность глубокого опроса подсети (1–254): низкая, чтобы полный
# перебор одного офиса занимал ~12–15 секунд без всплесков нагрузки.
DEEP_SCAN_CONCURRENCY: int = 5

# Границы полного опроса подсети офиса (все хосты от .1 до .254).
_DEEP_SCAN_FIRST_OCTET: int = 1
_DEEP_SCAN_LAST_OCTET: int = 254


@dataclass(slots=True)
class OfficeLocation:
    """Локация (офис) из реестра: код, подсеть и контактные данные."""

    code: str
    subnet: str
    phone: str | None = None
    city: str | None = None
    address: str | None = None

    def __post_init__(self) -> None:
        """Нормализовать и проверить код локации и адрес сети."""
        self.code = str(self.code).strip().upper()
        if _OFFICE_CODE_RE.fullmatch(self.code) is None:
            raise ValueError(
                "Код локации должен содержать от 2 до 32 символов "
                f"без пробелов: {self.code!r}"
            )

        raw_subnet = str(self.subnet).strip()
        network_text = raw_subnet if "/" in raw_subnet else f"{raw_subnet}/24"
        try:
            network = ipaddress.IPv4Network(network_text, strict=False)
        except ValueError as exc:
            raise ValueError(
                f"Некорректный адрес сети: {raw_subnet!r}"
            ) from exc
        self.subnet = str(network.network_address)

        self.phone = _normalize_optional(self.phone)
        self.city = _normalize_optional(self.city)
        self.address = _normalize_optional(self.address)


def _normalize_optional(value: str | None) -> str | None:
    """Привести необязательное поле: обрезать пробелы, пустое → None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(slots=True)
class PrinterTarget:
    """Цель опроса: IP-адрес принтера и, при известности, локация."""

    ip: str
    office: OfficeLocation | None = None

    def __post_init__(self) -> None:
        """Проверить и нормализовать IPv4-адрес цели."""
        raw_ip = str(self.ip).strip()
        try:
            self.ip = str(ipaddress.IPv4Address(raw_ip))
        except ValueError as exc:
            raise ValueError(f"Некорректный IP-адрес: {raw_ip!r}") from exc


@dataclass(slots=True)
class PrinterScanResult:
    """Результат опроса одной цели: статус, снимок и описание ошибки.

    Поля `events` и `new_errors` заполняются пакетным опросом только при
    включённых флагах `include_events` / `check_db_delta`; по умолчанию они
    пусты, поэтому существующий CLI продолжает работать без изменений.
    """

    target: PrinterTarget
    status: Literal["ONLINE", "OFFLINE", "NO_ROUTE"]
    data: dict[str, Any] | None = None
    error_detail: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    new_errors: list[str] = field(default_factory=list)


def _decode_table(path: Path) -> str:
    """Прочитать файл таблицы в UTF-8 (с BOM) либо в cp1251."""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251")


def _detect_delimiter(text: str) -> str:
    """Определить разделитель таблицы (`;` или `\\t`) по первым строкам."""
    sample = [line for line in text.splitlines() if line.strip()][:5]
    semicolons = sum(line.count(_SEMICOLON) for line in sample)
    tabs = sum(line.count(_TAB) for line in sample)
    return _TAB if tabs > semicolons else _SEMICOLON


def _header_map(row: list[str]) -> dict[str, int] | None:
    """
    Распознать строку заголовков и вернуть индексы известных колонок.

    Возвращает `None`, если в строке нет обязательных колонок `имя` и `сеть`,
    то есть строка является данными, а не заголовком.
    """
    normalized = [cell.strip().lower() for cell in row]
    mapping: dict[str, int] = {}
    for key, aliases in _COLUMN_ALIASES.items():
        for index, cell in enumerate(normalized):
            if cell in aliases:
                mapping[key] = index
                break
    if "code" in mapping and "subnet" in mapping:
        return mapping
    return None


def _row_value(
    row: list[str],
    mapping: dict[str, int] | None,
    key: str,
    position: int,
) -> str | None:
    """
    Достать значение ячейки по заголовку или позиции и нормализовать его.

    Пустые ячейки и отсутствующие колонки возвращают `None`.
    """
    if mapping is not None:
        index = mapping.get(key)
        if index is None or index >= len(row):
            return None
    else:
        if position >= len(row):
            return None
        index = position
    return _normalize_optional(row[index])


def load_offices_table(path: Path) -> list[OfficeLocation]:
    """
    Загрузить реестр локаций из CSV/TSV-файла, сохранённого из Excel.

    Поддерживаются кодировки `utf-8-sig` и `cp1251`, разделители `;` и `\\t`,
    наличие строки заголовков (`имя`, `сеть`, `телефон`, `город`, `адрес`)
    и данные без заголовка. Пустые строки игнорируются, пустые ячейки
    преобразуются в `None`.

    Возвращает список локаций в порядке следования строк файла. При
    отсутствии обязательных полей `имя`/`сеть` или некорректном адресе
    сети выбрасывает `ValueError` с номером строки.
    """
    text = _decode_table(Path(path))
    delimiter = _detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    offices: list[OfficeLocation] = []
    mapping: dict[str, int] | None = None
    header_checked = False

    for line_number, row in enumerate(reader, start=1):
        if not any(cell.strip() for cell in row):
            continue

        if not header_checked:
            mapping = _header_map(row)
            header_checked = True
            if mapping is not None:
                continue

        code = _row_value(row, mapping, "code", 0)
        subnet = _row_value(row, mapping, "subnet", 1)
        if code is None or subnet is None:
            raise ValueError(
                f"Строка {line_number}: не заполнены обязательные поля "
                "«имя» и «сеть»"
            )

        try:
            offices.append(
                OfficeLocation(
                    code=code,
                    subnet=subnet,
                    phone=_row_value(row, mapping, "phone", 2),
                    city=_row_value(row, mapping, "city", 3),
                    address=_row_value(row, mapping, "address", 4),
                )
            )
        except ValueError as exc:
            raise ValueError(f"Строка {line_number}: {exc}") from exc

    return offices


def expand_office_targets(
    office: OfficeLocation,
    start_octet: int = PRINTER_START_OCTET,
    count: int = PRINTER_SCAN_COUNT,
    deep_scan: bool = False,
    extra_ips: Sequence[str] | None = None,
) -> list[PrinterTarget]:
    """
    Сформировать список IP-адресов для опроса в подсети локации.

    В обычном режиме адреса идут последовательно от `start_octet` (по
    умолчанию `.50`) в количестве `count`. Последний октет не должен
    превышать `254`, иначе выбрасывается `ValueError`. Дополнительно в
    конец списка добавляются корректные адреса `extra_ips`, принадлежащие
    подсети локации: так в обычный опрос всегда попадают ранее найденные
    DHCP-принтеры с нестандартными адресами (`.80`, `.81`, `.151`).
    Некорректные и чужие подсети адреса игнорируются, дубликаты удаляются
    с сохранением порядка появления.

    При `deep_scan=True` формируются все хосты подсети от `.1` до `.254`:
    параметры `start_octet` и `count` игнорируются, а `extra_ips` не нужны,
    потому что полный диапазон уже содержит любой известный адрес.
    """
    network = ipaddress.IPv4Network(f"{office.subnet}/24", strict=False)
    base = int(network.network_address)

    if deep_scan:
        octets = range(_DEEP_SCAN_FIRST_OCTET, _DEEP_SCAN_LAST_OCTET + 1)
    else:
        if count < 1:
            raise ValueError(
                "Количество адресов для опроса должно быть не меньше 1"
            )
        if not 1 <= start_octet <= 254:
            raise ValueError(
                f"Начальный октет должен быть в диапазоне 1–254: {start_octet}"
            )

        end_octet = start_octet + count - 1
        if end_octet > 254:
            raise ValueError(
                f"Диапазон .{start_octet}–.{end_octet} выходит за пределы "
                "подсети (максимальный последний октет — .254)"
            )
        octets = range(start_octet, end_octet + 1)

    targets = [
        PrinterTarget(
            ip=str(ipaddress.IPv4Address(base + octet)),
            office=office,
        )
        for octet in octets
    ]
    if deep_scan or not extra_ips:
        return targets

    seen: set[str] = {target.ip for target in targets}
    for raw_ip in extra_ips:
        try:
            address = ipaddress.IPv4Address(str(raw_ip).strip())
        except ValueError:
            continue
        if address not in network or str(address) in seen:
            continue
        seen.add(str(address))
        targets.append(PrinterTarget(ip=str(address), office=office))
    return targets


def split_cli_tokens(raw_values: str | Sequence[str]) -> list[str]:
    """
    Разбить значения CLI-аргумента на отдельные токены.

    Принимает строку или последовательность строк (например, список от
    `argparse` с `nargs="+"`), разбивает каждый элемент по пробелам,
    запятым и точкам с запятой, отбрасывает пустые значения и убирает
    дубликаты с сохранением порядка первого появления.
    """
    chunks: Sequence[str] = (
        (raw_values,) if isinstance(raw_values, str) else raw_values
    )

    tokens: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for token in _TOKEN_SPLIT_RE.split(str(chunk)):
            value = token.strip()
            if not value or value in seen:
                continue
            seen.add(value)
            tokens.append(value)
    return tokens


def parse_ips_argument(raw_ips: str | Sequence[str]) -> list[PrinterTarget]:
    """
    Разобрать IP-адреса из строки или списка токенов CLI.

    Значения могут быть перечислены через пробелы, запятые или точки
    с запятой (`--ips 10.0.0.1 10.0.0.2`, `--ips 10.0.0.1,10.0.0.2`).
    Пустые фрагменты и дубликаты игнорируются, каждый адрес проверяется
    через `ipaddress.IPv4Address`. Локация у целей не задаётся
    (`office=None`). При некорректном адресе выбрасывается `ValueError`.
    """
    targets: list[PrinterTarget] = []
    for value in split_cli_tokens(raw_ips):
        try:
            ipaddress.IPv4Address(value)
        except ValueError as exc:
            raise ValueError(f"Некорректный IP-адрес: {value!r}") from exc
        targets.append(PrinterTarget(ip=value))
    return targets


def find_offices_by_codes(
    offices: list[OfficeLocation],
    raw_codes: str | Sequence[str],
) -> tuple[list[OfficeLocation], list[str]]:
    """
    Найти локации реестра по кодам из аргумента командной строки.

    Коды разбираются через `split_cli_tokens`, сравнение с реестром идёт
    без учёта регистра. Возвращает кортеж `(найденные_локации,
    ненайденные_коды)`: найденные локации идут в порядке ввода без
    повторов, ненайденные коды приводятся к верхнему регистру.
    """
    by_code: dict[str, OfficeLocation] = {
        office.code.upper(): office for office in offices
    }
    found: list[OfficeLocation] = []
    missing: list[str] = []
    seen: set[str] = set()

    for raw_code in split_cli_tokens(raw_codes):
        code = raw_code.upper()
        if code in seen:
            continue
        seen.add(code)
        office = by_code.get(code)
        if office is None:
            missing.append(code)
        else:
            found.append(office)

    return found, missing


def _is_no_route_error(error: BaseException) -> bool:
    """
    Проверить, означает ли системная ошибка отсутствие маршрута.

    Учитываются `winerror` 1231/10051/10065, `errno.ENETUNREACH`/`EHOSTUNREACH`,
    а также вложенная ошибка `.os_error` у `aiohttp.ClientConnectorError`
    и цепочки `__cause__`/`__context__`.
    """
    current: BaseException | None = error
    seen: set[int] = set()

    while current is not None and id(current) not in seen:
        seen.add(id(current))

        winerror = getattr(current, "winerror", None)
        if isinstance(winerror, int) and winerror in _NO_ROUTE_WINERRORS:
            return True

        error_number = getattr(current, "errno", None)
        if isinstance(error_number, int) and (
            error_number in _NO_ROUTE_ERRNOS
            or error_number in _NO_ROUTE_WINERRORS
        ):
            return True

        nested = getattr(current, "os_error", None)
        if isinstance(nested, BaseException):
            current = nested
            continue

        if current.__cause__ is not None:
            current = current.__cause__
            continue

        current = current.__context__

    return False


def _offline_result(
    target: PrinterTarget,
    error: BaseException | None,
    status: Literal["OFFLINE", "NO_ROUTE"] = "OFFLINE",
) -> PrinterScanResult:
    """Собрать результат неудачного опроса с описанием причины."""
    detail = str(error) if error is not None and str(error) else None
    if detail is None and error is not None:
        detail = type(error).__name__
    return PrinterScanResult(
        target=target,
        status=status,
        data=None,
        error_detail=detail,
    )


def _deep_sleep_result(target: PrinterTarget) -> PrinterScanResult:
    """Собрать ONLINE-результат для аппарата в глубоком сне.

    Используется, когда встроенный веб-сервер не отвечает, но открыт порт
    прямой печати 9100: принтер в сети, поэтому статус — `ONLINE`, а не
    `OFFLINE`. Снимок минимальный (без телеметрии), ранее известные модель
    и серийный номер сохраняются в базе смарт-слиянием, `missed_scans`
    сбрасывается.
    """
    return PrinterScanResult(
        target=target,
        status="ONLINE",
        data=minimal_online_snapshot(DEEP_SLEEP_STATUS),
        error_detail=None,
    )


async def _probe_tcp_route(
    target: PrinterTarget,
) -> PrinterScanResult | None:
    """
    Быстро проверить доступность TCP-порта 80 перед тяжелым опросом.

    Попытка соединения ограничена `_TCP_PROBE_TIMEOUT` секундами. При успехе
    соединение сразу закрывается и функция возвращает `None` — вызывающему
    коду следует выполнить полный опрос через `get_hp_snapshot`.

    Таймаут и отказ в соединении (`ConnectionRefusedError`) означают, что
    узел доступен по сети, но принтер не отвечает на порту 80. Перед
    возвратом `OFFLINE` выполняется быстрая проверка порта прямой печати
    9100 (таймаут 1,5 с): открытый порт даёт статус `ONLINE` с состоянием
    `Deep Sleep (TCP 9100)`, поэтому спящий аппарат не накапливает
    пропущенные сканирования и не уходит в автоархив. Системные ошибки
    отсутствия маршрута (`winerror` 1231/10051/10065, `ENETUNREACH`,
    `EHOSTUNREACH`) дают `NO_ROUTE` без проверки 9100.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(target.ip, _TCP_PROBE_PORT),
            timeout=_TCP_PROBE_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        if await is_jetdirect_open(target.ip):
            return _deep_sleep_result(target)
        return _offline_result(target, exc, "OFFLINE")
    except OSError as exc:
        # `ConnectionRefusedError` — тоже `OSError`, но маршрут существует.
        status: Literal["OFFLINE", "NO_ROUTE"] = (
            "NO_ROUTE" if _is_no_route_error(exc) else "OFFLINE"
        )
        if status == "OFFLINE" and await is_jetdirect_open(target.ip):
            return _deep_sleep_result(target)
        return _offline_result(target, exc, status)

    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        # Разрыв при закрытии пробного соединения не влияет на результат.
        pass
    return None


async def _check_target(
    target: PrinterTarget,
    semaphore: asyncio.Semaphore,
) -> PrinterScanResult:
    """
    Опросить одну цель под семафором и классифицировать ошибку.

    Сначала выполняется быстрая проверка TCP-порта 80: отсутствие маршрута
    сразу даёт `NO_ROUTE`, таймаут или отказ соединения — `OFFLINE`.
    При открытом порте выполняется полный опрос с `raise_network_errors=True`,
    поэтому отсутствие маршрута (`NO_ROUTE`) отделяется от таймаута или отказа
    соединения (`OFFLINE`). Ошибки уровня HTTP/разбора, возвращённые
    снимком как `{"error": "offline"}`, трактуются как `OFFLINE`.
    """
    async with semaphore:
        probe_result = await _probe_tcp_route(target)
        if probe_result is not None:
            return probe_result

        try:
            snapshot = await get_hp_snapshot(
                target.ip, raise_network_errors=True
            )
        except asyncio.TimeoutError as exc:
            return _offline_result(target, exc, "OFFLINE")
        except OSError as exc:
            status: Literal["OFFLINE", "NO_ROUTE"] = (
                "NO_ROUTE" if _is_no_route_error(exc) else "OFFLINE"
            )
            return _offline_result(target, exc, status)
        except aiohttp.ClientError as exc:
            status = "NO_ROUTE" if _is_no_route_error(exc) else "OFFLINE"
            return _offline_result(target, exc, status)
        except HpPrinterError as exc:
            status = "NO_ROUTE" if _is_no_route_error(exc) else "OFFLINE"
            return _offline_result(target, exc, status)

    if snapshot.get("error") == "offline":
        return PrinterScanResult(
            target=target,
            status="OFFLINE",
            data=None,
            error_detail="offline",
        )

    return PrinterScanResult(
        target=target,
        status="ONLINE",
        data=snapshot,
        error_detail=None,
    )


async def _attach_events(
    result: PrinterScanResult,
    semaphore: asyncio.Semaphore,
    check_db_delta: bool,
) -> PrinterScanResult:
    """
    Дополнить результат опроса журналом событий и списком новых ошибок.

    Журнал запрашивается только для ONLINE-целей: для остальных статусов
    результат возвращается без изменений. При `check_db_delta` из истории
    `storage/db.py` берётся последний сохранённый снимок (по серийному
    номеру, затем по IP) и сравнивается с текущим журналом; коды событий,
    которых не было ранее, попадают в `new_errors`.
    """
    if result.status != "ONLINE":
        return result

    async with semaphore:
        events = await get_event_log(result.target.ip)
    result.events = events

    if check_db_delta:
        snapshot = result.data or {}
        device_info = snapshot.get("device_info") or {}
        serial_number = (
            device_info.get("serial_number")
            if isinstance(device_info, dict)
            else None
        )
        previous = get_latest_snapshot(serial_number, result.target.ip)
        result.new_errors = compute_new_errors(events, previous)

    return result


async def check_targets_batch(
    targets: list[PrinterTarget],
    concurrency: int = 10,
    include_events: bool = False,
    check_db_delta: bool = False,
) -> list[PrinterScanResult]:
    """
    Асинхронно опросить список целей и вернуть результаты в исходном порядке.

    Одновременность ограничена семафором `concurrency`. Перед полным опросом
    выполняется быстрая проверка TCP-порта 80 (таймаут 2 с): таймауты и отказ
    соединения (`ConnectionRefusedError`) дают статус `OFFLINE`, системные
    ошибки отсутствия маршрута (`winerror` 1231/10051/10065, `ENETUNREACH`,
    `EHOSTUNREACH`, включая вложенный `.os_error` у
    `aiohttp.ClientConnectorError`) — `NO_ROUTE`.

    При `include_events` для ONLINE-целей дополнительно запрашивается журнал
    событий (`get_event_log`) и заполняется поле `events`. При
    `check_db_delta` журнал сравнивается с последним сохранённым снимком из
    `storage/db.py`, а коды новых ошибок попадают в поле `new_errors`.
    Оба флага по умолчанию выключены — поведение CLI не меняется.
    """
    if not targets:
        return []
    if concurrency < 1:
        raise ValueError("Одновременность опроса должна быть не меньше 1")

    semaphore = asyncio.Semaphore(concurrency)
    results: list[PrinterScanResult] = await asyncio.gather(
        *(_check_target(target, semaphore) for target in targets)
    )

    if include_events or check_db_delta:
        events_semaphore = asyncio.Semaphore(concurrency)
        results = list(
            await asyncio.gather(
                *(
                    _attach_events(result, events_semaphore, check_db_delta)
                    for result in results
                )
            )
        )

    return results
