# gui/views/offices_dialog.py
"""Окно справочника офисов с перезагрузкой CSV-реестра.

Модуль содержит `OfficesDialog` — немодальное окно ``Справочник офисов``:
таблицу `ttk.Treeview` с данными `data/offices.csv` и кнопку
``Перезагрузить CSV``, которая перечитывает файл и сообщает о результате
через подписку `on_reload`.
"""

from collections.abc import Callable
from tkinter import ttk

import customtkinter as ctk

from config.user_settings import load_user_settings
from connectors.registry import OfficeLocation, load_offices_table
from gui import theme

# Прочерк для пустых значений в таблице реестра.
_NO_VALUE: str = "—"

# Заголовки и ширины колонок таблицы реестра офисов.
_OFFICE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "Код", 80),
    ("subnet", "Подсеть", 120),
    ("city", "Город", 140),
    ("address", "Адрес", 250),
    ("phone", "Телефон", 150),
)


class OfficesDialog(ctk.CTkToplevel):
    """Немодальное окно справочника офисов из файла `data/offices.csv`."""

    def __init__(
        self,
        master: ctk.CTk,
        offices: list[OfficeLocation],
        on_reload: Callable[[list[OfficeLocation]], None],
    ) -> None:
        """Создать окно, таблицу реестра и заполнить её переданными офисами."""
        super().__init__(master)
        self.title("Справочник офисов")
        self.geometry("880x520")
        self.minsize(720, 420)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._on_reload = on_reload

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            header,
            text="Справочник офисов",
            anchor="w",
            font=("Segoe UI", 16, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")
        ctk.CTkButton(
            header,
            text="Перезагрузить CSV",
            width=170,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._reload_csv,
        ).pack(side="right")

        self._status = ctk.CTkLabel(
            self,
            text=load_user_settings().offices_file,
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status.pack(fill="x", padx=18)

        table_frame = ctk.CTkFrame(
            self, fg_color=theme.SURFACE, corner_radius=10
        )
        table_frame.pack(fill="both", expand=True, padx=16, pady=(8, 16))
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self._tree = ttk.Treeview(
            table_frame,
            columns=tuple(key for key, _title, _width in _OFFICE_COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _OFFICE_COLUMNS:
            self._tree.heading(key, text=title, anchor="w")
            self._tree.column(
                key,
                width=width,
                anchor="w",
                stretch=key in ("city", "address"),
            )
        self._tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)

        scrollbar = ctk.CTkScrollbar(table_frame, command=self._tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=8)
        self._tree.configure(yscrollcommand=scrollbar.set)

        self.fill(offices)

    def fill(self, offices: list[OfficeLocation]) -> None:
        """Заполнить таблицу переданным реестром офисов."""
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        for office in offices:
            self._tree.insert(
                "",
                "end",
                iid=office.code,
                values=(
                    office.code,
                    f"{office.subnet}/24",
                    office.city or _NO_VALUE,
                    office.address or _NO_VALUE,
                    office.phone or _NO_VALUE,
                ),
            )

    def _reload_csv(self) -> None:
        """Перечитать CSV-реестр, обновить таблицу и уведомить приложение."""
        offices_file = load_user_settings().offices_file
        try:
            offices = load_offices_table(offices_file)
        except (FileNotFoundError, ValueError) as exc:
            self._set_status(f"Реестр офисов: {exc}", error=True)
            return

        self.fill(offices)
        self._set_status(f"Реестр офисов перезагружен: {len(offices)}")
        self._on_reload(offices)

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать результат перезагрузки CSV под заголовком окна."""
        color = (
            theme.STATUS_COLORS["OFFLINE"]["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._status.configure(text=text, text_color=color)
