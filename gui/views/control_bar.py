# gui/views/control_bar.py
"""Панель управления PrintDoctor: режимы сети, офисы и прогресс.

Модуль содержит `ControlBar` — панель под заголовком окна: переключатель
режимов («Корпоративная сеть» / «Локальная сеть»), мультивыбор офисов,
поле ручного ввода IP, кнопки «Проверить» / «Сканировать локальную сеть»
и полосу прогресса. Панель хранит реестр офисов и определяет код офиса
по результату опроса принтера.
"""

import ipaddress
from collections.abc import Callable
from tkinter import BooleanVar
from typing import Any

import customtkinter as ctk

from connectors.registry import OfficeLocation, PrinterScanResult
from gui import theme
from gui.widgets import OfficeMultiSelect

# Названия режимов сканирования.
_MODE_CORPORATE: str = "Корпоративная сеть"
_MODE_LOCAL: str = "Локальная сеть"

# Заглушка списка локальных принтеров до первого сканирования.
_NO_LOCAL_PRINTERS: str = "Сначала отсканируйте сеть"

# Код офиса для принтеров, не привязанных к реестру (локальная сеть).
_LOCAL_OFFICE_CODE: str = "LOCAL"


class ControlBar(ctk.CTkFrame):
    """Режимы сети, мультивыбор офисов, ручные IP и полоса прогресса."""

    def __init__(
        self,
        master: Any,
        on_check_corporate: Callable[[], None],
        on_check_local: Callable[[], None],
        on_scan_local: Callable[[], None],
    ) -> None:
        """Создать панель управления и показать корпоративный режим."""
        super().__init__(master, corner_radius=12, fg_color=theme.SURFACE)
        self._on_check_corporate = on_check_corporate
        self._on_check_local = on_check_local
        self._on_scan_local = on_scan_local
        self._offices: list[OfficeLocation] = []
        self._local_printers: list[dict[str, str]] = []

        self.grid_columnconfigure(0, weight=1)
        self._build_mode_row()
        self._build_progress()
        self._mode_switch.set(_MODE_CORPORATE)
        self._show_mode(_MODE_CORPORATE)

    def _build_mode_row(self) -> None:
        """Создать переключатель режимов и блоки их параметров."""
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        top.grid_columnconfigure(1, weight=1)

        self._mode_switch = ctk.CTkSegmentedButton(
            top, values=[_MODE_CORPORATE, _MODE_LOCAL],
            command=self._show_mode,
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._mode_switch.grid(row=0, column=0, sticky="w")

        self._corporate_frame = ctk.CTkFrame(top, fg_color="transparent")
        self._corporate_frame.grid(
            row=0, column=1, sticky="ew", padx=(14, 0)
        )
        self._local_frame = ctk.CTkFrame(top, fg_color="transparent")
        self._local_frame.grid(row=0, column=1, sticky="ew", padx=(14, 0))
        self._build_corporate_controls()
        self._build_local_controls()

    def _build_corporate_controls(self) -> None:
        """Создать элементы корпоративного режима: офисы, IP, кнопку."""
        frame = self._corporate_frame
        self._office_select = OfficeMultiSelect(
            frame, offices=self._offices, width=250
        )
        self._office_select.pack(side="left")
        self._deep_scan_var = BooleanVar(master=frame, value=False)
        ctk.CTkCheckBox(
            frame,
            text="Полная подсеть (1–254)",
            variable=self._deep_scan_var,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(8, 0))
        self._ip_entry = ctk.CTkEntry(
            frame, placeholder_text="10.15.21.50, 10.15.22.50...",
            height=32, fg_color=theme.BACKGROUND, border_color=theme.BORDER,
        )
        self._ip_entry.pack(side="left", fill="x", expand=True, padx=8)
        self._corporate_check_button = ctk.CTkButton(
            frame, text="Проверить", width=120, height=32,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            command=self._on_check_corporate,
        )
        self._corporate_check_button.pack(side="left")

    def _build_local_controls(self) -> None:
        """Создать элементы локального режима: сканирование, список, кнопку."""
        frame = self._local_frame
        self._local_scan_button = ctk.CTkButton(
            frame, text="Сканировать локальную сеть", width=210, height=32,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            command=self._on_scan_local,
        )
        self._local_scan_button.pack(side="left")
        self._local_printer_menu = ctk.CTkOptionMenu(
            frame, values=[_NO_LOCAL_PRINTERS], height=32,
            fg_color=theme.BACKGROUND, button_color=theme.BORDER,
            button_hover_color=theme.ACCENT, state="disabled",
        )
        self._local_printer_menu.set(_NO_LOCAL_PRINTERS)
        self._local_printer_menu.pack(
            side="left", fill="x", expand=True, padx=8
        )
        self._local_check_button = ctk.CTkButton(
            frame, text="Проверить", width=120, height=32,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            command=self._on_check_local,
        )
        self._local_check_button.pack(side="left")

    def _build_progress(self) -> None:
        """Создать полосу прогресса и подпись под ней."""
        self._progress = ctk.CTkProgressBar(
            self, height=8, corner_radius=4,
            fg_color=theme.BACKGROUND, progress_color=theme.ACCENT,
        )
        self._progress.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 4))
        self._progress.set(0)
        self._progress_label = ctk.CTkLabel(
            self, text="Готово", anchor="w",
            font=("Segoe UI", 11), text_color=theme.TEXT_MUTED,
        )
        self._progress_label.grid(
            row=2, column=0, sticky="ew", padx=14, pady=(0, 10)
        )

    def _show_mode(self, mode: str) -> None:
        """Показать параметры выбранного режима сети."""
        if mode == _MODE_LOCAL:
            self._corporate_frame.grid_remove()
            self._local_frame.grid()
        else:
            self._local_frame.grid_remove()
            self._corporate_frame.grid()

    def set_offices(self, offices: list[OfficeLocation]) -> None:
        """Обновить реестр офисов и список мультивыбора."""
        self._offices = list(offices)
        self._office_select.set_offices(self._offices)

    def selected_codes(self) -> list[str]:
        """Вернуть коды офисов, выбранных в мультивыборе."""
        return self._office_select.get_selected_codes()

    def deep_scan_checked(self) -> bool:
        """Вернуть состояние флажка «Полная подсеть (1–254)»."""
        return bool(self._deep_scan_var.get())

    def set_deep_scan(self, enabled: bool) -> None:
        """Включить или выключить флажок полного опроса подсети.

        После завершения глубокого сканирования главное окно снимает
        флажок, чтобы следующее нажатие «Проверить» работало в быстром
        режиме `.50–.5x` с известными адресами офиса.
        """
        self._deep_scan_var.set(enabled)

    def manual_ip_text(self) -> str:
        """Вернуть текст поля ручного ввода IP-адресов."""
        return self._ip_entry.get().strip()

    def set_manual_ip_text(self, text: str) -> None:
        """Записать IP-адрес в поле ручного ввода и показать корпоративный режим.

        Используется переходом «Открыть в диагностике» из окна «База
        принтеров»: адрес сохранённого аппарата подставляется в панель
        управления, чтобы его можно было сразу перепроверить.
        """
        self._mode_switch.set(_MODE_CORPORATE)
        self._show_mode(_MODE_CORPORATE)
        self._ip_entry.delete(0, "end")
        if text:
            self._ip_entry.insert(0, text)

    def office_for(self, result: PrinterScanResult) -> OfficeLocation | None:
        """Найти офис принтера: цель опроса или подсеть реестра."""
        if result.target.office is not None:
            return result.target.office
        return self._find_office_by_ip(result.target.ip)

    def office_code(self, result: PrinterScanResult) -> str:
        """Вернуть код офиса принтера или LOCAL для локальной сети."""
        office = self.office_for(result)
        return office.code if office is not None else _LOCAL_OFFICE_CODE

    @staticmethod
    def office_text(office: OfficeLocation | None) -> str:
        """Собрать строку «КОД — город, адрес · тел.» для карточки."""
        if office is None:
            return _LOCAL_OFFICE_CODE
        details = [part for part in (office.city, office.address) if part]
        text = f"{office.code} — {', '.join(details)}" if details else office.code
        if office.phone:
            text += f" · тел. {office.phone}"
        return text

    def _find_office_by_ip(self, ip: str) -> OfficeLocation | None:
        """Найти офис реестра, в подсети /24 которого находится IP-адрес."""
        network = ipaddress.IPv4Network(f"{ip}/24", strict=False)
        for office in self._offices:
            if office.subnet == str(network.network_address):
                return office
        return None

    def selected_local_printer(self) -> dict[str, str] | None:
        """Вернуть принтер, выбранный в списке локальной сети."""
        label = self._local_printer_menu.get()
        return next(
            (item for item in self._local_printers if item["label"] == label),
            None,
        )

    def show_local_printers(self, printers: list[dict[str, str]]) -> None:
        """Заполнить список принтеров, найденных в локальной сети."""
        self._local_printers = list(printers)
        if printers:
            labels = [printer["label"] for printer in printers]
            self._local_printer_menu.configure(values=labels, state="normal")
            self._local_printer_menu.set(labels[0])
            return
        self._local_printer_menu.configure(
            values=[_NO_LOCAL_PRINTERS], state="disabled"
        )
        self._local_printer_menu.set(_NO_LOCAL_PRINTERS)

    def set_local_scan_running(self, running: bool) -> None:
        """Заблокировать кнопку сканирования на время поиска в сети."""
        state = "disabled" if running else "normal"
        self._local_scan_button.configure(state=state)

    def set_progress(self, value: float) -> None:
        """Установить заполнение полосы прогресса (0.0–1.0)."""
        self._progress.set(value)

    def set_progress_text(self, text: str) -> None:
        """Обновить подпись прогресса под полосой загрузки."""
        self._progress_label.configure(text=text)

    def set_check_buttons_enabled(self, enabled: bool) -> None:
        """Включить или выключить кнопки «Проверить» на время опроса."""
        state = "normal" if enabled else "disabled"
        self._corporate_check_button.configure(state=state)
        self._local_check_button.configure(state=state)
