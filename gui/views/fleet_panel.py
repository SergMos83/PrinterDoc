# gui/views/fleet_panel.py
"""Зона C интерфейса: таблица парка принтеров с фильтром и сортировкой.

Модуль содержит `FleetPanel` — фрейм с сегментированным фильтром («Все»,
«Online», «Offline / Нет пути», «Внимание»), компактной кнопкой «Очистить»,
таблицей `ttk.Treeview` и сортировкой по IPv4. Пустые OFFLINE-порты, по
которым никогда не сохранялся снимок, при отображении скрываются, если IP
не введён вручную и отсутствует в истории. Дополнительно модуль предоставляет
функции извлечения полей принтера, которые использует инспектор.
"""

import ipaddress
from collections.abc import Callable
from tkinter import ttk
from typing import Any

import customtkinter as ctk

from config.error_codes import resolve_error_code
from connectors.registry import PrinterScanResult
from gui import theme

# Прочерк для пустых значений в интерфейсе.
NO_VALUE: str = "—"

# Заголовки и ширины колонок таблицы парка принтеров.
_TABLE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("status", "Статус", 90),
    ("office", "Офис", 70),
    ("ip", "IP-адрес", 130),
    ("model", "Модель", 210),
    ("toner", "Тонер", 70),
    ("delta", "Ошибки (Дельта)", 230),
)

# Категории фильтра таблицы парка принтеров.
_FILTER_ALL: str = "Все"
_FILTER_ONLINE: str = "Online"
_FILTER_OFFLINE: str = "Offline / Нет пути"
_FILTER_WARNING: str = "Внимание"

# Статусы, при которых принтер показывается как доступный.
_ONLINE_STATUSES: tuple[str, ...] = ("ONLINE", "WARNING")

# Статусы, которые попадают в категорию «Offline / Нет пути».
_OFFLINE_STATUSES: tuple[str, ...] = ("OFFLINE", "NO_ROUTE")


def toner_black(result: PrinterScanResult) -> int | None:
    """Достать уровень чёрного тонера (в процентах) из снимка состояния."""
    snapshot = result.data or {}
    toner = snapshot.get("toner") or {}
    if not isinstance(toner, dict):
        return None

    for consumable_id, info in toner.items():
        key = str(consumable_id).strip().lower()
        if key not in ("black", "k", "blk"):
            continue
        level = info.get("level") if isinstance(info, dict) else info
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            continue
        return int(level)
    return None


def active_jam_code(result: PrinterScanResult) -> str | None:
    """Вернуть код первого активного замятия из журнала событий."""
    for event in result.events:
        code = str(event.get("code") or "").strip()
        if code.startswith("13."):
            return code
    return None


def model_text(result: PrinterScanResult) -> str:
    """Вернуть название модели принтера или прочерк."""
    snapshot = result.data or {}
    model = str(snapshot.get("model") or "").strip()
    return model or NO_VALUE


class FleetPanel(ctk.CTkFrame):
    """Таблица парка принтеров: фильтр, счётчики, сортировка и выбор строки."""

    def __init__(
        self,
        master: Any,
        office_code: Callable[[PrinterScanResult], str],
        on_select: Callable[[PrinterScanResult | None], None],
        on_clear: Callable[[], None],
    ) -> None:
        """Создать панель, таблицу и начальное состояние фильтра."""
        super().__init__(master, fg_color=theme.SURFACE, corner_radius=12)

        self._office_code_for = office_code
        self._notify_select = on_select
        self._notify_clear = on_clear

        self._results: dict[str, PrinterScanResult] = {}
        self._manual_ips: set[str] = set()
        self._known_ips: set[str] = set()
        self._filter: str = _FILTER_ALL
        self._sort_ascending: bool = True
        self._selected_ip: str | None = None
        self._filter_labels: dict[str, str] = {}

        self._build()
        self._refresh_filter_buttons()

    def set_known_ips(self, known_ips: set[str]) -> None:
        """Задать IP-адреса, по которым в истории уже есть снимки."""
        self._known_ips = set(known_ips)

    def set_manual_ips(self, manual_ips: set[str]) -> None:
        """Задать IP-адреса, введённые вручную в панели управления."""
        self._manual_ips = set(manual_ips)

    def add_results(self, results: list[PrinterScanResult]) -> None:
        """Добавить порцию результатов опроса и перерисовать таблицу."""
        for result in results:
            if self._is_hidden_offline(result):
                continue
            self._results[result.target.ip] = result
        self._render_table()

    def clear(self) -> None:
        """Удалить все результаты опроса и вернуть фильтр «Все»."""
        self._results.clear()
        self._filter = _FILTER_ALL
        self._selected_ip = None
        self._render_table()

    def remove_result(self, ip: str) -> bool:
        """Удалить результат опроса по IP-адресу из таблицы парка.

        Используется синхронизацией с окном «База принтеров»: удалённое из
        базы тестовое или не-принтерное устройство исчезает и из текущей
        таблицы главного окна. Если строка была выбрана, выбор сбрасывается
        и подписчик получает `None`. Возвращает `True`, если результат был
        удалён.
        """
        address = str(ip or "").strip()
        if not address or address not in self._results:
            return False

        del self._results[address]
        was_selected = self._selected_ip == address
        if was_selected:
            self._selected_ip = None
        self._render_table()
        if was_selected:
            self._notify_select(None)
        return True

    def results(self) -> dict[str, PrinterScanResult]:
        """Вернуть отображаемые результаты опроса по IP-адресам."""
        return dict(self._results)

    def online_results(self) -> list[PrinterScanResult]:
        """Вернуть результаты принтеров, доступных по сети."""
        return [
            result
            for result in self._results.values()
            if result.status == "ONLINE"
        ]

    def selected_result(self) -> PrinterScanResult | None:
        """Вернуть результат принтера, выбранного в таблице."""
        if self._selected_ip is None:
            return None
        return self._results.get(self._selected_ip)

    def select(self, ip: str) -> None:
        """Выделить строку принтера и уведомить подписчика о выборе."""
        if not self._tree.exists(ip):
            return
        self._selected_ip = ip
        self._tree.selection_set(ip)
        self._tree.focus(ip)
        self._notify_select(self._results.get(ip))

    @staticmethod
    def printer_label(result: PrinterScanResult) -> str:
        """Собрать подпись принтера «Модель (IP)» для списков печати."""
        return f"{model_text(result)} ({result.target.ip})"

    def _build(self) -> None:
        """Создать заголовок, кнопку очистки, фильтр и таблицу парка."""
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header, text="Парк принтеров", anchor="w",
            font=("Segoe UI", 15, "bold"), text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            header, text="Очистить", width=90, height=28,
            fg_color=theme.SURFACE, hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._on_clear_clicked,
        ).grid(row=0, column=1, sticky="e")

        self._filter_switch = ctk.CTkSegmentedButton(
            self, values=[], command=self._on_filter_change,
            font=("Segoe UI", 11), selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._filter_switch.grid(
            row=1, column=0, sticky="ew", padx=14, pady=(0, 8)
        )

        table_frame = ctk.CTkFrame(self, fg_color="transparent")
        table_frame.grid(
            row=2, column=0, sticky="nsew", padx=(10, 6), pady=(0, 12)
        )
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self._tree = ttk.Treeview(
            table_frame,
            columns=tuple(key for key, _label, _width in _TABLE_COLUMNS),
            show="headings", selectmode="browse",
        )
        for key, label, width in _TABLE_COLUMNS:
            self._tree.heading(
                key, text=label, anchor="w",
                command=lambda column=key: self._on_heading_click(column),
            )
            self._tree.column(
                key, width=width, minwidth=60, anchor="w",
                stretch=key == "model",
            )
        for status in ("ONLINE", "WARNING", "OFFLINE", "NO_ROUTE"):
            self._tree.tag_configure(
                status, foreground=theme.status_colors(status)["text"]
            )
        self._tree.tag_configure("even", background=theme.ROW_ALTERNATE)
        self._tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ctk.CTkScrollbar(table_frame, command=self._tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.bind("<<TreeviewSelect>>", self._on_tree_select)

    def _is_hidden_offline(self, result: PrinterScanResult) -> bool:
        """Проверить, нужно ли скрыть пустой OFFLINE-порт без истории."""
        if result.status != "OFFLINE":
            return False
        ip = result.target.ip
        return ip not in self._manual_ips and ip not in self._known_ips

    def _on_clear_clicked(self) -> None:
        """Очистить таблицу по кнопке «Очистить» и уведомить приложение."""
        self.clear()
        self._notify_clear()

    def _on_filter_change(self, label: str) -> None:
        """Переключить категорию фильтра и перерисовать таблицу."""
        self._filter = self._filter_labels.get(label, _FILTER_ALL)
        self._render_table(refresh_filters=False)

    def _on_heading_click(self, column: str) -> None:
        """Переключить сортировку таблицы по IP при клике на заголовок."""
        if column != "ip":
            return
        self._sort_ascending = not self._sort_ascending
        self._render_table()

    def _on_tree_select(self, _event: Any) -> None:
        """Уведомить приложение о выборе строки в таблице."""
        selection = self._tree.selection()
        if not selection:
            return
        ip = selection[0]
        if ip == self._selected_ip:
            return
        self._selected_ip = ip
        self._notify_select(self._results.get(ip))

    def _render_table(self, refresh_filters: bool = True) -> None:
        """
        Перерисовать таблицу с учётом фильтра, сортировки и выбора.

        Параметр `refresh_filters` выключается при переключении самого
        фильтра: пересборка сегментированной кнопки внутри её обработчика
        нажатия недопустима (кнопка уничтожается в момент клика).
        """
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        for index, result in enumerate(self._visible_results()):
            tags = (self._display_status(result),)
            if index % 2 == 1:
                tags = (*tags, "even")
            self._tree.insert(
                "", "end", iid=result.target.ip,
                values=self._row_values(result), tags=tags,
            )

        if self._selected_ip is None or not self._tree.exists(self._selected_ip):
            self._selected_ip = None
        else:
            self._tree.selection_set(self._selected_ip)

        if refresh_filters:
            self._refresh_filter_buttons()

    def _visible_results(self) -> list[PrinterScanResult]:
        """Вернуть результаты, прошедшие фильтр, в порядке сортировки по IP."""
        visible: list[PrinterScanResult] = []
        for result in self._results.values():
            display = self._display_status(result)
            if self._filter == _FILTER_ONLINE and display not in _ONLINE_STATUSES:
                continue
            if self._filter == _FILTER_OFFLINE and display not in _OFFLINE_STATUSES:
                continue
            if self._filter == _FILTER_WARNING and display != "WARNING":
                continue
            visible.append(result)

        visible.sort(
            key=lambda item: ipaddress.IPv4Address(item.target.ip),
            reverse=not self._sort_ascending,
        )
        return visible

    def _filter_counts(self) -> dict[str, int]:
        """Посчитать количество принтеров в каждой категории фильтра."""
        counts: dict[str, int] = {
            _FILTER_ALL: 0,
            _FILTER_ONLINE: 0,
            _FILTER_OFFLINE: 0,
            _FILTER_WARNING: 0,
        }
        for result in self._results.values():
            counts[_FILTER_ALL] += 1
            display = self._display_status(result)
            if display in _ONLINE_STATUSES:
                counts[_FILTER_ONLINE] += 1
            if display in _OFFLINE_STATUSES:
                counts[_FILTER_OFFLINE] += 1
            if display == "WARNING":
                counts[_FILTER_WARNING] += 1
        return counts

    def _refresh_filter_buttons(self) -> None:
        """Обновить подписи и счётчики сегментированного фильтра."""
        counts = self._filter_counts()
        labels: dict[str, str] = {}
        for name in (
            _FILTER_ALL,
            _FILTER_ONLINE,
            _FILTER_OFFLINE,
            _FILTER_WARNING,
        ):
            labels[f"{name} ({counts[name]})"] = name

        self._filter_labels = labels
        self._filter_switch.configure(values=list(labels))
        current = next(
            (label for label, name in labels.items() if name == self._filter),
            None,
        )
        if current is not None:
            self._filter_switch.set(current)

    def _row_values(
        self, result: PrinterScanResult
    ) -> tuple[str, str, str, str, str, str]:
        """Собрать значения шести колонок строки таблицы парка принтеров."""
        return (
            self._display_status(result),
            self._office_code_for(result),
            result.target.ip,
            model_text(result),
            self._toner_text(result),
            self._delta_text(result),
        )

    def _display_status(self, result: PrinterScanResult) -> str:
        """Вернуть статус для таблицы, добавляя WARNING для замечаний."""
        if result.status != "ONLINE":
            return result.status
        has_jam = active_jam_code(result) is not None
        warning = theme.is_warning_state(
            result.status, toner_black(result), has_jam, result.new_errors
        )
        return "WARNING" if warning else "ONLINE"

    def _toner_text(self, result: PrinterScanResult) -> str:
        """Вернуть уровень чёрного тонера строкой вида «78%»."""
        level = toner_black(result)
        return f"{level}%" if level is not None else NO_VALUE

    def _delta_text(self, result: PrinterScanResult) -> str:
        """Сформировать колонку «Ошибки (Дельта)»: новые коды или замятие."""
        if result.new_errors:
            codes = result.new_errors[:2]
            details = "; ".join(
                f"{code} {resolve_error_code(code)}" for code in codes
            )
            tail = " …" if len(result.new_errors) > 2 else ""
            return f"+{len(result.new_errors)}: {details}{tail}"

        jam_code = active_jam_code(result)
        if jam_code is not None:
            return f"{jam_code} {resolve_error_code(jam_code)}"
        return NO_VALUE
