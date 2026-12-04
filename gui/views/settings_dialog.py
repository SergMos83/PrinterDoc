# gui/views/settings_dialog.py
"""Окно «Настройки»: пути к данным и параметры тихого сбора парка.

Модуль содержит `SettingsDialog` — немодальное окно `CTkToplevel`, которое
правит `data/user_settings.json`: файл базы принтеров (SQLite), каталог
текстовых отчётов и сводок Excel, реестр офисов CSV, начальный последний
октет подсети, количество опрашиваемых адресов и диапазон паузы между
офисами.

Кнопка «Обзор…» открывает стандартные диалоги выбора файла или папки,
«Сохранить» проверяет значения и записывает настройки через
`save_user_settings`, «Сбросить по умолчанию» возвращает значения
`default_user_settings`. После сохранения вызывается подписка `on_saved`,
поэтому главное окно сразу перечитывает реестр офисов и базу.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from tkinter import StringVar, filedialog, messagebox

import customtkinter as ctk

from config.user_settings import (
    USER_SETTINGS_PATH,
    UserSettings,
    default_user_settings,
    load_user_settings,
    save_user_settings,
)
from gui import theme

# Ширина колонки подписей и высота полей ввода.
_LABEL_WIDTH: int = 240
_ENTRY_HEIGHT: int = 30

# Заголовок окна и подсказки к числовым полям.
_TITLE: str = "Настройки"
_OCTET_HINT: str = "1–254"
_DELAY_HINT: str = "сек."


def _start_dir(value: str) -> str:
    """Вернуть каталог для стартового выбора файла или папки.

    Если значение уже указывает на существующий каталог, он и
    открывается; иначе используется родительский каталог пути, а при
    пустом значении — домашний каталог пользователя.
    """
    text = value.strip()
    if not text:
        return str(Path.home())
    path = Path(text)
    if path.is_dir():
        return str(path)
    parent = path.parent
    return str(parent) if str(parent) else str(Path.home())


def _parse_int(value: str, title: str) -> int:
    """Разобрать целое число из поля окна или выбросить `ValueError`."""
    text = value.strip()
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f"{title}: ожидается целое число") from exc


def _parse_float(value: str, title: str) -> float:
    """Разобрать дробное число (с точкой или запятой) из поля окна."""
    text = value.strip().replace(",", ".")
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{title}: ожидается число") from exc


class SettingsDialog(ctk.CTkToplevel):
    """Немодальное окно «Настройки» с путями и параметрами сбора."""

    def __init__(
        self,
        master: ctk.CTk,
        on_saved: Callable[[UserSettings], None] | None = None,
    ) -> None:
        """Создать окно настроек, заполнить поля текущими значениями."""
        super().__init__(master)
        self.title(_TITLE)
        self.geometry("900x560")
        self.minsize(760, 520)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._on_saved = on_saved
        self._vars: dict[str, StringVar] = {}

        self._build_header()
        self._build_form()
        self._build_footer()
        self._fill(load_user_settings())

    def _build_header(self) -> None:
        """Создать заголовок окна и строку с путём к файлу настроек."""
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            header,
            text=_TITLE,
            anchor="w",
            font=("Segoe UI", 16, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")

        self._status = ctk.CTkLabel(
            self,
            text=str(USER_SETTINGS_PATH),
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status.pack(fill="x", padx=18)

    def _build_form(self) -> None:
        """Создать поля путей, диапазона адресов и паузы между офисами."""
        form = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        form.pack(fill="both", expand=True, padx=16, pady=(8, 8))
        form.grid_columnconfigure(1, weight=1)

        self._add_path_row(
            form, 0, "Файл базы данных (SQLite):", "db_path", self._browse_db
        )
        self._add_path_row(
            form,
            1,
            "Каталог отчётов и сводок Excel:",
            "reports_dir",
            self._browse_reports_dir,
        )
        self._add_path_row(
            form,
            2,
            "Реестр офисов (CSV):",
            "offices_file",
            self._browse_offices,
        )
        self._add_number_row(
            form, 3, "Начальный последний октет:", "start_octet", _OCTET_HINT
        )
        self._add_number_row(
            form, 4, "Количество адресов на офис:", "scan_count", "адресов"
        )
        self._add_number_row(
            form,
            5,
            "Пауза между офисами, минимум:",
            "gentle_delay_min",
            _DELAY_HINT,
        )
        self._add_number_row(
            form,
            6,
            "Пауза между офисами, максимум:",
            "gentle_delay_max",
            _DELAY_HINT,
        )

        ctk.CTkLabel(
            form,
            text=(
                "Пути можно указывать на сетевую папку: для базы на SMB "
                "автоматически включается безопасный журнал SQLite."
            ),
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=640,
        ).grid(row=7, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 12))

    def _add_path_row(
        self,
        parent: ctk.CTkFrame,
        row: int,
        title: str,
        key: str,
        browse: Callable[[str], None],
    ) -> None:
        """Добавить строку «подпись + поле пути + кнопка обзора»."""
        ctk.CTkLabel(
            parent,
            text=title,
            anchor="w",
            width=_LABEL_WIDTH,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=0, sticky="w", padx=(14, 8), pady=6)

        variable = StringVar(master=self)
        self._vars[key] = variable
        ctk.CTkEntry(
            parent,
            textvariable=variable,
            height=_ENTRY_HEIGHT,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).grid(row=row, column=1, sticky="ew", pady=6)

        ctk.CTkButton(
            parent,
            text="Обзор…",
            width=100,
            height=_ENTRY_HEIGHT,
            fg_color=theme.BORDER,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=lambda: browse(key),
        ).grid(row=row, column=2, sticky="w", padx=(8, 14), pady=6)

    def _add_number_row(
        self,
        parent: ctk.CTkFrame,
        row: int,
        title: str,
        key: str,
        hint: str,
    ) -> None:
        """Добавить строку числового поля с подсказкой о допустимых значениях."""
        ctk.CTkLabel(
            parent,
            text=title,
            anchor="w",
            width=_LABEL_WIDTH,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=0, sticky="w", padx=(14, 8), pady=6)

        variable = StringVar(master=self)
        self._vars[key] = variable
        ctk.CTkEntry(
            parent,
            textvariable=variable,
            width=140,
            height=_ENTRY_HEIGHT,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).grid(row=row, column=1, sticky="w", pady=6)

        ctk.CTkLabel(
            parent,
            text=hint,
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=2, sticky="w", padx=(8, 14), pady=6)

    def _build_footer(self) -> None:
        """Создать кнопки «Сохранить», «Сбросить по умолчанию», «Закрыть»."""
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))

        self._footer_status = ctk.CTkLabel(
            footer,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._footer_status.pack(side="left")

        ctk.CTkButton(
            footer,
            text="Закрыть",
            width=120,
            fg_color="transparent",
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self.destroy,
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Сохранить",
            width=160,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            command=self._save,
        ).pack(side="right", padx=(0, 8))
        ctk.CTkButton(
            footer,
            text="Сбросить по умолчанию",
            width=210,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._reset,
        ).pack(side="right", padx=(0, 8))

    def _browse_db(self, key: str) -> None:
        """Выбрать существующий файл базы принтеров или задать новый путь."""
        current = self._vars[key].get()
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="Файл базы данных принтеров",
            initialdir=_start_dir(current),
            initialfile=Path(current).name or "printdoctor.db",
            defaultextension=".db",
            confirmoverwrite=False,
            filetypes=(("SQLite", "*.db"), ("Все файлы", "*.*")),
        )
        if chosen:
            self._vars[key].set(chosen)

    def _browse_reports_dir(self, key: str) -> None:
        """Выбрать каталог для текстовых отчётов и сводок Excel."""
        current = self._vars[key].get()
        chosen = filedialog.askdirectory(
            parent=self,
            title="Каталог отчётов",
            initialdir=_start_dir(current),
        )
        if chosen:
            self._vars[key].set(chosen)

    def _browse_offices(self, key: str) -> None:
        """Выбрать CSV-реестр офисов."""
        current = self._vars[key].get()
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Реестр офисов",
            initialdir=_start_dir(current),
            filetypes=(("CSV", "*.csv"), ("Все файлы", "*.*")),
        )
        if chosen:
            self._vars[key].set(chosen)

    def _fill(self, settings: UserSettings) -> None:
        """Заполнить поля окна значениями переданных настроек."""
        self._vars["db_path"].set(settings.db_path)
        self._vars["reports_dir"].set(settings.reports_dir)
        self._vars["offices_file"].set(settings.offices_file)
        self._vars["start_octet"].set(str(settings.start_octet))
        self._vars["scan_count"].set(str(settings.scan_count))
        self._vars["gentle_delay_min"].set(f"{settings.gentle_delay_min:g}")
        self._vars["gentle_delay_max"].set(f"{settings.gentle_delay_max:g}")

    def _collect(self) -> UserSettings:
        """Прочитать поля окна и вернуть проверенные настройки.

        Проверяются заполненность путей, диапазон последнего октета
        (`1–254`), положительное количество адресов и порядок пауз
        (максимум не меньше минимума). При нарушении выбрасывается
        `ValueError` с русским текстом для `messagebox.showerror`.
        """
        db_path = self._vars["db_path"].get().strip()
        reports_dir = self._vars["reports_dir"].get().strip()
        offices_file = self._vars["offices_file"].get().strip()
        if not db_path:
            raise ValueError("Укажите путь к файлу базы данных")
        if not reports_dir:
            raise ValueError("Укажите каталог отчётов и сводок Excel")
        if not offices_file:
            raise ValueError("Укажите путь к реестру офисов CSV")

        start_octet = _parse_int(
            self._vars["start_octet"].get(), "Начальный последний октет"
        )
        if not 1 <= start_octet <= 254:
            raise ValueError("Начальный последний октет должен быть 1–254")

        scan_count = _parse_int(
            self._vars["scan_count"].get(), "Количество адресов на офис"
        )
        if scan_count < 1:
            raise ValueError("Количество адресов на офис должно быть не меньше 1")
        if start_octet + scan_count - 1 > 254:
            raise ValueError(
                "Диапазон адресов выходит за пределы подсети: "
                f".{start_octet} + {scan_count} > .254"
            )

        delay_min = _parse_float(
            self._vars["gentle_delay_min"].get(), "Пауза, минимум"
        )
        delay_max = _parse_float(
            self._vars["gentle_delay_max"].get(), "Пауза, максимум"
        )
        if delay_min < 0 or delay_max < 0:
            raise ValueError("Пауза между офисами не может быть отрицательной")
        if delay_max < delay_min:
            raise ValueError(
                "Максимальная пауза не может быть меньше минимальной"
            )

        return UserSettings(
            db_path=db_path,
            reports_dir=reports_dir,
            offices_file=offices_file,
            start_octet=start_octet,
            scan_count=scan_count,
            gentle_delay_min=delay_min,
            gentle_delay_max=delay_max,
        )

    def _save(self) -> None:
        """Проверить поля, сохранить настройки и уведомить главное окно."""
        try:
            settings = self._collect()
        except ValueError as exc:
            messagebox.showerror(_TITLE, str(exc), parent=self)
            return

        try:
            save_user_settings(settings)
        except OSError as exc:
            self._set_status(f"Не удалось сохранить настройки: {exc}", True)
            return

        self._fill(settings)
        self._set_status(f"Настройки сохранены: {USER_SETTINGS_PATH}")
        if self._on_saved is not None:
            self._on_saved(settings)

    def _reset(self) -> None:
        """Вернуть значения по умолчанию и сразу сохранить их в файл."""
        question = "Вернуть все настройки к значениям по умолчанию?"
        if not messagebox.askyesno(_TITLE, question, parent=self):
            return

        defaults = default_user_settings()
        self._fill(defaults)
        try:
            save_user_settings(defaults)
        except OSError as exc:
            self._set_status(f"Не удалось сохранить настройки: {exc}", True)
            return

        self._set_status("Настройки сброшены к значениям по умолчанию")
        if self._on_saved is not None:
            self._on_saved(defaults)

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать результат сохранения в строке над кнопками."""
        color = (
            theme.STATUS_COLORS["OFFLINE"]["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._footer_status.configure(text=text, text_color=color)

