# gui/views/registry_view.py
"""Стартовое представление «Реестр принтеров».

Модуль содержит `RegistryView` — главную страницу приложения: четыре
KPI-карточки (`Всего устройств`, `Онлайн`, `Требуют ТО / Ошибки`,
`Офлайн / Архив`), панель действий («Обновить базу», «Экспорт в Excel»,
«Удалить», живой поиск и фильтры) и сортируемую таблицу `ttk.Treeview`
с колонками статуса, филиала, модели, IP/серийного номера, пробега с
дельтой, ошибок на 1 000 страниц, ресурса печки и заметки инженера.

KPI-карточки кликабельны: щелчок левой кнопкой по самой карточке или по
её подписям применяет соответствующий фильтр таблицы (`Все`, `Онлайн`,
`Требуют ТО`, `Офлайн`) и подсвечивает активную пилюлю панели фильтров.
Карточка, соответствующая текущему фильтру, выделяется акцентной рамкой
(`border_width=2`, `border_color=theme.ACCENT`), неактивные остаются с
тонкой рамкой цвета границ `theme.BORDER`.

Рядом с кнопкой «Обновить базу» находится компактный индикатор состояния
задачи (полоса прогресса и подпись `Готово` / `Опрос: X / Y`): щелчок по
нему открывает «Журнал событий», а прогресс обновляется из
`gui.app.PrintDoctorApp`. Кнопка «Удалить» удаляет выбранный аппарат из
SQLite (`devices`, `snapshots`, `device_events`) после подтверждения
`tkinter.messagebox.askyesno` и перечитывает таблицу с KPI-счётчиками.

Кнопка «Обновить базу» опрашивает только активные неархивные адреса
`last_ip` из SQLite (`storage.db.list_devices`) без перебора подсетей:
результаты порциями сохраняются через `storage.db.save_scan_results`, а
во время работы кнопка превращается в «Остановить» (общий
`threading.Event` приложения). Двойной щелчок по строке открывает
`PrinterCardDialog` выбранного устройства.

Реестр принимает переход из «Светофора здоровья филиалов» аналитики:
метод `RegistryView.focus_branch(office_code)` переключает фильтр на
«Все», подставляет код филиала в строку живого поиска и выделяет первую
найденную строку таблицы.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime
from ipaddress import IPv4Address
from pathlib import Path
from tkinter import StringVar, messagebox, ttk
from typing import TYPE_CHECKING, Any

import customtkinter as ctk
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from config.user_settings import load_user_settings
from connectors.registry import (
    PrinterScanResult,
    PrinterTarget,
    check_targets_batch,
    load_offices_table,
)
from gui import theme
from gui.views.export_dialog import ExportSuccessDialog
from storage.db import (
    DbSaveSummary,
    delete_device,
    get_period_analytics,
    list_devices,
    save_scan_results,
)

if TYPE_CHECKING:
    from gui.app import PrintDoctorApp

# Прочерк для пустых значений таблицы.
NO_VALUE: str = "—"

# Колонки таблицы реестра: ключ, заголовок и ширина.
_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("status", "Статус", 130),
    ("office", "Филиал / Город", 180),
    ("model", "Модель", 220),
    ("identity", "IP / S/N", 200),
    ("pages", "Общий пробег (+Δ)", 160),
    ("density", "Ошибки / 1000 стр.", 150),
    ("fuser", "Ресурс печки", 180),
    ("notes", "Заметка", 260),
)

# Фильтры таблицы реестра.
_FILTER_ALL: str = "Все"
_FILTER_ONLINE: str = "Онлайн"
_FILTER_SERVICE: str = "Требуют ТО"
_FILTER_OFFLINE: str = "Офлайн"
_FILTER_ARCHIVE: str = "Архив"
_FILTERS: tuple[str, ...] = (
    _FILTER_ALL,
    _FILTER_ONLINE,
    _FILTER_SERVICE,
    _FILTER_OFFLINE,
    _FILTER_ARCHIVE,
)

# Соответствие KPI-карточек фильтрам таблицы (щелчок по карточке).
_KPI_FILTERS: dict[str, str] = {
    "total": _FILTER_ALL,
    "online": _FILTER_ONLINE,
    "service": _FILTER_SERVICE,
    "offline": _FILTER_OFFLINE,
}

# Обратное соответствие «фильтр таблицы → KPI-карточка» для подсветки.
_KPI_BY_FILTER: dict[str, str] = {
    value: key for key, value in _KPI_FILTERS.items()
}

# Рамки KPI-карточек: активная — акцентная, остальные — тонкие цвета границ.
_KPI_BORDER_ACTIVE: int = 2
_KPI_BORDER_IDLE: int = 1

# Период аналитики для колонок «Ошибки / 1 000 стр.» и «Ресурс печки».
_ANALYTICS_DAYS: int = 30

# Размер порции опроса известных адресов и одновременность внутри порции.
_SCAN_CHUNK_SIZE: int = 8
_SCAN_CONCURRENCY: int = 6

# Порог плотности аппаратных ошибок, при котором аппарат требует внимания.
_SERVICE_DENSITY: float = 5.0

# Ширина текстовой шкалы ресурса печки в символах.
_BAR_WIDTH: int = 8

# Оформление заголовка листа Excel.
_HEADER_FILL: PatternFill = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT: Font = Font(bold=True, color="FFFFFF")

# Колонки выгрузки Excel: заголовок и ширина.
_EXCEL_COLUMNS: tuple[tuple[str, int], ...] = (
    ("Статус", 18),
    ("Филиал", 16),
    ("Город", 20),
    ("Модель", 32),
    ("IP-адрес", 16),
    ("Серийный номер", 20),
    ("Пробег", 14),
    ("Δ Пробег", 14),
    ("Ошибки / 1000 стр.", 18),
    ("Ресурс печки, %", 16),
    ("Последний онлайн", 20),
    ("Заметка", 40),
)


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
    """Показать дельту пробега со знаком «+» либо прочерк без истории.

    Отрицательный прирост не выводится: замена платы форматтера или
    сброс счётчика не должны показывать падение пробега (`-22 606`),
    поэтому такое значение отображается как `0`.
    """
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    delta = max(int(value), 0)
    if delta == 0:
        return "0"
    return f"+{delta:,}".replace(",", " ")


def _format_density(value: Any) -> str:
    """Показать плотность аппаратных ошибок на 1 000 страниц."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.2f}".replace(".", ",")


def _format_timestamp(value: Any) -> str:
    """Показать отметку ISO-8601 без секунд: «2026-12-04 10:00»."""
    text = _text(value)
    if text == NO_VALUE:
        return NO_VALUE
    return text.replace("T", " ")[:16]


def _bar_text(percent: float | None) -> str:
    """Собрать текстовую шкалу ресурса печки вида «████░░░░ 62%»."""
    if percent is None:
        return NO_VALUE
    value = min(max(float(percent), 0.0), 100.0)
    filled = round(_BAR_WIDTH * value / 100.0)
    bar = "█" * filled + "░" * (_BAR_WIDTH - filled)
    return f"{bar} {value:.0f}%"


def _persist_results(
    results: list[PrinterScanResult],
) -> tuple[DbSaveSummary | None, str | None]:
    """Сохранить порцию результатов опроса в SQLite из фонового потока."""
    events_by_ip = {
        result.target.ip: result.events
        for result in results
        if result.status == "ONLINE" and result.events
    }
    try:
        return save_scan_results(results, events_by_ip), None
    except (OSError, sqlite3.Error) as exc:
        return None, str(exc)


class RegistryView(ctk.CTkFrame):
    """Реестр принтеров: KPI, фильтры, поиск и сортируемая таблица."""

    def __init__(self, master: Any, app: PrintDoctorApp) -> None:
        """Создать представление реестра и загрузить устройства из базы."""
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._devices: list[dict[str, Any]] = []
        self._stats: dict[str, dict[str, Any]] = {}
        self._cities: dict[str, str] = {}
        self._filter: str = _FILTER_ALL
        self._sort_column: str | None = None
        self._sort_ascending: bool = True
        self._running: bool = False
        self._cancel: Any = None

        self._search_var = StringVar(master=self, value="")
        self._search_var.trace_add("write", self._on_search_changed)

        self._build()
        self.refresh()

    def _build(self) -> None:
        """Собрать KPI-карточки, панель действий и таблицу устройств."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._build_kpi()
        self._build_actions()
        self._build_table()
        self._refresh_kpi_selection()

    def _build_kpi(self) -> None:
        """Создать четыре KPI-карточки состояния парка."""
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        for column in range(4):
            row.grid_columnconfigure(column, weight=1, uniform="kpi")

        self._kpi_values: dict[str, ctk.CTkLabel] = {}
        self._kpi_cards: dict[str, ctk.CTkFrame] = {}
        cards = (
            ("total", "Всего устройств", theme.TEXT_PRIMARY),
            ("online", "Онлайн", theme.SUCCESS),
            ("service", "Требуют ТО / Ошибки", theme.WARNING),
            ("offline", "Офлайн / Архив", theme.DANGER),
        )
        for column, (key, title, color) in enumerate(cards):
            card = ctk.CTkFrame(
                row,
                fg_color=theme.SURFACE,
                corner_radius=10,
                border_width=_KPI_BORDER_IDLE,
                border_color=theme.BORDER,
                cursor="hand2",
            )
            card.grid(
                row=0,
                column=column,
                sticky="nsew",
                padx=(0 if column == 0 else 8, 0),
            )
            card.grid_columnconfigure(0, weight=1)
            title_label = ctk.CTkLabel(
                card,
                text=title,
                anchor="w",
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
                cursor="hand2",
            )
            title_label.grid(
                row=0, column=0, sticky="w", padx=14, pady=(12, 0)
            )
            value = ctk.CTkLabel(
                card,
                text=NO_VALUE,
                anchor="w",
                font=("Segoe UI", 26, "bold"),
                text_color=color,
                cursor="hand2",
            )
            value.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 12))
            self._kpi_values[key] = value
            self._kpi_cards[key] = card
            for widget in (card, title_label, value):
                self._bind_kpi_click(widget, key)

    def _bind_kpi_click(self, widget: Any, key: str) -> None:
        """Связать элемент KPI-карточки с фильтром таблицы реестра."""
        widget.bind(
            "<Button-1>",
            lambda _event, name=key: self._apply_kpi_filter(name),
        )

    def _apply_kpi_filter(self, key: str) -> None:
        """Применить фильтр таблицы по щелчку на KPI-карточке.

        Активная пилюля панели фильтров подсвечивается методом `set`,
        поэтому состояние кнопок всегда совпадает с выбранной карточкой:
        `Всего устройств` → «Все», `Онлайн` → «Онлайн», `Требуют ТО /
        Ошибки` → «Требуют ТО», `Офлайн / Архив` → «Офлайн».
        """
        selected = _KPI_FILTERS.get(key, _FILTER_ALL)
        self._filter = selected
        self._filter_switch.set(selected)
        self._refresh_kpi_selection()
        self._render_table()

    def _refresh_kpi_selection(self) -> None:
        """Подсветить KPI-карточку, соответствующую активному фильтру.

        Выбранная карточка получает акцентную рамку (`border_width=2`,
        `border_color=theme.ACCENT`), остальные — тонкую рамку цвета
        границ (`border_width=1`, `theme.BORDER`). У фильтра «Архив»
        своей карточки нет, поэтому в нём подсветка снимается со всех
        четырёх карточек. Цвета заданы парами «светлая/тёмная», поэтому
        CustomTkinter сам перекрашивает рамку при смене темы.
        """
        active = _KPI_BY_FILTER.get(self._filter)
        for key, card in self._kpi_cards.items():
            selected = key == active
            card.configure(
                border_width=(
                    _KPI_BORDER_ACTIVE if selected else _KPI_BORDER_IDLE
                ),
                border_color=theme.ACCENT if selected else theme.BORDER,
            )

    def _build_actions(self) -> None:
        """Создать панель действий: обновление, индикатор, экспорт и удаление."""
        bar = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        bar.grid_columnconfigure(5, weight=1)

        self._update_button = ctk.CTkButton(
            bar,
            text="Обновить базу",
            width=160,
            height=34,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._on_update_clicked,
        )
        self._update_button.grid(row=0, column=0, padx=(12, 8), pady=10)

        # Компактный индикатор состояния задачи в заголовке панели действий:
        # щелчок по полосе или подписи открывает «Журнал событий».
        indicator = ctk.CTkFrame(bar, fg_color="transparent")
        indicator.grid(row=0, column=1, padx=(0, 10), pady=10)
        self._task_progress = ctk.CTkProgressBar(
            indicator,
            width=90,
            height=8,
            corner_radius=4,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.ACCENT,
            cursor="hand2",
        )
        self._task_progress.pack(side="left", padx=(0, 6))
        self._task_progress.set(0)
        self._task_progress.bind("<Button-1>", lambda _event: self._open_log())
        self._task_label = ctk.CTkLabel(
            indicator,
            text="Готово",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            cursor="hand2",
        )
        self._task_label.pack(side="left")
        self._task_label.bind("<Button-1>", lambda _event: self._open_log())

        self._export_button = ctk.CTkButton(
            bar,
            text="Экспорт в Excel",
            width=160,
            height=34,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._export_excel,
        )
        self._export_button.grid(row=0, column=2, padx=(0, 8), pady=10)

        self._delete_button = ctk.CTkButton(
            bar,
            text="Удалить",
            width=110,
            height=34,
            fg_color=theme.DANGER,
            hover_color=theme.BORDER,
            text_color=theme.ON_ACCENT,
            command=self._on_delete_clicked,
        )
        self._delete_button.grid(row=0, column=3, padx=(0, 8), pady=10)

        ctk.CTkLabel(
            bar,
            text="Поиск:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=4, padx=(8, 4), pady=10)

        self._search_entry = ctk.CTkEntry(
            bar,
            textvariable=self._search_var,
            placeholder_text="филиал, город, модель, IP, S/N, заметка",
            height=34,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        )
        self._search_entry.grid(row=0, column=5, sticky="ew", padx=(0, 8))

        self._filter_switch = ctk.CTkSegmentedButton(
            bar,
            values=list(_FILTERS),
            command=self._on_filter_change,
            font=("Segoe UI", 11),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._filter_switch.grid(row=0, column=6, padx=(0, 12), pady=10)
        self._filter_switch.set(_FILTER_ALL)

        self._summary_label = ctk.CTkLabel(
            self,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._summary_label.grid(row=3, column=0, sticky="w", pady=(6, 0))

    def set_task_status(
        self,
        text: str,
        color: tuple[str, str] | None = None,
    ) -> None:
        """Показать состояние фоновой задачи рядом с «Обновить базу»."""
        self._task_label.configure(
            text=text, text_color=color or theme.TEXT_MUTED
        )

    def set_task_progress(self, value: float) -> None:
        """Обновить компактную полосу прогресса в панели действий."""
        self._task_progress.set(min(max(float(value), 0.0), 1.0))

    def _open_log(self) -> None:
        """Открыть «Журнал событий» щелчком по индикатору состояния."""
        self._app.open_log_dialog()

    def _build_table(self) -> None:
        """Создать сортируемую таблицу устройств с полосой прокрутки."""
        frame = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        frame.grid(row=2, column=0, sticky="nsew")
        frame.grid_rowconfigure(0, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        self._tree = ttk.Treeview(
            frame,
            columns=tuple(key for key, _title, _width in _COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _COLUMNS:
            self._tree.heading(
                key,
                text=title,
                anchor="w",
                command=lambda column=key: self._on_heading_click(column),
            )
            self._tree.column(
                key,
                width=width,
                minwidth=80,
                anchor="w",
                stretch=key in ("model", "notes"),
            )
        self.apply_theme()
        self._tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        self._tree.bind("<Double-1>", self._on_double_click)
        self._tree.bind("<Return>", lambda _event: self._open_selected())

        scrollbar = ctk.CTkScrollbar(frame, command=self._tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=8)
        self._tree.configure(yscrollcommand=scrollbar.set)

    def apply_theme(self) -> None:
        """Перекрасить теги таблицы под текущую тему оформления."""
        colors = theme.row_colors()
        self._tree.tag_configure("even", background=colors["alternate"])
        for status in ("ONLINE", "WARNING", "OFFLINE", "ARCHIVE"):
            self._tree.tag_configure(
                status, foreground=theme.status_colors(status)["text"]
            )

    def refresh(self) -> None:
        """Перечитать устройства и аналитику периода из SQLite."""
        try:
            self._devices = list_devices(include_archived=True)
            analytics = get_period_analytics(days=_ANALYTICS_DAYS)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self._app.set_status(f"Реестр принтеров: {exc}")
            return

        self._stats = {
            str(item.get("device_key")): item
            for item in analytics.get("devices") or []
        }
        self._cities = self._load_cities()
        self._update_kpi()
        self._render_table()

    @staticmethod
    def _load_cities() -> dict[str, str]:
        """Собрать карту «код офиса → город» из реестра офисов."""
        settings = load_user_settings()
        try:
            offices = load_offices_table(Path(settings.offices_file))
        except (OSError, ValueError):
            return {}
        return {office.code: office.city for office in offices if office.city}

    def _update_kpi(self) -> None:
        """Пересчитать значения четырёх KPI-карточек парка."""
        total = len(self._devices)
        online = sum(1 for item in self._devices if self._is_online(item))
        service = sum(1 for item in self._devices if self._needs_service(item))
        offline = sum(
            1
            for item in self._devices
            if not self._is_online(item) or self._is_archived(item)
        )
        values = {
            "total": f"{total}",
            "online": f"{online}",
            "service": f"{service}",
            "offline": f"{offline}",
        }
        for key, label in self._kpi_values.items():
            label.configure(text=values.get(key, "0"))

    @staticmethod
    def _is_archived(device: dict[str, Any]) -> bool:
        """Проверить, находится ли аппарат в автоматическом архиве."""
        value = device.get("is_archived")
        return bool(int(value)) if isinstance(value, (int, float)) else False

    @staticmethod
    def _is_online(device: dict[str, Any]) -> bool:
        """Проверить, что последний опрос аппарата завершился ONLINE."""
        return str(device.get("last_status") or "").upper() == "ONLINE"

    def _needs_service(self, device: dict[str, Any]) -> bool:
        """Определить, требует ли аппарат ТО или внимания инженера.

        Признаки: новые ошибки последнего опроса, критичная плотность
        аппаратных ошибок периода, низкий уровень тонера или пачка
        пропущенных сканирований.
        """
        if self._is_archived(device):
            return False
        if int(device.get("last_new_events") or 0) > 0:
            return True
        missed = device.get("missed_scans")
        if isinstance(missed, (int, float)) and int(missed) >= 3:
            return True
        toner = device.get("last_toner_black")
        if isinstance(toner, (int, float)) and int(toner) < theme.LOW_TONER_THRESHOLD:
            return True
        stats = self._stats.get(str(device.get("device_key"))) or {}
        density = stats.get("errors_per_1k")
        return isinstance(density, (int, float)) and float(density) > _SERVICE_DENSITY

    def _render_table(self) -> None:
        """Перерисовать таблицу с учётом фильтра, поиска и сортировки."""
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        devices = self._visible_devices()
        for index, device in enumerate(devices):
            tags: list[str] = [self._display_status(device)]
            if index % 2 == 1:
                tags.append("even")
            self._tree.insert(
                "",
                "end",
                iid=str(device.get("device_key")),
                values=self._row_values(device),
                tags=tuple(tags),
            )

        self._refresh_headings()
        total = len(self._devices)
        shown = len(devices)
        suffix = (
            f"Устройств: {total}"
            if shown == total
            else f"Показано {shown} из {total}"
        )
        self._summary_label.configure(
            text=(
                f"{suffix} · фильтр «{self._filter}» · "
                f"аналитика {_ANALYTICS_DAYS} дней"
            )
        )

    def _visible_devices(self) -> list[dict[str, Any]]:
        """Вернуть устройства после фильтра и поиска в порядке сортировки."""
        query = self._search_var.get().strip().lower()
        devices = [
            device
            for device in self._devices
            if self._matches_filter(device) and self._matches_search(device, query)
        ]
        column = self._sort_column
        if column is not None:
            devices.sort(
                key=lambda device: self._sort_value(device, column),
                reverse=not self._sort_ascending,
            )
        return devices

    def _matches_filter(self, device: dict[str, Any]) -> bool:
        """Проверить попадание аппарата в выбранный фильтр-пилюлю."""
        archived = self._is_archived(device)
        if self._filter == _FILTER_ARCHIVE:
            return archived
        if archived:
            return False
        if self._filter == _FILTER_ONLINE:
            return self._is_online(device)
        if self._filter == _FILTER_SERVICE:
            return self._needs_service(device)
        if self._filter == _FILTER_OFFLINE:
            return not self._is_online(device)
        return True

    def _matches_search(self, device: dict[str, Any], query: str) -> bool:
        """Проверить вхождение строки поиска в поля аппарата и его города."""
        if not query:
            return True
        code = str(device.get("last_office_code") or "")
        haystack = " ".join(
            (
                code,
                self._cities.get(code.upper(), ""),
                str(device.get("model") or ""),
                str(device.get("last_ip") or ""),
                str(device.get("serial_number") or ""),
                str(device.get("notes") or ""),
            )
        ).lower()
        return query in haystack

    def _sort_value(
        self, device: dict[str, Any], column: str
    ) -> tuple[int, Any]:
        """Собрать ключ сортировки строки: число, IPv4-адрес или текст."""
        numeric = {
            "pages": "last_page_count",
            "density": "errors_per_1k",
            "fuser": "fuser_remaining_pct",
        }
        if column in numeric:
            field = numeric[column]
            source = (
                (self._stats.get(str(device.get("device_key"))) or {})
                if column in ("density", "fuser")
                else device
            )
            value = source.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (1, 0.0)
            return (0, float(value))
        if column == "identity":
            text = str(device.get("last_ip") or "").strip()
            try:
                return (0, int(IPv4Address(text)))
            except ValueError:
                return (1, 0)
        text_fields = {
            "status": "last_status",
            "office": "last_office_code",
            "model": "model",
            "notes": "notes",
        }
        field = text_fields.get(column)
        if field is None:
            return (1, "")
        text = str(device.get(field) or "").strip().lower()
        return (0, text) if text else (1, "")

    def _on_heading_click(self, column: str) -> None:
        """Отсортировать таблицу по колонке, переключая направление кликом."""
        if self._sort_column == column:
            self._sort_ascending = not self._sort_ascending
        else:
            self._sort_column = column
            self._sort_ascending = True
        self._render_table()

    def _refresh_headings(self) -> None:
        """Показать стрелку направления сортировки в заголовке колонки."""
        for key, title, _width in _COLUMNS:
            if key == self._sort_column:
                arrow = "▲" if self._sort_ascending else "▼"
                text = f"{title} {arrow}"
            else:
                text = title
            self._tree.heading(key, text=text)

    def _on_search_changed(self, *_args: Any) -> None:
        """Перерисовать таблицу при изменении строки живого поиска."""
        self._render_table()

    def _on_filter_change(self, selected: str) -> None:
        """Переключить фильтр-пилюлю, подсветку KPI и перерисовать таблицу."""
        self._filter = selected if selected in _FILTERS else _FILTER_ALL
        self._refresh_kpi_selection()
        self._render_table()

    def focus_branch(self, office_code: str) -> None:
        """Отфильтровать реестр по коду филиала (переход из светофора).

        Вызывается при двойном щелчке по строке «Светофора здоровья
        филиалов» в аналитике: фильтр-пилюля переключается на «Все»,
        строка живого поиска заполняется кодом офиса (`office_code`),
        таблица перерисовывается, а первая найденная строка выделяется —
        карточку аппарата можно открыть двойным щелчком или клавишей
        `Enter`.
        """
        code = str(office_code or "").strip()
        if not code or code == NO_VALUE:
            self._app.set_status("У филиала нет кода офиса")
            return

        self._filter = _FILTER_ALL
        self._filter_switch.set(_FILTER_ALL)
        self._refresh_kpi_selection()
        self._search_var.set(code)

        children = self._tree.get_children()
        if not children:
            self._app.set_status(
                f"Реестр: по филиалу {code} аппараты не найдены"
            )
            return
        self._tree.selection_set(children[0])
        self._tree.see(children[0])
        self._app.set_status(f"Реестр: филиал {code}")

    def _display_status(self, device: dict[str, Any]) -> str:
        """Вернуть ключ статуса строки для цвета текста таблицы."""
        if self._is_archived(device):
            return "ARCHIVE"
        if not self._is_online(device):
            return "OFFLINE"
        return "WARNING" if self._needs_service(device) else "ONLINE"

    def _office_text(self, device: dict[str, Any]) -> str:
        """Собрать подпись «Филиал — Город» для колонки таблицы."""
        code = str(device.get("last_office_code") or "").strip()
        if not code:
            return NO_VALUE
        city = self._cities.get(code.upper())
        return f"{code} — {city}" if city else code

    def _pages_text(self, device: dict[str, Any]) -> str:
        """Собрать колонку пробега с дельтой двух последних снимков."""
        pages = _format_count(device.get("last_page_count"))
        delta = _format_delta(device.get("page_delta"))
        if pages == NO_VALUE:
            return NO_VALUE
        return f"{pages} ({delta})" if delta != NO_VALUE else pages

    def _density_text(self, device: dict[str, Any]) -> str:
        """Показать плотность аппаратных ошибок периода."""
        stats = self._stats.get(str(device.get("device_key"))) or {}
        return _format_density(stats.get("errors_per_1k"))

    def _fuser_text(self, device: dict[str, Any]) -> str:
        """Показать текстовую шкалу остатка ресурса печки."""
        stats = self._stats.get(str(device.get("device_key"))) or {}
        value = stats.get("fuser_remaining_pct")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return NO_VALUE
        return _bar_text(float(value))

    def _row_values(self, device: dict[str, Any]) -> tuple[str, ...]:
        """Собрать значения восьми колонок строки реестра."""
        status = self._display_status(device)
        label = theme.status_colors(status)["label"]
        identity = str(device.get("last_ip") or "").strip() or NO_VALUE
        serial = str(device.get("serial_number") or "").strip()
        if serial:
            identity = f"{identity} / {serial}"
        notes = str(device.get("notes") or "").replace("\n", " ").replace(
            "\r", " "
        )
        return (
            f"{theme.STATUS_DOT} {label}",
            self._office_text(device),
            _text(device.get("model")),
            identity,
            self._pages_text(device),
            self._density_text(device),
            self._fuser_text(device),
            notes.strip() or NO_VALUE,
        )

    def _on_double_click(self, event: Any) -> None:
        """Открыть карточку устройства, по строке которого выполнен щелчок."""
        row = self._tree.identify_row(event.y)
        if not row:
            return
        self._tree.selection_set(row)
        self._open_card(row)

    def _open_selected(self) -> None:
        """Открыть карточку выбранного устройства реестра."""
        selection = self._tree.selection()
        if not selection:
            self._app.set_status("Выберите устройство в реестре")
            return
        self._open_card(selection[0])

    def _open_card(self, device_key: str) -> None:
        """Открыть карточку устройства по ключу из таблицы реестра."""
        self._app.open_printer_card(device_key=device_key)

    def _on_delete_clicked(self) -> None:
        """Удалить выбранный аппарат из базы после подтверждения."""
        selection = self._tree.selection()
        if not selection:
            self._app.set_status("Выберите устройство для удаления")
            return

        device_key = str(selection[0])
        device = next(
            (
                item
                for item in self._devices
                if str(item.get("device_key")) == device_key
            ),
            None,
        )
        label = self._device_label(device)
        confirmed = messagebox.askyesno(
            "Удаление устройства",
            f"Удалить «{label}» из базы?\n\n"
            "Вместе с аппаратом удаляются его снимки и журнал ошибок. "
            "Действие необратимо.",
            parent=self,
        )
        if not confirmed:
            return

        try:
            deleted = delete_device(device_key)
        except (OSError, sqlite3.Error) as exc:
            self._app.set_status(f"Удаление: {exc}", error=True)
            return

        if not deleted:
            self._app.set_status("Устройство не найдено в базе", error=True)
            return

        self.refresh()
        self._app.database_changed(origin=self)
        self._app.log_line(f"Удалено устройство: {label}")
        self._app.set_status(f"Удалено: {label}")

    @staticmethod
    def _device_label(device: dict[str, Any] | None) -> str:
        """Собрать подпись аппарата для диалога подтверждения удаления."""
        if device is None:
            return "выбранное устройство"
        parts = [
            str(device.get("last_office_code") or "").strip(),
            str(device.get("model") or "").strip(),
            str(device.get("last_ip") or "").strip(),
        ]
        text = " · ".join(part for part in parts if part)
        return text or "выбранное устройство"

    def _on_update_clicked(self) -> None:
        """Запустить опрос активных адресов базы либо остановить текущий."""
        if self._running:
            self._request_stop()
            return
        if self._app.task_running:
            self._app.set_status("Дождитесь завершения текущей задачи")
            return

        targets = [
            PrinterTarget(ip=str(device.get("last_ip")).strip())
            for device in self._devices
            if not self._is_archived(device)
            and str(device.get("last_ip") or "").strip()
        ]
        if not targets:
            self._app.set_status("В базе нет активных адресов для опроса")
            return

        self._running = True
        self._cancel = self._app.begin_task(
            f"Обновление базы: 0 из {len(targets)}"
        )
        self._update_button.configure(
            text="Остановить",
            fg_color=theme.DANGER,
            hover_color=theme.BORDER,
        )
        self._app.log_line(f"Обновление базы: адресов {len(targets)}")
        self._app.run_coroutine(self._poll_targets(targets), self._on_poll_done)

    def _request_stop(self) -> None:
        """Попросить опрос остановиться после текущей порции адресов."""
        if self._cancel is not None:
            self._cancel.set()
        self._update_button.configure(text="Остановка…", state="disabled")
        self._app.set_status(
            "Обновление базы: остановка после текущей порции…"
        )

    async def _poll_targets(
        self, targets: list[PrinterTarget]
    ) -> tuple[int, int, str | None]:
        """Опросить известные адреса порциями и сохранить результаты."""
        processed = 0
        updated = 0
        error: str | None = None
        total = len(targets)
        for start in range(0, total, _SCAN_CHUNK_SIZE):
            if self._cancel is not None and self._cancel.is_set():
                break
            chunk = targets[start:start + _SCAN_CHUNK_SIZE]
            results = await check_targets_batch(
                chunk,
                concurrency=_SCAN_CONCURRENCY,
                include_events=True,
                check_db_delta=True,
            )
            summary, db_error = await asyncio.to_thread(
                _persist_results, results
            )
            processed += len(results)
            if summary is not None:
                updated += summary.devices_updated
            if db_error is not None:
                error = db_error
            lines = [
                f"{result.target.ip}: {result.status}" for result in results
            ]
            self.after(
                0,
                lambda items=lines, done=processed: self._apply_progress(
                    items, done, total
                ),
            )
        return processed, updated, error

    def _apply_progress(
        self, lines: list[str], done: int, total: int
    ) -> None:
        """Добавить строки журнала и обновить строку состояния задачи."""
        for line in lines:
            self._app.log_line(line)
        self._app.set_status(f"Обновление базы: {done} из {total}")
        self._app.set_progress(done / max(total, 1))

    def _on_poll_done(self, outcome: tuple[int, int, str | None]) -> None:
        """Завершить опрос: вернуть кнопку, обновить таблицу и статус."""
        processed, updated, error = outcome
        cancelled = self._cancel is not None and self._cancel.is_set()
        self._running = False
        self._cancel = None
        self._update_button.configure(
            text="Обновить базу",
            state="normal",
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
        )

        if error is not None:
            self._app.end_task(f"Обновление базы: ошибка — {error}")
        elif cancelled:
            self._app.end_task(
                f"Обновление остановлено · опрошено {processed}"
            )
        else:
            self._app.end_task(
                f"База обновлена · опрошено {processed} · записей {updated}"
            )

        self.refresh()
        self._app.database_changed(origin=self)

    def _export_excel(self) -> None:
        """Выгрузить текущую выборку реестра в XLSX и показать результат."""
        devices = self._visible_devices()
        if not devices:
            self._app.set_status("Нет данных для экспорта")
            return

        path = Path(load_user_settings().reports_dir) / (
            f"registry_{datetime.now():%Y-%m-%d_%H-%M}.xlsx"
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Реестр принтеров"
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

            for row_index, device in enumerate(devices, start=2):
                for column_index, value in enumerate(
                    self._excel_values(device), start=1
                ):
                    cell = sheet.cell(
                        row=row_index, column=column_index, value=value
                    )
                    cell.alignment = Alignment(
                        vertical="center",
                        wrap_text=column_index in (4, 12),
                    )
            sheet.auto_filter.ref = sheet.dimensions
            workbook.save(path)
        except OSError as exc:
            self._app.set_status(f"Экспорт: {exc}")
            return

        self._app.set_status(f"Экспортировано: {path}")
        ExportSuccessDialog(self, path)

    def _excel_values(self, device: dict[str, Any]) -> tuple[Any, ...]:
        """Собрать значения строки выгрузки Excel для аппарата."""
        stats = self._stats.get(str(device.get("device_key"))) or {}
        fuser = stats.get("fuser_remaining_pct")
        fuser_text = (
            f"{float(fuser):.1f}".replace(".", ",")
            if isinstance(fuser, (int, float)) and not isinstance(fuser, bool)
            else NO_VALUE
        )
        code = str(device.get("last_office_code") or "")
        pages = device.get("last_page_count")
        pages_text: Any = (
            pages
            if isinstance(pages, int) and not isinstance(pages, bool)
            else NO_VALUE
        )
        return (
            theme.status_colors(self._display_status(device))["label"],
            _text(code),
            _text(self._cities.get(code.upper())),
            _text(device.get("model")),
            _text(device.get("last_ip")),
            _text(device.get("serial_number")),
            pages_text,
            _format_delta(device.get("page_delta")),
            _format_density(stats.get("errors_per_1k")),
            fuser_text,
            _format_timestamp(device.get("last_online_at")),
            str(device.get("notes") or "").strip() or NO_VALUE,
        )
