# connectors/registry.py
"""Реестр офисов и пакетная проверка принтеров в подсетях.

Модуль загружает таблицу локаций из CSV/TSV/XLSX (файл, сохранённый из
Excel), формирует список целей для опроса в 50-м диапазоне подсети и
асинхронно диагностирует принтеры через `connectors.ews_hp`.

Обязательна только подсеть: пустой код локации генерируется автоматически
(`NET-01`, `NET-192-168-1-0`), пустые контакты сохраняются как пустая
строка, а некорректные строки таблицы пропускаются без исключений.
Хелперы `save_offices_csv`, `export_offices_xlsx` и `create_template_xlsx`
позволяют окну «Настройки» управлять реестром без ручной правки файла.
"""

import asyncio
import csv
import errno
import io
import ipaddress
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from zipfile import BadZipFile

import aiohttp
from aiohpprinter import HpPrinterError
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from config.settings import (
    OFFICES_FILE_PATH,
    PRINTER_SCAN_COUNT,
    PRINTER_START_OCTET,
)
from config.user_settings import load_user_settings
from connectors.ews_hp import (
    DEEP_SLEEP_STATUS,
    fill_snapshot_from_snmp,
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

# Код локации: 1–32 символа без пробелов и разделителей таблицы
# (например, MSK1, DELTA, SKK/SOCH, СПБ-2). Пустой код заменяется
# автоматическим (`NET-01`), поэтому длина в один символ тоже допустима.
_OFFICE_CODE_RE: re.Pattern[str] = re.compile(r"^[^\s;\t\r\n]{1,32}$")

# Символы, которые при нормализации кода локации заменяются дефисом.
_CODE_SEPARATORS_RE: re.Pattern[str] = re.compile(r"[\s;,]+")

# Максимальная длина кода локации (совпадает с `_OFFICE_CODE_RE`).
_MAX_CODE_LENGTH: int = 32

# Префикс автоматически сгенерированного кода локации.
_FALLBACK_CODE_PREFIX: str = "NET"

# Разделители токенов CLI-аргументов: пробелы, запятые и точки с запятой.
_TOKEN_SPLIT_RE: re.Pattern[str] = re.compile(r"[\s,;]+")

# Поддерживаемые разделители CSV/TSV.
_SEMICOLON: str = ";"
_TAB: str = "\t"

# Заголовок, разделитель и кодировка CSV-файла реестра офисов.
_CSV_HEADER: tuple[str, ...] = ("имя", "сеть", "телефон", "город", "адрес")
_CSV_DELIMITER: str = ";"
_CSV_ENCODING: str = "utf-8-sig"

# Расширения Excel-файлов, которые читает `load_offices_table`.
_XLSX_SUFFIXES: frozenset[str] = frozenset({".xlsx", ".xlsm"})

# Названия листов XLSX-реестра и листа с подсказками шаблона.
_REGISTRY_SHEET_TITLE: str = "Офисы"
_REGISTRY_NOTES_SHEET_TITLE: str = "Инструкция"

# Ширины колонок XLSX-реестра офисов в порядке `_CSV_HEADER`.
_XLSX_COLUMN_WIDTHS: tuple[int, ...] = (18, 22, 16, 22, 40)

# Пример строки шаблона: обязательна только подсеть, остальное можно менять.
_TEMPLATE_SAMPLE_ROW: tuple[str, ...] = (
    "MSK1",
    "192.168.1.0/24",
    "доб. 1234",
    "Москва",
    "ул. Ленина, 1",
)

# Подсказки листа «Инструкция» XLSX-шаблона реестра офисов.
_TEMPLATE_NOTES: tuple[str, ...] = (
    "Реестр офисов PrintDoctor: заполните строки листа «Офисы».",
    ("Обязательна только колонка «сеть»: пустой или битый адрес — "
    "строка пропускается."),
    ("Колонка «имя» необязательна: пустой код заменяется на NET-01, "
    "NET-02 и далее."),
    ("Допустимые адреса сети: 192.168.1.0/24, 192.168.1.0, "
    "192.168.1.10/24, 192.168.20."),
    "Запятые в адресе сети заменяются точками: 192,168,20,0 → 192.168.20.0.",
    "Телефон, город и адрес можно оставить пустыми.",
    "Сохраните файл и укажите его в окне «Настройки» либо в CLI через --file.",
)

# Оформление заголовка и примера строки XLSX-реестра офисов.
_HEADER_FILL: PatternFill = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT: Font = Font(bold=True, color="FFFFFF")
_SAMPLE_FONT: Font = Font(italic=True, color="7F7F7F")

# Быстрая проверка доступности принтера: TCP-порт и таймаут в секундах.
_TCP_PROBE_PORT: int = 80
_TCP_PROBE_TIMEOUT: float = 2.0

# Начала статусов ONLINE-аппаратов, у которых журнал событий заведомо
# недоступен: в глубоком сне EWS отключён, а закрытый паролем EWS отвечает
# `401`/`403`. Запрос журнала для таких целей только тратит таймаут.
_NO_EVENT_LOG_STATUSES: tuple[str, ...] = ("Deep Sleep", "EWS Locked")

# Одновременность глубокого опроса подсети (1–254): низкая, чтобы полный
# перебор одного офиса занимал ~12–15 секунд без всплесков нагрузки.
DEEP_SCAN_CONCURRENCY: int = 5

# Границы полного опроса подсети офиса (все хосты от .1 до .254).
_DEEP_SCAN_FIRST_OCTET: int = 1
_DEEP_SCAN_LAST_OCTET: int = 254


def normalize_subnet(value: str) -> str:
    """Нормализовать адрес сети офиса и вернуть его без длины маски.

    Значение обрезается по краям, запятые заменяются точками (частая
    опечатка при вводе `192,168,20,0`). Поддержаны форматы:

    * стандартный CIDR — `192.168.1.0/24`, `192.168.1.10/24`: маска
      применяется нестрого (`strict=False`), адрес хоста приводится к
      адресу сети, поэтому для опроса остаётся диапазон `.1–.254`;
    * неполная запись из трёх октетов — `192.168.20.` или `192.168.20`:
      трактуется как сеть `/24` (`192.168.20.0`);
    * запись из одного-двух октетов — `192` или `192.168`: дополняется
      нулями до `/8` и `/16` соответственно;
    * полный адрес без маски — `192.168.1.10`: трактуется как сеть `/24`.

    Возвращает адрес сети без маски (`192.168.1.0`) — именно в таком виде
    его хранит `OfficeLocation.subnet` и ожидают `expand_office_targets`,
    CLI и GUI. При пустом или некорректном значении выбрасывает
    `ValueError`: загрузчик таблицы ловит его и пропускает строку.
    """
    text = str(value).strip().replace(",", ".")
    if not text:
        raise ValueError("Адрес сети не заполнен")

    if "/" in text:
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"Некорректный адрес сети: {text!r}") from exc
        if network.version != 4:
            raise ValueError(f"Поддерживаются только IPv4-сети: {text!r}")
        return str(network.network_address)

    parts = [part.strip() for part in text.split(".")]
    while parts and not parts[-1]:
        parts.pop()
    if not 1 <= len(parts) <= 4 or any(
        not part.isdigit() for part in parts
    ):
        raise ValueError(f"Некорректный адрес сети: {text!r}")

    prefix = 24 if len(parts) >= 3 else 8 * len(parts)
    candidate = ".".join([*parts, *(["0"] * (4 - len(parts)))])
    try:
        network = ipaddress.ip_network(f"{candidate}/{prefix}", strict=False)
    except ValueError as exc:
        raise ValueError(f"Некорректный адрес сети: {text!r}") from exc
    return str(network.network_address)


@dataclass(slots=True)
class OfficeLocation:
    """Локация (офис) из реестра: код, подсеть и контактные данные.

    Обязательна только подсеть: пустой код заменяется автоматическим
    (`NET-01` при загрузке таблицы либо `NET-192-168-1-0` при создании
    локации напрямую), а пустые `phone`, `city` и `address` хранятся как
    пустая строка, поэтому UI показывает их без проверок на `None`.
    """

    code: str = ""
    subnet: str = ""
    phone: str = ""
    city: str = ""
    address: str = ""

    def __post_init__(self) -> None:
        """Нормализовать подсеть, код локации и контактные данные."""
        self.subnet = normalize_subnet(self.subnet)
        self.code = _normalize_code(self.code, self.subnet)
        self.phone = _normalize_text(self.phone)
        self.city = _normalize_text(self.city)
        self.address = _normalize_text(self.address)


def _normalize_text(value: str | None) -> str:
    """Привести необязательное поле: обрезать пробелы, пустое → `""`."""
    if value is None:
        return ""
    return str(value).strip()


def _normalize_optional(value: str | None) -> str | None:
    """Привести необязательное поле: обрезать пробелы, пустое → None."""
    return _normalize_text(value) or None


def _fallback_code(subnet: str) -> str:
    """Собрать автоматический код локации из адреса сети.

    Используется, когда колонка «имя» пуста: `192.168.1.0` →
    `NET-192-168-1-0`. Адрес сети уже нормализован, поэтому код не
    содержит пробелов и разделителей таблицы.
    """
    return f"{_FALLBACK_CODE_PREFIX}-{subnet.replace('.', '-')}"


def _normalize_code(value: str, subnet: str) -> str:
    """Нормализовать код локации, заменив пустое значение автоматическим.

    Пробелы, запятые и точки с запятой внутри кода заменяются дефисом
    (`МСК 1` → `МСК-1`), длина ограничивается `_MAX_CODE_LENGTH`. Если
    после нормализации код пуст или не проходит `_OFFICE_CODE_RE`,
    возвращается автоматический код из адреса сети.
    """
    text = _CODE_SEPARATORS_RE.sub("-", str(value or "").strip().upper())
    text = text.strip("-")[:_MAX_CODE_LENGTH].strip("-")
    if _OFFICE_CODE_RE.fullmatch(text) is None:
        return _fallback_code(subnet)
    return text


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


def _cell_text(value: object) -> str:
    """Привести значение ячейки таблицы к строке без хвоста `.0` у чисел.

    Excel хранит телефон и числовой добавочный как числа с плавающей
    точкой (`1234.0`), поэтому такие значения приводятся к целым, чтобы
    в реестре не появлялся номер с хвостом `.0`.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value).strip()


def _read_xlsx_rows(path: Path) -> list[list[str]]:
    """Прочитать активный лист XLSX-файла в список строковых значений.

    Книга открывается в режиме `read_only` и закрывается в любом случае.
    Ошибки чтения (`OSError`, `InvalidFileException`, `BadZipFile`)
    переводятся в `ValueError` с путём к файлу и текстом причины, поэтому
    GUI и CLI обрабатывают их как обычную ошибку реестра.
    """
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except (OSError, InvalidFileException, BadZipFile) as exc:
        raise ValueError(
            f"Не удалось прочитать Excel-файл {path}: {exc}"
        ) from exc

    try:
        sheet = workbook.active
        if sheet is None:
            return []
        return [
            [_cell_text(value) for value in row]
            for row in sheet.iter_rows(values_only=True)
        ]
    finally:
        workbook.close()


def _header_map(row: list[str]) -> dict[str, int] | None:
    """
    Распознать строку заголовков и вернуть индексы известных колонок.

    Возвращает `None`, если в строке нет обязательной колонки «сеть»: без
    неё строка не может быть заголовком и считается данными. Колонка
    «имя» необязательна — при её отсутствии код генерируется при загрузке.
    """
    normalized = [cell.strip().lower() for cell in row]
    mapping: dict[str, int] = {}
    for key, aliases in _COLUMN_ALIASES.items():
        for index, cell in enumerate(normalized):
            if cell in aliases:
                mapping[key] = index
                break
    if "subnet" in mapping:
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


def _auto_code(offices: Sequence[OfficeLocation], taken: set[str]) -> str:
    """Подобрать свободный автоматический код вида `NET-01` для строки.

    Номер берётся по порядку загруженных строк, а при совпадении с уже
    занятым кодом увеличивается, поэтому автогенерируемые коды остаются
    уникальными даже в таблице с десятками безымянных подсетей.
    """
    number = len(offices) + 1
    code = f"{_FALLBACK_CODE_PREFIX}-{number:02d}"
    while code in taken:
        number += 1
        code = f"{_FALLBACK_CODE_PREFIX}-{number:02d}"
    return code


def load_offices_table(path: Path) -> list[OfficeLocation]:
    """
    Загрузить реестр локаций из CSV/TSV- или XLSX-файла.

    Поддерживаются кодировки `utf-8-sig` и `cp1251`, разделители `;` и
    `\\t`, наличие строки заголовков (`имя`, `сеть`, `телефон`, `город`,
    `адрес`) и данные без заголовка, а также листы Excel (`.xlsx`,
    `.xlsm`). Обязательна только подсеть: строки с пустой или некорректной
    сетью молча пропускаются, пустой код заменяется на `NET-01`, `NET-02`
    и далее, пустые контакты сохраняются как пустая строка.

    Возвращает список локаций в порядке следования строк файла. Ошибки
    чтения самого файла Excel переводятся в `ValueError`.
    """
    source = Path(path)
    rows: Iterable[list[str]]
    if source.suffix.lower() in _XLSX_SUFFIXES:
        rows = _read_xlsx_rows(source)
    else:
        text = _decode_table(source)
        delimiter = _detect_delimiter(text)
        rows = csv.reader(io.StringIO(text), delimiter=delimiter)

    offices: list[OfficeLocation] = []
    mapping: dict[str, int] | None = None
    header_checked = False
    taken_codes: set[str] = set()

    for row in rows:
        cells = [_cell_text(cell) for cell in row]
        if not any(cells):
            continue

        if not header_checked:
            mapping = _header_map(cells)
            header_checked = True
            if mapping is not None:
                continue

        raw_code = _row_value(cells, mapping, "code", 0) or ""
        try:
            office = OfficeLocation(
                code=raw_code,
                subnet=_row_value(cells, mapping, "subnet", 1) or "",
                phone=_row_value(cells, mapping, "phone", 2) or "",
                city=_row_value(cells, mapping, "city", 3) or "",
                address=_row_value(cells, mapping, "address", 4) or "",
            )
        except ValueError:
            # Пустая или некорректная подсеть — строка таблицы пропускается.
            continue

        if not raw_code:
            office.code = _auto_code(offices, taken_codes)
        taken_codes.add(office.code)
        offices.append(office)

    return offices


def _office_row(office: OfficeLocation) -> list[str]:
    """Собрать значения строки реестра в порядке колонок `_CSV_HEADER`."""
    return [
        office.code,
        office.subnet,
        office.phone,
        office.city,
        office.address,
    ]


def save_offices_csv(
    offices: Sequence[OfficeLocation],
    path: Path = OFFICES_FILE_PATH,
) -> Path:
    """Сохранить реестр офисов в CSV-файл для `load_offices_table`.

    Файл пишется в кодировке `utf-8-sig` с разделителем `;` и заголовком
    «имя;сеть;телефон;город;адрес», поэтому его можно открыть в Excel и
    снова загрузить в приложение. Родительский каталог создаётся
    автоматически, пустые контакты записываются пустыми ячейками.
    Возвращает путь к сохранённому файлу.
    """
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding=_CSV_ENCODING, newline="") as handle:
        writer = csv.writer(handle, delimiter=_CSV_DELIMITER)
        writer.writerow(_CSV_HEADER)
        for office in offices:
            writer.writerow(_office_row(office))
    return output_path


def _style_sheet(sheet: Worksheet) -> None:
    """Оформить строку заголовков XLSX-реестра офисов.

    Заголовок получает заливку, белый жирный шрифт, ширины колонок из
    `_XLSX_COLUMN_WIDTHS`, а первая строка закрепляется, чтобы при
    прокрутке длинного реестра названия колонок оставались видны.
    """
    for index, (title, width) in enumerate(
        zip(_CSV_HEADER, _XLSX_COLUMN_WIDTHS), start=1
    ):
        cell = sheet.cell(row=1, column=index, value=title)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.row_dimensions[1].height = 24
    sheet.freeze_panes = "A2"


def export_offices_xlsx(
    path: Path,
    offices: Sequence[OfficeLocation] | None = None,
) -> Path:
    """Выгрузить реестр офисов в XLSX-файл.

    Если `offices` не передан, список читается из реестра, указанного в
    пользовательских настройках (`load_user_settings().offices_file`), а
    при отсутствии или ошибке чтения файла получается таблица только с
    заголовком. Лист «Офисы» оформлен через `_style_sheet`: строка
    заголовков закреплена, включён автофильтр, ширины колонок подобраны
    под контактные данные. Возвращает путь к сохранённому файлу.
    """
    if offices is None:
        registry_path = Path(
            load_user_settings().offices_file or OFFICES_FILE_PATH
        )
        try:
            offices = load_offices_table(registry_path)
        except (OSError, ValueError):
            offices = []

    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _REGISTRY_SHEET_TITLE
    _style_sheet(sheet)
    for row_index, office in enumerate(offices, start=2):
        for column_index, value in enumerate(_office_row(office), start=1):
            sheet.cell(row=row_index, column=column_index, value=value)
    sheet.auto_filter.ref = sheet.dimensions
    workbook.save(output_path)
    return output_path


def create_template_xlsx(path: Path) -> Path:
    """Создать XLSX-шаблон реестра офисов с примером строки.

    Лист «Офисы» содержит оформленный заголовок и одну строку-пример
    (`MSK1`, `192.168.1.0/24`), показывающую допустимый формат подсети.
    Лист «Инструкция» перечисляет правила заполнения: обязательна только
    сеть, остальные колонки можно оставить пустыми. Возвращает путь к
    созданному файлу; каталог создаётся автоматически.
    """
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _REGISTRY_SHEET_TITLE
    _style_sheet(sheet)
    for column_index, value in enumerate(_TEMPLATE_SAMPLE_ROW, start=1):
        cell = sheet.cell(row=2, column=column_index, value=value)
        cell.font = _SAMPLE_FONT
    sheet.auto_filter.ref = sheet.dimensions

    notes = workbook.create_sheet(_REGISTRY_NOTES_SHEET_TITLE)
    for row_index, text in enumerate(_TEMPLATE_NOTES, start=1):
        notes.cell(row=row_index, column=1, value=text)
    notes.column_dimensions["A"].width = 96

    workbook.save(output_path)
    return output_path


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


async def _deep_sleep_result(target: PrinterTarget) -> PrinterScanResult:
    """Собрать ONLINE-результат для аппарата в глубоком сне.

    Используется, когда встроенный веб-сервер не отвечает, но открыт порт
    прямой печати 9100: принтер в сети, поэтому статус — `ONLINE`, а не
    `OFFLINE`. Минимальный снимок дополняется универсальным SNMP-опросом
    по RFC 3805 (`fill_snapshot_from_snmp`): Printer-MIB отдаёт модель,
    серийный номер, пробег, MAC, тонер, барабан и активные ошибки консоли
    даже при выключенном EWS. Ранее известные поля сохраняются в базе
    смарт-слиянием, `missed_scans` сбрасывается.
    """
    snapshot = await fill_snapshot_from_snmp(
        minimal_online_snapshot(DEEP_SLEEP_STATUS), target.ip
    )
    return PrinterScanResult(
        target=target,
        status="ONLINE",
        data=snapshot,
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
    `Deep Sleep (TCP 9100)` и телеметрией из Printer-MIB (SNMP), поэтому
    спящий аппарат не накапливает пропущенные сканирования и не уходит в
    автоархив. Системные ошибки отсутствия маршрута (`winerror`
    1231/10051/10065, `ENETUNREACH`, `EHOSTUNREACH`) дают `NO_ROUTE` без
    проверки 9100.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(target.ip, _TCP_PROBE_PORT),
            timeout=_TCP_PROBE_TIMEOUT,
        )
    except TimeoutError as exc:
        if await is_jetdirect_open(target.ip):
            return await _deep_sleep_result(target)
        return _offline_result(target, exc, "OFFLINE")
    except OSError as exc:
        # `ConnectionRefusedError` — тоже `OSError`, но маршрут существует.
        status: Literal["OFFLINE", "NO_ROUTE"] = (
            "NO_ROUTE" if _is_no_route_error(exc) else "OFFLINE"
        )
        if status == "OFFLINE" and await is_jetdirect_open(target.ip):
            return await _deep_sleep_result(target)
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

    Всё тело обёрнуто в защитный `try`: любое непредвиденное исключение
    одной цели превращается в `OFFLINE`-результат с текстом причины,
    поэтому `asyncio.gather` в `check_targets_batch` не прерывается и
    остальные адреса офиса опрашиваются до конца. `asyncio.CancelledError`
    пробрасывается дальше без изменений — отмена сканирования работает
    как раньше.
    """
    try:
        async with semaphore:
            probe_result = await _probe_tcp_route(target)
            if probe_result is not None:
                return probe_result

            try:
                snapshot = await get_hp_snapshot(
                    target.ip, raise_network_errors=True
                )
            except TimeoutError as exc:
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
    except asyncio.CancelledError:
        # Отмена сканирования не должна маскироваться под OFFLINE.
        raise
    except Exception as exc:  # noqa: BLE001 - одна цель не должна ронять пакет
        return _offline_result(target, exc, "OFFLINE")


async def _attach_events(
    result: PrinterScanResult,
    semaphore: asyncio.Semaphore,
    check_db_delta: bool,
) -> PrinterScanResult:
    """
    Дополнить результат опроса журналом событий и списком новых ошибок.

    Журнал запрашивается только для ONLINE-целей: для остальных статусов
    результат возвращается без изменений. Если аппарат опрошен по
    Printer-MIB (RFC 3805) и снимок содержит ключ `snmp_events`, события
    берутся из него: у Kyocera, Brother, Canon, Pantum, Xerox и Ricoh нет
    LEDM-журнала HP, а активные сообщения консоли уже нормализованы
    `connectors.snmp_printer_mib`. Аппараты в глубоком сне
    (`Deep Sleep (TCP 9100)`) и с закрытым паролем EWS
    (`EWS Locked (401/403)`) журнал не отдают, поэтому для них запрос
    пропускается — иначе каждая такая цель ждала бы полный таймаут EWS.
    При `check_db_delta` из истории `storage/db.py` берётся последний
    сохранённый снимок (по серийному номеру, затем по IP) и сравнивается
    с текущим журналом; коды событий, которых не было ранее, попадают в
    `new_errors`.
    """
    if result.status != "ONLINE":
        return result

    snapshot = result.data or {}
    status = str(snapshot.get("status") or "")
    snmp_events = snapshot.get("snmp_events")
    if isinstance(snmp_events, list):
        events = [
            event for event in snmp_events if isinstance(event, dict)
        ]
    elif status.startswith(_NO_EVENT_LOG_STATUSES):
        # Журнал у спящего аппарата и закрытого EWS недоступен: не тратим
        # таймаут запроса и оставляем `events` / `new_errors` пустыми.
        return result
    else:
        async with semaphore:
            events = await get_event_log(result.target.ip)
    result.events = events

    if check_db_delta:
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
