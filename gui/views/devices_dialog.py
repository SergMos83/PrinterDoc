# gui/views/devices_dialog.py
"""Окно «База принтеров»: таблица известных устройств из SQLite.

Модуль содержит `DeviceDatabaseDialog` — немодальное окно `CTkToplevel` с
таблицей `ttk.Treeview` из `storage.db.list_devices()`: статус, количество
пропущенных сканирований, время последнего успешного опроса, офис, IP,
модель, поддержка модели парсером, серийный номер, MAC-адрес, пробег,
Δ пробега, новые ошибки, уровень тонера и комментарий инженера.

Список фильтруется живым поиском по офису, IP, модели, S/N и комментарию,
флажком «Только неподдерживаемые» (модели, которым требуется доработка
парсера) и флажком «Показать архив» (аппараты, пропустившие 10 и более
сканирований), а также сортируется кликом по любому заголовку (числовые
колонки — численно). Окно служит точкой быстрого перехода: двойной щелчок
по строке или кнопка «Открыть в диагностике» передаёт ключ устройства в
главное окно, а «Веб-морда (EWS)» открывает веб-интерфейс аппарата в
браузере. Кнопка «Комментарий» открывает компактное окно правки `notes`,
«Обновить» перечитывает базу, «Удалить выбранное» после подтверждения
`messagebox.askyesno` удаляет устройство и всю его историю, а главное окно
получает адрес удалённого аппарата (`on_delete_device`), чтобы убрать его
из текущей таблицы парка.
"""

import ipaddress
import sqlite3
import webbrowser
from collections.abc import Callable
from tkinter import BooleanVar, StringVar, messagebox, ttk
from typing import Any

import customtkinter as ctk

from config.user_settings import load_user_settings
from gui import theme
from gui.views.fleet_panel import NO_VALUE
from gui.views.kpi_cards import format_count
from storage.db import delete_device, list_devices, update_device_notes

# Значения колонки «Поддержка»: полная поддержка и требуемая доработка.
_SUPPORT_OK: str = "ОК"
_SUPPORT_TODO: str = "Доработать"

# Заголовки и ширины колонок таблицы базы принтеров.
_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("status", "Статус", 90),
    ("missed", "Пропуски", 85),
    ("online", "Последний онлайн", 150),
    ("office", "Офис", 80),
    ("ip", "IP", 125),
    ("model", "Модель", 200),
    ("support", "Поддержка", 110),
    ("serial", "S/N", 140),
    ("mac", "MAC", 140),
    ("pages", "Пробег", 100),
    ("delta", "Δ Пробег", 100),
    ("new_events", "Новые ошибки", 115),
    ("toner", "Тонер (%)", 90),
    ("notes", "Комментарий", 220),
)

# Колонки с числовой сортировкой: ключ колонки → поле устройства.
_NUMERIC_FIELDS: dict[str, str] = {
    "missed": "missed_scans",
    "pages": "last_page_count",
    "delta": "page_delta",
    "new_events": "last_new_events",
    "support": "is_supported",
    "toner": "last_toner_black",
}

# Колонки с текстовой сортировкой: ключ колонки → поле устройства.
_TEXT_FIELDS: dict[str, str] = {
    "status": "last_status",
    "online": "last_online_at",
    "office": "last_office_code",
    "model": "model",
    "serial": "serial_number",
    "mac": "mac_address",
    "notes": "notes",
}

# Поля устройства, по которым работает живой поиск в окне базы.
_SEARCH_FIELDS: tuple[str, ...] = (
    "last_office_code",
    "last_ip",
    "model",
    "serial_number",
    "notes",
)

# Статусы, для которых настроен цвет строки таблицы.
_STATUSES: tuple[str, ...] = ("ONLINE", "OFFLINE")


def _text(value: Any) -> str:
    """Вернуть строку значения или прочерк для пустых данных."""
    if value is None:
        return NO_VALUE
    text = str(value).strip()
    return text or NO_VALUE


def _format_timestamp(value: Any) -> str:
    """Показать отметку ISO-8601 без секунд: «2026-12-04 10:00»."""
    text = _text(value)
    if text == NO_VALUE:
        return NO_VALUE
    return text.replace("T", " ")[:16]


def _format_toner(value: Any) -> str:
    """Показать уровень тонера в процентах или прочерк."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{int(value)}%"


def _format_delta(value: Any) -> str:
    """Показать Δ пробега со знаком «+» либо прочерк без истории.

    Дельта вычисляется в `storage.db.list_devices` как разница двух
    последних снимков. Отрицательное значение (счётчик страниц сброшен)
    выводится со знаком «−» без лишнего плюса.
    """
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    delta = int(value)
    if delta < 0:
        return f"{delta:,}".replace(",", " ")
    return f"+{delta:,}".replace(",", " ")


def _format_new_events(value: Any) -> str:
    """Показать количество новых ошибок последнего опроса: «+N» или «0»."""
    if value is None or isinstance(value, bool):
        return "0"
    if not isinstance(value, (int, float)):
        return "0"
    count = int(value)
    return f"+{count}" if count > 0 else "0"


def _format_support(value: Any) -> str:
    """Показать поддержку модели парсером: «ОК» либо «Доработать».

    Значение `is_supported` хранится в базе как `0`/`1`; отсутствие
    значения (старая запись до миграции) считается полной поддержкой.
    """
    if value is None or isinstance(value, bool):
        return _SUPPORT_OK
    if not isinstance(value, (int, float)):
        return _SUPPORT_OK
    return _SUPPORT_OK if int(value) else _SUPPORT_TODO


class DeviceDatabaseDialog(ctk.CTkToplevel):
    """Немодальное окно базы принтеров: поиск, сортировка и переходы."""

    def __init__(
        self,
        master: ctk.CTk,
        on_open_device: Callable[[str], None] | None = None,
        on_delete_device: Callable[[str], None] | None = None,
    ) -> None:
        """Создать окно, поиск, таблицу устройств и кнопки управления.

        `on_open_device` вызывается при двойном щелчке и кнопке «Открыть в
        диагностике»; `on_delete_device` получает IP-адрес удалённого
        аппарата, чтобы главное окно убрало его строку из таблицы парка.
        """
        super().__init__(master)
        self.title("База принтеров")
        self.geometry("1580x640")
        self.minsize(1180, 460)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._on_open_device = on_open_device
        self._on_delete_device = on_delete_device
        self._devices: list[dict[str, Any]] = []
        self._sort_column: str | None = None
        self._sort_ascending: bool = True

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            header,
            text="База принтеров",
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
            text=str(load_user_settings().db_path),
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status.pack(fill="x", padx=18)

        self._build_search()

        table_frame = ctk.CTkFrame(
            self, fg_color=theme.SURFACE, corner_radius=10
        )
        table_frame.pack(fill="both", expand=True, padx=16, pady=(8, 8))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self._tree = ttk.Treeview(
            table_frame,
            columns=tuple(key for key, _title, _width in _COLUMNS),
            show="headings",
            selectmode="extended",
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
                minwidth=60,
                anchor="w",
                stretch=key == "model",
            )
        for status in _STATUSES:
            self._tree.tag_configure(
                status, foreground=theme.status_colors(status)["text"]
            )
        self._tree.tag_configure("even", background=theme.ROW_ALTERNATE)
        self._tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        self._tree.bind("<Double-1>", self._on_double_click)
        self._tree.bind("<Return>", lambda _event: self._open_selected())

        scrollbar = ctk.CTkScrollbar(table_frame, command=self._tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=8)
        self._tree.configure(yscrollcommand=scrollbar.set)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Удалить выбранное",
            width=180,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._delete_selected,
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Комментарий",
            width=140,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._edit_notes,
        ).pack(side="right", padx=(0, 8))
        ctk.CTkButton(
            footer,
            text="Веб-морда (EWS)",
            width=160,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_ews,
        ).pack(side="right", padx=(0, 8))
        ctk.CTkButton(
            footer,
            text="Открыть в диагностике",
            width=200,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._open_selected,
        ).pack(side="right", padx=(0, 8))
        self._footer_status = ctk.CTkLabel(
            footer,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._footer_status.pack(side="left")

        self.refresh()

    def _build_search(self) -> None:
        """Создать поле живого поиска и флажок фильтра неподдерживаемых."""
        search = ctk.CTkFrame(self, fg_color="transparent")
        search.pack(fill="x", padx=16, pady=(6, 0))
        ctk.CTkLabel(
            search,
            text="Поиск:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left")
        self._search_var = StringVar(master=self)
        self._search_var.trace_add("write", self._on_search_changed)
        self._search_entry = ctk.CTkEntry(
            search,
            textvariable=self._search_var,
            placeholder_text="офис, IP, модель, S/N",
            height=30,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        )
        self._search_entry.pack(
            side="left", fill="x", expand=True, padx=(8, 0)
        )

        self._only_unsupported = BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            search,
            text="Только неподдерживаемые",
            variable=self._only_unsupported,
            command=self._render_table,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(12, 0))

        self._show_archived = BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            search,
            text="Показать архив",
            variable=self._show_archived,
            command=self._on_archive_toggle,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(12, 0))

    def _on_archive_toggle(self) -> None:
        """Перечитать базу с архивными устройствами или без них."""
        self.refresh()

    def refresh(self) -> None:
        """Перечитать таблицу `devices` и перерисовать список устройств.

        Флажок «Показать архив» включает в выборку аппараты с
        `is_archived = 1` (10 и более пропущенных сканирований подряд).
        """
        try:
            devices = list_devices(
                include_archived=self._show_archived.get()
            )
        except (OSError, sqlite3.Error) as exc:
            self._set_status(f"База принтеров: {exc}", error=True)
            return

        self._devices = devices
        self._render_table()
        db_path = load_user_settings().db_path
        suffix = " (с архивом)" if self._show_archived.get() else ""
        self._set_status(
            f"{db_path} · устройств в базе: {len(devices)}{suffix}"
        )

    def _render_table(self) -> None:
        """Перерисовать таблицу с учётом поиска, сортировки и выделения."""
        selected = set(self._tree.selection())
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        devices = self._visible_devices()
        for index, device in enumerate(devices):
            status = str(device.get("last_status") or NO_VALUE)
            tags: tuple[str, ...] = (status,)
            if index % 2 == 1:
                tags = (*tags, "even")
            self._tree.insert(
                "",
                "end",
                iid=str(device.get("device_key")),
                values=self._row_values(device),
                tags=tags,
            )

        restored = [key for key in selected if self._tree.exists(key)]
        if restored:
            self._tree.selection_set(restored)

        total = len(self._devices)
        shown = len(devices)
        if shown == total:
            self._set_footer(f"Устройств: {total}")
        else:
            self._set_footer(f"Показано {shown} из {total}")
        self._refresh_headings()

    @staticmethod
    def _row_values(device: dict[str, Any]) -> tuple[str, ...]:
        """Собрать значения четырнадцати колонок строки таблицы устройств."""
        notes = _text(device.get("notes")).replace("\n", " ").replace(
            "\r", " "
        )
        return (
            str(device.get("last_status") or NO_VALUE),
            format_count(device.get("missed_scans")),
            _format_timestamp(device.get("last_online_at")),
            _text(device.get("last_office_code")),
            _text(device.get("last_ip")),
            _text(device.get("model")),
            _format_support(device.get("is_supported")),
            _text(device.get("serial_number")),
            _text(device.get("mac_address")),
            format_count(device.get("last_page_count")),
            _format_delta(device.get("page_delta")),
            _format_new_events(device.get("last_new_events")),
            _format_toner(device.get("last_toner_black")),
            notes,
        )

    def _visible_devices(self) -> list[dict[str, Any]]:
        """Вернуть устройства после поиска и фильтра в порядке сортировки."""
        query = self._search_var.get().strip().lower()
        devices = [
            device
            for device in self._devices
            if self._matches_search(device, query)
            and self._matches_support(device)
        ]
        column = self._sort_column
        if column is not None:
            devices.sort(
                key=lambda device: self._sort_value(device, column),
                reverse=not self._sort_ascending,
            )
        return devices

    def _matches_support(self, device: dict[str, Any]) -> bool:
        """Проверить фильтр «Только неподдерживаемые» для строки таблицы."""
        if not self._only_unsupported.get():
            return True
        value = device.get("is_supported")
        if value is None or isinstance(value, bool):
            return False
        if not isinstance(value, (int, float)):
            return False
        return int(value) == 0

    @staticmethod
    def _matches_search(device: dict[str, Any], query: str) -> bool:
        """Проверить, содержит ли офис, IP, модель или S/N строку поиска."""
        if not query:
            return True
        haystack = " ".join(
            str(device.get(field) or "") for field in _SEARCH_FIELDS
        ).lower()
        return query in haystack

    @staticmethod
    def _sort_value(device: dict[str, Any], column: str) -> tuple[int, Any]:
        """Собрать ключ сортировки строки: число, IPv4-адрес или текст.

        Пустые значения получают признак `1` и при сортировке по возрастанию
        оказываются в конце списка, заполненные — признак `0`.
        """
        if column in _NUMERIC_FIELDS:
            value = device.get(_NUMERIC_FIELDS[column])
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (1, 0.0)
            return (0, float(value))
        if column == "ip":
            text = str(device.get("last_ip") or "").strip()
            try:
                return (0, int(ipaddress.IPv4Address(text)))
            except ValueError:
                return (1, 0)
        field = _TEXT_FIELDS.get(column)
        if field is None:
            return (1, "")
        text = str(device.get(field) or "").strip().lower()
        return (0, text) if text else (1, "")

    def _on_search_changed(self, *_args: Any) -> None:
        """Перерисовать таблицу при изменении строки живого поиска."""
        self._render_table()

    def _on_heading_click(self, column: str) -> None:
        """Отсортировать строки по колонке, переключая направление кликом."""
        if self._sort_column == column:
            self._sort_ascending = not self._sort_ascending
        else:
            self._sort_column = column
            self._sort_ascending = True
        self._render_table()

    def _refresh_headings(self) -> None:
        """Показать в заголовке стрелку текущего направления сортировки."""
        for key, title, _width in _COLUMNS:
            if key == self._sort_column:
                arrow = "▲" if self._sort_ascending else "▼"
                text = f"{title} {arrow}"
            else:
                text = title
            self._tree.heading(key, text=text)

    def _on_double_click(self, event: Any) -> None:
        """Открыть устройство, по строке которого выполнен двойной щелчок."""
        row = self._tree.identify_row(event.y)
        if not row:
            return
        self._tree.selection_set(row)
        self._open_device(row)

    def _open_selected(self) -> None:
        """Открыть выбранное устройство в главном окне диагностики."""
        selection = self._tree.selection()
        if not selection:
            self._set_footer("Выберите устройство в таблице", error=True)
            return
        self._open_device(selection[0])

    def _open_device(self, device_key: str) -> None:
        """Передать ключ устройства в главное окно и свернуть окно базы."""
        if self._on_open_device is None:
            self._set_footer("Переход в диагностику недоступен", error=True)
            return
        self._on_open_device(device_key)
        self.lower()

    def _selected_device(self) -> dict[str, Any] | None:
        """Вернуть словарь устройства, выбранного в таблице."""
        selection = self._tree.selection()
        if not selection:
            return None
        key = selection[0]
        return next(
            (
                device
                for device in self._devices
                if str(device.get("device_key")) == key
            ),
            None,
        )

    def _open_ews(self) -> None:
        """Открыть веб-интерфейс (EWS) выбранного устройства в браузере."""
        device = self._selected_device()
        if device is None:
            self._set_footer("Выберите устройство в таблице", error=True)
            return
        ip = str(device.get("last_ip") or "").strip()
        if not ip:
            self._set_footer(
                "У устройства нет сохранённого IP-адреса", error=True
            )
            return
        webbrowser.open(f"http://{ip}")

    def _delete_selected(self) -> None:
        """Удалить выбранные устройства после подтверждения пользователя."""
        keys = [key for key in self._tree.selection() if key]
        if not keys:
            self._set_footer("Выберите устройство в таблице", error=True)
            return

        if len(keys) == 1:
            question = (
                f"Удалить устройство {keys[0]} и всю его историю?"
            )
        else:
            question = (
                "Удалить выбранные устройства "
                f"({len(keys)}) и всю их историю?"
            )
        if not messagebox.askyesno("База принтеров", question, parent=self):
            return

        deleted = 0
        errors: list[str] = []
        deleted_ips: list[str] = []
        for key in keys:
            try:
                if delete_device(key):
                    deleted += 1
                    ip = self._device_ip(key)
                    if ip:
                        deleted_ips.append(ip)
            except (OSError, sqlite3.Error) as exc:
                errors.append(f"{key}: {exc}")

        self.refresh()

        # Синхронизация с главным окном: удалённые тестовые/не-принтерные
        # устройства убираются и из текущей таблицы парка.
        if self._on_delete_device is not None:
            for ip in deleted_ips:
                self._on_delete_device(ip)

        if errors:
            self._set_footer(
                f"Удалено: {deleted}; ошибки: {'; '.join(errors)}",
                error=True,
            )
            return
        self._set_footer(f"Удалено устройств: {deleted}")

    def _device_ip(self, device_key: str) -> str:
        """Вернуть последний известный IP-адрес устройства по его ключу."""
        device = next(
            (
                item
                for item in self._devices
                if str(item.get("device_key")) == device_key
            ),
            None,
        )
        if device is None:
            return ""
        return str(device.get("last_ip") or "").strip()

    def _edit_notes(self) -> None:
        """Открыть компактное окно правки комментария выбранного аппарата."""
        device = self._selected_device()
        if device is None:
            self._set_footer("Выберите устройство в таблице", error=True)
            return

        device_key = str(device.get("device_key") or "").strip()
        if not device_key:
            self._set_footer("У устройства нет ключа в базе", error=True)
            return

        label = " · ".join(
            part
            for part in (
                str(device.get("model") or "").strip(),
                str(device.get("last_ip") or "").strip(),
            )
            if part
        ) or device_key
        _NotesDialog(
            self,
            device_key,
            label,
            str(device.get("notes") or ""),
            self._save_notes,
        )

    def _save_notes(self, device_key: str, notes: str) -> None:
        """Сохранить комментарий устройства в базе и обновить таблицу."""
        try:
            update_device_notes(device_key, notes)
        except (OSError, sqlite3.Error) as exc:
            self._set_footer(f"Комментарий не сохранён: {exc}", error=True)
            return
        self.refresh()
        self._set_footer("Комментарий сохранён")

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать путь к базе и количество устройств под заголовком."""
        color = (
            theme.STATUS_COLORS["OFFLINE"]["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._status.configure(text=text, text_color=color)

    def _set_footer(self, text: str, error: bool = False) -> None:
        """Показать результат удаления или сохранения комментария."""
        color = (
            theme.STATUS_COLORS["OFFLINE"]["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._footer_status.configure(text=text, text_color=color)


class _NotesDialog(ctk.CTkToplevel):
    """Компактное модальное окно правки комментария к устройству."""

    def __init__(
        self,
        master: ctk.CTkToplevel,
        device_key: str,
        device_label: str,
        notes: str,
        on_saved: Callable[[str, str], None],
    ) -> None:
        """Создать окно с многострочным полем комментария и кнопками.

        `device_label` — подпись аппарата (модель и IP) в заголовке окна,
        `notes` — текущий комментарий из базы. После нажатия «Сохранить»
        вызывается `on_saved(device_key, notes)`, и окно закрывается.
        """
        super().__init__(master)
        self._device_key = device_key
        self._on_saved = on_saved
        self.title("Комментарий к устройству")
        self.geometry("480x280")
        self.resizable(False, False)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        ctk.CTkLabel(
            self,
            text=device_label,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(fill="x", padx=16, pady=(14, 2))
        ctk.CTkLabel(
            self,
            text="Комментарий виден в окне базы, поиске и сводке Excel",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).pack(fill="x", padx=16, pady=(0, 6))

        self._textbox = ctk.CTkTextbox(
            self,
            height=120,
            fg_color=theme.SURFACE,
            border_color=theme.BORDER,
            border_width=1,
            wrap="word",
        )
        self._textbox.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        self._textbox.insert("1.0", notes)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Отмена",
            width=110,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self.destroy,
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Сохранить",
            width=130,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._save,
        ).pack(side="right", padx=(0, 8))

        self.after(50, self._make_modal)

    def _make_modal(self) -> None:
        """Захватить фокус окна (модальный режим) и подставить курсор."""
        self.grab_set()
        self.lift()
        self.focus_force()
        self._textbox.focus_set()

    def _save(self) -> None:
        """Передать введённый комментарий подписчику и закрыть окно."""
        text = self._textbox.get("1.0", "end").strip()
        self._on_saved(self._device_key, text)
        self.destroy()

