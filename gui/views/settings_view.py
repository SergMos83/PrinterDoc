# gui/views/settings_view.py
"""Представление «Настройки»: тема оформления, данные и параметры опроса.

Модуль содержит `SettingsView` — страницу настроек единого окна:

* переключатель темы **«Светлая» / «Тёмная»** — значение сразу
  сохраняется в `data/user_settings.json` и применяется к интерфейсу и
  таблицам `ttk.Treeview` без перезапуска;
* отображение пути к базе SQLite, каталога отчётов и файла реестра
  офисов;
* кнопка **«Настройка сетей и реестра»**, открывающая модальное окно
  `NetworkRegistryDialog` (форма локации, таблица `offices.csv`, импорт и
  экспорт Excel, шаблон); после правок реестр перечитывается, и
  `ScannerView` сразу видит новые офисы;
* поля паузы между офисами и таймаута быстрой проверки стенда;
* кнопка импорта `offices.csv` (копирует выбранный файл в каталог
  данных и перечитывает реестр офисов).
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path
from tkinter import StringVar, filedialog, messagebox
from typing import TYPE_CHECKING, Any

import customtkinter as ctk

from config.settings import APP_NAME, APP_VERSION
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

if TYPE_CHECKING:
    from gui.app import PrintDoctorApp

# Ширина колонки подписей и высота полей ввода.
_LABEL_WIDTH: int = 260
_ENTRY_HEIGHT: int = 32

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
    """Настройки приложения: тема, пути к данным и параметры опроса."""

    def __init__(self, master: Any, app: PrintDoctorApp) -> None:
        """Создать страницу настроек и заполнить поля текущими значениями."""
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._settings = load_user_settings()
        self._vars: dict[str, StringVar] = {}
        self._network_dialog: NetworkRegistryDialog | None = None

        self._build()
        self._fill(self._settings)

    def _build(self) -> None:
        """Собрать карточки оформления, данных и параметров опроса."""
        self.grid_columnconfigure(0, weight=1)

        self._build_theme_card()
        self._build_paths_card()
        self._build_probe_card()
        self._build_footer()

    def _card(self, row: int, title: str) -> ctk.CTkFrame:
        """Создать карточку-секцию настроек с заголовком."""
        card = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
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
        """Создать карточку с путями к базе, отчётам и реестру офисов."""
        card = self._card(1, "Данные приложения")
        rows = (
            ("База принтеров (SQLite):", "db_path"),
            ("Каталог отчётов и сводок:", "reports_dir"),
            ("Реестр офисов (CSV):", "offices_file"),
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
            entry = ctk.CTkEntry(
                card,
                textvariable=variable,
                height=_ENTRY_HEIGHT,
                fg_color=theme.BACKGROUND,
                border_color=theme.BORDER,
            )
            entry.grid(row=index, column=1, sticky="ew", pady=3)
            entry.configure(state="readonly")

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

    def _build_probe_card(self) -> None:
        """Создать карточку параметров опроса: пауза и таймаут."""
        card = self._card(2, "Параметры опроса")
        rows = (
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

        ctk.CTkLabel(
            card,
            text=(
                "Таймаут используется локальным стендом: короткое значение "
                "ускоряет поиск в подсети, длинное — точнее для медленной сети."
            ),
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=680,
        ).grid(
            row=4,
            column=0,
            columnspan=2,
            sticky="w",
            padx=14,
            pady=(6, 12),
        )

    def _build_footer(self) -> None:
        """Создать строку состояния, кнопку сохранения и подпись версии."""
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=3, column=0, sticky="ew")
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
            self,
            text=_BRAND_LINE,
            anchor="w",
            font=("Segoe UI", 9),
            text_color=theme.TEXT_MUTED,
        ).grid(row=4, column=0, sticky="w", pady=(6, 0))

    def _fill(self, settings: UserSettings) -> None:
        """Заполнить поля страницы значениями настроек."""
        self._vars["db_path"].set(settings.db_path)
        self._vars["reports_dir"].set(settings.reports_dir)
        self._vars["offices_file"].set(settings.offices_file)
        self._vars["gentle_delay_min"].set(f"{settings.gentle_delay_min:g}")
        self._vars["gentle_delay_max"].set(f"{settings.gentle_delay_max:g}")
        self._vars["scan_timeout"].set(f"{settings.scan_timeout:g}")
        self._theme_switch.set(THEME_LABELS.get(settings.theme, _THEME_VALUES[1]))

    def refresh(self) -> None:
        """Перечитать настройки с диска и обновить поля страницы."""
        self._settings = load_user_settings()
        self._fill(self._settings)

    def _collect(self) -> UserSettings:
        """Прочитать поля страницы и вернуть проверенные настройки.

        Проверяется неотрицательность паузы, порядок «минимум ≤ максимум»
        и положительный таймаут проверки адреса. При нарушении
        выбрасывается `ValueError` с русским текстом для `messagebox`.
        """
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

        return replace(
            self._settings,
            gentle_delay_min=delay_min,
            gentle_delay_max=delay_max,
            scan_timeout=scan_timeout,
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

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать результат сохранения настроек или импорта файла."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._footer_status.configure(text=text, text_color=color)
