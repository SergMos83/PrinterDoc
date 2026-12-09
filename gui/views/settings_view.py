# gui/views/settings_view.py
"""Представление «Настройки»: тема оформления, данные и параметры опроса.

Модуль содержит `SettingsView` — страницу настроек единого окна:

* переключатель темы **«Светлая» / «Тёмная»** — значение сразу
  сохраняется в `data/user_settings.json` и применяется к интерфейсу и
  таблицам `ttk.Treeview` без перезапуска;
* пути к базе SQLite, каталогу отчётов и файлу реестра офисов с
  кнопками «Обзор...» (`asksaveasfilename` для базы, `askdirectory` для
  отчётов, `askopenfilename` для CSV/Excel); выбранные значения
  сохраняются кнопкой «Сохранить настройки»;
* кнопка **«Настройка сетей и реестра»**, открывающая модальное окно
  `NetworkRegistryDialog` (форма локации, таблица `offices.csv`, импорт и
  экспорт Excel, шаблон); после правок реестр перечитывается, и
  `ScannerView` сразу видит новые офисы;
* блок **«Параметры сетевого сканера»** — восстановленные параметры
  диапазона офисной подсети (первый октет и «Глубина сканирования сети»,
  то есть `start_octet` / `scan_count` в `data/user_settings.json`), пауза
  между офисами, таймаут быстрой проверки стенда и флажок
  **«Очищать таблицу перед новым сканом»** (`auto_clear_scan_table`),
  которым управляется таблица результатов `ScannerView`;
* кнопка импорта `offices.csv` (копирует выбранный файл в каталог
  данных и перечитывает реестр офисов); в той же строке кнопок карточки
  **«Открыть папку с данными»** и **«Открыть папку отчётов»** открывают в
  проводнике Windows каталог активной базы принтеров и текущий каталог
  отчётов (`os.startfile`), создавая папку при необходимости;
* блок **«База Service Manuals»** — количество проиндексированных PDF и
  страниц (`storage.manuals_db.get_manuals_stats`), редактируемые пути к
  папке PDF-мануалов и файлу индекса SQLite FTS5 с кнопками «Обзор...»
  (оба пути можно указать на общую сетевую папку, чтобы библиотека и
  готовый индекс были доступны всем рабочим местам) и кнопки
  «Проиндексировать папку мануалов» / «Открыть папку мануалов».
  Индексация PDF идёт в фоновом потоке (`asyncio.to_thread` через
  `app.run_coroutine`), поэтому интерфейс не замирает: прогресс каждого
  файла показывается полосой и подписью, а результат — счётчиками.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from tkinter import BooleanVar, StringVar, filedialog, messagebox
from typing import TYPE_CHECKING, Any

import customtkinter as ctk

from config.settings import APP_NAME, APP_VERSION, REPORTS_DIR
from config.user_settings import (
    THEME_DARK,
    THEME_LABELS,
    THEME_LIGHT,
    USER_SETTINGS_PATH,
    UserSettings,
    load_user_settings,
    save_user_settings,
)
from gui import theme
from gui.views.network_registry_dialog import NetworkRegistryDialog
from storage.manuals_db import get_manuals_stats, index_manuals_dir

if TYPE_CHECKING:
    from gui.app import PrintDoctorApp

# Ширина колонки подписей и высота полей ввода.
_LABEL_WIDTH: int = 260
_ENTRY_HEIGHT: int = 32

# Период опроса прогресса индексации мануалов из главного потока, мс.
_INDEX_POLL_MS: int = 150

# Подпись кнопки запуска индексации (меняется на время работы).
_INDEX_BUTTON_TEXT: str = "Проиндексировать папку мануалов"


def _format_count(value: Any) -> str:
    """Отформатировать счётчик с пробелами между тысячами."""
    if isinstance(value, bool) or not isinstance(value, int):
        return "0"
    return f"{value:,}".replace(",", " ")

# Подписи переключателя темы.
_THEME_VALUES: tuple[str, ...] = (
    THEME_LABELS[THEME_LIGHT],
    THEME_LABELS[THEME_DARK],
)

# Подпись в самом низу страницы: имя продукта и версия релиза.
_BRAND_LINE: str = f"{APP_NAME} • Версия {APP_VERSION}"


def _parse_int(value: str, title: str) -> int:
    """Разобрать целое число из поля настроек или выбросить `ValueError`."""
    text = value.strip()
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f"{title}: ожидается целое число") from exc


def _parse_float(value: str, title: str) -> float:
    """Разобрать дробное число (с точкой или запятой) из поля настроек."""
    text = value.strip().replace(",", ".")
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{title}: ожидается число") from exc


class SettingsView(ctk.CTkFrame):
    """Настройки приложения: тема, данные, мануалы и параметры опроса."""

    def __init__(self, master: Any, app: PrintDoctorApp) -> None:
        """Создать страницу настроек и заполнить поля текущими значениями."""
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._settings = load_user_settings()
        self._vars: dict[str, StringVar] = {}
        self._network_dialog: NetworkRegistryDialog | None = None
        self._indexing: bool = False
        self._index_progress: tuple[int, int, str] | None = None

        # Карточки страницы прокручиваются: после добавления блока
        # «База Service Manuals» четыре секции не помещаются в окно
        # минимального размера целиком.
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._scroll.grid(row=0, column=0, sticky="nsew")

        self._build()
        self._fill(self._settings)

    def _build(self) -> None:
        """Собрать карточки оформления, данных, мануалов и опроса."""
        self._scroll.grid_columnconfigure(0, weight=1)

        self._build_theme_card()
        self._build_paths_card()
        self._build_manuals_card()
        self._build_scanner_card()
        self._build_footer()

    def _card(self, row: int, title: str) -> ctk.CTkFrame:
        """Создать карточку-секцию настроек с заголовком."""
        card = ctk.CTkFrame(self._scroll, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            card,
            text=title,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(
            row=0,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(10, 6),
        )
        return card

    def _build_theme_card(self) -> None:
        """Создать переключатель светлой и тёмной темы оформления."""
        card = self._card(0, "Оформление")
        ctk.CTkLabel(
            card,
            text="Тема интерфейса:",
            anchor="w",
            width=_LABEL_WIDTH,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", padx=(14, 8), pady=(0, 6))

        self._theme_switch = ctk.CTkSegmentedButton(
            card,
            values=list(_THEME_VALUES),
            command=self._on_theme_change,
            font=("Segoe UI", 11),
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BACKGROUND,
            unselected_hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._theme_switch.grid(row=1, column=1, sticky="w", pady=(0, 6))

        ctk.CTkLabel(
            card,
            text="Смена темы применяется сразу и сохраняется в файл настроек",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(
            row=2,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(0, 12),
        )

    def _build_paths_card(self) -> None:
        """Создать карточку с путями к базе, отчётам и реестру офисов.

        Кнопки «Обзор...» оформлены так же, как в блоке «База Service
        Manuals»: база принтеров выбирается `asksaveasfilename` с
        расширением `.db` и без подтверждения перезаписи (можно указать
        и будущий файл), каталог отчётов — `askdirectory`, реестр офисов
        — `askopenfilename` с фильтром CSV/Excel. Поля остаются
        `readonly`: путь меняется только через диалог, а сохраняется
        кнопкой «Сохранить настройки».

        В нижней строке кнопок рядом с «Настройка сетей и реестра» и
        «Импортировать offices.csv» добавлены **«Открыть папку с
        данными»** и **«Открыть папку отчётов»**: они открывают в
        проводнике каталог активной базы и текущий каталог отчётов, в том
        числе когда данные лежат в профиле пользователя
        (`%LOCALAPPDATA%\\PrintDoctor`), а не рядом с `.exe`.
        """
        card = self._card(1, "Данные приложения")
        rows = (
            ("База принтеров (SQLite):", "db_path", self._browse_db_path),
            (
                "Каталог отчётов и сводок:",
                "reports_dir",
                self._browse_reports_dir,
            ),
            (
                "Реестр офисов (CSV):",
                "offices_file",
                self._browse_offices_file,
            ),
        )
        for index, (title, key, browse) in enumerate(rows, start=1):
            ctk.CTkLabel(
                card,
                text=title,
                anchor="w",
                width=_LABEL_WIDTH,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=index, column=0, sticky="w", padx=(14, 8), pady=3)

            variable = StringVar(master=self)
            self._vars[key] = variable
            entry = ctk.CTkEntry(
                card,
                textvariable=variable,
                height=_ENTRY_HEIGHT,
                fg_color=theme.BACKGROUND,
                border_color=theme.BORDER,
            )
            entry.grid(row=index, column=1, sticky="ew", pady=3)
            entry.configure(state="readonly")
            ctk.CTkButton(
                card,
                text="Обзор...",
                width=110,
                height=_ENTRY_HEIGHT,
                fg_color=theme.SURFACE_ALT,
                hover_color=theme.BORDER,
                text_color=theme.TEXT_PRIMARY,
                command=browse,
            ).grid(row=index, column=2, sticky="e", padx=(6, 14), pady=3)

        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(
            row=4,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(8, 12),
        )
        ctk.CTkButton(
            actions,
            text="Настройка сетей и реестра",
            width=250,
            height=_ENTRY_HEIGHT,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._open_network_dialog,
        ).pack(side="left")
        ctk.CTkButton(
            actions,
            text="Импортировать offices.csv",
            width=250,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._import_offices,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            actions,
            text="Открыть папку с данными",
            width=210,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_data_dir,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            actions,
            text="Открыть папку отчётов",
            width=200,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_reports_dir,
        ).pack(side="left", padx=(8, 0))

    def _build_manuals_card(self) -> None:
        """Создать блок «База Service Manuals»: статистика и индексация.

        Карточка показывает размеры локального FTS5-индекса
        (`get_manuals_stats`), редактируемые пути к папке PDF-мануалов и
        файлу индекса (оба можно указать на сетевой папке) и запускает
        постраничное индексирование PDF в фоновом потоке. Прогресс
        каждого файла обновляется опросом `after`, поэтому главный поток
        Tk не блокируется чтением PDF.
        """
        card = self._card(2, "База Service Manuals")

        ctk.CTkLabel(
            card,
            text="Проиндексировано:",
            anchor="w",
            width=_LABEL_WIDTH,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", padx=(14, 8), pady=3)
        self._manuals_stats_label = ctk.CTkLabel(
            card,
            text="Индекс ещё не создан — запустите индексацию",
            anchor="w",
            font=("Segoe UI", 11, "bold"),
            text_color=theme.TEXT_PRIMARY,
        )
        self._manuals_stats_label.grid(
            row=1,
            column=1,
            columnspan=2,
            sticky="w",
            padx=(0, 14),
            pady=3,
        )

        for row, (title, key, browse) in enumerate(
            (
                (
                    "Папка мануалов (PDF):",
                    "manuals_dir",
                    self._browse_manuals_dir,
                ),
                (
                    "Файл индекса (SQLite FTS5):",
                    "manuals_db_path",
                    self._browse_manuals_db,
                ),
            ),
            start=2,
        ):
            ctk.CTkLabel(
                card,
                text=title,
                anchor="w",
                width=_LABEL_WIDTH,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=row, column=0, sticky="w", padx=(14, 8), pady=3)
            variable = StringVar(master=self)
            self._vars[key] = variable
            ctk.CTkEntry(
                card,
                textvariable=variable,
                height=_ENTRY_HEIGHT,
                fg_color=theme.BACKGROUND,
                border_color=theme.BORDER,
            ).grid(row=row, column=1, sticky="ew", pady=3)
            ctk.CTkButton(
                card,
                text="Обзор...",
                width=110,
                height=_ENTRY_HEIGHT,
                fg_color=theme.SURFACE_ALT,
                hover_color=theme.BORDER,
                text_color=theme.TEXT_PRIMARY,
                command=browse,
            ).grid(row=row, column=2, sticky="e", padx=(6, 14), pady=3)

        ctk.CTkLabel(
            card,
            text=(
                "Оба пути можно указать на общую сетевую папку: библиотека "
                "PDF и готовый индекс будут доступны всем рабочим местам."
            ),
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=680,
        ).grid(
            row=4,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(4, 0),
        )

        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(
            row=5,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(8, 6),
        )
        self._index_button = ctk.CTkButton(
            actions,
            text=_INDEX_BUTTON_TEXT,
            width=280,
            height=_ENTRY_HEIGHT,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._start_indexing,
        )
        self._index_button.pack(side="left")
        ctk.CTkButton(
            actions,
            text="Открыть папку мануалов",
            width=230,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_manuals_dir,
        ).pack(side="left", padx=(8, 0))

        self._index_progress_bar = ctk.CTkProgressBar(
            card,
            height=8,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.ACCENT,
        )
        self._index_progress_bar.grid(
            row=6,
            column=0,
            columnspan=3,
            sticky="ew",
            padx=14,
            pady=(4, 4),
        )
        self._index_progress_bar.set(0)

        self._manuals_status = ctk.CTkLabel(
            card,
            text="",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=820,
        )
        self._manuals_status.grid(
            row=7,
            column=0,
            columnspan=3,
            sticky="w",
            padx=14,
            pady=(0, 12),
        )

        self._refresh_manuals_stats()

    def _build_scanner_card(self) -> None:
        """Создать карточку «Параметры сетевого сканера».

        Здесь восстановлены параметры диапазона офисной подсети, которые
        раньше терялись из интерфейса: первый последний октет
        (`start_octet`) и «Глубина сканирования сети» (`scan_count`) —
        количество последовательных адресов от первого октета. Рядом
        остаются паузы между офисами и таймаут проверки стенда, а флажок
        «Очищать таблицу перед новым сканом» сохраняет
        `auto_clear_scan_table` и управляет поведением таблицы результатов
        `ScannerView`. Вся страница лежит в `CTkScrollableFrame`, поэтому
        блок виден целиком при любой высоте окна.
        """
        card = self._card(3, "Параметры сетевого сканера")
        rows = (
            ("Первый адрес диапазона (последний октет):", "start_octet"),
            ("Глубина сканирования сети (адресов):", "scan_count"),
            ("Пауза между офисами, минимум (сек.):", "gentle_delay_min"),
            ("Пауза между офисами, максимум (сек.):", "gentle_delay_max"),
            ("Таймаут проверки адреса стенда (сек.):", "scan_timeout"),
        )
        for index, (title, key) in enumerate(rows, start=1):
            ctk.CTkLabel(
                card,
                text=title,
                anchor="w",
                width=_LABEL_WIDTH,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=index, column=0, sticky="w", padx=(14, 8), pady=3)

            variable = StringVar(master=self)
            self._vars[key] = variable
            ctk.CTkEntry(
                card,
                textvariable=variable,
                width=140,
                height=_ENTRY_HEIGHT,
                fg_color=theme.BACKGROUND,
                border_color=theme.BORDER,
            ).grid(row=index, column=1, sticky="w", pady=3)

        self._auto_clear_var = BooleanVar(master=self, value=True)
        ctk.CTkCheckBox(
            card,
            text="Очищать таблицу перед новым сканом",
            variable=self._auto_clear_var,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_PRIMARY,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).grid(
            row=6,
            column=0,
            columnspan=2,
            sticky="w",
            padx=14,
            pady=(8, 0),
        )

        ctk.CTkLabel(
            card,
            text=(
                "Глубина сканирования сети — количество последовательных "
                "адресов от первого октета: например, октет .50 и 4 адреса "
                "дадут диапазон .50–.53. Снятый флажок очистки дополняет "
                "таблицу сканера новыми строками, включённый — начинает "
                "каждый опрос с пустой таблицы. Таймаут используется "
                "локальным стендом: короткое значение ускоряет поиск в "
                "подсети, длинное — точнее для медленной сети."
            ),
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=680,
        ).grid(
            row=7,
            column=0,
            columnspan=2,
            sticky="w",
            padx=14,
            pady=(6, 12),
        )

    def _build_footer(self) -> None:
        """Создать строку состояния, кнопку сохранения и подпись версии."""
        footer = ctk.CTkFrame(self._scroll, fg_color="transparent")
        footer.grid(row=4, column=0, sticky="ew")
        self._footer_status = ctk.CTkLabel(
            footer,
            text=f"Файл настроек: {USER_SETTINGS_PATH}",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._footer_status.pack(side="left")
        ctk.CTkButton(
            footer,
            text="Сохранить настройки",
            width=200,
            height=34,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._save,
        ).pack(side="right")

        ctk.CTkLabel(
            self._scroll,
            text=_BRAND_LINE,
            anchor="w",
            font=("Segoe UI", 9),
            text_color=theme.TEXT_MUTED,
        ).grid(row=5, column=0, sticky="w", pady=(6, 0))

    def _fill(self, settings: UserSettings) -> None:
        """Заполнить поля страницы значениями настроек."""
        self._vars["db_path"].set(settings.db_path)
        self._vars["reports_dir"].set(settings.reports_dir)
        self._vars["offices_file"].set(settings.offices_file)
        self._vars["manuals_dir"].set(settings.manuals_dir)
        self._vars["manuals_db_path"].set(settings.manuals_db_path)
        self._vars["start_octet"].set(str(settings.start_octet))
        self._vars["scan_count"].set(str(settings.scan_count))
        self._vars["gentle_delay_min"].set(f"{settings.gentle_delay_min:g}")
        self._vars["gentle_delay_max"].set(f"{settings.gentle_delay_max:g}")
        self._vars["scan_timeout"].set(f"{settings.scan_timeout:g}")
        self._auto_clear_var.set(bool(settings.auto_clear_scan_table))
        self._theme_switch.set(THEME_LABELS.get(settings.theme, _THEME_VALUES[1]))

    def _var_text(self, key: str) -> str:
        """Вернуть обрезанный текст поля настроек либо пустую строку."""
        variable = self._vars.get(key)
        return variable.get().strip() if variable is not None else ""

    def _browse_db_path(self) -> None:
        """Выбрать файл базы принтеров (SQLite) или путь нового файла.

        `asksaveasfilename` с `defaultextension=".db"` и
        `confirmoverwrite=False` позволяет указать как существующую базу,
        так и файл, который создаст `storage.db.init_db` после сохранения
        настроек, — без лишнего вопроса о перезаписи.
        """
        current = Path(self._var_text("db_path") or self._settings.db_path)
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="База принтеров (SQLite)",
            initialdir=str(current.parent),
            initialfile=current.name,
            defaultextension=".db",
            confirmoverwrite=False,
            filetypes=(("SQLite", "*.db"), ("Все файлы", "*.*")),
        )
        if chosen:
            self._vars["db_path"].set(chosen)
            self._set_status(f"Выбрана база принтеров: {chosen}")

    def _browse_reports_dir(self) -> None:
        """Выбрать каталог отчётов и сводок (в том числе на сетевом диске)."""
        current = Path(
            self._var_text("reports_dir") or self._settings.reports_dir
        )
        chosen = filedialog.askdirectory(
            parent=self,
            title="Каталог отчётов и сводок",
            initialdir=str(current),
        )
        if chosen:
            self._vars["reports_dir"].set(chosen)
            self._set_status(f"Выбран каталог отчётов: {chosen}")

    def _browse_offices_file(self) -> None:
        """Выбрать файл реестра офисов (CSV или Excel)."""
        current = Path(
            self._var_text("offices_file") or self._settings.offices_file
        )
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Реестр офисов (CSV)",
            initialdir=str(current.parent),
            filetypes=(
                ("CSV / Excel", "*.csv *.xlsx"),
                ("CSV", "*.csv"),
                ("Все файлы", "*.*"),
            ),
        )
        if chosen:
            self._vars["offices_file"].set(chosen)
            self._set_status(f"Выбран реестр офисов: {chosen}")

    def _manuals_paths(self) -> tuple[Path, Path]:
        """Вернуть папку мануалов и файл индекса из полей карточки.

        Поля отражают и ещё не сохранённые правки, поэтому индексация,
        счётчики и открытие папки работают с актуальными значениями, а
        пустое поле заменяется последней сохранённой настройкой.
        """
        manuals_dir = (
            self._var_text("manuals_dir") or self._settings.manuals_dir
        )
        db_path = (
            self._var_text("manuals_db_path") or self._settings.manuals_db_path
        )
        return Path(manuals_dir), Path(db_path)

    def _browse_manuals_dir(self) -> None:
        """Выбрать папку PDF-мануалов (в том числе на сетевом диске)."""
        current = Path(
            self._var_text("manuals_dir") or self._settings.manuals_dir
        )
        chosen = filedialog.askdirectory(
            parent=self,
            title="Папка сервис-мануалов (PDF)",
            initialdir=str(current),
        )
        if chosen:
            self._vars["manuals_dir"].set(chosen)

    def _browse_manuals_db(self) -> None:
        """Выбрать файл индекса мануалов: готовый на сетевой папке или новый.

        Используется `asksaveasfilename` с отключённым подтверждением
        перезаписи (`confirmoverwrite=False`): можно как указать уже
        собранный индекс на общем диске, так и задать путь к файлу,
        который создастся при индексации. Диалог `askopenfilename`
        применяется, когда файл индекса уже существует, — он привычно
        показывает только файлы `.db`.
        """
        current = Path(
            self._var_text("manuals_db_path") or self._settings.manuals_db_path
        )
        filetypes = (("SQLite FTS5", "*.db"), ("Все файлы", "*.*"))
        if current.is_file():
            chosen = filedialog.askopenfilename(
                parent=self,
                title="Файл индекса мануалов (SQLite FTS5)",
                initialdir=str(current.parent),
                initialfile=current.name,
                filetypes=filetypes,
            )
        else:
            chosen = filedialog.asksaveasfilename(
                parent=self,
                title="Файл индекса мануалов (SQLite FTS5)",
                initialdir=str(current.parent),
                initialfile=current.name,
                defaultextension=".db",
                confirmoverwrite=False,
                filetypes=filetypes,
            )
        if chosen:
            self._vars["manuals_db_path"].set(chosen)

    def refresh(self) -> None:
        """Перечитать настройки с диска и обновить поля страницы."""
        self._settings = load_user_settings()
        self._fill(self._settings)
        self._refresh_manuals_stats()

    def _refresh_manuals_stats(self) -> None:
        """Обновить счётчики проиндексированных PDF, страниц и моделей."""
        _manuals_dir, db_path = self._manuals_paths()
        if not db_path.exists():
            self._manuals_stats_label.configure(
                text="Индекс ещё не создан — запустите индексацию",
                text_color=theme.TEXT_MUTED,
            )
            return
        try:
            stats = get_manuals_stats(db_path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self._manuals_stats_label.configure(
                text=f"Индекс недоступен: {exc}",
                text_color=theme.status_colors("OFFLINE")["text"],
            )
            return

        self._manuals_stats_label.configure(
            text=(
                f"{_format_count(stats.get('pdf_files', 0))} PDF · "
                f"{_format_count(stats.get('pages', 0))} страниц · "
                f"{_format_count(stats.get('models', 0))} моделей"
            ),
            text_color=theme.TEXT_PRIMARY,
        )

    def _start_indexing(self) -> None:
        """Запустить индексацию папки мануалов в фоновом потоке.

        Чтение PDF выполняется `storage.manuals_db.index_manuals_dir` в
        потоке `asyncio.to_thread` через цикл событий приложения
        (`run_coroutine`), поэтому главный поток Tk остаётся отзывчивым.
        Пути берутся из полей карточки: папка PDF-мануалов и файл индекса
        могут лежать на общем сетевом диске. Прогресс файлов забирается
        опросом `_poll_index_progress`, а итог (`_on_index_done`)
        обновляет счётчики индекса и журнал событий.
        """
        if self._indexing:
            self._set_manuals_status("Индексация уже выполняется", error=True)
            return
        manuals_dir, db_path = self._manuals_paths()
        try:
            manuals_dir.mkdir(parents=True, exist_ok=True)
            db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_manuals_status(
                f"Не удалось создать папку мануалов или индекс: {exc}",
                error=True,
            )
            return

        self._indexing = True
        self._index_progress = None
        self._index_button.configure(state="disabled", text="Индексация...")
        self._index_progress_bar.set(0)
        self._set_manuals_status(f"Индексация PDF из {manuals_dir}...")
        self.after(_INDEX_POLL_MS, self._poll_index_progress)
        self._app.run_coroutine(
            self._index_task(manuals_dir, db_path), self._on_index_done
        )

    async def _index_task(
        self, manuals_dir: Path, db_path: Path
    ) -> tuple[dict[str, int] | None, str | None]:
        """Проиндексировать PDF в отдельном потоке и вернуть счётчики."""
        try:
            stats = await asyncio.to_thread(
                index_manuals_dir,
                manuals_dir,
                db_path,
                self._on_index_progress,
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            return None, f"{type(exc).__name__}: {exc}"
        return stats, None

    def _on_index_progress(
        self, index: int, total: int, file_name: str
    ) -> None:
        """Запомнить прогресс индексации, пришедший из рабочего потока.

        Колбэк `index_manuals_dir` вызывается в потоке `asyncio.to_thread`,
        где нельзя трогать виджеты Tk: значение складывается в атрибут, а
        главный поток читает его методом `_poll_index_progress`.
        """
        self._index_progress = (index, total, file_name)

    def _poll_index_progress(self) -> None:
        """Показать прогресс индексации в главном потоке Tk."""
        if not self._indexing or not self.winfo_exists():
            return
        progress = self._index_progress
        if progress is not None:
            index, total, file_name = progress
            share = index / total if total else 0.0
            self._index_progress_bar.set(min(max(share, 0.0), 1.0))
            self._set_manuals_status(
                f"Индексация {index} из {total}: {file_name}"
            )
        self.after(_INDEX_POLL_MS, self._poll_index_progress)

    def _on_index_done(
        self, result: tuple[dict[str, int] | None, str | None]
    ) -> None:
        """Показать итог индексации и обновить счётчики индекса."""
        if not self.winfo_exists():
            return
        self._indexing = False
        self._index_button.configure(
            state="normal", text=_INDEX_BUTTON_TEXT
        )
        stats, error = result
        if error is not None or stats is None:
            self._index_progress_bar.set(0)
            self._set_manuals_status(
                f"Индексация не выполнена: {error or 'нет данных'}",
                error=True,
            )
            return

        self._index_progress_bar.set(1)
        self._refresh_manuals_stats()
        summary = (
            f"Готово: PDF {_format_count(stats.get('pdf_files', 0))}, "
            f"проиндексировано {_format_count(stats.get('indexed', 0))}, "
            f"пропущено {_format_count(stats.get('skipped', 0))}, "
            f"ошибок {_format_count(stats.get('failed', 0))}, "
            f"удалено {_format_count(stats.get('removed', 0))}, "
            f"страниц {_format_count(stats.get('pages', 0))}"
        )
        self._set_manuals_status(summary)
        self._app.log_line(f"Индексация мануалов: {summary}")

    def _open_manuals_dir(self) -> None:
        """Открыть папку PDF-мануалов в проводнике Windows.

        Открывается путь из поля карточки, поэтому работает и для папки
        рядом с `.exe`, и для общей сетевой папки.
        """
        manuals_dir, _db_path = self._manuals_paths()
        try:
            manuals_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_manuals_status(
                f"Не удалось создать папку {manuals_dir}: {exc}", error=True
            )
            return

        opener = getattr(os, "startfile", None)
        if opener is None:
            self._set_manuals_status(
                "Открытие папок доступно только в Windows", error=True
            )
            return
        try:
            opener(str(manuals_dir))
        except OSError as exc:
            self._set_manuals_status(
                f"Не удалось открыть папку: {exc}", error=True
            )
            return
        self._set_manuals_status(f"Открыта папка: {manuals_dir}")

    def _set_manuals_status(self, text: str, error: bool = False) -> None:
        """Показать состояние индексации мануалов под кнопками карточки."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._manuals_status.configure(text=text, text_color=color)

    def _collect(self) -> UserSettings:
        """Прочитать поля страницы и вернуть проверенные настройки.

        Проверяется диапазон офисной подсети: первый последний октет —
        `1–254`, «Глубина сканирования сети» — не меньше одного адреса, а
        сумма октета и глубины не выходит за `.254`. Дополнительно
        проверяются неотрицательность паузы, порядок «минимум ≤ максимум»,
        положительный таймаут проверки адреса и типы путей: база и реестр
        офисов не могут указывать на папку, каталог отчётов и папка
        мануалов — на файл, путь индекса мануалов — на папку. Флажок
        «Очищать таблицу перед новым сканом» переносится в
        `auto_clear_scan_table`. Пути, выбранные кнопками «Обзор...»,
        попадают в возвращаемые настройки и сохраняются в
        `data/user_settings.json`. При нарушении выбрасывается
        `ValueError` с русским текстом для `messagebox`.
        """
        start_octet = _parse_int(
            self._vars["start_octet"].get(), "Первый адрес диапазона"
        )
        if not 1 <= start_octet <= 254:
            raise ValueError(
                "Первый адрес диапазона должен быть в диапазоне 1–254"
            )

        scan_count = _parse_int(
            self._vars["scan_count"].get(), "Глубина сканирования сети"
        )
        if scan_count < 1:
            raise ValueError(
                "Глубина сканирования сети должна быть не меньше 1 адреса"
            )
        if start_octet + scan_count - 1 > 254:
            raise ValueError(
                "Диапазон опроса выходит за пределы подсети: "
                f".{start_octet} + {scan_count} адресов больше .254"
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

        scan_timeout = _parse_float(
            self._vars["scan_timeout"].get(), "Таймаут проверки адреса"
        )
        if scan_timeout <= 0:
            raise ValueError("Таймаут проверки адреса должен быть больше нуля")

        manuals_dir = (
            self._var_text("manuals_dir") or self._settings.manuals_dir
        )
        manuals_db_path = (
            self._var_text("manuals_db_path") or self._settings.manuals_db_path
        )
        db_path = self._var_text("db_path") or self._settings.db_path
        reports_dir = (
            self._var_text("reports_dir") or self._settings.reports_dir
        )
        offices_file = (
            self._var_text("offices_file") or self._settings.offices_file
        )
        # Сетевой путь может быть недоступен — проверяются только те пути,
        # которые существуют локально: папка не должна быть файлом и наоборот.
        if Path(db_path).is_dir():
            raise ValueError("Путь базы принтеров указывает на папку")
        if Path(reports_dir).is_file():
            raise ValueError("Путь каталога отчётов указывает на файл")
        if Path(offices_file).is_dir():
            raise ValueError("Путь реестра офисов указывает на папку")
        if Path(manuals_dir).is_file():
            raise ValueError("Путь папки мануалов указывает на файл")
        if Path(manuals_db_path).is_dir():
            raise ValueError("Путь индекса мануалов указывает на папку")

        return replace(
            self._settings,
            db_path=db_path,
            reports_dir=reports_dir,
            offices_file=offices_file,
            manuals_dir=manuals_dir,
            manuals_db_path=manuals_db_path,
            start_octet=start_octet,
            scan_count=scan_count,
            gentle_delay_min=delay_min,
            gentle_delay_max=delay_max,
            scan_timeout=scan_timeout,
            auto_clear_scan_table=bool(self._auto_clear_var.get()),
        )

    def _on_theme_change(self, selected: str) -> None:
        """Применить и сохранить выбранную тему оформления сразу."""
        mode = (
            THEME_DARK
            if selected == THEME_LABELS[THEME_DARK]
            else THEME_LIGHT
        )
        updated = replace(self._settings, theme=mode)
        try:
            save_user_settings(updated)
        except OSError as exc:
            self._theme_switch.set(
                THEME_LABELS.get(self._settings.theme, _THEME_VALUES[1])
            )
            messagebox.showerror(
                "Настройки",
                "Не удалось сохранить тему оформления:\n"
                f"{USER_SETTINGS_PATH}\n\n{exc}",
                parent=self,
            )
            self._set_status(f"Тема не сохранена: {exc}", error=True)
            return

        self._settings = updated
        self._app.apply_theme(mode)
        self._set_status(f"Тема применена: {THEME_LABELS[mode]}")

    def _save(self) -> None:
        """Проверить и сохранить настройки, применив их к сеансу работы."""
        try:
            settings = self._collect()
        except ValueError as exc:
            messagebox.showerror("Настройки", str(exc), parent=self)
            return

        try:
            save_user_settings(settings)
        except OSError as exc:
            messagebox.showerror(
                "Настройки",
                "Не удалось сохранить файл настроек:\n"
                f"{USER_SETTINGS_PATH}\n\n{exc}",
                parent=self,
            )
            self._set_status(f"Не удалось сохранить настройки: {exc}", True)
            return

        self._settings = settings
        self._fill(settings)
        self._refresh_manuals_stats()
        self._set_status(f"Настройки сохранены: {USER_SETTINGS_PATH}")
        self._app.on_settings_saved(settings)

    def _open_network_dialog(self) -> None:
        """Открыть модальное окно «Настройка сетей и реестра».

        Повторный щелчок по кнопке не создаёт второе окно: уже открытый
        диалог поднимается наверх и получает фокус.
        """
        dialog = self._network_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.deiconify()
            dialog.lift()
            dialog.focus_force()
            return
        self._network_dialog = NetworkRegistryDialog(
            self, on_registry_changed=self._on_registry_changed
        )

    def _on_registry_changed(self) -> None:
        """Перечитать реестр офисов после правок окна сетей и реестра.

        Вызывается диалогом после сохранения `offices.csv`: приложение
        обновляет мультивыбор офисов в `ScannerView`, реестр принтеров и
        аналитику, а страница настроек показывает подтверждение.
        """
        self._app.on_offices_reloaded()
        self._set_status("Реестр офисов обновлён после правки сетей")

    def _import_offices(self) -> None:
        """Импортировать выбранный `offices.csv` и перечитать реестр."""
        current = Path(self._settings.offices_file)
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Импорт реестра офисов",
            initialdir=str(current.parent),
            filetypes=(("CSV", "*.csv"), ("Все файлы", "*.*")),
        )
        if not chosen:
            return

        try:
            current.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(chosen, current)
        except OSError as exc:
            self._set_status(f"Импорт не выполнен: {exc}", error=True)
            return

        self._set_status(f"Реестр офисов импортирован: {current}")
        self._app.on_offices_reloaded()

    def _data_dir_path(self) -> Path:
        """Вернуть каталог данных: папку активной базы принтеров.

        Путь берётся из поля «База принтеров (SQLite)», поэтому кнопка
        «Открыть папку с данными» открывает именно ту папку, где лежит
        `printdoctor.db`: в портативном режиме это `data\\` рядом с
        `.exe`, при защищённой от записи папке программы —
        `%LOCALAPPDATA%\\PrintDoctor\\data`.
        """
        db_path = self._var_text("db_path") or self._settings.db_path
        return Path(db_path).parent

    def _reports_dir_path(self) -> Path:
        """Вернуть каталог отчётов из поля карточки или из настроек."""
        reports_dir = (
            self._var_text("reports_dir") or self._settings.reports_dir
        )
        return Path(reports_dir or REPORTS_DIR)

    def _open_data_dir(self) -> None:
        """Открыть папку с данными приложения в проводнике Windows."""
        self._open_directory(self._data_dir_path())

    def _open_reports_dir(self) -> None:
        """Открыть папку отчётов и сводок в проводнике Windows."""
        self._open_directory(self._reports_dir_path())

    def _open_directory(self, directory: Path) -> None:
        """Создать каталог при необходимости и открыть его в проводнике.

        Папка создаётся до открытия (`mkdir(parents=True,
        exist_ok=True)`): в резервном режиме `reports/` может быть ещё
        пустой. Открытие выполняется `os.startfile`, поэтому на других
        платформах кнопка сообщает об ограничении, а ошибка создания
        папки или запуска проводника (`OSError`) показывается в нижней
        строке страницы.
        """
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_status(
                f"Не удалось создать папку {directory}: {exc}", error=True
            )
            return

        opener = getattr(os, "startfile", None)
        if opener is None:
            self._set_status(
                "Открытие папок доступно только в Windows", error=True
            )
            return
        try:
            opener(str(directory))
        except OSError as exc:
            self._set_status(f"Не удалось открыть папку: {exc}", error=True)
            return
        self._set_status(f"Открыта папка: {directory}")

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать результат сохранения настроек или импорта файла."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._footer_status.configure(text=text, text_color=color)
