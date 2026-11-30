# gui/views/kpi_cards.py
"""Ряд KPI-карточек инспектора: тонер, пробег, замятия, последняя ошибка.

Модуль содержит `KpiRow` — фрейм из четырёх карточек с центрированным
содержимым и основным значением полужирным шрифтом 28–30 pt, а также
функцию `format_count` для форматирования счётчиков с пробелами.
"""

from typing import Any

import customtkinter as ctk

from config.error_codes import resolve_error_code
from connectors.registry import PrinterScanResult
from gui import theme
from gui.views.fleet_panel import NO_VALUE, toner_black

# Шрифты карточек: основное значение, код ошибки и поясняющая подпись.
_VALUE_FONT: tuple[str, int, str] = ("Segoe UI", 30, "bold")
_ERROR_FONT: tuple[str, int, str] = ("Segoe UI", 28, "bold")
_SUB_FONT: tuple[str, int] = ("Segoe UI", 10)


def format_count(value: Any) -> str:
    """Отформатировать счётчик с пробелами между тысячами."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{int(value):,}".replace(",", " ")


class KpiRow(ctk.CTkFrame):
    """Четыре KPI-карточки выбранного принтера с центрированным текстом."""

    def __init__(self, master: Any) -> None:
        """Создать карточки «Тонер», «Пробег», «Замятия», «Последняя ошибка»."""
        super().__init__(master, fg_color="transparent")
        for column in range(4):
            self.grid_columnconfigure(column, weight=1, uniform="kpi")

        toner_card, self._toner_value, _ = self._create_card(0, "Тонер")
        self._toner_value.configure(text="н/д")
        self._toner_bar = ctk.CTkProgressBar(
            toner_card, height=6, fg_color=theme.BACKGROUND,
            progress_color=theme.STATUS_COLORS["ONLINE"]["text"],
        )
        self._toner_bar.grid(
            row=3, column=0, sticky="ew", padx=14, pady=(6, 12)
        )
        self._toner_bar.set(0)

        _, self._pages_value, self._pages_sub = self._create_card(1, "Пробег")
        _, self._jams_value, self._jams_sub = self._create_card(2, "Замятия")
        error_card, self._error_value, self._error_sub = self._create_card(
            3, "Последняя ошибка"
        )
        self._error_value.configure(font=_ERROR_FONT)
        ctk.CTkButton(
            error_card, text="[? RAG]", width=70, height=22,
            state="disabled", fg_color=theme.BORDER,
            text_color=theme.TEXT_MUTED, text_color_disabled=theme.TEXT_MUTED,
        ).grid(row=3, column=0, pady=(2, 10))

    def update(
        self,
        result: PrinterScanResult,
        snapshot: dict[str, Any],
        usage: dict[str, Any],
        jams: dict[str, Any],
    ) -> None:
        """Обновить значения всех четырёх KPI-карточек."""
        self._update_toner(result)
        self._update_pages(snapshot, usage)
        self._update_jams(jams)
        self._update_error(result)

    def clear(self) -> None:
        """Вернуть KPI-карточки в исходное состояние «нет данных»."""
        self._toner_value.configure(text="н/д")
        self._toner_bar.set(0)
        for label, text in (
            (self._pages_value, NO_VALUE),
            (self._pages_sub, ""),
            (self._jams_value, NO_VALUE),
            (self._jams_sub, ""),
            (self._error_value, NO_VALUE),
            (self._error_sub, ""),
        ):
            label.configure(text=text)

    def _create_card(
        self, column: int, title: str
    ) -> tuple[ctk.CTkFrame, ctk.CTkLabel, ctk.CTkLabel]:
        """Создать карточку с центрированным заголовком, значением и подписью."""
        card = ctk.CTkFrame(self, fg_color=theme.BACKGROUND, corner_radius=10)
        card.grid(
            row=0, column=column, sticky="nsew",
            padx=(0 if column == 0 else 6, 0),
        )
        card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card, text=title, anchor="center", justify="center",
            font=("Segoe UI", 11), text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="ew", padx=8, pady=(10, 2))
        value = self._add_label(card, 1, NO_VALUE, _VALUE_FONT)
        sub = self._add_label(card, 2, "", _SUB_FONT)
        return card, value, sub

    @staticmethod
    def _add_label(
        card: ctk.CTkFrame, row: int, text: str,
        font: tuple[str, int, str] | tuple[str, int],
    ) -> ctk.CTkLabel:
        """Добавить центрированную подпись в KPI-карточку."""
        label = ctk.CTkLabel(
            card, text=text, anchor="center", justify="center", font=font,
            text_color=theme.TEXT_PRIMARY, wraplength=150,
        )
        label.grid(row=row, column=0, sticky="ew", padx=8, pady=(0, 2))
        return label

    def _update_toner(self, result: PrinterScanResult) -> None:
        """Обновить KPI тонера: процент и полосу заполнения."""
        level = toner_black(result)
        if level is None:
            self._toner_value.configure(text="н/д")
            self._toner_bar.set(0)
            return

        percent = min(max(level, 0), 100)
        self._toner_value.configure(text=f"{level}%")
        self._toner_bar.set(percent / 100)
        low = percent < theme.LOW_TONER_THRESHOLD
        palette = theme.STATUS_COLORS["WARNING" if low else "ONLINE"]
        self._toner_bar.configure(progress_color=palette["text"])

    def _update_pages(
        self, snapshot: dict[str, Any], usage: dict[str, Any]
    ) -> None:
        """Обновить KPI пробега: всего страниц и подпись с детализацией."""
        total = usage.get("total_pages")
        if total is None:
            total = snapshot.get("page_count")
        self._pages_value.configure(text=format_count(total))

        details: list[str] = []
        duplex = usage.get("duplex_sheets")
        if duplex is not None:
            details.append(f"дуплекс {format_count(duplex)}")
        scans = usage.get("scan_total")
        if scans is not None:
            details.append(f"сканы {format_count(scans)}")
        self._pages_sub.configure(text=" · ".join(details))

    def _update_jams(self, jams: dict[str, Any]) -> None:
        """Обновить KPI замятий: всего и самая проблемная зона."""
        total = jams.get("total")
        self._jams_value.configure(text=format_count(total))
        zones = [
            (zone, count)
            for zone, count in jams.items()
            if zone != "total" and isinstance(count, int) and count > 0
        ]
        if not zones:
            self._jams_sub.configure(text="")
            return
        zone, count = max(zones, key=lambda item: item[1])
        self._jams_sub.configure(text=f"{zone}: {format_count(count)}")

    def _update_error(self, result: PrinterScanResult) -> None:
        """Обновить KPI последней ошибки: код и его расшифровка."""
        code = ""
        if result.events:
            code = str(result.events[0].get("code") or "").strip()
        if not code:
            self._error_value.configure(text=NO_VALUE)
            self._error_sub.configure(text="Журнал событий пуст")
            return
        self._error_value.configure(text=code)
        self._error_sub.configure(text=resolve_error_code(code))
