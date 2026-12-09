# connectors/collector.py
"""Тихий сбор парка принтеров и выгрузка сводки в Excel.

Модуль реализует Этап 2.3: последовательный обход офисов реестра с
одновременным опросом двух адресов и случайной паузой (по умолчанию
2.0–3.5 секунды) между локациями, чтобы не перегружать корпоративную сеть
и не провоцировать IDS/файрвол. Диапазон адресов офиса и диапазон паузы
берутся из пользовательских настроек (`config.user_settings`), поэтому их
можно менять в окне «Настройки» без пересборки. Результаты каждого офиса
сразу сохраняются в SQLite (`storage.db.save_scan_results`), а итоговый
список можно выгрузить в XLSX-сводку
`reports/fleet_summary_ГГГГ-ММ-ДД_ЧЧ-ММ.xlsx` с колонкой «Поддержка»,
помечающей модели, которые требуют доработки парсера, и колонкой
«Комментарий» с `devices.notes` из окна «База принтеров».
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from config.error_codes import resolve_error_code
from config.user_settings import load_user_settings
from connectors.registry import (
    OfficeLocation,
    PrinterScanResult,
    check_targets_batch,
    expand_office_targets,
)
from storage.db import evaluate_model_support, list_devices, save_scan_results

# Прочерк для пустых значений в сводке.
_NO_VALUE: str = "—"

# Значения колонки «Поддержка» в сводке Excel.
_SUPPORT_OK: str = "ОК"
_SUPPORT_TODO: str = "Требует доработки"

# Заголовки и ширины колонок сводки Excel.
_EXCEL_COLUMNS: tuple[tuple[str, int], ...] = (
    ("Код офиса", 14),
    ("Город", 18),
    ("Адрес", 34),
    ("Телефон", 18),
    ("IP-адрес", 16),
    ("Статус", 11),
    ("Модель", 30),
    ("Поддержка", 18),
    ("Серийный номер", 20),
    ("Тонер (%)", 12),
    ("Пробег (стр.)", 14),
    ("Замятия", 11),
    ("Последние ошибки", 48),
    ("Комментарий", 34),
)

# Оформление заголовка сводки и цвета статусов.
_HEADER_FILL: PatternFill = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT: Font = Font(bold=True, color="FFFFFF")
_STATUS_COLORS: dict[str, str] = {
    "ONLINE": "1E7B45",
    "OFFLINE": "B23B3B",
    "NO_ROUTE": "B07A1E",
}

# Идентификаторы чёрного картриджа в снимке состояния (ключи тонера).
_BLACK_CONSUMABLE_KEYS: tuple[str, ...] = ("black", "k", "blk")

# Шаг прерываемой паузы между офисами, секунды.
_PAUSE_STEP_SECONDS: float = 0.25

# Журнал модуля: сбой одного офиса фиксируется здесь и не прерывает
# тихий сбор остальных филиалов парка.
_LOGGER: logging.Logger = logging.getLogger(__name__)


def _text(value: Any) -> str:
    """Привести значение к строке, пустое или отсутствующее — к прочерку."""
    if value is None:
        return _NO_VALUE
    text = str(value).strip()
    return text or _NO_VALUE


def _toner_percent(snapshot: dict[str, Any]) -> int | None:
    """Достать уровень чёрного картриджа (в процентах) из снимка."""
    toner = snapshot.get("toner") or {}
    if not isinstance(toner, dict):
        return None

    for consumable_id, info in toner.items():
        if str(consumable_id).strip().lower() not in _BLACK_CONSUMABLE_KEYS:
            continue
        level = info.get("level") if isinstance(info, dict) else info
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            continue
        return int(level)
    return None


def _page_count(snapshot: dict[str, Any]) -> int | None:
    """Достать счётчик страниц из снимка или счётчиков использования.

    Ноль и отрицательные значения означают, что тег/OID пробега не пришёл
    (глубокий сон, закрытый паролем EWS): возвращается `None`, поэтому в
    сводке Excel остаётся прочерк, а не ложный нулевой пробег.
    """
    value = snapshot.get("page_count")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        usage = snapshot.get("usage")
        value = usage.get("total_pages") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if int(value) <= 0:
        return None
    return int(value)


def _jams_total(snapshot: dict[str, Any]) -> int | None:
    """Достать общее количество замятий из снимка состояния."""
    jams = snapshot.get("jams")
    value = jams.get("total") if isinstance(jams, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _serial_number(snapshot: dict[str, Any]) -> str:
    """Достать серийный номер из блока идентификации аппарата."""
    info = snapshot.get("device_info")
    if not isinstance(info, dict):
        return _NO_VALUE
    return _text(info.get("serial_number"))


def _last_errors(result: PrinterScanResult) -> str:
    """Собрать последние коды ошибок с расшифровкой для сводки Excel.

    Для OFFLINE-аппаратов возвращается причина недоступности, для
    ONLINE-аппаратов — до трёх последних кодов журнала в формате
    «код расшифровка»; остальные коды обозначаются припиской «… (+N)».
    """
    if result.status != "ONLINE":
        return _text(result.error_detail)

    codes = [
        str(event.get("code") or "").strip()
        for event in result.events
        if isinstance(event, dict)
    ]
    codes = [code for code in codes if code]
    if not codes:
        return _NO_VALUE

    details = [f"{code} {resolve_error_code(code)}" for code in codes[:3]]
    text = "; ".join(details)
    if len(codes) > 3:
        text += f" … (+{len(codes) - 3})"
    return text


def _support_text(snapshot: dict[str, Any]) -> str:
    """Показать поддержку модели в сводке: «ОК» либо «Требует доработки».

    Оценка выполняется функцией `storage.db.evaluate_model_support`: модель
    без счётчика страниц, серийного номера и тонера (или неизвестная
    модель) помечается как требующая доработки парсера, чтобы её можно
    было отфильтровать в Excel сразу после сканирования парка.
    """
    model = snapshot.get("model")
    text = str(model).strip() if model is not None else None
    supported = evaluate_model_support(text or None, snapshot)
    return _SUPPORT_OK if supported else _SUPPORT_TODO


def _notes_by_ip() -> dict[str, str]:
    """Собрать комментарии устройств из базы по последнему IP-адресу.

    Читается текущее состояние `devices` вместе с архивными аппаратами
    (`list_devices(include_archived=True)`), поэтому колонка «Комментарий»
    в сводке совпадает с окном «База принтеров». Аппараты без комментария
    в словарь не попадают.
    """
    notes: dict[str, str] = {}
    for device in list_devices(include_archived=True):
        ip = str(device.get("last_ip") or "").strip()
        text = str(device.get("notes") or "").strip()
        if ip and text:
            notes[ip] = text
    return notes


def _style_sheet(sheet: Worksheet) -> None:
    """Оформить заголовок листа: заливку, шрифт, ширины и автофильтр."""
    last_column = len(_EXCEL_COLUMNS)
    for index, (title, width) in enumerate(_EXCEL_COLUMNS, start=1):
        cell = sheet.cell(row=1, column=index, value=title)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.row_dimensions[1].height = 28
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = (
        f"A1:{sheet.cell(row=1, column=last_column).column_letter}1"
    )


def export_fleet_to_excel(
    results: list[PrinterScanResult],
    output_path: Path | None = None,
) -> Path:
    """Выгрузить сводку тихого сбора парка в XLSX-файл.

    Если `output_path` не задан, файл сохраняется в каталог отчётов из
    пользовательских настроек (`load_user_settings().reports_dir`) под
    именем `fleet_summary_ГГГГ-ММ-ДД_ЧЧ-ММ.xlsx`. Колонки сводки: код
    офиса, город, адрес, телефон, IP-адрес, статус, модель, поддержка,
    серийный номер, уровень чёрного тонера, пробег, замятия, последние
    ошибки и комментарий инженера (`devices.notes`). Колонка «Поддержка»
    содержит «ОК» для полностью разобранных моделей и «Требует доработки»
    для остальных, поэтому после сбора парка неподдерживаемые модели
    фильтруются автофильтром Excel. Комментарии читаются из базы
    (`_notes_by_ip`) и совпадают с окном «База принтеров».
    Возвращает путь к сохранённому файлу; каталог создаётся автоматически.
    """
    if output_path is None:
        reports_dir = Path(load_user_settings().reports_dir)
        path = reports_dir / (
            f"fleet_summary_{datetime.now():%Y-%m-%d_%H-%M}.xlsx"
        )
    else:
        path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    notes_by_ip = _notes_by_ip()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Сводка парка"
    _style_sheet(sheet)

    for row_index, result in enumerate(results, start=2):
        snapshot = result.data if isinstance(result.data, dict) else {}
        office = result.target.office
        toner = _toner_percent(snapshot)
        pages = _page_count(snapshot)
        jams = _jams_total(snapshot)
        values: tuple[Any, ...] = (
            _text(office.code if office is not None else None),
            _text(office.city if office is not None else None),
            _text(office.address if office is not None else None),
            _text(office.phone if office is not None else None),
            result.target.ip,
            result.status,
            _text(snapshot.get("model")),
            _support_text(snapshot),
            _serial_number(snapshot),
            toner if toner is not None else _NO_VALUE,
            pages if pages is not None else _NO_VALUE,
            jams if jams is not None else _NO_VALUE,
            _last_errors(result),
            _text(notes_by_ip.get(result.target.ip)),
        )
        for column_index, value in enumerate(values, start=1):
            cell = sheet.cell(
                row=row_index, column=column_index, value=value
            )
            cell.alignment = Alignment(
                vertical="center",
                wrap_text=column_index in (3, 13, 14),
            )
        status_cell = sheet.cell(row=row_index, column=6)
        color = _STATUS_COLORS.get(result.status)
        if color is not None:
            status_cell.font = Font(bold=True, color=color)

    sheet.auto_filter.ref = sheet.dimensions
    workbook.save(path)
    return path


async def _pause_between_offices(
    seconds: float,
    cancel_event: threading.Event | None,
) -> None:
    """Выдержать паузу между офисами, прерывая её при отмене сбора."""
    remaining = max(seconds, 0.0)
    while remaining > 0:
        if cancel_event is not None and cancel_event.is_set():
            return
        step = min(_PAUSE_STEP_SECONDS, remaining)
        await asyncio.sleep(step)
        remaining -= step


async def collect_fleet_gently(
    offices: list[OfficeLocation],
    concurrency: int = 2,
    delay_range: tuple[float, float] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    db_path: Path | None = None,
) -> list[PrinterScanResult]:
    """Тихо опросить офисы парка и сохранить результаты в базу.

    Офисы обходятся последовательно: в каждом опрашивается настроенный
    диапазон адресов (`expand_office_targets` с `start_octet` и
    `scan_count` из пользовательских настроек) с одновременностью
    `concurrency` (по умолчанию два потока), для ONLINE-принтеров
    запрашивается журнал событий (`get_event_log` через
    `check_targets_batch`). После каждого офиса результаты пакетно
    сохраняются в SQLite (`save_scan_results`), затем выдерживается
    случайная пауза `delay_range` секунд — при 75 офисах сбор занимает
    примерно 3–5 минут и не создаёт лавины запросов.

    Если `delay_range` не задан, диапазон паузы берётся из настроек
    (`gentle_delay_min`, `gentle_delay_max`); путь к базе — из аргумента
    `db_path` либо из настроек. `progress_callback` вызывается после
    каждого офиса с аргументами `(обработано, всего, код_офиса)`. Если
    `cancel_event` установлен, сбор останавливается после текущего офиса
    и возвращает уже собранные результаты.

    Опрос офиса, сохранение в SQLite и вызов `progress_callback` обёрнуты
    в защитный `try`: сбой одной локации (недоступный файл базы, ошибка
    парсера, исключение колбэка) журналируется и не прерывает сбор
    остальных филиалов парка. `asyncio.CancelledError` пробрасывается
    дальше, поэтому отмена задачи работает как раньше.

    Результаты офиса добавляются в возвращаемый список сразу после
    `check_targets_batch`, до сохранения в SQLite, поэтому временная
    блокировка файла базы (SMB-ресурс, антивирус) не лишает сводку Excel
    уже собранных аппаратов — исключение `save_scan_results` фиксируется
    в журнале, а данные остаются в списке.
    """
    if concurrency < 1:
        raise ValueError("Одновременность опроса должна быть не меньше 1")

    settings = load_user_settings()
    if delay_range is None:
        delay_range = (settings.gentle_delay_min, settings.gentle_delay_max)
    minimum, maximum = delay_range
    if minimum < 0 or maximum < minimum:
        raise ValueError(
            "Диапазон паузы должен быть неотрицательным: "
            "(минимум, максимум)"
        )

    total = len(offices)
    results: list[PrinterScanResult] = []

    for index, office in enumerate(offices, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break

        try:
            targets = expand_office_targets(
                office,
                start_octet=settings.start_octet,
                count=settings.scan_count,
            )
            office_results = await check_targets_batch(
                targets,
                concurrency=concurrency,
                include_events=True,
                check_db_delta=False,
            )
            # Результаты офиса попадают в возвращаемый список сразу после
            # опроса, до сохранения в SQLite: сбой файла базы (например,
            # временная блокировка на SMB-ресурсе) не должен отнимать уже
            # собранные данные у сводки Excel.
            results.extend(office_results)
            events_by_ip = {
                result.target.ip: result.events
                for result in office_results
                if result.status == "ONLINE" and result.events
            }
            await asyncio.to_thread(
                save_scan_results,
                office_results,
                events_by_ip,
                db_path,
            )
        except Exception as exc:  # noqa: BLE001 - один офис не должен ронять сбор
            # Сбой локации (сеть, база, парсер) фиксируется в журнале, а
            # сбор продолжается со следующего филиала парка.
            _LOGGER.warning(
                "Офис %s пропущен: %s: %s",
                office.code,
                type(exc).__name__,
                exc,
            )

        try:
            if progress_callback is not None:
                progress_callback(index, total, office.code)
        except Exception as exc:  # noqa: BLE001 - колбэк не должен ронять сбор
            _LOGGER.warning(
                "Ошибка отчёта о прогрессе офиса %s: %s: %s",
                office.code,
                type(exc).__name__,
                exc,
            )

        if index < total:
            await _pause_between_offices(
                random.uniform(minimum, maximum), cancel_event
            )

    return results
