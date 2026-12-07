# gui/widgets.py
"""Переиспользуемые виджеты GUI PrintDoctor.

Модуль содержит мультивыбор офисов `OfficeMultiSelect` (живой поиск,
счётчик выбранных, переключение чекбоксов без сетевых запросов) и
модальный диалог печати `PrintDialog` (прямая печать по TCP 9100 либо
через системный принтер Windows).
"""

import queue
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from tkinter import BooleanVar, StringVar
from typing import Any

import customtkinter as ctk

from connectors.local_discovery import (
    get_windows_installed_printers,
    print_text_to_windows_printer,
)
from connectors.raw_print import send_raw_print
from connectors.registry import OfficeLocation
from gui import theme

# Названия режимов печати в диалоге.
_MODE_NETWORK: str = "Сетевая (RAW 9100)"
_MODE_WINDOWS: str = "Принтер Windows"

# Заглушки для пустых списков и состояния загрузки.
_NO_NETWORK_PRINTERS: str = "Нет ONLINE-принтеров"
_NO_WINDOWS_PRINTERS: str = "Принтеры Windows не найдены"
_LOADING_PRINTERS: str = "Загрузка списка..."

# Задержка отложенной проверки фокуса всплывающего окна, мс.
_FOCUS_CHECK_DELAY_MS: int = 120

# Период опроса очереди фоновых операций, мс.
_QUEUE_POLL_DELAY_MS: int = 120


class OfficeMultiSelect(ctk.CTkFrame):
    """Компактный мультивыбор офисов со счётчиком и живым поиском.

    Кнопка-триггер показывает «Офисы: выбрано (N)». По нажатию открывается
    всплывающее окно с поиском по коду и городу, кнопками «Выбрать все» /
    «Сбросить» и списком чекбоксов. Переключение чекбоксов меняет только
    состояние выбора и текст кнопки — сетевые запросы не выполняются.
    """

    def __init__(
        self,
        master: Any,
        offices: list[OfficeLocation],
        on_change: Callable[[list[str]], None] | None = None,
        width: int = 260,
        **kwargs: Any,
    ) -> None:
        """Создать кнопку-триггер мультивыбора и состояние выбора офисов."""
        super().__init__(master, fg_color="transparent", width=width, **kwargs)

        self._offices: list[OfficeLocation] = list(offices)
        self._on_change = on_change
        self._selected: set[str] = set()
        self._variables: dict[str, BooleanVar] = {}
        self._popup: ctk.CTkToplevel | None = None
        self._list_frame: ctk.CTkScrollableFrame | None = None
        self._width = width

        self._search_var = StringVar(master=self, value="")
        self._search_var.trace_add("write", self._on_search_changed)

        self._button = ctk.CTkButton(
            self,
            text=self._button_text(),
            width=width,
            height=32,
            anchor="w",
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._toggle_popup,
        )
        self._button.pack(fill="x")

    def get_selected_codes(self) -> list[str]:
        """Вернуть коды выбранных офисов в порядке строк реестра."""
        return [
            office.code
            for office in self._offices
            if office.code in self._selected
        ]

    def set_selected_codes(self, codes: list[str]) -> None:
        """
        Задать выбранные офисы по списку кодов.

        Неизвестные коды игнорируются, текст кнопки обновляется
        немедленно; открытое всплывающее окно перерисовывается.
        """
        available = {office.code for office in self._offices}
        self._selected = {code for code in codes if code in available}
        self._refresh_button()
        if self._popup is not None:
            self._render_office_list()

    def set_offices(self, offices: list[OfficeLocation]) -> None:
        """
        Заменить список офисов, сохранив пересечение с текущим выбором.

        Используется после перезагрузки CSV: коды, которых больше нет в
        реестре, исключаются из выбора, счётчик на кнопке обновляется.
        """
        self._offices = list(offices)
        available = {office.code for office in self._offices}
        self._selected &= available
        self._refresh_button()
        if self._popup is not None:
            self._render_office_list()

    def _button_text(self) -> str:
        """Сформировать текст кнопки-триггера со счётчиком выбранных."""
        return f"Офисы: выбрано ({len(self._selected)})"

    def _refresh_button(self) -> None:
        """Обновить текст кнопки-триггера по текущему выбору."""
        self._button.configure(text=self._button_text())

    def _toggle_popup(self) -> None:
        """Открыть или закрыть всплывающее окно выбора офисов."""
        if self._popup is not None:
            self._close_popup()
        else:
            self._open_popup()

    def _popup_geometry(self) -> str:
        """Рассчитать размер и положение окна под кнопкой-триггером."""
        self.update_idletasks()
        x = self._button.winfo_rootx()
        y = self._button.winfo_rooty() + self._button.winfo_height() + 4
        width = max(self._button.winfo_width(), 340)
        height = 380

        if y + height > self.winfo_screenheight():
            y = max(0, self.winfo_screenheight() - height - 40)
        if x + width > self.winfo_screenwidth():
            x = max(0, self.winfo_screenwidth() - width - 10)
        return f"{width}x{height}+{x}+{y}"

    def _open_popup(self) -> None:
        """Создать и показать всплывающее окно выбора офисов."""
        popup = ctk.CTkToplevel(self)
        popup.overrideredirect(True)
        popup.configure(fg_color=theme.SURFACE)
        popup.geometry(self._popup_geometry())
        popup.attributes("-topmost", True)
        popup.bind("<FocusOut>", self._on_popup_focus_out)
        popup.bind("<Escape>", lambda _event: self._close_popup())
        self._popup = popup

        search = ctk.CTkEntry(
            popup,
            textvariable=self._search_var,
            placeholder_text="Поиск по коду или городу",
            height=30,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        )
        search.pack(fill="x", padx=10, pady=(10, 6))

        actions = ctk.CTkFrame(popup, fg_color="transparent")
        actions.pack(fill="x", padx=10, pady=(0, 6))
        ctk.CTkButton(
            actions,
            text="Выбрать все",
            height=26,
            fg_color=theme.BORDER,
            hover_color=theme.ACCENT,
            command=self._select_all_visible,
        ).pack(side="left")
        ctk.CTkButton(
            actions,
            text="Сбросить",
            height=26,
            fg_color=theme.BORDER,
            hover_color=theme.ACCENT,
            command=self._clear_selection,
        ).pack(side="left", padx=(6, 0))

        self._list_frame = ctk.CTkScrollableFrame(
            popup,
            height=260,
            fg_color=theme.BACKGROUND,
            corner_radius=8,
        )
        self._list_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self._render_office_list()
        popup.focus_force()
        search.focus_set()

    def _close_popup(self) -> None:
        """Закрыть всплывающее окно выбора офисов, если оно открыто."""
        popup = self._popup
        self._popup = None
        self._list_frame = None
        self._variables = {}
        if popup is not None:
            popup.destroy()

    def _on_popup_focus_out(self, _event: Any) -> None:
        """Запланировать закрытие окна при потере фокуса."""
        self.after(_FOCUS_CHECK_DELAY_MS, self._close_if_unfocused)

    def _close_if_unfocused(self) -> None:
        """
        Закрыть окно выбора, если фокус ушёл за его пределы.

        Фокус на дочерних виджетах окна или на кнопке-триггере считается
        «своим»: в этом случае окно остаётся открытым.
        """
        if self._popup is None:
            return
        focused = self.focus_get()
        if focused is not None and (
            self._is_descendant(focused, self._popup)
            or self._is_descendant(focused, self._button)
        ):
            return
        self._close_popup()

    @staticmethod
    def _is_descendant(widget: Any, ancestor: Any) -> bool:
        """Проверить, входит ли виджет в дерево указанного контейнера."""
        widget_path = str(widget)
        ancestor_path = str(ancestor)
        return widget_path == ancestor_path or widget_path.startswith(
            f"{ancestor_path}."
        )

    def _on_search_changed(self, *_args: Any) -> None:
        """Перерисовать список офисов при изменении строки поиска."""
        if self._popup is not None:
            self._render_office_list()

    @staticmethod
    def _matches(office: OfficeLocation, query: str) -> bool:
        """Проверить, подходит ли офис под строку поиска (код или город)."""
        if not query:
            return True
        if query in office.code.lower():
            return True
        return bool(office.city) and query in str(office.city).lower()

    def _render_office_list(self) -> None:
        """Перерисовать список чекбоксов с учётом строки поиска."""
        frame = self._list_frame
        if frame is None:
            return

        for child in frame.winfo_children():
            child.destroy()
        self._variables = {}

        query = self._search_var.get().strip().lower()
        matched = [
            office for office in self._offices if self._matches(office, query)
        ]
        if not matched:
            ctk.CTkLabel(
                frame,
                text="Офисы не найдены",
                text_color=theme.TEXT_MUTED,
            ).pack(pady=10)
            return

        for office in matched:
            variable = BooleanVar(
                master=frame, value=office.code in self._selected
            )
            self._variables[office.code] = variable
            title = (
                f"{office.code} — {office.city}"
                if office.city
                else office.code
            )
            ctk.CTkCheckBox(
                frame,
                text=f"{title}  ·  {office.subnet}/24",
                variable=variable,
                command=lambda code=office.code, var=variable: (
                    self._on_checkbox_toggle(code, var)
                ),
                checkbox_width=20,
                checkbox_height=20,
                fg_color=theme.ACCENT,
                hover_color=theme.ACCENT_HOVER,
                text_color=theme.TEXT_PRIMARY,
                font=("Segoe UI", 11),
            ).pack(anchor="w", fill="x", padx=6, pady=3)

    def _on_checkbox_toggle(self, code: str, variable: BooleanVar) -> None:
        """
        Обновить выбор офиса без сетевых запросов.

        Меняется только множество выбранных кодов, текст кнопки-счётчика и
        уведомление `on_change`; опрос принтеров не запускается.
        """
        if variable.get():
            self._selected.add(code)
        else:
            self._selected.discard(code)
        self._refresh_button()
        if self._on_change is not None:
            self._on_change(self.get_selected_codes())

    def _select_all_visible(self) -> None:
        """Выбрать все офисы, попадающие под текущий поиск."""
        query = self._search_var.get().strip().lower()
        for office in self._offices:
            if self._matches(office, query):
                self._selected.add(office.code)
        self._refresh_button()
        self._render_office_list()
        if self._on_change is not None:
            self._on_change(self.get_selected_codes())

    def _clear_selection(self) -> None:
        """Сбросить выбор всех офисов."""
        self._selected.clear()
        self._refresh_button()
        self._render_office_list()
        if self._on_change is not None:
            self._on_change(self.get_selected_codes())


class PrintDialog(ctk.CTkToplevel):
    """Модальный диалог печати сервисного отчёта.

    Режим «Сетевая (RAW 9100)» отправляет отчёт на один из ONLINE-принтеров
    текущего сканирования через `send_raw_print` в фоновом цикле событий
    приложения (корутина передаётся через `submit_coroutine`). Режим
    «Принтер Windows» ставит отчёт в очередь локального принтера в
    отдельном потоке через `print_text_to_windows_printer`.
    """

    def __init__(
        self,
        master: ctk.CTk,
        online_printers: list[dict[str, str]],
        default_ip: str | None,
        report_text: str,
        submit_coroutine: Callable[
            [Coroutine[Any, Any, tuple[bool, str]]],
            Future[tuple[bool, str]],
        ],
    ) -> None:
        """Создать модальный диалог печати с двумя режимами отправки."""
        super().__init__(master)
        self.title("Печать отчёта")
        self.geometry("640x370")
        self.resizable(False, False)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._report_text = report_text
        self._submit_coroutine = submit_coroutine
        self._ip_by_label: dict[str, str] = {
            str(printer["label"]): str(printer["ip"])
            for printer in online_printers
        }
        self._online_labels: list[str] = list(self._ip_by_label)
        self._results_queue: queue.Queue[tuple[bool, str]] = queue.Queue()
        self._printers_queue: queue.Queue[list[str]] = queue.Queue()
        self._windows_printers: list[str] = []
        self._printers_loading = False
        self._network_future: Future[tuple[bool, str]] | None = None
        self._busy = False

        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self,
            text="Печать сервисного отчёта",
            anchor="w",
            font=("Segoe UI", 16, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 10))

        self._mode_switch = ctk.CTkSegmentedButton(
            self,
            values=[_MODE_NETWORK, _MODE_WINDOWS],
            command=self._on_mode_change,
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.SURFACE,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._mode_switch.grid(row=1, column=0, sticky="ew", padx=16)
        self._mode_switch.set(_MODE_NETWORK)

        self._network_frame = self._build_network_frame(default_ip)
        self._windows_frame = self._build_windows_frame()

        self._status_label = ctk.CTkLabel(
            self,
            text="",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        )
        self._status_label.grid(
            row=3, column=0, sticky="ew", padx=16, pady=(10, 4)
        )

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, sticky="ew", padx=16, pady=(0, 16))
        self._print_button = ctk.CTkButton(
            footer,
            text="Печать",
            width=140,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._on_print,
        )
        self._print_button.pack(side="right")
        ctk.CTkButton(
            footer,
            text="Закрыть",
            width=120,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            command=self._close,
        ).pack(side="right", padx=(0, 8))

        self._apply_mode(_MODE_NETWORK)
        self.after(120, self.grab_set)
        self._reload_windows_printers()

    def _build_network_frame(self, default_ip: str | None) -> ctk.CTkFrame:
        """Создать блок выбора ONLINE-принтера для прямой печати RAW 9100."""
        frame = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(12, 4))
        ctk.CTkLabel(
            frame,
            text="Принтер в сети (RAW TCP 9100):",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(fill="x", padx=12, pady=(10, 4))

        self._network_menu = ctk.CTkOptionMenu(
            frame,
            values=self._online_labels or [_NO_NETWORK_PRINTERS],
            fg_color=theme.BACKGROUND,
            button_color=theme.BORDER,
            button_hover_color=theme.ACCENT,
            state="normal" if self._online_labels else "disabled",
        )
        if self._online_labels:
            default_label = next(
                (
                    label
                    for label, ip in self._ip_by_label.items()
                    if ip == default_ip
                ),
                self._online_labels[0],
            )
            self._network_menu.set(default_label)
        else:
            self._network_menu.set(_NO_NETWORK_PRINTERS)

        self._network_menu.pack(fill="x", padx=12, pady=(0, 12))
        return frame

    def _build_windows_frame(self) -> ctk.CTkFrame:
        """Создать блок выбора системного принтера Windows."""
        frame = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(12, 4))
        ctk.CTkLabel(
            frame,
            text="Системный принтер Windows:",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).pack(fill="x", padx=12, pady=(10, 4))

        row = ctk.CTkFrame(frame, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 12))
        self._windows_menu = ctk.CTkOptionMenu(
            row,
            values=[_LOADING_PRINTERS],
            fg_color=theme.BACKGROUND,
            button_color=theme.BORDER,
            button_hover_color=theme.ACCENT,
            state="disabled",
        )
        self._windows_menu.set(_LOADING_PRINTERS)
        self._windows_menu.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            row,
            text="Обновить",
            width=110,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            command=self._reload_windows_printers,
        ).pack(side="left", padx=(8, 0))
        return frame

    def _on_mode_change(self, mode: str) -> None:
        """Переключить режим печати по нажатию сегментированной кнопки."""
        self._apply_mode(mode)

    def _apply_mode(self, mode: str) -> None:
        """Показать блок выбора принтера для выбранного режима печати."""
        if mode == _MODE_WINDOWS:
            self._network_frame.grid_remove()
            self._windows_frame.grid()
        else:
            self._windows_frame.grid_remove()
            self._network_frame.grid()
        self._set_status("")

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать сообщение о ходе печати в нижней части диалога."""
        color = theme.STATUS_COLORS["OFFLINE"]["text"] if error else theme.TEXT_MUTED
        self._status_label.configure(text=text, text_color=color)

    def _close(self) -> None:
        """Закрыть диалог печати."""
        self.destroy()

    def _reload_windows_printers(self) -> None:
        """Запустить загрузку списка принтеров Windows в фоновом потоке."""
        if self._printers_loading:
            return
        self._printers_loading = True
        self._windows_menu.configure(values=[_LOADING_PRINTERS], state="disabled")
        self._windows_menu.set(_LOADING_PRINTERS)
        threading.Thread(
            target=self._load_windows_printers, daemon=True
        ).start()
        self.after(_QUEUE_POLL_DELAY_MS, self._poll_windows_printers)

    def _load_windows_printers(self) -> None:
        """Получить список принтеров Windows и передать его в UI-поток."""
        self._printers_queue.put(get_windows_installed_printers())

    def _poll_windows_printers(self) -> None:
        """Дождаться списка принтеров Windows и заполнить выпадающий список."""
        if not self.winfo_exists():
            return
        try:
            printers = self._printers_queue.get_nowait()
        except queue.Empty:
            self.after(_QUEUE_POLL_DELAY_MS, self._poll_windows_printers)
            return

        self._printers_loading = False
        self._windows_printers = printers
        if printers:
            self._windows_menu.configure(values=printers, state="normal")
            self._windows_menu.set(printers[0])
        else:
            self._windows_menu.configure(
                values=[_NO_WINDOWS_PRINTERS], state="disabled"
            )
            self._windows_menu.set(_NO_WINDOWS_PRINTERS)

    def _on_print(self) -> None:
        """Запустить печать отчёта выбранным способом."""
        if self._busy:
            return
        if self._mode_switch.get() == _MODE_WINDOWS:
            self._start_windows_print()
        else:
            self._start_network_print()

    def _start_network_print(self) -> None:
        """Отправить отчёт на выбранный сетевой принтер по RAW TCP 9100."""
        ip = self._ip_by_label.get(self._network_menu.get())
        if ip is None:
            self._set_status("Нет доступных ONLINE-принтеров", error=True)
            return

        self._set_busy(True)
        self._set_status(f"Отправка отчёта на {ip}...")
        self._network_future = self._submit_coroutine(
            send_raw_print(ip, self._report_text)
        )
        self.after(_QUEUE_POLL_DELAY_MS, self._poll_network_future)

    def _poll_network_future(self) -> None:
        """Дождаться завершения асинхронной прямой печати по TCP 9100."""
        if not self.winfo_exists():
            return
        future = self._network_future
        if future is None:
            return
        if not future.done():
            self.after(_QUEUE_POLL_DELAY_MS, self._poll_network_future)
            return

        self._network_future = None
        ok, message = future.result()
        self._finish_print(ok, message)

    def _start_windows_print(self) -> None:
        """Отправить отчёт в очередь системного принтера Windows."""
        printer = self._windows_menu.get()
        if printer not in self._windows_printers:
            self._set_status("Системный принтер Windows не выбран", error=True)
            return

        self._set_busy(True)
        self._set_status(f"Отправка отчёта на «{printer}»...")
        threading.Thread(
            target=self._print_on_windows_printer,
            args=(printer,),
            daemon=True,
        ).start()
        self.after(_QUEUE_POLL_DELAY_MS, self._poll_print_results)

    def _print_on_windows_printer(self, printer: str) -> None:
        """Выполнить печать на системном принтере в фоновом потоке."""
        result = print_text_to_windows_printer(printer, self._report_text)
        self._results_queue.put(result)

    def _poll_print_results(self) -> None:
        """Дождаться результата печати через спулер Windows."""
        if not self.winfo_exists():
            return
        try:
            ok, message = self._results_queue.get_nowait()
        except queue.Empty:
            self.after(_QUEUE_POLL_DELAY_MS, self._poll_print_results)
            return

        self._finish_print(ok, message)

    def _finish_print(self, ok: bool, message: str) -> None:
        """Показать результат отправки отчёта и вернуть кнопку в работу."""
        self._set_busy(False)
        detail = message if ok else f"Ошибка печати: {message}"
        self._set_status(detail, error=not ok)

    def _set_busy(self, busy: bool) -> None:
        """Заблокировать кнопку печати на время отправки задания."""
        self._busy = busy
        self._print_button.configure(state="disabled" if busy else "normal")
