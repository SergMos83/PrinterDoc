# reporting/builder.py
"""Сборка текстовых сервисных отчётов по принтерам HP.

Модуль не зависит от CLI и сетевых коннекторов: на вход подаются уже
полученный снимок состояния (`connectors.ews_hp.get_hp_snapshot`) и журнал
событий (`connectors.ews_hp.get_event_log`). Один и тот же отчёт
используется для вывода в консоль, отправки на печать по порту 9100
и сохранения в каталог отчётов (по умолчанию — `reports_dir` из
пользовательских настроек `data/user_settings.json`).
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from config.error_codes import resolve_error_code
from config.user_settings import load_user_settings

# Читаемые названия расходных материалов по их кодам.
CONSUMABLE_LABELS: dict[str, str] = {
    "K": "Картридж",
    "C": "Картридж (голубой)",
    "M": "Картридж (пурпурный)",
    "Y": "Картридж (жёлтый)",
}

# Названия расходных материалов по их кодам для английского отчёта.
CONSUMABLE_LABELS_EN: dict[str, str] = {
    "K": "Cartridge",
    "C": "Cyan",
    "M": "Magenta",
    "Y": "Yellow",
}

# Подписи и заголовки отчётов на русском языке (язык по умолчанию).
_TEXTS_RU: dict[str, str] = {
    "empty": "—",
    "generated": "Сформирован",
    "offline_title": "=== СЕРВИСНЫЙ ОТЧЁТ: {ip} ===",
    "offline_body": (
        "Аппарат недоступен (offline).\n"
        "Проверьте питание принтера, сетевой кабель и доступность "
        "IP-адреса, затем повторите проверку."
    ),
    "title": "=== СЕРВИСНЫЙ ОТЧЁТ: {model} ({ip}) ===",
    "section1": "--- 1. Идентификация ---",
    "model": "Модель",
    "ip": "IP-адрес",
    "status": "Статус",
    "serial": "Серийный номер",
    "sku": "Код продукта (SKU)",
    "mac": "MAC-адрес",
    "hostname": "Hostname",
    "firmware": "Прошивка",
    "section2": "--- 2. Счётчики печати и замятий ---",
    "total_pages": "Всего отпечатков",
    "duplex": "Двусторонних листов (дуплекс)",
    "jam_total": "Всего замятий",
    "section3": "--- 3. Сканер и копирование ---",
    "scan_total": "Всего сканирований",
    "scan_flatbed": "со стекла: {value}",
    "scan_adf": "с АПД: {value}",
    "copy_pages": "Отпечатков копирования",
    "section4": "--- 4. Расходные материалы (тонер) ---",
    "toner_fallback": "Картридж ({consumable_id})",
    "no_toner": "Нет данных о расходных материалах.",
    "section5": "--- 5. Журнал событий (последние {count}) ---",
    "page": "Стр. {count}",
    "page_empty": "Стр. —",
    "more_events": "... и ещё {count} записей",
    "empty_log": "Журнал пуст или недоступен.",
    "summary_title": "=== СВОДКА ПО ПРИНТЕРАМ ===",
    "sum_no": "№",
    "sum_ip": "IP-адрес",
    "sum_model": "Модель",
    "sum_pages": "Счётчик страниц",
    "sum_status": "Статус",
    "sum_no_printers": "Принтеры не найдены.",
    "sum_total": "Всего принтеров: {count}",
}

# Подписи и заголовки отчётов на английском языке: используются при lang="en",
# чтобы отчёт печатался на принтере без кириллических шрифтов в прошивке.
_TEXTS_EN: dict[str, str] = {
    "empty": "N/A",
    "generated": "Generated",
    "offline_title": "=== SERVICE REPORT: {ip} ===",
    "offline_body": (
        "Device is unreachable (offline).\n"
        "Check the printer power, network cable and IP address availability, "
        "then repeat the check."
    ),
    "title": "=== SERVICE REPORT: {model} ({ip}) ===",
    "section1": "--- 1. IDENTIFICATION ---",
    "model": "Model",
    "ip": "IP Address",
    "status": "Status",
    "serial": "Serial Number",
    "sku": "Product Number (SKU)",
    "mac": "MAC Address",
    "hostname": "Hostname",
    "firmware": "Firmware",
    "section2": "--- 2. PRINT & JAM COUNTERS ---",
    "total_pages": "Total Impressions",
    "duplex": "Duplex Sheets",
    "jam_total": "Total Jam Events",
    "section3": "--- 3. SCANNER & COPY ---",
    "scan_total": "Total Scans",
    "scan_flatbed": "Flatbed: {value}",
    "scan_adf": "ADF: {value}",
    "copy_pages": "Copy Impressions",
    "section4": "--- 4. SUPPLIES (TONER) ---",
    "toner_fallback": "Cartridge ({consumable_id})",
    "no_toner": "No supplies data available.",
    "section5": "--- 5. EVENT LOG (LAST {count}) ---",
    "page": "Page {count}",
    "page_empty": "Page N/A",
    "more_events": "... and {count} more entries",
    "empty_log": "Event log is empty or unavailable.",
    "summary_title": "=== PRINTER SUMMARY ===",
    "sum_no": "#",
    "sum_ip": "IP Address",
    "sum_model": "Model",
    "sum_pages": "Page Count",
    "sum_status": "Status",
    "sum_no_printers": "No printers found.",
    "sum_total": "Total printers: {count}",
}

# Символы, недопустимые в имени файла в Windows.
_INVALID_FILENAME_CHARS: str = '<>:"/\\|?*'

# Ширина колонки подписи в блоках отчёта.
_LABEL_WIDTH: int = 30

# Максимальное число записей журнала событий в отчёте.
_MAX_EVENTS: int = 20


def _now_text() -> str:
    """Вернуть текущие дату и время в формате `ДД.ММ.ГГГГ ЧЧ:ММ:СС`."""
    return datetime.now().strftime("%d.%m.%Y %H:%M:%S")


def _now_stamp() -> str:
    """Вернуть текущее время для имени файла в формате `ГГГГ-ММ-ДД_ЧЧ-ММ-СС`."""
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def _is_english(lang: str) -> bool:
    """Вернуть True, если запрошен английский язык отчёта (`lang="en"`)."""
    return str(lang or "").strip().lower() == "en"


def _dash(value: Any, empty: str = "—") -> str:
    """
    Вернуть значение строкой либо прочерк, если значение пустое.

    Параметр `empty` задаёт текст для пустого значения: по умолчанию
    прочерк `—` для русского отчёта, в английском отчёте передаётся `N/A`.
    """
    if value is None:
        return empty
    text = str(value).strip()
    return text if text else empty


def _field(label: str, value: str, label_width: int = _LABEL_WIDTH) -> str:
    """Сформировать строку `подпись: значение` с выравниванием подписи."""
    return f"{label.ljust(label_width)}: {value}"


def _format_toner_bar(
    level: float | int | None,
    state: str | None = None,
    width: int = 20,
    ascii_only: bool = False,
    lang: str = "ru",
) -> str:
    """
    Сформировать текстовую шкалу уровня тонера.

    Заполненные деления рисуются символом `█` (или `#` при `ascii_only`),
    пустые — `░` (или `-` при `ascii_only`). Если уровень неизвестен,
    возвращается пустая шкала с пометкой `н/д` (`N/A` при `lang="en"`) и,
    при наличии, статусом.
    """
    bar_width = max(1, int(width))
    filled_char, empty_char = ("#", "-") if ascii_only else ("█", "░")
    english = _is_english(lang)

    if level is None:
        unknown = "N/A" if english else "н/д"
        empty_bar = f"[{empty_char * bar_width}] {unknown}"
        if state:
            state_label = "state" if english else "статус"
            empty_bar += f" ({state_label}: {state})"
        return empty_bar

    level_value = min(max(float(level), 0.0), 100.0)
    filled = min(bar_width, max(0, round(level_value * bar_width / 100.0)))
    bar = f"{filled_char * filled}{empty_char * (bar_width - filled)}"
    return f"[{bar}] {level_value:g}%"


def _short_model(model: str) -> str:
    """
    Выделить короткое обозначение модели из полного названия.

    Например, из `HP LaserJet Pro MFP M521dn` возвращается `M521dn`,
    из `HP LaserJet 1102` — `1102`.
    """
    tokens = re.split(r"\s+", model.strip())
    for token in reversed(tokens):
        if any(ch.isdigit() for ch in token):
            cleaned = re.sub(r"[^0-9A-Za-z\-]", "", token)
            if cleaned:
                return cleaned
    return re.sub(r"[^0-9A-Za-z\-]", "", model.strip()) or "printer"


def _sanitize_filename_part(value: str) -> str:
    """Очистить фрагмент имени файла от недопустимых в Windows символов."""
    cleaned = "".join(
        "_" if ch in _INVALID_FILENAME_CHARS or ch.isspace() else ch
        for ch in value.strip()
    )
    return cleaned.strip("._") or "na"


def _build_report_name(ip: str, snapshot: dict[str, Any] | None) -> str:
    """
    Собрать имя файла отчёта вида `{модель}_{серийный номер}_{ip}.txt`.

    Серийный номер добавляется только при наличии в снимке состояния.
    """
    data = snapshot or {}
    device_info: dict[str, Any] = data.get("device_info") or {}
    model = _short_model(str(data.get("model") or ""))

    parts: list[str] = [model]
    serial = device_info.get("serial_number")
    if serial:
        parts.append(_sanitize_filename_part(str(serial)))
    parts.append(_sanitize_filename_part(ip))
    return "_".join(parts) + ".txt"


def build_printer_report(
    ip: str,
    snapshot: dict[str, Any],
    events: list[dict[str, Any]],
    toner_bar_width: int = 20,
    ascii_only: bool = False,
    lang: str = "ru",
) -> str:
    """
    Сформировать текстовый сервисный отчёт по одному принтеру.

    Параметры:
      - ip: IP-адрес аппарата;
      - snapshot: результат `connectors.ews_hp.get_hp_snapshot`;
      - events: результат `connectors.ews_hp.get_event_log`;
      - toner_bar_width: ширина шкалы тонера в символах;
      - ascii_only: рисовать шкалу только ASCII-символами (`#`, `-`),
        чтобы отчёт гарантированно печатался на порту 9100 любым принтером;
      - lang: язык отчёта: `ru` (по умолчанию) или `en`; английский вариант
        состоит только из ASCII-символов и используется для прямой печати.

    Если в снимке установлен `error == "offline"`, возвращается сообщение
    о недоступности аппарата.
    """
    t = _TEXTS_EN if _is_english(lang) else _TEXTS_RU
    empty = t["empty"]
    consumable_labels = (
        CONSUMABLE_LABELS_EN if _is_english(lang) else CONSUMABLE_LABELS
    )

    created_at = _now_text()
    model = _dash(snapshot.get("model"), empty)

    if snapshot.get("error") == "offline":
        return (
            f"{t['offline_title'].format(ip=ip)}\n"
            f"{t['generated']}: {created_at}\n"
            "\n"
            f"{t['offline_body']}"
        )

    device_info: dict[str, Any] = snapshot.get("device_info") or {}
    usage: dict[str, Any] = snapshot.get("usage") or {}
    capabilities: dict[str, Any] = snapshot.get("capabilities") or {}
    jams: dict[str, Any] = snapshot.get("jams") or {}

    lines: list[str] = [
        t["title"].format(model=model, ip=ip),
        f"{t['generated']}: {created_at}",
        "",
    ]

    # --- Блок 1: идентификация аппарата ---
    lines.append(t["section1"])
    lines.append(_field(t["model"], model))
    lines.append(_field(t["ip"], ip))
    lines.append(_field(t["status"], _dash(snapshot.get("status"), empty)))
    lines.append(
        _field(t["serial"], _dash(device_info.get("serial_number"), empty))
    )
    lines.append(
        _field(t["sku"], _dash(device_info.get("product_number"), empty))
    )
    lines.append(_field(t["mac"], _dash(device_info.get("mac_address"), empty)))
    lines.append(_field(t["hostname"], _dash(device_info.get("hostname"), empty)))
    lines.append(_field(t["firmware"], _dash(device_info.get("firmware"), empty)))
    lines.append("")

    # --- Блок 2: счётчики печати и замятий ---
    lines.append(t["section2"])
    total_pages = usage.get("total_pages")
    if total_pages is None:
        total_pages = snapshot.get("page_count")
    lines.append(_field(t["total_pages"], _dash(total_pages, empty)))

    duplex_sheets = usage.get("duplex_sheets")
    if duplex_sheets is not None:
        lines.append(_field(t["duplex"], _dash(duplex_sheets, empty)))

    jam_total = jams.get("total")
    if jam_total is not None:
        lines.append(_field(t["jam_total"], _dash(jam_total, empty)))
    for zone, count in jams.items():
        if zone == "total" or count is None:
            continue
        lines.append(_field(f"  {zone}", _dash(count, empty)))
    lines.append("")

    # --- Блок 3: сканер и копирование (только для МФУ) ---
    if capabilities.get("is_mfp"):
        lines.append(t["section3"])

        scan_total = usage.get("scan_total")
        scan_flatbed = usage.get("scan_flatbed")
        scan_adf = usage.get("scan_adf")

        details: list[str] = []
        if scan_flatbed is not None:
            details.append(
                t["scan_flatbed"].format(value=_dash(scan_flatbed, empty))
            )
        if capabilities.get("has_adf") and scan_adf is not None:
            details.append(t["scan_adf"].format(value=_dash(scan_adf, empty)))

        scan_text = _dash(scan_total, empty)
        if scan_total is not None and details:
            scan_text += f" ({', '.join(details)})"
        lines.append(_field(t["scan_total"], scan_text))

        copy_pages = usage.get("copy_pages")
        if copy_pages is not None:
            lines.append(_field(t["copy_pages"], _dash(copy_pages, empty)))
        lines.append("")

    # --- Блок 4: расходные материалы ---
    lines.append(t["section4"])
    toner: dict[str, Any] = snapshot.get("toner") or {}
    if toner:
        for consumable_id, info in toner.items():
            label = consumable_labels.get(
                consumable_id, t["toner_fallback"].format(consumable_id=consumable_id)
            )
            level = info.get("level")
            state = info.get("state")
            bar = _format_toner_bar(
                level, state, toner_bar_width, ascii_only, lang
            )
            lines.append(f"{label}: {bar}")
    else:
        lines.append(t["no_toner"])
    lines.append("")

    # --- Блок 5: журнал событий ---
    lines.append(t["section5"].format(count=_MAX_EVENTS))
    if events:
        for event in events[:_MAX_EVENTS]:
            code = _dash(event.get("code"), empty)
            page_count = event.get("page_count") or 0
            pages = (
                t["page"].format(count=page_count)
                if page_count
                else t["page_empty"]
            )
            description = resolve_error_code(code, lang=lang)
            line = f"[{code}] - {pages} - {description}"
            timestamp = event.get("timestamp")
            if timestamp is not None:
                line += f" - {str(timestamp).replace('T', ' ')}"
            lines.append(line)
        if len(events) > _MAX_EVENTS:
            lines.append(
                t["more_events"].format(count=len(events) - _MAX_EVENTS)
            )
    else:
        lines.append(t["empty_log"])

    return "\n".join(lines)


def build_summary_report(
    items: list[dict[str, Any]], lang: str = "ru"
) -> str:
    """
    Сформировать компактную сводную таблицу по списку принтеров.

    Каждый элемент `items` содержит ключи `ip`, `model`, `page_count`
    и `status`. Таблица содержит только колонки `№`, `IP-адрес`,
    `Модель`, `Счётчик страниц`, `Статус`.

    Параметры:
      - items: список принтеров для сводки;
      - lang: язык отчёта: `ru` (по умолчанию) или `en`; английский вариант
        состоит только из ASCII-символов и используется для прямой печати.
    """
    t = _TEXTS_EN if _is_english(lang) else _TEXTS_RU
    empty = t["empty"]

    headers: tuple[str, ...] = (
        t["sum_no"],
        t["sum_ip"],
        t["sum_model"],
        t["sum_pages"],
        t["sum_status"],
    )
    rows: list[tuple[str, ...]] = [
        (
            str(index),
            _dash(item.get("ip"), empty),
            _dash(item.get("model"), empty),
            _dash(item.get("page_count"), empty),
            _dash(item.get("status"), empty),
        )
        for index, item in enumerate(items, start=1)
    ]

    lines: list[str] = [
        t["summary_title"],
        f"{t['generated']}: {_now_text()}",
        "",
    ]

    if not rows:
        lines.append(t["sum_no_printers"])
        return "\n".join(lines)

    widths: list[int] = [
        max(len(headers[column]), *(len(row[column]) for row in rows))
        for column in range(len(headers))
    ]
    separator = "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    lines.append(separator)
    lines.append(
        "| "
        + " | ".join(header.ljust(width) for header, width in zip(headers, widths))
        + " |"
    )
    lines.append(separator)
    for row in rows:
        lines.append(
            "| "
            + " | ".join(cell.ljust(width) for cell, width in zip(row, widths))
            + " |"
        )
    lines.append(separator)
    lines.append(t["sum_total"].format(count=len(rows)))

    return "\n".join(lines)


def save_report_to_file(
    content: str,
    ip: str,
    snapshot: dict[str, Any] | None = None,
    prefix: str | None = None,
    reports_dir: str | None = None,
) -> Path:
    """
    Сохранить текстовый отчёт в папку `reports_dir` и вернуть путь к файлу.

    Если `reports_dir` не передан, каталог берётся из пользовательских
    настроек (`load_user_settings().reports_dir`), поэтому окно
    «Настройки» меняет место сохранения отчётов для GUI и CLI-скриптов.
    Если задан `prefix`, имя файла формируется как
    `{prefix}_{ГГГГ-ММ-ДД_ЧЧ-ММ-СС}.txt`. Иначе используется имя
    `{короткая модель}_{серийный номер}_{ip}.txt`; серийный номер
    добавляется только при наличии в снимке состояния.
    """
    directory = Path(
        reports_dir
        if reports_dir is not None
        else load_user_settings().reports_dir
    )
    directory.mkdir(parents=True, exist_ok=True)

    if prefix:
        filename = f"{_sanitize_filename_part(prefix)}_{_now_stamp()}.txt"
    else:
        filename = _build_report_name(ip, snapshot)

    path = directory / filename
    path.write_text(content, encoding="utf-8")
    return path
