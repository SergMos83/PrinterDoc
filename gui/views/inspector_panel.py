# gui/views/inspector_panel.py
"""Зона D интерфейса: карточка устройства, KPI, отчёт и действия.

Модуль содержит `InspectorPanel` — фрейм выбранного принтера: карточку
идентификации, четыре KPI-карточки («Тонер», «Пробег», «Замятия»,
«Последняя ошибка»), вкладки «Сервисный отчет» / «Ошибки и зоны замятий»
и нижнюю панель действий (EWS, сохранение отчётов, печать). Содержимое
KPI-карточек выровнено по центру, основные значения набраны полужирным
шрифтом 28–30 pt.
"""

from collections.abc import Callable
from typing import Any

import customtkinter as ctk

from config.error_codes import resolve_error_code
from connectors.registry import PrinterScanResult
from gui import theme
from gui.views.fleet_panel import NO_VALUE, model_text
from gui.views.kpi_cards import KpiRow, format_count

# Подписи зон замятий и фрагменты ключей снимка состояния для каждой зоны.
_JAM_ZONES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Лоток", ("лотк", "подач")),
    ("Печь/Выход", ("печк", "тракт", "выход")),
    ("Дуплекс", ("дуплекс",)),
    ("АПД", ("апд", "автоподат")),
)


class InspectorPanel(ctk.CTkFrame):
    """Инспектор выбранного принтера: карточка, KPI, отчёт и действия."""

    def __init__(
        self,
        master: Any,
        on_open_ews: Callable[[], None],
        on_save_report: Callable[[], None],
        on_save_all: Callable[[], None],
        on_print_report: Callable[[], None],
    ) -> None:
        """Создать карточку устройства, KPI, вкладки и панель действий."""
        super().__init__(master, fg_color=theme.SURFACE, corner_radius=12)
        self._open_ews = on_open_ews
        self._save_report = on_save_report
        self._save_all = on_save_all
        self._print_report = on_print_report
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._build_header_card()
        self._kpi = KpiRow(self)
        self._kpi.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        self._build_tabs()
        self._build_action_bar()
        self.clear()

    def _build_header_card(self) -> None:
        """Создать карточку идентификации выбранного устройства."""
        card = ctk.CTkFrame(self, fg_color=theme.BACKGROUND, corner_radius=10)
        card.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        card.grid_columnconfigure(1, weight=1)

        self._header_model = ctk.CTkLabel(
            card, text="Принтер не выбран", anchor="w",
            font=("Segoe UI", 16, "bold"), text_color=theme.TEXT_PRIMARY,
        )
        self._header_model.grid(
            row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(10, 4)
        )
        self._header_ip = self._add_info_row(card, 1, "IP-адрес")
        self._header_office = self._add_info_row(card, 2, "Офис")
        self._header_serial = self._add_info_row(card, 3, "S/N")
        self._header_firmware = self._add_info_row(card, 4, "FW")
        self._header_mac = self._add_info_row(card, 5, "MAC")

    def _add_info_row(
        self, parent: ctk.CTkFrame, row: int, caption: str
    ) -> ctk.CTkLabel:
        """Добавить строку «подпись: значение» в карточку устройства."""
        ctk.CTkLabel(
            parent, text=f"{caption}:", width=80, anchor="w",
            font=("Segoe UI", 11), text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=0, sticky="w", padx=(12, 4), pady=2)
        value = ctk.CTkLabel(
            parent, text=NO_VALUE, anchor="w",
            font=("Segoe UI", 11), text_color=theme.TEXT_PRIMARY,
        )
        value.grid(row=row, column=1, sticky="ew", padx=(0, 12), pady=2)
        return value

    def _build_tabs(self) -> None:
        """Создать вкладки «Сервисный отчет» и «Ошибки и зоны замятий»."""
        tabs = ctk.CTkTabview(
            self, fg_color=theme.BACKGROUND, text_color=theme.TEXT_PRIMARY,
            segmented_button_fg_color=theme.SURFACE,
            segmented_button_selected_color=theme.ACCENT,
            segmented_button_selected_hover_color=theme.ACCENT_HOVER,
            segmented_button_unselected_color=theme.SURFACE,
            segmented_button_unselected_hover_color=theme.BORDER,
        )
        tabs.grid(row=2, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self._tabs = tabs

        report_tab = tabs.add("Сервисный отчет")
        report_tab.grid_rowconfigure(0, weight=1)
        report_tab.grid_columnconfigure(0, weight=1)
        self._report_textbox = ctk.CTkTextbox(
            report_tab, font=("Consolas", 12), state="disabled",
            fg_color=theme.BACKGROUND, border_width=0, wrap="none",
        )
        self._report_textbox.grid(
            row=0, column=0, sticky="nsew", padx=2, pady=2
        )

        errors_tab = tabs.add("Ошибки и зоны замятий")
        errors_tab.grid_rowconfigure(0, weight=1)
        errors_tab.grid_columnconfigure(0, weight=1)
        self._events_frame = ctk.CTkScrollableFrame(
            errors_tab, fg_color=theme.BACKGROUND, corner_radius=8
        )
        self._events_frame.grid(
            row=0, column=0, sticky="nsew", padx=2, pady=2
        )
        tabs.set("Сервисный отчет")

    def _build_action_bar(self) -> None:
        """Создать нижнюю панель действий под вкладками отчёта."""
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))
        self._action_status = ctk.CTkLabel(
            bar, text="Выберите принтер в таблице", anchor="w",
            font=("Segoe UI", 11), text_color=theme.TEXT_MUTED,
        )
        self._action_status.pack(fill="x", pady=(0, 6))
        row = ctk.CTkFrame(bar, fg_color="transparent")
        row.pack(fill="x")

        self._open_ews_button = self._add_action_button(
            row, "Открыть EWS", 130, self._open_ews
        )
        self._save_button = self._add_action_button(
            row, "Сохранить отчет", 150, self._save_report
        )
        self._save_all_button = self._add_action_button(
            row, "Сохранить все", 140, self._save_all
        )
        self._print_button = ctk.CTkButton(
            row, text="Печать отчета", width=140, height=32,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            command=self._print_report,
        )
        self._print_button.pack(side="left", padx=(8, 0))
        self._save_all_button.configure(state="disabled")
        self._set_selection_buttons_enabled(False)

    @staticmethod
    def _add_action_button(
        parent: ctk.CTkFrame, text: str, width: int,
        command: Callable[[], None],
    ) -> ctk.CTkButton:
        """Добавить вторичную кнопку в панель действий."""
        button = ctk.CTkButton(
            parent, text=text, width=width, height=32,
            fg_color=theme.SURFACE, hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER, command=command,
        )
        button.pack(side="left", padx=(8, 0))
        return button

    def _set_selection_buttons_enabled(self, enabled: bool) -> None:
        """Включить или выключить кнопки, требующие выбранного принтера."""
        state = "normal" if enabled else "disabled"
        for button in (
            self._open_ews_button, self._save_button, self._print_button
        ):
            button.configure(state=state)

    def set_save_all_enabled(self, enabled: bool) -> None:
        """Включить или выключить кнопку сохранения всех отчётов."""
        self._save_all_button.configure(
            state="normal" if enabled else "disabled"
        )

    def set_action_status(self, text: str) -> None:
        """Обновить подпись результата действий под вкладками отчёта."""
        self._action_status.configure(text=text)

    def show_result(
        self, result: PrinterScanResult, office_text: str, report: str
    ) -> None:
        """Показать в инспекторе выбранный принтер: карточка, KPI, отчёт."""
        snapshot = result.data or {"error": "offline"}
        device_info = snapshot.get("device_info") or {}
        usage = snapshot.get("usage") or {}
        jams = snapshot.get("jams") or {}

        self._header_model.configure(text=model_text(result))
        self._header_ip.configure(text=result.target.ip)
        self._header_office.configure(text=office_text)
        self._header_serial.configure(
            text=self._value_text(device_info.get("serial_number"))
        )
        self._header_firmware.configure(
            text=self._value_text(device_info.get("firmware"))
        )
        self._header_mac.configure(
            text=self._value_text(device_info.get("mac_address"))
        )

        self._kpi.update(result, snapshot, usage, jams)
        self._set_report_text(report)
        self._render_events_tab(result)

        online = result.status == "ONLINE"
        self._set_selection_buttons_enabled(online)
        status = (
            "Готово к сохранению отчёта"
            if online
            else f"Принтер недоступен: {result.status}"
        )
        self.set_action_status(status)

    def clear(self) -> None:
        """Сбросить инспектор в состояние «принтер не выбран»."""
        self._header_model.configure(text="Принтер не выбран")
        headers = (
            self._header_ip, self._header_office, self._header_serial,
            self._header_firmware, self._header_mac,
        )
        for label in headers:
            label.configure(text=NO_VALUE)

        self._kpi.clear()

        self._set_report_text("Принтер не выбран")
        self._render_events_tab(None)
        self._set_selection_buttons_enabled(False)
        self.set_action_status("Выберите принтер в таблице")

    def _set_report_text(self, text: str) -> None:
        """Показать текст сервисного отчёта в read-only вкладке."""
        self._report_textbox.configure(state="normal")
        self._report_textbox.delete("1.0", "end")
        self._report_textbox.insert("1.0", text)
        self._report_textbox.configure(state="disabled")

    def _render_events_tab(self, result: PrinterScanResult | None) -> None:
        """Перерисовать вкладку ошибок: последние 10 событий и зоны замятий."""
        for child in self._events_frame.winfo_children():
            child.destroy()

        if result is None:
            self._add_events_label("Принтер не выбран", muted=True)
            return

        events = result.events[:10]
        self._add_events_label(f"Последние события ({len(events)})", bold=True)
        if events:
            for event in events:
                self._build_event_row(event)
        else:
            self._add_events_label(
                "Журнал событий пуст или недоступен.", muted=True
            )
        self._render_jam_zones(result.data or {})

    def _add_events_label(
        self, text: str, muted: bool = False, bold: bool = False
    ) -> None:
        """Добавить текстовую строку на вкладку ошибок."""
        font = ("Segoe UI", 12, "bold") if bold else ("Segoe UI", 11)
        color = theme.TEXT_MUTED if muted else theme.TEXT_PRIMARY
        ctk.CTkLabel(
            self._events_frame, text=text, anchor="w",
            font=font, text_color=color,
        ).pack(fill="x", padx=6, pady=4)

    def _build_event_row(self, event: dict[str, Any]) -> None:
        """Добавить строку события журнала с кнопкой-заглушкой «[? RAG]»."""
        row = ctk.CTkFrame(
            self._events_frame, fg_color=theme.SURFACE, corner_radius=8
        )
        row.pack(fill="x", pady=3, padx=6)

        code = str(event.get("code") or "").strip() or NO_VALUE
        parts = [f"{code} — {resolve_error_code(code)}"]
        pages = event.get("page_count")
        if isinstance(pages, int) and pages > 0:
            parts.append(f"стр. {format_count(pages)}")
        timestamp = event.get("timestamp")
        if timestamp:
            parts.append(str(timestamp).replace("T", " "))

        ctk.CTkLabel(
            row, text=" · ".join(parts), anchor="w",
            font=("Segoe UI", 11), text_color=theme.TEXT_PRIMARY,
        ).pack(side="left", fill="x", expand=True, padx=10, pady=6)
        ctk.CTkButton(
            row, text="[? RAG]", width=70, height=24, state="disabled",
            fg_color=theme.BACKGROUND, text_color=theme.TEXT_MUTED,
            text_color_disabled=theme.TEXT_MUTED,
        ).pack(side="right", padx=8)

    def _render_jam_zones(self, snapshot: dict[str, Any]) -> None:
        """Показать разбивку замятий по четырём зонам."""
        self._add_events_label("Зоны замятий", bold=True)
        jams = snapshot.get("jams") or {}
        if not isinstance(jams, dict):
            jams = {}

        for title, fragments in _JAM_ZONES:
            count = self._jam_zone_value(jams, fragments)
            row = ctk.CTkFrame(
                self._events_frame, fg_color=theme.BACKGROUND, corner_radius=8
            )
            row.pack(fill="x", pady=2, padx=6)
            ctk.CTkLabel(
                row, text=title, anchor="w",
                font=("Segoe UI", 11), text_color=theme.TEXT_MUTED,
            ).pack(side="left", padx=10, pady=5)
            ctk.CTkLabel(
                row, text=format_count(count), anchor="e",
                font=("Segoe UI", 11), text_color=theme.TEXT_PRIMARY,
            ).pack(side="right", padx=10)

    @staticmethod
    def _jam_zone_value(
        jams: dict[str, Any], fragments: tuple[str, ...]
    ) -> int:
        """Просуммировать счётчики замятий по совпадению ключа зоны."""
        total = 0
        for zone, count in jams.items():
            if zone == "total" or not isinstance(count, int):
                continue
            lowered = str(zone).lower()
            if any(fragment in lowered for fragment in fragments):
                total += count
        return total

    @staticmethod
    def _value_text(value: Any) -> str:
        """Привести значение поля к строке, пустое значение — к прочерку."""
        if value is None:
            return NO_VALUE
        text = str(value).strip()
        return text or NO_VALUE
