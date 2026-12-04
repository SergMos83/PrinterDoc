# gui/views/history_dialog.py
"""Окно «История и Дельта»: аналитика периода и светофор филиалов.

Модуль содержит `HistoryAnalyticsDialog` — немодальное окно `CTkToplevel`
с двумя режимами. В режиме «Дельта и Ошибки» доступен выбор периода
(«С прошлого скана», «За 7 дней», «За 30 дней», «За всё время»,
«Произвольный период»), компактный ввод дат в формате `ДД.ММ.ГГГГ`, две
таблицы Top-5 (прирост страниц и аппаратные ошибки), сортируемая таблица
полной дельты по каждому принтеру и колонки «Нагрузка / Ротация»
(`load_ratio`, остаток ресурса печки и прогноз дней до ТО).

Режим «Светофор по филиалам» показывает результат
`storage.db.get_branch_traffic_light`: сортируемую таблицу с цветовой
индикацией `КРИТИЧНО` (`RED`), `ВНИМАНИЕ` (`YELLOW`) и `НОРМА` (`GREEN`),
кодом филиала, числом аппаратов, оффлайн-устройствами, объёмом печати за
30 дней и русским перечнем выявленных проблем.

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
from storage.db import get_branch_traffic_light, get_period_analytics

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

# Режимы окна: аналитика периода и светофор филиалов.
_MODE_DELTA: str = "Дельта и Ошибки"
_MODE_BRANCHES: str = "Светофор по филиалам"
_MODES: tuple[str, ...] = (_MODE_DELTA, _MODE_BRANCHES)

# Окно оценки светофора филиалов в днях (фиксировано требованием этапа).
_BRANCH_DAYS: int = 30

# Приоритет статусов светофора для сортировки колонки «Статус».
_STATUS_PRIORITY: dict[str, int] = {"RED": 0, "YELLOW": 1, "GREEN": 2}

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
    ("load", "Нагрузка", 90),
    ("fuser_pct", "Печка, %", 85),
    ("fuser_days", "Печка, дн.", 90),
    ("rotation", "Ротация", 210),
)

# Колонки таблицы «Светофор по филиалам».
_BRANCH_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("status", "Статус", 120),
    ("office", "Филиал", 110),
    ("devices", "Аппаратов", 100),
    ("offline", "Оффлайн", 95),
    ("pages", "Печать за 30 дней", 155),
    ("issues", "Проблемы", 640),
)

# Колонки Excel, в которых переносится длинный текст.
_WRAP_KEYS: frozenset[str] = frozenset({"model", "locations", "rotation"})

# Числовые колонки основной таблицы: ключ → поле аппарата.
_NUMERIC_FIELDS: dict[str, str] = {
    "start": "start_pages",
    "end": "end_pages",
    "delta": "page_delta",
    "hardware": "hardware_errors_count",
    "consumable": "consumable_events_count",
    "density": "errors_per_1k",
    "load": "load_ratio",
    "fuser_pct": "fuser_remaining_pct",
    "fuser_days": "fuser_days_left",
}

# Текстовые колонки основной таблицы: ключ → поле аппарата.
_TEXT_FIELDS: dict[str, str] = {
    "office": "office_code",
    "model": "model",
    "serial": "serial_number",
    "top_code": "top_hardware_code",
    "rotation": "rotation_hint",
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


def _format_ratio(value: Any) -> str:
    """Показать отношение прогноза нагрузки к рекомендованному объёму.

    Значение `0,0` означает, что нормативы модели неизвестны, поэтому
    выводится прочерк: пустая метрика не должна выглядеть как «нет
    нагрузки». Дробная часть отделяется запятой.
    """
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    ratio = float(value)
    if ratio <= 0.0:
        return NO_VALUE
    return f"{ratio:.2f}".replace(".", ",")


def _format_percent(value: Any) -> str:
    """Показать остаток ресурса печки в процентах с одним знаком."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.1f}".replace(".", ",")


def _wrap_columns() -> frozenset[int]:
    """Вернуть номера колонок Excel, где нужен перенос длинного текста."""
    return frozenset(
        index
        for index, (key, _title, _width) in enumerate(_MAIN_COLUMNS, start=1)
        if key in _WRAP_KEYS
    )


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
    """Окно «История и Дельта»: период, Top-5, светофор филиалов, экспорт."""

    def __init__(self, master: ctk.CTk) -> None:
        """Создать окно, режимы, период, Top-5, таблицы и кнопки."""
        super().__init__(master)
        self.title("История и Дельта")
        self.geometry("1480x820")
        self.minsize(1280, 700)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._data: dict[str, Any] = {}
        self._sort_column: str | None = None
        self._sort_ascending: bool = True
        self._branches: list[dict[str, Any]] = []
        self._branch_sort_column: str | None = None
        self._branch_sort_ascending: bool = True

        self._build_header()
        self._build_mode_switch()
        self._delta_body = ctk.CTkFrame(self, fg_color="transparent")
        self._delta_body.pack(fill="both", expand=True)
        self._build_period_controls()
        self._build_top_tables()
        self._build_table()
        self._branch_body = ctk.CTkFrame(self, fg_color="transparent")
        self._build_branch_panel()
        self._build_footer()
        self._period_switch.set(_PERIOD_7)
        self.refresh()

    def _build_mode_switch(self) -> None:
        """Создать переключатель режимов «Дельта и Ошибки» / «Светофор»."""
        modes = ctk.CTkSegmentedButton(
            self,
            values=list(_MODES),
            command=self._on_mode_change,
            font=("Segoe UI", 11, "bold"),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.SURFACE,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        modes.pack(anchor="w", padx=16, pady=(4, 2))
        modes.set(_MODE_DELTA)
        self._mode_switch = modes

    def _on_mode_change(self, selected: str) -> None:
        """Переключить режим окна: аналитика периода или светофор филиалов."""
        if selected == _MODE_BRANCHES:
            self._delta_body.pack_forget()
            self._branch_body.pack(
                fill="both", expand=True, before=self._footer_frame
            )
            self._refresh_branches()
            return

        self._branch_body.pack_forget()
        self._delta_body.pack(fill="both", expand=True)
        self._render()

    def _in_branch_mode(self) -> bool:
        """Проверить, что окно показывает светофор филиалов."""
        return self._mode_switch.get() == _MODE_BRANCHES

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
        controls = ctk.CTkFrame(self._delta_body, fg_color="transparent")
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
        top = ctk.CTkFrame(self._delta_body, fg_color="transparent")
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
            self._delta_body, fg_color=theme.SURFACE, corner_radius=10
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
            row=0, column=0, sticky="nsew", padx=(8, 0), pady=(8, 0)
        )

        scrollbar = ctk.CTkScrollbar(
            table_frame, command=self._main_tree.yview
        )
        scrollbar.grid(
            row=0, column=1, sticky="ns", padx=(0, 8), pady=(8, 0)
        )
        self._main_tree.configure(yscrollcommand=scrollbar.set)

        x_scrollbar = ctk.CTkScrollbar(
            table_frame,
            command=self._main_tree.xview,
            orientation="horizontal",
        )
        x_scrollbar.grid(
            row=1, column=0, sticky="ew", padx=(8, 0), pady=(0, 8)
        )
        self._main_tree.configure(xscrollcommand=x_scrollbar.set)

    def _build_footer(self) -> None:
        """Создать строку состояния и кнопку «Экспорт в Excel»."""
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        self._footer_frame = footer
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

    def _build_branch_panel(self) -> None:
        """Создать сортируемую таблицу «Светофор по филиалам»."""
        panel = ctk.CTkFrame(
            self._branch_body, fg_color=theme.SURFACE, corner_radius=10
        )
        panel.pack(fill="both", expand=True, padx=16, pady=(6, 8))
        panel.grid_rowconfigure(2, weight=1)
        panel.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            panel,
            text="Светофор по филиалам",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 0)
        )
        ctk.CTkLabel(
            panel,
            text=(
                "Окно оценки: последние 30 дней · активные аппараты без "
                "архива · сортировка по заголовкам колонок"
            ),
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(
            row=1, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 2)
        )

        self._branch_tree = ttk.Treeview(
            panel,
            columns=tuple(key for key, _title, _width in _BRANCH_COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _BRANCH_COLUMNS:
            self._branch_tree.heading(
                key,
                text=title,
                anchor="w",
                command=lambda column=key: self._on_branch_heading_click(
                    column
                ),
            )
            self._branch_tree.column(
                key,
                width=width,
                minwidth=70,
                anchor="w",
                stretch=key == "issues",
            )
        self._branch_tree.tag_configure(
            "even", background=theme.ROW_ALTERNATE
        )
        self._branch_tree.tag_configure(
            "red", foreground=theme.STATUS_COLORS["OFFLINE"]["text"]
        )
        self._branch_tree.tag_configure(
            "yellow", foreground=theme.STATUS_COLORS["WARNING"]["text"]
        )
        self._branch_tree.tag_configure(
            "green", foreground=theme.STATUS_COLORS["ONLINE"]["text"]
        )
        self._branch_tree.grid(
            row=2, column=0, sticky="nsew", padx=(8, 0), pady=(8, 0)
        )

        scrollbar = ctk.CTkScrollbar(
            panel, command=self._branch_tree.yview
        )
        scrollbar.grid(
            row=2, column=1, sticky="ns", padx=(0, 8), pady=(8, 0)
        )
        self._branch_tree.configure(yscrollcommand=scrollbar.set)

        x_scrollbar = ctk.CTkScrollbar(
            panel,
            command=self._branch_tree.xview,
            orientation="horizontal",
        )
        x_scrollbar.grid(
            row=3, column=0, sticky="ew", padx=(8, 0), pady=(0, 8)
        )
        self._branch_tree.configure(xscrollcommand=x_scrollbar.set)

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
        self._refresh_branches()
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
        """Перерисовать Top-5, основную таблицу и строку состояния.

        Строка состояния режима «Светофор по филиалам» не перезаписывается:
        её заполняет `_refresh_branches`, пока окно показывает светофор.
        """
        devices = list(self._data.get("devices") or [])
        usage = list(self._data.get("top_usage") or [])
        errors = list(self._data.get("top_errors") or [])
        self._fill_usage(usage)
        self._fill_errors(errors)
        self._fill_table()
        if self._in_branch_mode():
            return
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

    def _refresh_branches(self) -> None:
        """Перечитать светофор филиалов и перерисовать его таблицу."""
        try:
            branches = get_branch_traffic_light(days=_BRANCH_DAYS)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self._set_footer(f"Светофор по филиалам: {exc}", error=True)
            return

        self._branches = branches
        self._fill_branch_table()
        if not self._in_branch_mode():
            return

        critical = sum(
            1 for item in branches if item.get("status_color") == "RED"
        )
        attention = sum(
            1 for item in branches if item.get("status_color") == "YELLOW"
        )
        self._set_footer(
            f"Филиалов: {len(branches)} · критично: {critical} · "
            f"внимание: {attention}"
        )

    def _fill_branch_table(self) -> None:
        """Заполнить таблицу светофора с цветовой подсветкой статуса."""
        self._clear_tree(self._branch_tree)
        for index, branch in enumerate(self._sorted_branches()):
            tags: list[str] = [
                str(branch.get("status_color") or "GREEN").lower()
            ]
            if index % 2 == 1:
                tags.append("even")
            self._branch_tree.insert(
                "",
                "end",
                values=self._branch_values(branch),
                tags=tuple(tags),
            )
        self._refresh_branch_headings()

    def _sorted_branches(self) -> list[dict[str, Any]]:
        """Вернуть филиалы в порядке текущей сортировки светофора."""
        branches = list(self._branches)
        column = self._branch_sort_column
        if column is None:
            return branches
        branches.sort(
            key=lambda branch: self._branch_sort_value(branch, column),
            reverse=not self._branch_sort_ascending,
        )
        return branches

    @staticmethod
    def _branch_sort_value(
        branch: dict[str, Any], column: str
    ) -> tuple[int, Any]:
        """Собрать ключ сортировки светофора: статус, число или текст."""
        if column == "status":
            color = str(branch.get("status_color") or "GREEN")
            return (0, _STATUS_PRIORITY.get(color, 3))
        fields = {
            "devices": "device_count",
            "offline": "offline_count",
            "pages": "total_pages_30d",
        }
        field = fields.get(column)
        if field is not None:
            value = branch.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (1, 0.0)
            return (0, float(value))
        text_field = "issues_summary" if column == "issues" else "office_code"
        text = str(branch.get(text_field) or "").strip().lower()
        return (0, text) if text else (1, "")

    def _on_branch_heading_click(self, column: str) -> None:
        """Отсортировать таблицу светофора по колонке и перерисовать её."""
        if self._branch_sort_column == column:
            self._branch_sort_ascending = not self._branch_sort_ascending
        else:
            self._branch_sort_column = column
            self._branch_sort_ascending = True
        self._fill_branch_table()

    def _refresh_branch_headings(self) -> None:
        """Показать стрелку направления сортировки в заголовках светофора."""
        for key, title, _width in _BRANCH_COLUMNS:
            if key == self._branch_sort_column:
                arrow = "▲" if self._branch_sort_ascending else "▼"
                text = f"{title} {arrow}"
            else:
                text = title
            self._branch_tree.heading(key, text=text)

    @staticmethod
    def _branch_values(branch: dict[str, Any]) -> tuple[str, ...]:
        """Собрать значения шести колонок таблицы светофора."""
        return (
            _text(branch.get("status_label")),
            _text(branch.get("office_code")),
            format_count(branch.get("device_count")),
            format_count(branch.get("offline_count")),
            format_count(branch.get("total_pages_30d")),
            _text(branch.get("issues_summary")),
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
        """Собрать значения колонок дельты и блока «Нагрузка / Ротация»."""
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
            _format_ratio(device.get("load_ratio")),
            _format_percent(device.get("fuser_remaining_pct")),
            format_count(device.get("fuser_days_left")),
            _text(device.get("rotation_hint")),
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
            wrap_columns = _wrap_columns()
            for row_index, device in enumerate(devices, start=2):
                for column_index, value in enumerate(
                    self._device_values(device), start=1
                ):
                    cell = sheet.cell(
                        row=row_index, column=column_index, value=value
                    )
                    cell.alignment = Alignment(
                        vertical="center",
                        wrap_text=column_index in wrap_columns,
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
