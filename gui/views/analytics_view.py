# gui/views/analytics_view.py
"""Представление «Аналитика и Отчёты».

Модуль содержит `AnalyticsView` — визуальную аналитику парка без
`matplotlib`: все диаграммы рисуются нативными `CTkCanvas` и
`CTkProgressBar`. Верхняя панель задаёт период (1 / 7 / 30 дней либо
произвольный диапазон `ДД.ММ.ГГГГ`) и кнопку «Экспорт в Excel».

Первый уровень (визуальные сводки):

* две карточки 50/50 — «Всего напечатано за период» с пропорциональной
  полосой «Топ-5 офисов / Остальные» и «Всего критических ошибок за
  период» с полосой категорий «Замятия / Печка / Сканер-Лазер»;
* «Светофор здоровья филиалов» — сводная полоса и переключаемая таблица
  филиалов (`Красный` / `Жёлтый` / `Зелёный`) высотой 10 строк с полосой
  прокрутки и колонкой «Город / Телефон» из реестра офисов; двойной
  щелчок по строке открывает «Реестр принтеров» с поиском по коду
  филиала (`office_code`) и фильтром «Все»;
* два блока горизонтальных полос — «Лидеры печати» и «Лидеры по
  ошибкам» (Топ-5 и строка «Остальные»); аппараты без распознанной
  модели в расчёт «Топ-5» не попадают.

Второй уровень — сортируемая таблица износа и нагрузки парка за период:
филиал, модель, пробег за период, средний дневной пробег, нагрузка,
критические ошибки, «Ошибок / 1 000 стр.» и износ печки. Двойной щелчок
по строке или по элементу Топ-5 открывает `PrinterCardDialog`.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import StringVar, ttk
from typing import TYPE_CHECKING, Any

import customtkinter as ctk
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from config.user_settings import load_user_settings
from connectors.registry import load_offices_table
from gui import theme
from gui.views.export_dialog import ExportSuccessDialog
from storage.db import get_branch_traffic_light, get_period_analytics

if TYPE_CHECKING:
    from gui.app import PrintDoctorApp

# Прочерк для пустых значений таблиц и карточек.
NO_VALUE: str = "—"

# Предустановленные периоды (дней) и их подписи.
_PERIOD_PRESETS: tuple[tuple[str, int], ...] = (
    ("1 день", 1),
    ("7 дней", 7),
    ("30 дней", 30),
)
_PERIOD_CUSTOM: str = "Период"
_DATE_FORMAT: str = "%d.%m.%Y"

# Окно оценки светофора филиалов (дней).
_BRANCH_DAYS: int = 30

# Размеры выборок «лидеров» и число строк таблицы износа.
_TOP_SIZE: int = 5

# Колонки таблицы износа и нагрузки парка.
_TIER2_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("office", "Филиал / Город", 180),
    ("model", "Модель", 220),
    ("delta", "Пробег за период (Δ)", 170),
    ("daily", "Ср. в день", 110),
    ("load", "Нагрузка (%)", 130),
    ("errors", "Крит. ошибки", 120),
    ("density", "Ошибок / 1000 стр.", 150),
    ("wear", "Износ печки (%)", 150),
)

# Колонки таблицы светофора филиалов.
_BRANCH_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("office", "Филиал", 140),
    ("place", "Город / Телефон", 220),
    ("devices", "Аппаратов", 100),
    ("offline", "Оффлайн", 90),
    ("pages", "Печать за 30 дней", 160),
    ("issues", "Проблемы", 420),
)

# Фильтры таблицы светофора: подпись → ключ цвета филиала.
_BRANCH_FILTERS: dict[str, str] = {
    "Красный": "RED",
    "Жёлтый": "YELLOW",
    "Зелёный": "GREEN",
}

# Оформление заголовка листа Excel.
_HEADER_FILL: PatternFill = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT: Font = Font(bold=True, color="FFFFFF")


def _text(value: Any) -> str:
    """Вернуть строку значения или прочерк для пустых данных."""
    if value is None:
        return NO_VALUE
    text = str(value).strip()
    return text or NO_VALUE


def _format_count(value: Any) -> str:
    """Отформатировать счётчик с пробелами между тысячами."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{int(value):,}".replace(",", " ")


def _format_delta(value: Any) -> str:
    """Показать прирост страниц за период со знаком «+».

    Отрицательное значение (замена платы форматтера, сброс счётчика)
    выводится как `0`: падение пробега в сводке периода не показывается.
    """
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    delta = max(int(value), 0)
    if delta == 0:
        return "0"
    return f"+{delta:,}".replace(",", " ")


def _format_decimal(value: Any, digits: int = 1) -> str:
    """Показать дробное число с запятой в качестве разделителя."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.{digits}f}".replace(".", ",")


def _format_percent(value: Any) -> str:
    """Показать процент с одним знаком после запятой."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.1f}".replace(".", ",")


def _category_bucket(code: str | None) -> str:
    """Отнести код аппаратной ошибки к категории полосы «критические»."""
    text = str(code or "").strip().upper()
    if text.startswith(("13.05", "13.B9", "50.")):
        return "fuser"
    if text.startswith("13."):
        return "jam"
    if text.startswith(("30.", "51.", "52.")):
        return "laser"
    return "other"


class _StackedBar(ctk.CTkCanvas):
    """Горизонтальная пропорциональная полоса на нативном `CTkCanvas`.

    Полоса делится на сегменты по переданным весам: используется для
    пропорций «Топ-5 офисов / Остальные» и категорий критических ошибок.
    Перерисовка выполняется при изменении размера виджета, поэтому полоса
    корректно масштабируется вместе с окном.
    """

    def __init__(self, master: Any, height: int = 14) -> None:
        """Создать полосу без рамки и подписаться на изменение размера."""
        super().__init__(
            master,
            height=height,
            highlightthickness=0,
            bd=0,
            bg=theme.resolve(theme.SURFACE),
        )
        self._segments: list[tuple[float, str]] = []
        self.bind("<Configure>", lambda _event: self._redraw())

    def set_segments(self, segments: list[tuple[float, str]]) -> None:
        """Задать сегменты полосы парами «вес, цвет» и перерисовать её."""
        self._segments = list(segments)
        self._redraw()

    def apply_theme(self) -> None:
        """Перекрасить фон полосы под текущую тему и перерисовать её.

        Цвета сегментов хранятся уже разрешёнными строками, поэтому после
        смены темы вызывающий код передаёт новые значения через
        `set_segments`; фон canvas обновляется здесь же.
        """
        self.configure(bg=theme.resolve(theme.SURFACE))
        self._redraw()

    def _redraw(self) -> None:
        """Перерисовать сегменты полосы по текущей ширине виджета."""
        self.delete("all")
        width = max(self.winfo_width(), 1)
        height = max(self.winfo_height(), 1)
        total = sum(weight for weight, _color in self._segments)
        if total <= 0:
            self.create_rectangle(
                0,
                0,
                width,
                height,
                fill=theme.resolve(theme.SURFACE_ALT),
                outline="",
            )
            return

        left = 0.0
        for weight, color in self._segments:
            right = left + width * weight / total
            self.create_rectangle(left, 0, right, height, fill=color, outline="")
            left = right


class AnalyticsView(ctk.CTkFrame):
    """Аналитика периода: сводки, светофор филиалов и таблица износа."""

    def __init__(self, master: Any, app: PrintDoctorApp) -> None:
        """Создать представление аналитики и загрузить период по умолчанию."""
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._days: int = 7
        self._custom_range: tuple[str, str] | None = None
        self._data: dict[str, Any] = {}
        self._branches: list[dict[str, Any]] = []
        self._branch_meta: dict[str, str] = {}
        self._branch_filter: str = "RED"
        self._sort_column: str | None = None
        self._sort_ascending: bool = True

        today = date.today()
        self._date_from_var = StringVar(
            master=self,
            value=(today - timedelta(days=30)).strftime(_DATE_FORMAT),
        )
        self._date_to_var = StringVar(
            master=self, value=today.strftime(_DATE_FORMAT)
        )

        self._build()
        self.refresh()

    def _build(self) -> None:
        """Собрать верхнюю панель и прокручиваемое содержимое аналитики."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_toolbar()
        self._content = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._content.grid(row=1, column=0, sticky="nsew")
        self._content.grid_columnconfigure(0, weight=1)

        self._build_summary_cards()
        self._build_traffic_light()
        self._build_leaders()
        self._build_table()

        self._status = ctk.CTkLabel(
            self,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status.grid(row=2, column=0, sticky="w", pady=(6, 0))

    def _build_toolbar(self) -> None:
        """Создать панель периода, произвольного диапазона и экспорта.

        Пресеты периода, поля дат `С:` / `По:` и кнопка «Применить»
        собраны слева плотной группой: растягивается только пустая
        колонка-распорка, поэтому второе поле даты не уезжает к правому
        краю окна.
        """
        bar = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        bar.grid_columnconfigure(2, weight=1)

        self._period_switch = ctk.CTkSegmentedButton(
            bar,
            values=[label for label, _days in _PERIOD_PRESETS],
            command=self._on_period_change,
            font=("Segoe UI", 11),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._period_switch.grid(row=0, column=0, padx=(12, 8), pady=10)
        self._period_switch.set(_PERIOD_PRESETS[1][0])

        dates = ctk.CTkFrame(bar, fg_color="transparent")
        dates.grid(row=0, column=1, sticky="w", pady=10)

        ctk.CTkLabel(
            dates,
            text="С:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left", padx=(0, 4))
        ctk.CTkEntry(
            dates,
            textvariable=self._date_from_var,
            width=104,
            height=32,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkLabel(
            dates,
            text="По:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left", padx=(0, 4))
        ctk.CTkEntry(
            dates,
            textvariable=self._date_to_var,
            width=104,
            height=32,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            dates,
            text="Применить",
            width=120,
            height=32,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._apply_custom_range,
        ).pack(side="left")

        ctk.CTkButton(
            bar,
            text="Экспорт в Excel",
            width=180,
            height=32,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._export_excel,
        ).grid(row=0, column=3, padx=(0, 12), pady=10)

    def _build_summary_cards(self) -> None:
        """Создать две сводные карточки 50/50 с пропорциональными полосами."""
        row = ctk.CTkFrame(self._content, fg_color="transparent")
        row.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        row.grid_columnconfigure(0, weight=1, uniform="summary")
        row.grid_columnconfigure(1, weight=1, uniform="summary")

        left = ctk.CTkFrame(row, fg_color=theme.SURFACE, corner_radius=10)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            left,
            text="Всего напечатано за период",
            anchor="w",
            font=("Segoe UI", 12),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 0))
        self._pages_total = ctk.CTkLabel(
            left,
            text=NO_VALUE,
            anchor="w",
            font=("Segoe UI", 30, "bold"),
            text_color=theme.TEXT_PRIMARY,
        )
        self._pages_total.grid(row=1, column=0, sticky="w", padx=14)
        self._pages_bar = _StackedBar(left)
        self._pages_bar.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 4))
        self._pages_legend = ctk.CTkLabel(
            left,
            text="",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=420,
        )
        self._pages_legend.grid(row=3, column=0, sticky="w", padx=14, pady=(0, 12))

        right = ctk.CTkFrame(row, fg_color=theme.SURFACE, corner_radius=10)
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            right,
            text="Всего критических ошибок за период",
            anchor="w",
            font=("Segoe UI", 12),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 0))
        self._errors_total = ctk.CTkLabel(
            right,
            text=NO_VALUE,
            anchor="w",
            font=("Segoe UI", 30, "bold"),
            text_color=theme.DANGER,
        )
        self._errors_total.grid(row=1, column=0, sticky="w", padx=14)
        self._errors_bar = _StackedBar(right)
        self._errors_bar.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 4))
        self._errors_legend = ctk.CTkLabel(
            right,
            text="",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=420,
        )
        self._errors_legend.grid(
            row=3, column=0, sticky="w", padx=14, pady=(0, 12)
        )

    def _build_traffic_light(self) -> None:
        """Создать полосу светофора филиалов и переключаемую таблицу."""
        card = ctk.CTkFrame(self._content, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        card.grid_rowconfigure(2, weight=1)
        card.grid_columnconfigure(0, weight=1)

        title = ctk.CTkFrame(card, fg_color="transparent")
        title.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        title.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            title,
            text="Светофор здоровья филиалов",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w")
        self._branch_strip = ctk.CTkLabel(
            title,
            text="",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        )
        self._branch_strip.grid(row=0, column=1, sticky="w", padx=(14, 0))

        self._branch_switch = ctk.CTkSegmentedButton(
            card,
            values=list(_BRANCH_FILTERS),
            command=self._on_branch_filter_change,
            font=("Segoe UI", 11),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._branch_switch.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 6))
        self._branch_switch.set("Красный")

        self._branch_tree = ttk.Treeview(
            card,
            columns=tuple(key for key, _title, _width in _BRANCH_COLUMNS),
            show="headings",
            height=10,
            selectmode="browse",
        )
        for key, heading, width in _BRANCH_COLUMNS:
            self._branch_tree.heading(key, text=heading, anchor="w")
            self._branch_tree.column(
                key,
                width=width,
                minwidth=70,
                anchor="w",
                stretch=key == "issues",
            )
        self.apply_theme()
        self._branch_tree.grid(
            row=2, column=0, sticky="ew", padx=(14, 0), pady=(0, 12)
        )
        scrollbar = ctk.CTkScrollbar(card, command=self._branch_tree.yview)
        scrollbar.grid(row=2, column=1, sticky="ns", padx=(0, 14), pady=(0, 12))
        self._branch_tree.configure(yscrollcommand=scrollbar.set)
        self._branch_tree.bind("<Double-1>", self._on_branch_double_click)

    def _build_leaders(self) -> None:
        """Создать два блока горизонтальных полос «Топ-5 + Остальные»."""
        row = ctk.CTkFrame(self._content, fg_color="transparent")
        row.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        row.grid_columnconfigure(0, weight=1, uniform="leaders")
        row.grid_columnconfigure(1, weight=1, uniform="leaders")

        self._usage_leaders = self._build_leader_card(
            row,
            0,
            "Лидеры печати (Топ-5 + Остальные)",
            "Двойной щелчок по строке открывает карточку принтера",
        )
        self._error_leaders = self._build_leader_card(
            row,
            1,
            "Лидеры по ошибкам (Топ-5 + Остальные)",
            "Аппаратные ошибки без кодов 10.xxxx и 41.03",
        )

    def _build_leader_card(
        self,
        master: Any,
        column: int,
        title: str,
        subtitle: str,
    ) -> ctk.CTkFrame:
        """Создать карточку блока лидеров и вернуть её контейнер строк."""
        card = ctk.CTkFrame(master, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(
            row=0,
            column=column,
            sticky="nsew",
            padx=(0, 8) if column == 0 else (8, 0),
        )
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card,
            text=title,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        ctk.CTkLabel(
            card,
            text=subtitle,
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 6))

        rows = ctk.CTkFrame(card, fg_color="transparent")
        rows.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        rows.grid_columnconfigure(1, weight=1)
        return rows

    def _build_table(self) -> None:
        """Создать сортируемую таблицу износа и нагрузки парка."""
        card = ctk.CTkFrame(self._content, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(row=3, column=0, sticky="nsew")
        card.grid_rowconfigure(1, weight=1)
        card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            card,
            text="Износ и нагрузка парка за период",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))

        self._tier2_tree = ttk.Treeview(
            card,
            columns=tuple(key for key, _title, _width in _TIER2_COLUMNS),
            show="headings",
            height=10,
            selectmode="browse",
        )
        for key, title, width in _TIER2_COLUMNS:
            self._tier2_tree.heading(
                key,
                text=title,
                anchor="w",
                command=lambda column=key: self._on_heading_click(column),
            )
            self._tier2_tree.column(
                key,
                width=width,
                minwidth=90,
                anchor="w",
                stretch=key == "model",
            )
        self.apply_theme()
        self._tier2_tree.grid(
            row=1, column=0, sticky="nsew", padx=(14, 0), pady=(0, 12)
        )
        self._tier2_tree.bind("<Double-1>", self._on_double_click)

        scrollbar = ctk.CTkScrollbar(card, command=self._tier2_tree.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 14), pady=(0, 12))
        self._tier2_tree.configure(yscrollcommand=scrollbar.set)

    def apply_theme(self) -> None:
        """Перекрасить таблицы, полосы и сводные легенды под текущую тему.

        `ttk.Treeview` не понимает пары цветов, поэтому теги строк
        перекрашиваются вручную. `_StackedBar` рисуется на canvas и хранит
        разрешённые цвета сегментов, поэтому полосы перерисовываются, а
        сводные карточки и блоки «Топ-5» пересобираются из уже загруженных
        данных (`_fill_summary`, `_fill_leaders`) — так легенды и полосы
        сразу получают цвета новой темы.
        """
        colors = theme.row_colors()
        if hasattr(self, "_branch_tree"):
            self._branch_tree.tag_configure("even", background=colors["alternate"])
            for key, color in (
                ("red", "OFFLINE"),
                ("yellow", "WARNING"),
                ("green", "ONLINE"),
            ):
                self._branch_tree.tag_configure(
                    key, foreground=theme.status_colors(color)["text"]
                )
        if hasattr(self, "_tier2_tree"):
            self._tier2_tree.tag_configure("even", background=colors["alternate"])
            self._tier2_tree.tag_configure(
                "errors", foreground=theme.status_colors("OFFLINE")["text"]
            )
        for name in ("_pages_bar", "_errors_bar"):
            bar = getattr(self, name, None)
            if bar is not None:
                bar.apply_theme()
        if self._data:
            self._fill_summary()
            if hasattr(self, "_usage_leaders"):
                self._fill_leaders()

    def refresh(self) -> None:
        """Перечитать аналитику периода и светофор филиалов из SQLite."""
        try:
            if self._custom_range is not None:
                date_from, date_to = self._custom_range
                data = get_period_analytics(
                    date_from=date_from, date_to=date_to
                )
            else:
                data = get_period_analytics(days=self._days)
            branches = get_branch_traffic_light(days=_BRANCH_DAYS)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self._set_status(f"Аналитика: {exc}", error=True)
            return

        self._data = data
        self._branches = branches
        self._branch_meta = self._load_branch_meta()
        self._fill_summary()
        self._fill_traffic_light()
        self._fill_leaders()
        self._fill_table()
        self._set_status(
            f"{self._period_label()} · аппаратов в расчёте: "
            f"{len(data.get('devices') or [])} · филиалов: {len(branches)}"
        )

    def _period_label(self) -> str:
        """Вернуть подпись текущего периода расчёта."""
        if self._custom_range is not None:
            date_from, date_to = self._custom_range
            return f"{date_from} — {date_to}"
        return self._period_switch.get()

    def _on_period_change(self, selected: str) -> None:
        """Переключить предустановленный период аналитики."""
        days = next(
            (value for label, value in _PERIOD_PRESETS if label == selected),
            7,
        )
        self._days = days
        self._custom_range = None
        self.refresh()

    def _apply_custom_range(self) -> None:
        """Проверить даты и применить произвольный диапазон периода."""
        try:
            self._custom_range = self._parse_custom_range()
        except ValueError as exc:
            self._set_status(str(exc), error=True)
            return
        self.refresh()

    def _parse_custom_range(self) -> tuple[str, str]:
        """Разобрать даты `ДД.ММ.ГГГГ` и вернуть ISO-границы периода."""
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

    def _fill_summary(self) -> None:
        """Заполнить две сводные карточки: печать и критические ошибки."""
        devices = list(self._data.get("devices") or [])

        pages_by_office: dict[str, int] = {}
        for device in devices:
            delta = device.get("page_delta")
            if isinstance(delta, int) and not isinstance(delta, bool) and delta > 0:
                code = str(device.get("office_code") or "БЕЗ ОФИСА")
                pages_by_office[code] = pages_by_office.get(code, 0) + delta
        total_pages = sum(pages_by_office.values())
        top_offices = sorted(
            pages_by_office.items(), key=lambda item: item[1], reverse=True
        )[:_TOP_SIZE]
        top_codes = {code for code, _value in top_offices}
        top_pages = sum(value for _code, value in top_offices)
        rest_pages = max(total_pages - top_pages, 0)
        rest_devices = sum(
            1
            for device in devices
            if isinstance(device.get("page_delta"), int)
            and device.get("page_delta", 0) > 0
            and str(device.get("office_code") or "БЕЗ ОФИСА") not in top_codes
        )

        top_pct = (top_pages / total_pages * 100.0) if total_pages else 0.0
        rest_pct = 100.0 - top_pct if total_pages else 0.0
        self._pages_total.configure(text=_format_count(total_pages))
        self._pages_bar.set_segments(
            [
                (top_pages, theme.resolve(theme.ACCENT)),
                (rest_pages, theme.resolve(theme.SURFACE_ALT)),
            ]
        )
        self._pages_legend.configure(
            text=(
                f"Топ-5 офисов: {top_pct:.0f}% • "
                f"Остальные {rest_devices} принтеров: {rest_pct:.0f}%"
            )
        )

        buckets = {"jam": 0, "fuser": 0, "laser": 0, "other": 0}
        for device in devices:
            count = device.get("hardware_errors_count")
            if isinstance(count, bool) or not isinstance(count, (int, float)):
                continue
            if int(count) <= 0:
                continue
            buckets[_category_bucket(device.get("top_hardware_code"))] += int(
                count
            )
        total_errors = sum(buckets.values())

        palette = {
            "jam": theme.WARNING,
            "fuser": theme.DANGER,
            "laser": theme.ACCENT,
            "other": theme.TEXT_MUTED,
        }
        self._errors_total.configure(text=_format_count(total_errors))
        self._errors_bar.set_segments(
            [
                (buckets[key], theme.resolve(palette[key]))
                for key in ("jam", "fuser", "laser", "other")
                if buckets[key] > 0
            ]
        )

        shares = {
            key: (value / total_errors * 100.0) if total_errors else 0.0
            for key, value in buckets.items()
        }
        legend = (
            f"Замятия: {shares['jam']:.0f}% • "
            f"Печка: {shares['fuser']:.0f}% • "
            f"Сканер/Лазер: {shares['laser']:.0f}%"
        )
        if buckets["other"] > 0:
            legend += f" • Прочее: {shares['other']:.0f}%"
        self._errors_legend.configure(text=legend)

    def _fill_traffic_light(self) -> None:
        """Заполнить сводную полосу и таблицу светофора филиалов."""
        counts = {"RED": 0, "YELLOW": 0, "GREEN": 0}
        for branch in self._branches:
            color = str(branch.get("status_color") or "GREEN")
            counts[color] = counts.get(color, 0) + 1
        self._branch_strip.configure(
            text=(
                f"КРИТИЧНО: {counts['RED']} · "
                f"ВНИМАНИЕ: {counts['YELLOW']} · "
                f"НОРМА: {counts['GREEN']}"
            )
        )
        self._fill_branch_table()

    @staticmethod
    def _load_branch_meta() -> dict[str, str]:
        """Собрать карту «код офиса → город и телефон» из реестра офисов.

        Метаданные берутся из `offices.csv` (`load_offices_table`), который
        указан в пользовательских настройках; отсутствие или ошибка чтения
        файла не ломают светофор — колонка «Город / Телефон» покажет
        прочерк.
        """
        settings = load_user_settings()
        try:
            offices = load_offices_table(Path(settings.offices_file))
        except (OSError, ValueError):
            return {}

        meta: dict[str, str] = {}
        for office in offices:
            parts = [part for part in (office.city, office.phone) if part]
            if parts:
                meta[office.code] = " · ".join(parts)
        return meta

    def _on_branch_filter_change(self, selected: str) -> None:
        """Переключить цветовую выборку таблицы светофора."""
        self._branch_filter = _BRANCH_FILTERS.get(selected, "RED")
        self._fill_branch_table()

    def _fill_branch_table(self) -> None:
        """Перерисовать таблицу светофора для выбранного цвета."""
        children = self._branch_tree.get_children()
        if children:
            self._branch_tree.delete(*children)

        rows = [
            branch
            for branch in self._branches
            if str(branch.get("status_color") or "GREEN") == self._branch_filter
        ]
        for index, branch in enumerate(rows):
            tags = [str(branch.get("status_color") or "GREEN").lower()]
            if index % 2 == 1:
                tags.append("even")
            code = str(branch.get("office_code") or "").strip()
            self._branch_tree.insert(
                "",
                "end",
                values=(
                    _text(code),
                    _text(self._branch_meta.get(code.upper())),
                    _format_count(branch.get("device_count")),
                    _format_count(branch.get("offline_count")),
                    _format_count(branch.get("total_pages_30d")),
                    _text(branch.get("issues_summary")),
                ),
                tags=tuple(tags),
            )

    def _on_branch_double_click(self, event: Any) -> None:
        """Открыть реестр с фильтром по филиалу двойного щелчка.

        Двойной щелчок по строке светофора переключает приложение на
        вкладку «Реестр принтеров» и подставляет код офиса (`office_code`)
        в строку живого поиска с фильтром «Все» —
        `PrintDoctorApp.open_registry_branch` → `RegistryView.focus_branch`.
        """
        row = self._branch_tree.identify_row(event.y)
        if not row:
            return
        self._branch_tree.selection_set(row)
        values = self._branch_tree.item(row, "values")
        code = str(values[0]).strip() if values else ""
        if not code or code == NO_VALUE:
            self._set_status("У филиала нет кода офиса", error=True)
            return
        self._app.open_registry_branch(code)

    def _fill_leaders(self) -> None:
        """Заполнить блоки «Лидеры печати» и «Лидеры по ошибкам»."""
        self._fill_leader_block(self._usage_leaders, "usage")
        self._fill_leader_block(self._error_leaders, "errors")

    @staticmethod
    def _has_model(device: dict[str, Any]) -> bool:
        """Проверить, что у аппарата есть подпись модели для «Топ-5».

        Хранилище подставляет «Неизвестная модель» (`UNKNOWN_MODEL`)
        опрошенным аппаратам без распознанного названия, поэтому такие
        строки остаются в рейтинге и корректно подписываются.
        """
        return bool(str(device.get("model") or "").strip())

    def _fill_leader_block(self, container: ctk.CTkFrame, kind: str) -> None:
        """Перерисовать блок горизонтальных полос «Топ-5 + Остальные».

        Строки без подписи модели (аппарат ни разу не опрашивался и не
        оставил журнал ошибок) в расчёт не попадают; опрошенные аппараты
        без распознанного названия показываются в легенде как
        «Неизвестная модель».
        """
        for child in container.winfo_children():
            child.destroy()

        is_usage = kind == "usage"
        key = "top_usage" if is_usage else "top_errors"
        field = "page_delta" if is_usage else "hardware_errors_count"
        accent = theme.ACCENT if is_usage else theme.DANGER
        leaders = list(self._data.get(key) or [])

        devices = [
            device
            for device in self._data.get("devices") or []
            if self._has_model(device)
        ]
        total = 0
        affected = 0
        for device in devices:
            value = device.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if int(value) <= 0:
                continue
            total += int(value)
            affected += 1

        top_values = [
            int(device.get(field) or 0) for device in leaders
        ]
        rest_value = max(total - sum(top_values), 0)
        rest_count = max(affected - len(leaders), 0)
        maximum = max(top_values + [rest_value, 1])

        for row, device in enumerate(leaders):
            value = int(device.get(field) or 0)
            label = ctk.CTkLabel(
                container,
                text=(
                    f"{row + 1}. {_text(device.get('office_code'))} · "
                    f"{_text(device.get('model'))} ({_text(device.get('ip'))})"
                ),
                anchor="w",
                width=300,
                font=("Segoe UI", 10),
                text_color=theme.TEXT_PRIMARY,
                cursor="hand2",
            )
            label.grid(row=row, column=0, sticky="w", pady=2)
            label.bind(
                "<Double-1>",
                lambda _event, item=device: self._open_card(item),
            )

            bar = ctk.CTkProgressBar(
                container,
                height=10,
                fg_color=theme.SURFACE_ALT,
                progress_color=accent,
            )
            bar.grid(row=row, column=1, sticky="ew", padx=(8, 8), pady=2)
            bar.set(min(value / maximum, 1.0))

            ctk.CTkLabel(
                container,
                text=_format_count(value),
                anchor="e",
                width=90,
                font=("Segoe UI", 10, "bold"),
                text_color=theme.TEXT_PRIMARY,
            ).grid(row=row, column=2, sticky="e", pady=2)

        row = len(leaders)
        ctk.CTkLabel(
            container,
            text=f"Остальные ({rest_count})",
            anchor="w",
            width=300,
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=0, sticky="w", pady=(6, 2))
        rest_bar = ctk.CTkProgressBar(
            container,
            height=10,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.SURFACE_ALT,
        )
        rest_bar.grid(row=row, column=1, sticky="ew", padx=(8, 8), pady=(6, 2))
        rest_bar.set(min(rest_value / maximum, 1.0))
        ctk.CTkLabel(
            container,
            text=_format_count(rest_value),
            anchor="e",
            width=90,
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=2, sticky="e", pady=(6, 2))

    def _fill_table(self) -> None:
        """Заполнить таблицу износа и нагрузки с учётом сортировки."""
        children = self._tier2_tree.get_children()
        if children:
            self._tier2_tree.delete(*children)

        for index, device in enumerate(self._visible_devices()):
            tags: list[str] = []
            if index % 2 == 1:
                tags.append("even")
            errors = device.get("hardware_errors_count")
            if isinstance(errors, (int, float)) and not isinstance(errors, bool) and int(errors) > 0:
                tags.append("errors")
            device_key = str(device.get("device_key") or f"row-{index}")
            self._tier2_tree.insert(
                "",
                "end",
                iid=device_key,
                values=self._device_values(device),
                tags=tuple(tags),
            )
        self._refresh_headings()

    @staticmethod
    def _device_values(device: dict[str, Any]) -> tuple[str, ...]:
        """Собрать значения восьми колонок таблицы износа и нагрузки."""
        fuser_remaining = device.get("fuser_remaining_pct")
        wear = (
            100.0 - float(fuser_remaining)
            if isinstance(fuser_remaining, (int, float))
            and not isinstance(fuser_remaining, bool)
            else None
        )
        return (
            _text(device.get("office_code")),
            _text(device.get("model")),
            _format_delta(device.get("page_delta")),
            _format_decimal(device.get("daily_pages")),
            f"×{_format_decimal(device.get('load_ratio'), 2)}",
            _format_count(device.get("hardware_errors_count")),
            _format_decimal(device.get("errors_per_1k"), 2),
            _format_percent(wear),
        )

    def _visible_devices(self) -> list[dict[str, Any]]:
        """Вернуть аппараты периода в порядке текущей сортировки."""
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
        """Собрать ключ сортировки строки: число или текст."""
        numeric = {
            "delta": "page_delta",
            "daily": "daily_pages",
            "load": "load_ratio",
            "errors": "hardware_errors_count",
            "density": "errors_per_1k",
            "wear": "fuser_remaining_pct",
        }
        field = numeric.get(column)
        if field is not None:
            value = device.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (1, 0.0)
            result = float(value)
            if column == "wear":
                result = 100.0 - result
            return (0, result)
        text_field = "office_code" if column == "office" else "model"
        text = str(device.get(text_field) or "").strip().lower()
        return (0, text) if text else (1, "")

    def _on_heading_click(self, column: str) -> None:
        """Отсортировать таблицу износа по колонке при клике на заголовок."""
        if self._sort_column == column:
            self._sort_ascending = not self._sort_ascending
        else:
            self._sort_column = column
            self._sort_ascending = True
        self._fill_table()

    def _refresh_headings(self) -> None:
        """Показать стрелку направления сортировки в заголовках таблицы."""
        for key, title, _width in _TIER2_COLUMNS:
            if key == self._sort_column:
                arrow = "▲" if self._sort_ascending else "▼"
                text = f"{title} {arrow}"
            else:
                text = title
            self._tier2_tree.heading(key, text=text)

    def _on_double_click(self, event: Any) -> None:
        """Открыть карточку аппарата по двойному щелчку на строке."""
        row = self._tier2_tree.identify_row(event.y)
        if not row:
            return
        self._tier2_tree.selection_set(row)
        self._app.open_printer_card(device_key=row)

    def _open_card(self, device: dict[str, Any]) -> None:
        """Открыть карточку аппарата из элемента Топ-5."""
        device_key = str(device.get("device_key") or "").strip()
        if not device_key:
            self._set_status("У аппарата нет ключа в базе", error=True)
            return
        self._app.open_printer_card(device_key=device_key)

    def _export_excel(self) -> None:
        """Выгрузить сводку периода и таблицу износа в XLSX-файл."""
        devices = self._visible_devices()
        path = Path(load_user_settings().reports_dir) / (
            f"analytics_{datetime.now():%Y-%m-%d_%H-%M}.xlsx"
        )
        headers = tuple(title for _key, title, _width in _TIER2_COLUMNS)
        widths = tuple(width for _key, _title, width in _TIER2_COLUMNS)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Износ и нагрузка"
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
            for row_index, device in enumerate(devices, start=2):
                for column_index, value in enumerate(
                    self._device_values(device), start=1
                ):
                    cell = sheet.cell(
                        row=row_index, column=column_index, value=value
                    )
                    cell.alignment = Alignment(
                        vertical="center", wrap_text=column_index == 2
                    )
            sheet.auto_filter.ref = sheet.dimensions

            summary = workbook.create_sheet("Сводка")
            summary.append(["Показатель", "Значение"])
            summary.append(["Период", self._period_label()])
            summary.append(["Всего напечатано", self._pages_total.cget("text")])
            summary.append(
                ["Пропорция офисов", self._pages_legend.cget("text")]
            )
            summary.append(
                ["Критических ошибок", self._errors_total.cget("text")]
            )
            summary.append(
                ["Категории ошибок", self._errors_legend.cget("text")]
            )
            for cell in summary[1]:
                cell.fill = _HEADER_FILL
                cell.font = _HEADER_FONT
            summary.column_dimensions["A"].width = 32
            summary.column_dimensions["B"].width = 90
            workbook.save(path)
        except PermissionError:
            self._set_status(
                "Файл открыт в Excel — закройте его и повторите экспорт",
                error=True,
            )
            return
        except OSError as exc:
            self._set_status(f"Экспорт: {exc}", error=True)
            return

        self._set_status(f"Экспортировано: {path}")
        ExportSuccessDialog(self, path)

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать состояние расчёта периода или экспорта."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._status.configure(text=text, text_color=color)
