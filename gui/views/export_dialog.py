# gui/views/export_dialog.py
"""Модальное окно результата выгрузки Excel `ExportSuccessDialog`.

Модуль реализует Этап 2.5: после сохранения XLSX-файла (сводка тихого
сбора в `gui/app.py` и выгрузка окна «История и Дельта» в
`gui/views/history_dialog.py`) вместо простого `messagebox.showinfo`
показывается компактное окно с путём к файлу и тремя кнопками:

1. «Открыть файл» — запускает ассоциированное с `.xlsx` приложение
   (`os.startfile(str(filepath))`) и закрывает окно;
2. «Открыть папку» — открывает проводник Windows с выделением файла
   (`explorer /select,`), при недоступности explorer используется
   `os.startfile(str(filepath.parent))`;
3. «Закрыть» — закрывает окно.

Окно модальное (`grab_set`) и не блокирует главное окно после закрытия.
`print()` и `input()` не используются.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tkinter import messagebox

import customtkinter as ctk

from gui import theme

# Размеры компактного модального окна.
_WIDTH: int = 620
_HEIGHT: int = 210

# Задержка захвата фокуса после создания окна, мс.
_MODAL_DELAY_MS: int = 50


class ExportSuccessDialog(ctk.CTkToplevel):
    """Модальное окно успешной выгрузки Excel с быстрыми действиями."""

    def __init__(
        self,
        master: ctk.CTk | ctk.CTkToplevel,
        filepath: Path | str,
    ) -> None:
        """Создать окно с путём к файлу и кнопками действий.

        `filepath` — путь к сохранённому `.xlsx`-файлу; он показывается в
        окне целиком, чтобы пользователь видел, куда попала выгрузка.
        """
        super().__init__(master)
        self._filepath = Path(filepath)
        self.title("Выгрузка в Excel")
        self.geometry(f"{_WIDTH}x{_HEIGHT}")
        self.resizable(False, False)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 6))
        ctk.CTkLabel(
            header,
            text="Файл Excel сохранён",
            anchor="w",
            font=("Segoe UI", 15, "bold"),
            text_color=theme.STATUS_COLORS["ONLINE"]["text"],
        ).pack(side="left")

        self._path_entry = ctk.CTkEntry(
            self,
            height=30,
            fg_color=theme.SURFACE,
            border_color=theme.BORDER,
        )
        self._path_entry.pack(fill="x", padx=16, pady=(0, 12))
        self._path_entry.insert(0, str(self._filepath))
        self._path_entry.configure(state="readonly")

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Закрыть",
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
            text="Открыть папку",
            width=150,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_folder,
        ).pack(side="right", padx=(0, 8))
        ctk.CTkButton(
            footer,
            text="Открыть файл",
            width=150,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._open_file,
        ).pack(side="right", padx=(0, 8))

        self.after(_MODAL_DELAY_MS, self._make_modal)

    def _make_modal(self) -> None:
        """Захватить фокус окна (модальный режим) и поднять его наверх."""
        self.grab_set()
        self.lift()
        self.focus_force()

    def _open_file(self) -> None:
        """Открыть сохранённый XLSX-файл в Excel и закрыть окно.

        Если ассоциация `.xlsx` не настроена или файл уже удалён из
        каталога отчётов, `os.startfile` выбрасывает `OSError`: окно
        остаётся открытым, а пользователь видит сообщение об ошибке.
        """
        try:
            os.startfile(str(self._filepath))
        except OSError as exc:
            messagebox.showerror(
                "Выгрузка в Excel",
                f"Не удалось открыть файл:\n{self._filepath}\n\n{exc}",
                parent=self,
            )
            return
        self.destroy()

    def _open_folder(self) -> None:
        """Открыть проводник с выделением файла и закрыть окно.

        В Windows используется `explorer /select,` — файл подсвечивается в
        своей папке. Если explorer не запустился (`OSError`), открывается
        сам каталог выгрузки через `os.startfile`.
        """
        starter = getattr(os, "startfile", None)
        if os.name == "nt":
            try:
                subprocess.Popen(
                    ["explorer", "/select,", str(self._filepath)]
                )
            except OSError:
                if starter is not None:
                    starter(str(self._filepath.parent))
        elif starter is not None:
            starter(str(self._filepath.parent))
        self.destroy()
