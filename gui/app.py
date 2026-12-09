# gui/app.py
"""Главное окно PrintDoctor: единое окно с боковой навигацией.

Модуль реализует единое окно PrintDoctor: вместо разрозненных модальных
окон приложение показывает одно окно с левой панелью навигации (~210 px) и
областью содержимого, которая переключает четыре представления без
открытия дополнительных top-level окон:

* «Реестр принтеров» (`RegistryView`) — стартовая страница;
* «Сканер и Стенд» (`ScannerView`);
* «Аналитика и Отчёты» (`AnalyticsView`);
* «Настройки» (`SettingsView`).

Во время фоновых операций прогресс показывается не в отдельной нижней
строке, а компактными индикаторами в заголовках карточек: полоса и
подпись `Готово` / `Опрос: X / Y` в «Корпоративном поиске» (`ScannerView`)
и рядом с кнопкой «Обновить базу» (`RegistryView`). Щелчок левой кнопкой
мыши по любому из этих индикаторов открывает лёгкий диалог
`ScanLogDialog` с журналом событий (он же доступен кнопкой
«Журнал событий» в боковой панели).

Все сетевые операции выполняются в отдельном потоке с циклом `asyncio`.
Отмена глобальная: `threading.Event` общий для всех режимов, поэтому любая
активная кнопка запуска превращается в «Остановить» и сканирование
завершается с сохранением уже собранных снимков. `print()` и `input()` не
используются.

Горячие клавиши `Ctrl+C` / `Ctrl+V` / `Ctrl+X` / `Ctrl+A` работают в
полях ввода (`CTkEntry`, `CTkTextbox`) независимо от раскладки: обработчик
`_on_ctrl_keypress` определяет клавишу по физическому коду Windows и
генерирует стандартные виртуальные события Tk, поэтому в русской
раскладке копирование и вставка не «залипают».
"""

from __future__ import annotations

import asyncio
import ctypes
import sqlite3
import sys
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tkinter import TclError, messagebox, ttk
from typing import Any

import customtkinter as ctk
from PIL import Image

from config.settings import (
    APP_ICON_FILE,
    APP_LOGO_FILE,
    APP_NAME,
    DB_FILE_PATH,
    IS_FALLBACK_WORK_DIR,
    WORK_DIR,
)
from config.user_settings import (
    UserSettings,
    load_user_settings,
    save_user_settings,
)
from connectors.collector import collect_fleet_gently
from connectors.registry import load_offices_table
from gui import theme
from gui.views import (
    AnalyticsView,
    PrinterCardDialog,
    RegistryView,
    ScannerView,
    SettingsView,
)
from storage.db import init_db

# Идентификатор приложения Windows (`AppUserModelID`): с ним панель задач
# группирует окно под иконкой PrintDoctor, а не под иконкой Python.
_APP_USER_MODEL_ID: str = "PrintDoctor.Desktop.1"

# Ширина боковой панели навигации, px.
_SIDEBAR_WIDTH: int = 210

# Период опроса результата фоновой операции из главного потока, мс.
_POLL_DELAY_MS: int = 120

# Предел строк сырого журнала сканирования.
_LOG_LIMIT: int = 600

# Флаг тихого сбора парка без окна Tk: `PrintDoctor.exe --silent-collect`
# запускается «Планировщиком заданий» Windows и не требует рабочего стола.
_SILENT_COLLECT_FLAG: str = "--silent-collect"

# Имя файла журнала тихого сбора в каталоге отчётов (`reports/`).
_SILENT_COLLECT_LOG: str = "silent_collect.log"

# Названия представлений и иконки панели навигации.
_VIEW_REGISTRY: str = "Реестр принтеров"
_VIEW_SCANNER: str = "Сканер и Стенд"
_VIEW_ANALYTICS: str = "Аналитика и Отчёты"
_VIEW_SETTINGS: str = "Настройки"
_NAV_ITEMS: tuple[tuple[str, str], ...] = (
    (_VIEW_REGISTRY, "registry"),
    (_VIEW_SCANNER, "scanner"),
    (_VIEW_ANALYTICS, "analytics"),
    (_VIEW_SETTINGS, "settings"),
)

# Маска состояния Ctrl в событии клавиатуры Tk (`event.state & 0x4`).
_CTRL_STATE_MASK: int = 0x4

# Физические коды клавиш Windows (`event.keycode`) → виртуальные события Tk.
_CTRL_VIRTUAL_EVENTS: dict[int, str] = {
    65: "<<SelectAll>>",
    67: "<<Copy>>",
    86: "<<Paste>>",
    88: "<<Cut>>",
}

# Латинские keysym клавиш: в этой раскладке Tk обрабатывает Ctrl сам,
# поэтому повторная генерация виртуального события дала бы двойную вставку.
_CTRL_LATIN_KEYSYMS: frozenset[str] = frozenset(
    {"a", "c", "v", "x", "A", "C", "V", "X"}
)


def _configure_taskbar_identity() -> None:
    """Задать Windows `AppUserModelID` до создания окна приложения.

    Без явного идентификатора панель задач и меню «Пуск» группируют окно
    Python-процесса и показывают иконку интерпретатора. Вызов выполняется
    только на Windows и безопасно пропускается, если Win32 API недоступен
    (`AttributeError`) или вызов завершился ошибкой (`OSError`).
    """
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            _APP_USER_MODEL_ID
        )
    except (AttributeError, OSError):
        return


def _load_app_logo() -> ctk.CTkImage | None:
    """Загрузить мини-логотип 32×32 px для заголовка боковой панели.

    Логотип берётся из `APP_LOGO_FILE` (`assets/icons/logo_32.png`). Если
    файл отсутствует (сборка без ресурсов) или повреждён, возвращается
    `None`, и заголовок «PrintDoctor» показывается без картинки.
    """
    try:
        with Image.open(APP_LOGO_FILE) as source:
            logo = source.convert("RGBA").copy()
    except (OSError, ValueError):
        return None
    return ctk.CTkImage(light_image=logo, dark_image=logo, size=(32, 32))



class ScanLogDialog(ctk.CTkToplevel):
    """Лёгкий просмотр «Журнала событий» приложения."""

    def __init__(
        self,
        master: ctk.CTk,
        lines_provider: Callable[[], list[str]],
    ) -> None:
        """Создать окно журнала и показать накопленные строки сканирования."""
        super().__init__(master)
        self._lines_provider = lines_provider
        self.title("Журнал событий")
        self.geometry("820x560")
        self.minsize(640, 420)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(12, 6))
        ctk.CTkLabel(
            header,
            text="Журнал событий",
            anchor="w",
            font=("Segoe UI", 15, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")

        self._box = ctk.CTkTextbox(
            self,
            fg_color=theme.SURFACE,
            border_color=theme.BORDER,
            border_width=1,
            wrap="none",
            font=("Consolas", 11),
        )
        self._box.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Закрыть",
            width=120,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self.destroy,
        ).pack(side="right")
        ctk.CTkButton(
            footer,
            text="Обновить",
            width=140,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self.reload,
        ).pack(side="right", padx=(0, 8))

        self.reload()

    def reload(self) -> None:
        """Перерисовать журнал по актуальному списку строк."""
        lines = self._lines_provider()
        self._box.configure(state="normal")
        self._box.delete("1.0", "end")
        self._box.insert(
            "1.0", "\n".join(lines) if lines else "Журнал пуст"
        )
        self._box.configure(state="disabled")
        self._box.see("end")

    def append_line(self, line: str) -> None:
        """Дописать строку в открытое окно журнала без полной перерисовки."""
        self._box.configure(state="normal")
        self._box.insert("end", f"\n{line}")
        self._box.configure(state="disabled")
        self._box.see("end")


class PrintDoctorApp(ctk.CTk):
    """Единое окно PrintDoctor: боковая навигация и четыре представления."""

    def __init__(self) -> None:
        """Создать окно, боковую панель, представления и фоновый цикл.

        Если база данных недоступна и резервный путь по умолчанию тоже не
        открывается, окно уничтожается без traceback, а `main()` не
        запускает `mainloop()`: пользователь видит только сообщение об
        ошибке.
        """
        super().__init__()
        self._startup_failed: bool = False
        self._settings: UserSettings = load_user_settings()
        theme.apply_appearance(self._settings.theme)

        self.title(f"{APP_NAME} — диагностика парка принтеров")
        self.geometry("1460x900")
        self.minsize(1240, 760)
        self.configure(fg_color=theme.BACKGROUND)
        self._apply_window_icon()

        self._style = ttk.Style()
        theme.apply_treeview_theme(self._style, self._settings.theme)

        self._cancel_event = threading.Event()
        self._task_running: bool = False
        self._log_lines: list[str] = []
        self._log_dialog: ScanLogDialog | None = None
        self._current_view: str = _VIEW_REGISTRY
        self._status_text: str = "Готово"
        self._status_color: tuple[str, str] = theme.TEXT_MUTED

        self._loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()

        if not self._prepare_database():
            self._startup_failed = True
            self.destroy()
            return

        self._build_layout()
        self._log_work_dir()
        self.bind_all("<Control-KeyPress>", self._on_ctrl_keypress)
        self._start_async_loop()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    @property
    def startup_failed(self) -> bool:
        """Показать, что приложение не смогло открыть базу при старте."""
        return self._startup_failed

    def _apply_window_icon(self) -> None:
        """Установить иконку окна и панели задач из `APP_ICON_FILE`.

        Ошибки чтения `.ico` (нет файла в сборке, неверный формат) не
        мешают запуску: окно открывается со стандартной иконкой Tk.
        """
        try:
            self.iconbitmap(str(APP_ICON_FILE))
        except (OSError, TclError):
            return

    def _log_work_dir(self) -> None:
        """Сообщить в «Журнал событий» о резервном рабочем каталоге.

        Когда каталог программы защищён от записи (архив распакован в
        `C:\\Program Files (x86)` или на диск только для чтения),
        `config.settings` переносит базу, настройки, отчёты и мануалы в
        профиль пользователя. Строка в журнале объясняет инженеру, где
        искать рабочие файлы, поэтому путь не приходится угадывать.
        """
        if not IS_FALLBACK_WORK_DIR:
            return
        self.log_line(
            "Папка программы защищена от записи — рабочие данные "
            f"сохраняются в профиль пользователя: {WORK_DIR}"
        )

    def _prepare_database(self) -> bool:
        """Открыть базу приложения и вернуть признак успешного старта.

        Если пользовательская база (например, на сетевом диске) не
        открывается, приложение возвращается к базе по умолчанию рядом с
        `.exe` и сохраняет исправленный путь в файл настроек. Когда
        недоступна и она, показывается сообщение об ошибке, и приложение
        закрывается без traceback.
        """
        try:
            init_db()
            return True
        except (OSError, sqlite3.Error) as exc:
            default_path = str(DB_FILE_PATH)
            if str(self._settings.db_path) == default_path:
                messagebox.showerror(
                    APP_NAME,
                    "Не удалось открыть базу данных принтеров:\n"
                    f"{default_path}\n\n{exc}",
                    parent=self,
                )
                return False

            fallback = replace(self._settings, db_path=default_path)
            try:
                save_user_settings(fallback)
                init_db()
            except (OSError, sqlite3.Error) as fallback_exc:
                messagebox.showerror(
                    APP_NAME,
                    "Не удалось открыть пользовательскую базу:\n"
                    f"{self._settings.db_path}\n{exc}\n\n"
                    "База по умолчанию тоже недоступна:\n"
                    f"{default_path}\n{fallback_exc}",
                    parent=self,
                )
                return False

            self._settings = fallback
            self.log_line(
                f"База недоступна ({exc}); включена база по умолчанию: "
                f"{default_path}"
            )
            return True

    @property
    def task_running(self) -> bool:
        """Показать, выполняется ли сейчас фоновая задача сканирования."""
        return self._task_running

    def _build_layout(self) -> None:
        """Собрать боковую панель и область представлений."""
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()

        self._content = ctk.CTkFrame(self, fg_color="transparent")
        self._content.grid(row=0, column=1, sticky="nsew", padx=16, pady=16)
        self._content.grid_rowconfigure(0, weight=1)
        self._content.grid_columnconfigure(0, weight=1)

        self._build_views()
        self.show_view(_VIEW_REGISTRY)
        self.set_status("Готово")

    def _build_sidebar(self) -> None:
        """Создать левую панель с названием и кнопками разделов."""
        sidebar = ctk.CTkFrame(
            self,
            width=_SIDEBAR_WIDTH,
            corner_radius=0,
            fg_color=theme.SURFACE,
        )
        sidebar.grid(row=0, column=0, sticky="nsw")
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(5, weight=1)

        header = ctk.CTkFrame(sidebar, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(18, 14))
        self._logo_image = _load_app_logo()
        if self._logo_image is not None:
            ctk.CTkLabel(
                header,
                text="",
                image=self._logo_image,
                width=32,
                height=32,
            ).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(
            header,
            text=APP_NAME,
            anchor="w",
            font=("Segoe UI", 20, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")

        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        for index, (name, icon) in enumerate(_NAV_ITEMS, start=1):
            button = ctk.CTkButton(
                sidebar,
                text=f"  {name}",
                image=theme.load_icon(icon),
                compound="left",
                anchor="w",
                height=40,
                corner_radius=8,
                fg_color="transparent",
                hover_color=theme.BORDER,
                text_color=theme.TEXT_PRIMARY,
                font=("Segoe UI", 12),
                command=lambda value=name: self.show_view(value),
            )
            button.grid(row=index, column=0, sticky="ew", padx=10, pady=3)
            self._nav_buttons[name] = button

        ctk.CTkButton(
            sidebar,
            text="  Журнал событий",
            image=theme.load_icon("folder"),
            compound="left",
            anchor="w",
            height=34,
            corner_radius=8,
            fg_color="transparent",
            hover_color=theme.BORDER,
            text_color=theme.TEXT_MUTED,
            font=("Segoe UI", 11),
            command=self.open_log_dialog,
        ).grid(row=6, column=0, sticky="ew", padx=10, pady=(0, 16))

    def _build_views(self) -> None:
        """Создать четыре представления и скрыть все, кроме реестра."""
        self._registry = RegistryView(self._content, self)
        self._scanner = ScannerView(self._content, self)
        self._analytics = AnalyticsView(self._content, self)
        self._settings_view = SettingsView(self._content, self)

        self._views: dict[str, ctk.CTkFrame] = {
            _VIEW_REGISTRY: self._registry,
            _VIEW_SCANNER: self._scanner,
            _VIEW_ANALYTICS: self._analytics,
            _VIEW_SETTINGS: self._settings_view,
        }
        for view in self._views.values():
            view.grid(row=0, column=0, sticky="nsew")
            view.grid_remove()

    def _on_ctrl_keypress(self, event: Any) -> str | None:
        """Продублировать `Ctrl+C/V/X/A` виртуальными событиями Tk.

        В русской раскладке клавиши `C`, `V`, `X`, `A` дают кириллические
        keysym (`Cyrillic_es`, `Cyrillic_em` и т. п.), поэтому стандартные
        привязки Tk не срабатывают и копирование в `CTkEntry` /
        `CTkTextbox` не работает. Обработчик определяет клавишу по
        физическому коду Windows (`event.keycode`), когда удерживается
        Ctrl (маска `0x4`), и генерирует соответствующее виртуальное
        событие у виджета под фокусом. В латинской раскладке событие уже
        обработано штатной привязкой, поэтому обработчик его не повторяет.
        """
        if not int(event.state) & _CTRL_STATE_MASK:
            return None

        virtual_event = _CTRL_VIRTUAL_EVENTS.get(int(event.keycode))
        if virtual_event is None:
            return None
        if str(event.keysym) in _CTRL_LATIN_KEYSYMS:
            return None

        generate = getattr(event.widget, "event_generate", None)
        if not callable(generate):
            return None
        generate(virtual_event)
        return "break"

    def _refresh_nav(self) -> None:
        """Подсветить кнопку активного раздела боковой панели."""
        for name, button in self._nav_buttons.items():
            active = name == self._current_view
            button.configure(
                fg_color=theme.ACCENT if active else "transparent",
                text_color=theme.ON_ACCENT if active else theme.TEXT_PRIMARY,
            )

    def show_view(self, name: str) -> None:
        """Показать выбранное представление и обновить его данные."""
        view = self._views.get(name)
        if view is None:
            return

        for key, item in self._views.items():
            if key == name:
                item.grid()
            else:
                item.grid_remove()
        self._current_view = name
        self._refresh_nav()

        refresh = getattr(view, "refresh", None)
        if callable(refresh):
            refresh()

    def open_registry_branch(self, office_code: str) -> None:
        """Открыть «Реестр принтеров» с фильтром по коду филиала.

        Используется двойным щелчком по строке «Светофора здоровья
        филиалов» в аналитике: реестр показывается и перечитывает базу,
        после чего `RegistryView.focus_branch` переключает фильтр на
        «Все» и подставляет `office_code` в строку живого поиска.
        """
        self.show_view(_VIEW_REGISTRY)
        self._registry.focus_branch(office_code)

    def set_status(self, text: str, error: bool = False) -> None:
        """Обновить состояние задачи в заголовках карточек представлений."""
        self._status_text = text
        self._status_color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._paint_status()

    def _paint_status(self) -> None:
        """Передать текст и цвет состояния всем индикаторам представлений."""
        for view in self._status_views():
            update = getattr(view, "set_task_status", None)
            if callable(update):
                update(self._status_text, self._status_color)

    def _status_views(self) -> tuple[Any, ...]:
        """Вернуть представления с компактным индикатором состояния."""
        views: list[Any] = []
        for name in ("_scanner", "_registry"):
            view = getattr(self, name, None)
            if view is not None:
                views.append(view)
        return tuple(views)

    def set_progress(self, value: float) -> None:
        """Обновить полосы прогресса в заголовках карточек представлений."""
        normalized = min(max(float(value), 0.0), 1.0)
        for view in self._status_views():
            update = getattr(view, "set_task_progress", None)
            if callable(update):
                update(normalized)

    def log_line(self, text: str) -> None:
        """Добавить строку в «Журнал событий»."""
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {text}"
        self._log_lines.append(line)
        if len(self._log_lines) > _LOG_LIMIT:
            del self._log_lines[: len(self._log_lines) - _LOG_LIMIT]
        dialog = self._log_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.append_line(line)

    def open_log_dialog(self) -> None:
        """Открыть лёгкий диалог «Журнал событий»."""
        dialog = self._log_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.reload()
            dialog.focus_force()
            return
        self._log_dialog = ScanLogDialog(self, lambda: list(self._log_lines))

    def begin_task(self, text: str) -> threading.Event:
        """Начать фоновую задачу: сбросить отмену и показать статус."""
        self._cancel_event.clear()
        self._task_running = True
        self.set_status(text)
        self._status_color = theme.status_colors("WARNING")["text"]
        self._paint_status()
        self.set_progress(0.0)
        self.log_line(text)
        return self._cancel_event

    def end_task(self, text: str) -> None:
        """Завершить фоновую задачу и показать итоговое сообщение."""
        self._task_running = False
        self.set_status(text)
        self.set_progress(1.0)
        self.log_line(text)

    def open_printer_card(
        self,
        device_key: str | None = None,
        snapshot: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> PrinterCardDialog:
        """Открыть карточку принтера из базы либо по снимку стенда."""
        return PrinterCardDialog(
            self,
            device_key=device_key,
            snapshot=snapshot,
            events=events,
            submit_coroutine=self.submit_coroutine,
            run_coroutine=self.run_coroutine,
            on_changed=self._on_card_changed,
        )

    def _on_card_changed(self) -> None:
        """Обновить представления после правки заметки или отметки о ТО."""
        self.database_changed()

    def database_changed(self, origin: Any = None) -> None:
        """Перечитать базу в реестре и аналитике после изменения данных."""
        for view in (self._registry, self._analytics):
            if view is origin:
                continue
            refresh = getattr(view, "refresh", None)
            if callable(refresh):
                refresh()

    def apply_theme(self, mode: str) -> None:
        """Применить тему оформления к окну, таблицам и представлениям."""
        normalized = theme.apply_appearance(mode)
        theme.apply_treeview_theme(self._style, normalized)
        for view in self._views.values():
            apply = getattr(view, "apply_theme", None)
            if callable(apply):
                apply()
        label = "Светлая" if normalized == theme.MODE_LIGHT else "Тёмная"
        self.set_status(f"Тема оформления: {label}")

    def on_settings_saved(self, settings: UserSettings) -> None:
        """Применить сохранённые настройки к текущему сеансу работы."""
        self._settings = settings
        try:
            init_db()
        except (OSError, sqlite3.Error) as exc:
            self.set_status(f"Настройки: ошибка базы — {exc}", error=True)
            return

        self.on_offices_reloaded()
        self.set_status(
            f"Настройки применены · база: {settings.db_path} · "
            f"отчёты: {settings.reports_dir}"
        )

    def on_offices_reloaded(self) -> None:
        """Перечитать реестр офисов и обновить зависимые представления."""
        self._scanner.reload_offices()
        self._registry.refresh()
        self._analytics.refresh()
        self._settings_view.refresh()
        self.log_line("Реестр офисов перечитан")

    def _start_async_loop(self) -> None:
        """Запустить фоновый поток с отдельным циклом событий `asyncio`."""
        def run() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.run_forever()

        threading.Thread(
            target=run, name="printdoctor-async", daemon=True
        ).start()

    def run_coroutine(
        self,
        coroutine: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
    ) -> None:
        """Выполнить корутину в фоновом цикле и вернуть результат в UI-поток."""
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)

        def poll() -> None:
            if not future.done():
                self.after(_POLL_DELAY_MS, poll)
                return
            try:
                result = future.result()
                on_done(result)
            except Exception as exc:  # noqa: BLE001 - Tkinter-колбэк не должен падать
                self.set_status(f"Ошибка фоновой задачи: {exc}", error=True)
                self.log_line(
                    "Ошибка обработки результата фоновой задачи: "
                    f"{type(exc).__name__}: {exc}"
                )

        self.after(_POLL_DELAY_MS, poll)

    def submit_coroutine(
        self, coroutine: Coroutine[Any, Any, tuple[bool, str]]
    ) -> Future[tuple[bool, str]]:
        """Передать корутину прямой печати в фоновый цикл и вернуть Future."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    def _on_close(self) -> None:
        """Остановить фоновые операции, цикл событий и закрыть приложение.

        Пока выполняется фоновая задача, закрытие подтверждается: отмена
        общего `threading.Event` останавливает сканирование, а уже
        собранные снимки сохраняются.
        """
        if self._task_running and not messagebox.askyesno(
            APP_NAME,
            "Выполняется фоновая задача. Прервать её и закрыть приложение?",
            parent=self,
        ):
            return
        self._cancel_event.set()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self.destroy()


def _append_collect_log(path: Path, lines: list[str]) -> None:
    """Дописать строки журнала тихого сбора в файл UTF-8.

    Каталог отчётов создаётся автоматически. Ошибка записи (`OSError`) не
    прерывает сбор: результаты уже сохранены в базу, а журнал нужен только
    для истории запусков планировщика.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            for line in lines:
                stream.write(f"{line}\n")
    except OSError:
        return


def run_silent_collect() -> int:
    """Опросить офисы реестра без окна Tk и записать итог в журнал.

    Режим включается флагом `--silent-collect` (`PrintDoctor.exe
    --silent-collect` из «Планировщика заданий» Windows) и использует те
    же настройки, что и интерфейс: реестр офисов читается из `offices_file`,
    диапазон адресов и паузы между офисами — из `data/user_settings.json`,
    результаты сохраняются в `db_path` вызовом
    `connectors.collector.collect_fleet_gently`. Окно Tk не создаётся,
    поэтому запуск возможен в сеансе планировщика без рабочего стола, а
    итог дописывается в `reports/silent_collect.log`.

    Возвращается код выхода процесса: `0` — сбор выполнен, `1` — реестр
    офисов пуст или база недоступна.
    """
    settings = load_user_settings()
    log_path = Path(settings.reports_dir) / _SILENT_COLLECT_LOG
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        init_db()
        offices = load_offices_table(Path(settings.offices_file))
    except (OSError, sqlite3.Error, ValueError) as exc:
        _append_collect_log(
            log_path, [f"[{stamp}] Тихий сбор: ошибка — {exc}"]
        )
        return 1

    if not offices:
        message = (
            f"[{stamp}] Тихий сбор: реестр офисов пуст — "
            f"{settings.offices_file}"
        )
        _append_collect_log(log_path, [message])
        return 1

    results = asyncio.run(collect_fleet_gently(offices, concurrency=2))
    online = sum(1 for result in results if result.status == "ONLINE")
    summary = (
        f"[{stamp}] Тихий сбор: офисов {len(offices)} · "
        f"опрошено {len(results)} · ONLINE {online}"
    )
    _append_collect_log(log_path, [summary])
    return 0


def main() -> None:
    """Запустить десктопное приложение PrintDoctor.

    Перед созданием окна задаётся `AppUserModelID` Windows, чтобы панель
    задач и меню «Пуск» брали иконку PrintDoctor. Если база данных не
    открылась даже по резервному пути, окно уже уничтожено, и цикл событий
    Tk не запускается — приложение завершается без traceback.

    При запуске с флагом `--silent-collect` окно не создаётся: выполняется
    тихий сбор парка (`run_silent_collect`), а его код возврата становится
    кодом выхода процесса — это удобно для «Планировщика заданий» Windows.
    """
    if _SILENT_COLLECT_FLAG in sys.argv[1:]:
        raise SystemExit(run_silent_collect())

    _configure_taskbar_identity()
    app = PrintDoctorApp()
    if app.startup_failed:
        return
    app.mainloop()


if __name__ == "__main__":
    main()
