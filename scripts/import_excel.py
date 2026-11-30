# scripts/import_excel.py
"""Импорт таблицы офисов из Excel в CSV-реестр локаций.

Скрипт читает лист `.xlsx` через `openpyxl`, находит строку заголовков,
извлекает колонки «Имя», «Сеть», «Телефон INT», «Город», «Адрес»,
проверяет записи через `OfficeLocation` и сохраняет валидные локации
в CSV-файл, совместимый с `connectors.registry`.
"""

import argparse
import csv
import sys
from collections.abc import Iterator, Sequence
from itertools import chain, islice
from pathlib import Path
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from config.settings import OFFICES_FILE_PATH
from connectors.registry import OfficeLocation

# Количество первых строк листа, среди которых ищется заголовок таблицы.
_HEADER_SCAN_LIMIT: int = 15

# Заголовки CSV-файла реестра офисов в порядке колонок.
_CSV_HEADER: tuple[str, ...] = ("имя", "сеть", "телефон", "город", "адрес")

# Разделитель CSV-файла реестра офисов.
_CSV_DELIMITER: str = ";"

# Кодировка CSV-файла реестра офисов (UTF-8 с BOM для Excel).
_CSV_ENCODING: str = "utf-8-sig"

# Позиции колонок при отсутствии строки заголовков: A, B, E, G, H.
_FALLBACK_POSITIONS: dict[str, int] = {
    "code": 0,
    "subnet": 1,
    "phone": 4,
    "city": 6,
    "address": 7,
}

# Допустимые названия колонок листа (без учёта регистра и пробелов).
_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("имя",),
    "subnet": ("сеть",),
    "phone": ("телефон int", "телефон"),
    "city": ("город",),
    "address": ("адрес",),
}


def _normalize_header(value: object) -> str:
    """Привести название колонки к нижнему регистру без лишних пробелов."""
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ")
    return " ".join(text.split()).lower()


def _normalize_cell(value: object) -> str | None:
    """Привести значение ячейки к строке; пустое значение — `None`."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_phone(value: object) -> str | None:
    """Нормализовать телефон, убрав дробную часть у числового добавочного.

    Excel может хранить внутренний номер как число с плавающей точкой
    (`1234.0`). Такое значение приводится к целому (`"1234"`), чтобы
    в CSV попадал добавочный номер без хвоста `.0`.
    """
    if isinstance(value, bool):
        return _normalize_cell(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value).strip() or None
    return _normalize_cell(value)


def _header_mapping(row: Sequence[object]) -> dict[str, int] | None:
    """Распознать строку заголовков и вернуть индексы нужных колонок.

    Возвращает `None`, если в строке нет обязательных колонок «имя» и
    «сеть», то есть строка не является заголовком таблицы.
    """
    cells = [_normalize_header(cell) for cell in row]
    mapping: dict[str, int] = {}
    for key, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if alias in cells:
                mapping[key] = cells.index(alias)
                break
    if "code" in mapping and "subnet" in mapping:
        return mapping
    return None


def _locate_header(
    rows: Sequence[Sequence[object]],
) -> tuple[int, dict[str, int]] | None:
    """Найти строку заголовков среди первых строк листа."""
    for index, row in enumerate(rows):
        mapping = _header_mapping(row)
        if mapping is not None:
            return index, mapping
    return None


def _is_empty_row(row: Sequence[object]) -> bool:
    """Проверить, что все ячейки строки пусты или состоят из пробелов."""
    return all(_normalize_cell(cell) is None for cell in row)


def _row_value(
    row: Sequence[object],
    mapping: dict[str, int] | None,
    key: str,
) -> str | None:
    """Достать нормализованное значение колонки по её индексу.

    При наличии заголовков индекс берётся из `mapping`, иначе используется
    фиксированная позиция из `_FALLBACK_POSITIONS`. Для телефона применяется
    дополнительная нормализация числового добавочного.
    """
    if mapping is not None:
        index = mapping.get(key)
    else:
        index = _FALLBACK_POSITIONS.get(key)
    if index is None or index >= len(row):
        return None

    value = row[index]
    if key == "phone":
        return _normalize_phone(value)
    return _normalize_cell(value)


def _iter_data_rows(
    worksheet: Worksheet,
) -> Iterator[tuple[int, Sequence[object], dict[str, int] | None]]:
    """Перебрать строки данных листа вместе с номерами строк Excel.

    Первые `_HEADER_SCAN_LIMIT` строк буферизуются для поиска заголовков.
    Если заголовок найден, данные читаются со следующей строки и колонки
    определяются по названиям. Если заголовок не найден, используются
    фиксированные позиции колонок, а данные читаются с первой строки.
    """
    row_iterator = worksheet.iter_rows(values_only=True)
    buffered = list(islice(row_iterator, _HEADER_SCAN_LIMIT))
    located = _locate_header(buffered)

    mapping: dict[str, int] | None = None
    if located is None:
        data_rows = chain(buffered, row_iterator)
        first_row_number = 1
    else:
        header_index, mapping = located
        data_rows = chain(buffered[header_index + 1 :], row_iterator)
        first_row_number = header_index + 2

    for row_number, row in enumerate(data_rows, start=first_row_number):
        yield row_number, row, mapping


def _collect_offices(
    worksheet: Worksheet,
) -> tuple[list[OfficeLocation], int, int]:
    """Разобрать лист и вернуть офисы, число строк и количество пропусков.

    Пустые строки не учитываются. Некорректные строки и дубликаты кодов
    пропускаются с предупреждением, содержащим номер строки Excel.
    """
    offices: list[OfficeLocation] = []
    seen_codes: set[str] = set()
    scanned = 0
    skipped = 0

    for row_number, row, mapping in _iter_data_rows(worksheet):
        if _is_empty_row(row):
            continue
        scanned += 1

        try:
            office = OfficeLocation(
                code=_row_value(row, mapping, "code") or "",
                subnet=_row_value(row, mapping, "subnet") or "",
                phone=_row_value(row, mapping, "phone"),
                city=_row_value(row, mapping, "city"),
                address=_row_value(row, mapping, "address"),
            )
        except ValueError as exc:
            skipped += 1
            print(
                f"Предупреждение: строка {row_number} пропущена — {exc}",
                file=sys.stderr,
            )
            continue

        if office.code in seen_codes:
            skipped += 1
            print(
                f"Предупреждение: строка {row_number} пропущена — "
                f"дубликат кода {office.code}",
                file=sys.stderr,
            )
            continue

        seen_codes.add(office.code)
        offices.append(office)

    return offices, scanned, skipped


def _write_offices(path: Path, offices: Sequence[OfficeLocation]) -> None:
    """Записать офисы в CSV-файл с заголовком в кодировке `utf-8-sig`.

    Родительская папка создаётся при необходимости. Колонки записываются
    в порядке «имя;сеть;телефон;город;адрес», пустые поля остаются пустыми.
    """
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding=_CSV_ENCODING, newline="") as handle:
        writer = csv.writer(handle, delimiter=_CSV_DELIMITER)
        writer.writerow(_CSV_HEADER)
        for office in offices:
            writer.writerow(
                [
                    office.code,
                    office.subnet,
                    office.phone or "",
                    office.city or "",
                    office.address or "",
                ]
            )


def _build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки импортёра."""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.import_excel",
        description=(
            "Импорт таблицы офисов из Excel (.xlsx) в CSV-реестр "
            "для connectors.registry."
        ),
    )
    parser.add_argument(
        "excel_path",
        type=Path,
        help="путь к исходному файлу Excel (.xlsx)",
    )
    parser.add_argument(
        "--sheet",
        default=None,
        metavar="NAME",
        help="имя листа (по умолчанию активный лист книги)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OFFICES_FILE_PATH,
        metavar="PATH",
        help=f"путь к CSV-файлу реестра (по умолчанию {OFFICES_FILE_PATH})",
    )
    return parser


def main() -> int:
    """Выполнить импорт Excel-таблицы в CSV-реестр офисов."""
    parser = _build_parser()
    args = parser.parse_args()

    excel_path: Path = args.excel_path
    if not excel_path.is_file():
        parser.error(f"Файл Excel не найден: {excel_path}")

    try:
        workbook = load_workbook(excel_path, read_only=True, data_only=True)
    except (OSError, InvalidFileException, BadZipFile) as exc:
        print(
            f"Ошибка чтения Excel-файла {excel_path}: {exc}",
            file=sys.stderr,
        )
        return 1

    try:
        if args.sheet is None:
            worksheet = workbook.active
        elif args.sheet in workbook.sheetnames:
            worksheet = workbook[args.sheet]
        else:
            print(
                f"Ошибка: лист {args.sheet!r} не найден. "
                f"Доступные листы: {', '.join(workbook.sheetnames)}",
                file=sys.stderr,
            )
            return 1

        if worksheet is None:
            print("Ошибка: в книге нет активного листа", file=sys.stderr)
            return 1

        offices, scanned, skipped = _collect_offices(worksheet)
    finally:
        workbook.close()

    output_path: Path = args.output
    _write_offices(output_path, offices)
    print(
        f"Импорт завершён: строк просмотрено — {scanned}, "
        f"экспортировано — {len(offices)}, пропущено — {skipped}. "
        f"Файл: {output_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
