# gui/views/history_dialog.py
"""Окно «История и Дельта»: аналитика пробега и ошибок за период.

Модуль содержит `HistoryAnalyticsDialog` — немодальное окно `CTkToplevel`
с выбором периода («С прошлого скана», «За 7 дней», «За 30 дней», «За всё
время», «Произвольный период»), компактным вводом дат в формате
`ДД.ММ.ГГГГ`, двумя таблицами Top-5 (прирост страниц и аппаратные ошибки)
и сортируемой таблицей полной дельты по каждому принтеру.

Данные берутся из `storage.db.get_period_analytics`: коды расходных
материалов `10.xxxx` исключены из аппаратных ошибок и показаны отдельным
счётчиком, коды `41.03` (несовпадение формата бумаги) не учитываются.
Метрика «Ошибок / 1 000 стр.» считается для аппаратов с пробегом от 200
страниц, а рядом с частым кодом выводится русское название узла из
`HP_ERROR_CATEGORIES`. Кнопка «Экспорт в Excel» сохраняет текущую выборку
и Top-5 в `reports/history_delta_ГГГГ-ММ-ДД_ЧЧ-ММ.xlsx`, после чего
открывается модальное окно `ExportSuccessDialog` («Открыть файл» /
«Открыть папку» / «Закрыть»).
"""

import ipaddress
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import StringVar, ttk
from typing import Any

import customtkinter as ctk
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from config.user_settings import load_user_settings
from gui import theme
from gui.views.export_dialog import ExportSuccessDialog
from gui.views.fleet_panel import NO_VALUE
from gui.views.kpi_cards import format_count
from storage.db import get_period_analytics

# Названия периодов и порядок их показа в переключателе.
_PERIOD_PREV: str = "С прошлого скана"
_PERIOD_7: str = "За 7 дней"
_PERIOD_30: str = "За 30 дней"
_PERIOD_ALL: str = "За всё время"
_PERIOD_CUSTOM: str = "Произвольный период"
_PERIODS: tuple[str, ...] = (
    _PERIOD_PREV,
    _PERIOD_7,
    _PERIOD_30,
    _PERIOD_ALL,
    _PERIOD_CUSTOM,
)

# Формат даты в полях произвольного периода.
_DATE_FORMAT: str = "%d.%m.%Y"

# Каталог выгрузок Excel: по умолчанию из пользовательских настроек.
def _reports_dir() -> Path:
    """Вернуть каталог выгрузок Excel из пользовательских настроек."""
    return Path(load_user_settings().reports_dir)

# Колонки таблицы Top-5 по приросту страниц.
_USAGE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("office", "Офис", 80),
    ("ip", "IP", 120),
    ("model", "Модель", 200),
    ("delta", "+Страниц", 100),
)

# Колонки таблицы Top-5 по аппаратным ошибкам.
_ERROR_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("office", "Офис", 55),
    ("ip", "IP", 100),
    ("model", "Модель", 140),
    ("count", "Ошибок", 65),
    ("code", "Частый код", 90),
    ("category", "Категория", 200),
)

# Колонки основной таблицы полной дельты за период.
_MAIN_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("office", "Офис", 70),
    ("ip", "IP", 110),
    ("model", "Модель", 160),
    ("serial", "S/N", 120),
    ("start", "Пробег нач.", 90),
    ("end", "Пробег кон.", 90),
    ("delta", "+Страниц", 90),
    ("hardware", "Ошибки", 85),
    ("consumable", "Расходники", 95),
    ("density", "Ошибок / 1 000 стр.", 140),
    ("top_code", "Частый код", 110),
    ("locations", "Локации", 110),
)

# Числовые колонки основной таблицы: ключ → поле аппарата.
_NUMERIC_FIELDS: dict[str, str] = {
    "start": "start_pages",
    "end": "end_pages",
    "delta": "page_delta",
    "hardware": "hardware_errors_count",
    "consumable": "consumable_events_count",
    "density": "errors_per_1k",
}

# Текстовые колонки основной таблицы: ключ → поле аппарата.
_TEXT_FIELDS: dict[str, str] = {
    "office": "office_code",
    "model": "model",
    "serial": "serial_number",
    "top_code": "top_hardware_code",
}

# Оформление заголовков листов Excel.
_HEADER_FILL: PatternFill = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT: Font = Font(bold=True, color="FFFFFF")
_SECTION_FONT: Font = Font(bold=True, size=12, color="1F4E78")


def _text(value: Any) -> str:
    """Вернуть строку значения или прочерк для пустых данных."""
    if value is None:
        return NO_VALUE
    text = str(value).strip()
    return text or NO_VALUE


def _format_delta(value: Any) -> str:
    """Показать дельту пробега со знаком «+» либо прочерк без истории."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    delta = int(value)
    if delta == 0:
        return "0"
    if delta < 0:
        return f"{delta:,}".replace(",", " ")
    return f"+{delta:,}".replace(",", " ")


def _format_density(value: Any) -> str:
    """Показать плотность аппаратных ошибок на 1 000 страниц.

    Значение приходит из `storage.db.get_period_analytics` и равно `None`,
    если пробег аппарата за период меньше 200 страниц: в этом случае
    метрика не показательна, поэтому выводится прочерк. Дробная часть
    отделяется запятой, как принято в русской локали.
    """
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.2f}".replace(".", ",")


def _write_header(
    sheet: Worksheet,
    headers: tuple[str, ...],
    widths: tuple[int, ...],
) -> None:
    """Записать и оформить строку заголовков листа Excel."""
    for index, (title, width) in enumerate(zip(headers, widths), start=1):
        cell = sheet.cell(row=1, column=index, value=title)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.row_dimensions[1].height = 28
    sheet.freeze_panes = "A2"


class HistoryAnalyticsDialog(ctk.CTkToplevel):
    """Немодальное окно «История и Дельта» с периодами, Top-5 и экспортом."""

    def __init__(self, master: ctk.CTk) -> None:
        """Создать окно, период, Top-5, основную таблицу и кнопки."""
        super().__init__(master)
        self.title("История и Дельта")
        self.geometry("1360x800")
        self.minsize(1180, 660)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._data: dict[str, Any] = {}
        self._sort_column: str | None = None
        self._sort_ascending: bool = True

        self._build_header()
        self._build_period_controls()
        self._build_top_tables()
        self._build_table()
        self._build_footer()
        self._period_switch.set(_PERIOD_7)
        self.refresh()

    def _build_header(self) -> None:
        """Создать заголовок окна, путь к базе и кнопку «Обновить»."""
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            header,
            text="История и Дельта",
            anchor="w",
            font=("Segoe UI", 16, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkButton(
            header,
            text="Обновить",
            width=140,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self.refresh,
        ).pack(side="right")

        self._status = ctk.CTkLabel(
            self,
            text=load_user_settings().db_path,
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status.pack(fill="x", padx=18)

    def _build_period_controls(self) -> None:
        """Создать переключатель периодов и поля произвольного диапазона."""
        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.pack(fill="x", padx=16, pady=(6, 2))

        self._period_switch = ctk.CTkSegmentedButton(
            controls,
            values=list(_PERIODS),
            command=self._on_period_change,
            font=("Segoe UI", 11),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._period_switch.pack(anchor="w")

        custom = ctk.CTkFrame(controls, fg_color="transparent")
        custom.pack(fill="x", pady=(6, 0))

        today = date.today()
        self._date_from_var = StringVar(
            master=self,
            value=(today - timedelta(days=30)).strftime(_DATE_FORMAT),
        )
        self._date_to_var = StringVar(
            master=self, value=today.strftime(_DATE_FORMAT)
        )

        ctk.CTkLabel(
            custom,
            text="С:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left")
        ctk.CTkEntry(
            custom,
            textvariable=self._date_from_var,
            width=110,
            height=30,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).pack(side="left", padx=(6, 12))
        ctk.CTkLabel(
            custom,
            text="По:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left")
        ctk.CTkEntry(
            custom,
            textvariable=self._date_to_var,
            width=110,
            height=30,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).pack(side="left", padx=(6, 10))
        ctk.CTkButton(
            custom,
            text="Применить",
            width=120,
            height=30,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._apply_custom_range,
        ).pack(side="left")
        ctk.CTkLabel(
            custom,
            text="Формат даты: ДД.ММ.ГГГГ",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left", padx=(12, 0))

    def _build_top_tables(self) -> None:
        """Создать две таблицы Top-5: пробег и аппаратные ошибки."""
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=16, pady=(6, 4))
        top.grid_columnconfigure(0, weight=1, uniform="top")
        top.grid_columnconfigure(1, weight=1, uniform="top")

        self._usage_tree = self._build_top_panel(
            top,
            0,
            "Top-5 по пробегу",
            "Максимальный прирост страниц за период",
            _USAGE_COLUMNS,
            theme.TEXT_MUTED,
        )
        self._error_tree = self._build_top_panel(
            top,
            1,
            "Top-5 аппаратных ошибок",
            "Коды 10.xxxx (расходники) и 41.03 (формат бумаги) исключены",
            _ERROR_COLUMNS,
            theme.STATUS_COLORS["ONLINE"]["text"],
        )

    def _build_top_panel(
        self,
        master: Any,
        column: int,
        title: str,
        subtitle: str,
        columns: tuple[tuple[str, str, int], ...],
        subtitle_color: str,
    ) -> ttk.Treeview:
        """Создать панель Top-5 с заголовком, пояснением и таблицей."""
        panel = ctk.CTkFrame(master, fg_color=theme.SURFACE, corner_radius=10)
        panel.grid(
            row=0,
            column=column,
            sticky="nsew",
            padx=(0, 8) if column == 0 else (8, 0),
        )
        panel.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            panel,
            text=title,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 0))
        ctk.CTkLabel(
            panel,
            text=subtitle,
            anchor="w",
            font=("Segoe UI", 10),
            text_color=subtitle_color,
        ).grid(row=1, column=0, sticky="w", padx=12, pady=(0, 2))

        tree = ttk.Treeview(
            panel,
            columns=tuple(key for key, _label, _width in columns),
            show="headings",
            selectmode="browse",
            height=5,
        )
        for key, label, width in columns:
            tree.heading(key, text=label, anchor="w")
            tree.column(
                key,
                width=width,
                minwidth=60,
                anchor="w",
                stretch=key == "model",
            )
        tree.tag_configure("even", background=theme.ROW_ALTERNATE)
        tree.grid(row=2, column=0, sticky="ew", padx=(10, 10), pady=(4, 10))
        return tree

    def _build_table(self) -> None:
        """Создать основную сортируемую таблицу полной дельты за период."""
        table_frame = ctk.CTkFrame(
            self, fg_color=theme.SURFACE, corner_radius=10
        )
        table_frame.pack(fill="both", expand=True, padx=16, pady=(4, 8))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self._main_tree = ttk.Treeview(
            table_frame,
            columns=tuple(key for key, _title, _width in _MAIN_COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _MAIN_COLUMNS:
            self._main_tree.heading(
                key,
                text=title,
                anchor="w",
                command=lambda column=key: self._on_heading_click(column),
            )
            self._main_tree.column(
                key,
                width=width,
                minwidth=60,
                anchor="w",
                stretch=key == "model",
            )
        self._main_tree.tag_configure(
            "even", background=theme.ROW_ALTERNATE
        )
        self._main_tree.tag_configure(
            "errors",
            foreground=theme.STATUS_COLORS["OFFLINE"]["text"],
        )
        self._main_tree.grid(
            row=0, column=0, sticky="nsew", padx=(8, 0), pady=8
        )

        scrollbar = ctk.CTkScrollbar(
            table_frame, command=self._main_tree.yview
        )
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=8)
        self._main_tree.configure(yscrollcommand=scrollbar.set)

    def _build_footer(self) -> None:
        """Создать строку состояния и кнопку «Экспорт в Excel»."""
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Экспорт в Excel",
            width=180,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._export_excel,
        ).pack(side="right")
        self._footer_status = ctk.CTkLabel(
            footer,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._footer_status.pack(side="left")

    def refresh(self) -> None:
        """Перечитать аналитику выбранного периода из SQLite и обновить окно."""
        period = self._period_switch.get()
        try:
            if period == _PERIOD_PREV:
                data = get_period_analytics(days=0)
            elif period == _PERIOD_7:
                data = get_period_analytics(days=7)
            elif period == _PERIOD_30:
                data = get_period_analytics(days=30)
            elif period == _PERIOD_ALL:
                data = get_period_analytics(days=None)
            else:
                date_from, date_to = self._parse_custom_range()
                data = get_period_analytics(
                    date_from=date_from, date_to=date_to
                )
        except (ValueError, OSError, sqlite3.Error) as exc:
            self._set_footer(f"История и Дельта: {exc}", error=True)
            return

        self._data = data
        self._render()

    def _apply_custom_range(self) -> None:
        """Проверить даты и применить произвольный период."""
        try:
            self._parse_custom_range()
        except ValueError as exc:
            self._set_footer(str(exc), error=True)
            return
        self._period_switch.set(_PERIOD_CUSTOM)
        self.refresh()

    def _parse_custom_range(self) -> tuple[str, str]:
        """Разобрать даты `ДД.ММ.ГГГГ` и вернуть ISO-границы периода.

        Проверка выполняется без внешней зависимости `tkcalendar`:
        неверный формат и перевёрнутый диапазон дают `ValueError` с
        понятным русским текстом.
        """
        from_text = self._date_from_var.get().strip()
        to_text = self._date_to_var.get().strip()
        try:
            start = datetime.strptime(from_text, _DATE_FORMAT).date()
        except ValueError as exc:
            raise ValueError(
                "Дата начала должна быть в формате ДД.ММ.ГГГГ"
            ) from exc
        try:
            end = datetime.strptime(to_text, _DATE_FORMAT).date()
        except ValueError as exc:
            raise ValueError(
                "Дата окончания должна быть в формате ДД.ММ.ГГГГ"
            ) from exc
        if start > end:
            raise ValueError("Дата начала позже даты окончания")
        return start.isoformat(), end.isoformat()

    def _on_period_change(self, selected: str) -> None:
        """Переключить период: для произвольного ждать «Применить»."""
        if selected == _PERIOD_CUSTOM:
            self._set_footer(
                "Укажите даты в формате ДД.ММ.ГГГГ и нажмите «Применить»"
            )
            return
        self.refresh()

    def _render(self) -> None:
        """Перерисовать Top-5, основную таблицу и строку состояния."""
        devices = list(self._data.get("devices") or [])
        usage = list(self._data.get("top_usage") or [])
        errors = list(self._data.get("top_errors") or [])
        self._fill_usage(usage)
        self._fill_errors(errors)
        self._fill_table()
        self._set_footer(
            f"{self._period_switch.get()} · устройств: {len(devices)} · "
            f"в Top-5: {len(usage)} / {len(errors)}"
        )

    def _fill_usage(self, devices: list[dict[str, Any]]) -> None:
        """Заполнить таблицу Top-5 по приросту страниц."""
        self._clear_tree(self._usage_tree)
        for index, device in enumerate(devices):
            tags = ("even",) if index % 2 == 1 else ()
            self._usage_tree.insert(
                "",
                "end",
                values=(
                    _text(device.get("office_code")),
                    _text(device.get("ip")),
                    _text(device.get("model")),
                    _format_delta(device.get("page_delta")),
                ),
                tags=tags,
            )

    def _fill_errors(self, devices: list[dict[str, Any]]) -> None:
        """Заполнить таблицу Top-5 по аппаратным ошибкам.

        Рядом с частым кодом выводится русское название узла из
        `HP_ERROR_CATEGORIES` (`top_hardware_category`); для неизвестных
        кодов остаётся только сам код.
        """
        self._clear_tree(self._error_tree)
        for index, device in enumerate(devices):
            tags = ("even",) if index % 2 == 1 else ()
            self._error_tree.insert(
                "",
                "end",
                values=(
                    _text(device.get("office_code")),
                    _text(device.get("ip")),
                    _text(device.get("model")),
                    format_count(device.get("hardware_errors_count")),
                    _text(device.get("top_hardware_code")),
                    _text(device.get("top_hardware_category")),
                ),
                tags=tags,
            )

    def _fill_table(self) -> None:
        """Заполнить основную таблицу с учётом текущей сортировки."""
        self._clear_tree(self._main_tree)
        for index, device in enumerate(self._visible_devices()):
            tags: list[str] = []
            if index % 2 == 1:
                tags.append("even")
            if int(device.get("hardware_errors_count") or 0) > 0:
                tags.append("errors")
            device_key = str(device.get("device_key") or f"row-{index}")
            self._main_tree.insert(
                "",
                "end",
                iid=device_key,
                values=self._device_values(device),
                tags=tuple(tags),
            )
        self._refresh_headings()

    @staticmethod
    def _clear_tree(tree: ttk.Treeview) -> None:
        """Удалить все строки таблицы перед перерисовкой."""
        children = tree.get_children()
        if children:
            tree.delete(*children)

    def _visible_devices(self) -> list[dict[str, Any]]:
        """Вернуть аппараты в порядке текущей сортировки."""
        devices = list(self._data.get("devices") or [])
        column = self._sort_column
        if column is not None:
            devices.sort(
                key=lambda device: self._sort_value(device, column),
                reverse=not self._sort_ascending,
            )
        return devices

    @staticmethod
    def _sort_value(device: dict[str, Any], column: str) -> tuple[int, Any]:
        """Собрать ключ сортировки: число, IPv4-адрес или текст."""
        if column in _NUMERIC_FIELDS:
            value = device.get(_NUMERIC_FIELDS[column])
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (1, 0.0)
            return (0, float(value))
        if column == "ip":
            text = str(device.get("ip") or "").strip()
            try:
                return (0, int(ipaddress.IPv4Address(text)))
            except ValueError:
                return (1, 0)
        if column == "locations":
            text = ", ".join(
                str(item) for item in device.get("location_history") or []
            ).strip().lower()
            return (0, text) if text else (1, "")
        field = _TEXT_FIELDS.get(column)
        if field is None:
            return (1, "")
        text = str(device.get(field) or "").strip().lower()
        return (0, text) if text else (1, "")

    def _on_heading_click(self, column: str) -> None:
        """Отсортировать основную таблицу по колонке и перерисовать её."""
        if self._sort_column == column:
            self._sort_ascending = not self._sort_ascending
        else:
            self._sort_column = column
            self._sort_ascending = True
        self._fill_table()

    def _refresh_headings(self) -> None:
        """Показать стрелку направления сортировки в заголовке колонки."""
        for key, title, _width in _MAIN_COLUMNS:
            if key == self._sort_column:
                arrow = "▲" if self._sort_ascending else "▼"
                text = f"{title} {arrow}"
            else:
                text = title
            self._main_tree.heading(key, text=text)

    @staticmethod
    def _device_values(device: dict[str, Any]) -> tuple[str, ...]:
        """Собрать значения двенадцати колонок основной таблицы."""
        locations = ", ".join(
            str(item) for item in device.get("location_history") or []
        )
        return (
            _text(device.get("office_code")),
            _text(device.get("ip")),
            _text(device.get("model")),
            _text(device.get("serial_number")),
            format_count(device.get("start_pages")),
            format_count(device.get("end_pages")),
            _format_delta(device.get("page_delta")),
            format_count(device.get("hardware_errors_count")),
            format_count(device.get("consumable_events_count")),
            _format_density(device.get("errors_per_1k")),
            _text(device.get("top_hardware_code")),
            locations or NO_VALUE,
        )

    def _set_footer(self, text: str, error: bool = False) -> None:
        """Показать состояние загрузки, проверки дат или экспорта."""
        color = (
            theme.STATUS_COLORS["OFFLINE"]["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._footer_status.configure(text=text, text_color=color)

    def _export_excel(self) -> None:
        """Сохранить текущую выборку и Top-5 в XLSX-файл.

        После успешного сохранения открывается модальное окно
        `ExportSuccessDialog` с путём к файлу и кнопками «Открыть файл»,
        «Открыть папку» и «Закрыть».
        """
        devices = self._visible_devices()
        if not devices:
            self._set_footer("Нет данных для экспорта", error=True)
            return

        path = _reports_dir() / (
            f"history_delta_{datetime.now():%Y-%m-%d_%H-%M}.xlsx"
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Дельта"
            headers = tuple(title for _key, title, _width in _MAIN_COLUMNS)
            widths = tuple(width for _key, _title, width in _MAIN_COLUMNS)
            _write_header(sheet, headers, widths)
            for row_index, device in enumerate(devices, start=2):
                for column_index, value in enumerate(
                    self._device_values(device), start=1
                ):
                    cell = sheet.cell(
                        row=row_index, column=column_index, value=value
                    )
                    cell.alignment = Alignment(
                        vertical="center",
                        wrap_text=column_index in (3, 11),
                    )
            sheet.auto_filter.ref = sheet.dimensions

            top = workbook.create_sheet("Top-5")
            top.append(["Top-5 по пробегу"])
            top.append(["Офис", "IP", "Модель", "+Страниц"])
            for device in self._data.get("top_usage") or []:
                top.append(
                    [
                        _text(device.get("office_code")),
                        _text(device.get("ip")),
                        _text(device.get("model")),
                        _format_delta(device.get("page_delta")),
                    ]
                )
            top.append([])
            top.append(
                [
                    "Top-5 аппаратных ошибок "
                    "(коды 10.xxxx и 41.03 исключены)"
                ]
            )
            top.append(
                ["Офис", "IP", "Модель", "Ошибок", "Частый код", "Категория"]
            )
            for device in self._data.get("top_errors") or []:
                top.append(
                    [
                        _text(device.get("office_code")),
                        _text(device.get("ip")),
                        _text(device.get("model")),
                        format_count(device.get("hardware_errors_count")),
                        _text(device.get("top_hardware_code")),
                        _text(device.get("top_hardware_category")),
                    ]
                )
            _style_top_sheet(top)
            workbook.save(path)
        except OSError as exc:
            self._set_footer(f"Экспорт: {exc}", error=True)
            return

        self._set_footer(f"Экспортировано: {path}")
        ExportSuccessDialog(self, path)


def _style_top_sheet(sheet: Worksheet) -> None:
    """Оформить лист Top-5: заголовки секций, шапки и ширины колонок."""
    sections = {
        "Top-5 по пробегу",
        "Top-5 аппаратных ошибок (коды 10.xxxx и 41.03 исключены)",
    }
    for row in sheet.iter_rows():
        first = row[0]
        if isinstance(first.value, str) and first.value in sections:
            first.font = _SECTION_FONT
        elif first.value == "Офис":
            for cell in row:
                cell.fill = _HEADER_FILL
                cell.font = _HEADER_FONT
                cell.alignment = Alignment(horizontal="center")

    for letter, width in (
        ("A", 16),
        ("B", 16),
        ("C", 34),
        ("D", 16),
        ("E", 14),
        ("F", 34),
    ):
        sheet.column_dimensions[letter].width = width
