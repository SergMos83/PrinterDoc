# gui/views/printer_card_dialog.py
"""Универсальная карточка принтера `PrinterCardDialog`.

Окно работает в двух режимах:

1. **Устройство из базы** (`device_key`) — паспорт, телеметрия и заметки
   читаются из SQLite (`list_devices`, `get_device_latest_report_data`),
   правка комментария сохраняется через `update_device_notes`, а кнопка
   «Выполнено ТО / Замена печки» вызывает `record_fuser_maintenance`.
2. **Снимок со стенда** (`snapshot` + `events`) — карточка показывает
   данные прямого подключения, ничего не записывая в общую базу.

Окно выводит паспорт (`Модель`, `S/N`, `MAC`, `IP`, `Филиал`, `Адрес`,
`Телефон`), уровни расходных материалов, аналитику износа (первой строкой
блока — `Общий пробег (с завода)` из `last_page_count`, далее дневной
пробег, коэффициент нагрузки, остаток ресурса печки и прогноз дней до ТО)
и расшифрованный журнал аппаратных ошибок. Значения паспорта показаны
borderless-полями `CTkEntry` в режиме `readonly`: их можно выделить мышью и
скопировать через `Ctrl+C`, не опасаясь случайной правки. Действия:
«Открыть EWS в браузере», «Печать сервисного листа (RAW 9100)»,
«Сохранить паспорт (HTML)» — после сохранения HTML показывается баннер с
кнопками «Открыть файл» и «Открыть папку». Для устройства из базы в нижней
панели доступна красная кнопка «Удалить устройство»: она подтверждает
удаление через `tkinter.messagebox.askyesno`, вызывает
`storage.db.delete_device`, обновляет представления и закрывает карточку.

Секция **«База знаний и диагностика»** связывает карточку с локальным
индексом PDF-мануалов (`storage.manuals_db`): строка поиска предзаполняется
кодом первой ошибки журнала, а щелчок по строке таблицы аппаратных ошибок
переносит её код в запрос, делает ошибку активной для промпта и сразу
запускает поиск. Пустой запрос не ищется: список совпадений остаётся
пустым, а `build_ai_diagnostic_prompt` получает `manual_snippets=[]`, пока
инженер не введёт код или узел. Кнопка «Найти в мануалах» ищет
совпадения (`search_manuals` с подсказкой модели аппарата, строгой
фильтрацией по модели и каскадом по коду вида `50.4000`) в фоновом
потоке, а результаты показывают файл, номер страницы
и сниппет с кнопкой «Открыть PDF». Пока флажок «Искать по всем мануалам»
снят (по умолчанию), выдача ограничена мануалом самой модели: PDF чужого
аппарата (например, CP4025) не засоряет результаты для `M521dn`. PDF
открывается тем обработчиком `.pdf`, который выбран пользователем в
Windows: программа определяется через `winreg` (`UserChoice` → `ProgId` →
`HKCR\\<ProgId>\\shell\\open\\command`, с откатом на `HKCR\\.pdf`), поэтому
Adobe Acrobat/Reader получает `/A page=N`, SumatraPDF — `-page N`, а
Chromium/Mozilla браузер — ссылку `file:///...#page=N`; для неизвестной
программы и при любой ошибке используется `os.startfile`.
Кнопка **«Скопировать промпт для ИИ»** собирает инженерный промпт
(`build_ai_diagnostic_prompt`) с паспортом аппарата, общим пробегом
(счётчик с завода), кодом ошибки и найденными выдержками и кладёт его в
буфер обмена. Кнопка **«Снять
отпечаток (Debug)»** в нижней панели запускает `save_raw_fingerprint(ip)`
в фоне, сохраняет `reports/fingerprint_<ip>.txt` и предлагает открыть файл.
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import shlex
import sqlite3
import subprocess
import webbrowser
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from tkinter import TclError, messagebox, ttk
from typing import Any

import customtkinter as ctk

from config.error_codes import resolve_error_code
from config.user_settings import load_user_settings
from connectors.ews_hp import save_raw_fingerprint
from connectors.raw_print import send_raw_print
from connectors.registry import OfficeLocation, load_offices_table
from gui import theme
from reporting.builder import build_printer_report
from storage.db import (
    compute_device_health_metrics,
    delete_device,
    get_device_latest_report_data,
    get_period_analytics,
    list_devices,
    record_fuser_maintenance,
    update_device_notes,
)
from storage.manuals_db import build_ai_diagnostic_prompt, search_manuals

# Прочерк для пустых значений карточки.
NO_VALUE: str = "—"

# Окно карточки и период аналитики износа (дней).
# Ширина 1340 px нужна нижней панели: кнопки «Удалить устройство»,
# «Сохранить паспорт (HTML)», «Печать сервисного листа»,
# «Снять отпечаток (Debug)» и «Открыть EWS» вместе с подписью состояния
# помещаются в одну строку без обрезки.
_WINDOW_SIZE: str = "1340x880"
_ANALYTICS_DAYS: int = 30

# Сколько совпадений по PDF-мануалам показывать в «Базе знаний».
_KB_LIMIT: int = 8

# Длина переноса строк сниппетов и подписей секции знаний, px.
_KB_WRAP_LENGTH: int = 780

# Период опроса готовности фоновой печати, мс.
_POLL_DELAY_MS: int = 120

# Сколько последних ошибок журнала показывать в карточке.
_MAX_ERRORS: int = 30

# Префиксы критичных кодов: замятия, ошибки печки, лазера и сканера.
_CRITICAL_PREFIXES: tuple[str, ...] = ("13.", "30.", "50.", "51.", "52.")

# Поля паспорта и блока износа для standalone HTML-паспорта.
_PASSPORT_HTML_FIELDS: tuple[tuple[str, str], ...] = (
    ("model", "Модель"),
    ("serial", "Серийный номер"),
    ("mac", "MAC-адрес"),
    ("ip", "IP-адрес"),
    ("office", "Филиал / Город"),
    ("address", "Адрес"),
    ("phone", "Телефон"),
    ("firmware", "Прошивка"),
)
_WEAR_HTML_FIELDS: tuple[tuple[str, str], ...] = (
    ("total", "Общий пробег (с завода)"),
    ("daily", "Средний пробег в день"),
    ("monthly", "Прогноз в месяц"),
    ("load", "Нагрузка к нормативу"),
    ("tier", "Класс техники"),
    ("fuser_pct", "Остаток ресурса печки"),
    ("fuser_days", "Дней до ТО печки"),
    ("fuser_used", "Пробег с последнего ТО"),
    ("hint", "Рекомендация"),
)

# Идентификаторы чёрного картриджа в снимке состояния.
_BLACK_KEYS: tuple[str, ...] = ("black", "k", "blk")

# Читаемые названия расходных материалов по коду в снимке.
_CONSUMABLE_LABELS: dict[str, str] = {
    "black": "Чёрный картридж",
    "k": "Чёрный картридж",
    "cyan": "Голубой картридж",
    "c": "Голубой картридж",
    "magenta": "Пурпурный картридж",
    "m": "Пурпурный картридж",
    "yellow": "Жёлтый картридж",
    "y": "Жёлтый картридж",
    "drum": "Фотобарабан",
}


def _text(value: Any) -> str:
    """Вернуть строку значения или прочерк для пустых данных."""
    if value is None:
        return NO_VALUE
    text = str(value).strip()
    return text or NO_VALUE


def _format_count(value: Any) -> str:
    """Отформатировать счётчик с пробелами между тысячами."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{int(value):,}".replace(",", " ")


def _format_decimal(value: Any, digits: int = 1) -> str:
    """Показать дробное число с запятой в качестве разделителя."""
    if value is None or isinstance(value, bool):
        return NO_VALUE
    if not isinstance(value, (int, float)):
        return NO_VALUE
    return f"{float(value):.{digits}f}".replace(".", ",")


def _snapshot_pages(snapshot: dict[str, Any]) -> int | None:
    """Достать счётчик страниц из снимка либо из блока `usage`."""
    value = snapshot.get("page_count")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        usage = snapshot.get("usage")
        value = usage.get("total_pages") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _snapshot_toner(snapshot: dict[str, Any]) -> int | None:
    """Достать уровень чёрного тонера (в процентах) из снимка."""
    toner = snapshot.get("toner") or {}
    if not isinstance(toner, dict):
        return None
    for consumable_id, info in toner.items():
        if str(consumable_id).strip().lower() not in _BLACK_KEYS:
            continue
        level = info.get("level") if isinstance(info, dict) else info
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            continue
        return int(level)
    return None


def _toner_state(info: Any) -> str:
    """Вернуть состояние расходного материала из снимка (или прочерк)."""
    if isinstance(info, dict):
        return str(info.get("state") or "").strip() or NO_VALUE
    return NO_VALUE


def _sanitize(value: Any) -> str:
    """Очистить фрагмент имени файла от недопустимых символов Windows."""
    text = str(value or "").strip()
    cleaned = "".join(
        "_" if char in '<>:"/\\|?*' or char.isspace() else char for char in text
    )
    return cleaned.strip("._") or "na"


def _format_timestamp(value: Any) -> str:
    """Показать отметку ISO-8601 в формате `ДД.ММ.ГГГГ ЧЧ:ММ`."""
    text = _text(value)
    if text == NO_VALUE:
        return NO_VALUE
    return text.replace("T", " ")[:16]


# Ветка реестра Windows с фактическим обработчиком `.pdf`: Windows 10/11
# хранит выбор пользователя в HKCU, а не в системной ассоциации HKCR.
_PDF_USER_CHOICE_KEY: str = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts"
    r"\.pdf\UserChoice"
)

# Исполняемые файлы Adobe Acrobat/Reader: страница передаётся ключом `/A`.
_ADOBE_EXECUTABLES: frozenset[str] = frozenset({"acrobat.exe", "acrord32.exe"})

# SumatraPDF открывает страницу параметром `-page N`.
_SUMATRA_EXECUTABLE: str = "sumatrapdf.exe"

# Chromium- и Mozilla-браузеры понимают ссылку `file:///...#page=N`.
_BROWSER_EXECUTABLES: frozenset[str] = frozenset(
    {
        "msedge.exe",
        "chrome.exe",
        "browser.exe",
        "firefox.exe",
        "opera.exe",
        "brave.exe",
    }
)


def _registry_pdf_command() -> str | None:
    """Вернуть команду открытия `.pdf` из реестра Windows.

    Сначала читается выбор пользователя
    (`HKCU\\...\\FileExts\\.pdf\\UserChoice` → `ProgId`), затем команда
    `HKCR\\<ProgId>\\shell\\open\\command`. Если выбор пользователя
    отсутствует или повреждён, используется системная ассоциация —
    `HKCR\\.pdf`. Любая ошибка чтения реестра, отсутствие `winreg` вне
    Windows или пустое значение возвращают `None`: вызывающий код
    открывает файл через `os.startfile`.
    """
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None

    prog_ids: list[str] = []
    for root, key_path, value_name in (
        (winreg.HKEY_CURRENT_USER, _PDF_USER_CHOICE_KEY, "ProgId"),
        (winreg.HKEY_CLASSES_ROOT, ".pdf", ""),
    ):
        try:
            with winreg.OpenKey(root, key_path) as key:
                value, _value_type = winreg.QueryValueEx(key, value_name)
        except OSError:
            continue
        if isinstance(value, str) and value.strip():
            prog_ids.append(value.strip())

    for prog_id in prog_ids:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CLASSES_ROOT,
                f"{prog_id}\\shell\\open\\command",
            ) as key:
                command, _value_type = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if isinstance(command, str) and command.strip():
            return command.strip()
    return None


def _command_executable(command: str) -> str | None:
    """Извлечь путь к исполняемому файлу из команды ассоциации реестра.

    Команда выглядит как `"C:\\Program Files\\...\\AcroRd32.exe" /n "%1"`
    или `C:\\...\\msedge.exe --single-argument %1`. Сначала ищется полный
    путь с буквой диска — регулярное выражение не разрезает путь с
    пробелами, как `shlex`; затем первый токен в кавычках и, наконец,
    `shlex.split` в Windows-режиме (`posix=False` сохраняет обратные
    слэши) для команд вида `viewer.exe "%1"`.
    """
    text = command.strip()
    if not text:
        return None

    match = re.search(
        r'([A-Za-z]:\\[^"]+\.(?:exe|com|bat|cmd))', text, re.IGNORECASE
    )
    if match:
        return match.group(1).strip()
    match = re.search(r'^\s*"([^"]+)"', text)
    if match:
        return match.group(1).strip()

    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = []
    for part in parts:
        candidate = part.strip().strip('"').strip()
        if candidate.lower().endswith((".exe", ".com", ".bat", ".cmd")):
            return candidate
    return None


def _open_pdf_at_page(path: Path, page: int) -> tuple[bool, str]:
    """Открыть PDF на нужной странице обработчиком `.pdf` по умолчанию.

    Программа определяется по команде из реестра (`_registry_pdf_command`):
    Adobe Acrobat/Reader получает `/A page=N`, SumatraPDF — `-page N`,
    Chromium/Mozilla браузер — ссылку `file:///...#page=N`. Для остальных
    программ и при любой ошибке запуска файл открывается через
    `os.startfile`, поэтому кнопка работает и с неизвестным
    просмотрщиком. Возвращает `(успех, текст состояния для карточки)`.
    """
    command = _registry_pdf_command()
    executable = _command_executable(command) if command else None
    if executable:
        name = Path(executable).name.strip().lower()
        try:
            if name in _ADOBE_EXECUTABLES:
                subprocess.Popen(
                    [executable, "/A", f"page={page}", str(path)]
                )
                return True, (
                    f"Открыт мануал: {path.name}, стр. {page} "
                    "(Adobe Acrobat)"
                )
            if name == _SUMATRA_EXECUTABLE:
                subprocess.Popen([executable, "-page", str(page), str(path)])
                return True, (
                    f"Открыт мануал: {path.name}, стр. {page} (SumatraPDF)"
                )
            if name in _BROWSER_EXECUTABLES:
                subprocess.Popen(
                    [executable, f"{path.resolve().as_uri()}#page={page}"]
                )
                return True, (
                    f"Открыт мануал: {path.name}, стр. {page} "
                    f"({Path(executable).name})"
                )
        except (OSError, ValueError):
            # Ошибка запуска обработчика — ниже используется os.startfile.
            pass

    starter = getattr(os, "startfile", None)
    if starter is None:
        return False, "Не удалось открыть PDF: открытие файлов недоступно"
    try:
        starter(str(path))
    except OSError as exc:
        return False, f"Не удалось открыть PDF: {exc}"
    return True, f"Открыт мануал: {path.name} (ассоциация Windows)"


class PrinterCardDialog(ctk.CTkToplevel):
    """Карточка принтера: паспорт, расходники, износ, ошибки и заметки."""

    def __init__(
        self,
        master: ctk.CTk | ctk.CTkToplevel,
        device_key: str | None = None,
        snapshot: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        submit_coroutine: (
            Callable[
                [Coroutine[Any, Any, tuple[bool, str]]],
                Future[tuple[bool, str]],
            ]
            | None
        ) = None,
        run_coroutine: (
            Callable[
                [Coroutine[Any, Any, Any], Callable[[Any], None]],
                None,
            ]
            | None
        ) = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        """Создать карточку устройства из базы либо по снимку стенда.

        `device_key` включает режим устройства из SQLite (заметки и ТО
        сохраняются), `snapshot`/`events` — режим эфемерного снимка со
        стенда. `submit_coroutine` передаёт корутину прямой печати в цикл
        событий приложения, `run_coroutine` — корутины базы знаний и
        «сырого отпечатка» (поиск по мануалам, снятие отпечатка не
        блокируют интерфейс), `on_changed` уведомляет представление об
        изменении базы (после сохранения заметки или отметки о ТО).
        """
        super().__init__(master)
        self._device_key = str(device_key or "").strip() or None
        self._snapshot: dict[str, Any] = dict(snapshot or {})
        self._events: list[dict[str, Any]] = list(events or [])
        self._submit_coroutine = submit_coroutine
        self._run_coroutine = run_coroutine
        self._on_changed = on_changed
        self._device: dict[str, Any] = {}
        self._office: OfficeLocation | None = None
        self._stats: dict[str, Any] = {}
        self._print_future: Future[tuple[bool, str]] | None = None
        self._export_banner: ctk.CTkFrame | None = None
        self._kb_results: list[dict[str, Any]] = []
        # Код ошибки, выбранной в таблице журнала: он попадает в промпт ИИ.
        self._active_error: str | None = None
        self._ip: str = ""

        self.title("Карточка принтера")
        self.geometry(_WINDOW_SIZE)
        self.minsize(900, 660)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        error = self._load_data()
        self._build_header()
        self._build_body()
        self._fill()
        if error is not None:
            self._set_status(error, error=True)

    def _load_data(self) -> str | None:
        """Прочитать устройство из базы или подготовить снимок стенда.

        Возвращает текст ошибки чтения SQLite (`None` при успехе), чтобы
        карточка показала причину, а не пустые поля.
        """
        if self._device_key is not None:
            try:
                stored = get_device_latest_report_data(self._device_key)
                devices = list_devices(include_archived=True)
                analytics = get_period_analytics(days=_ANALYTICS_DAYS)
            except (OSError, sqlite3.Error, ValueError) as exc:
                return f"База принтеров: {exc}"

            self._device = next(
                (
                    item
                    for item in devices
                    if str(item.get("device_key")) == self._device_key
                ),
                {},
            )
            self._stats = next(
                (
                    item
                    for item in analytics.get("devices") or []
                    if str(item.get("device_key")) == self._device_key
                ),
                {},
            )
            if stored is not None:
                ip, snapshot, events = stored
                self._ip = ip
                if not self._snapshot:
                    self._snapshot = snapshot
                if not self._events:
                    self._events = events
            else:
                self._ip = str(self._device.get("last_ip") or "").strip()

        if not self._ip:
            self._ip = self._snapshot_ip()
        self._office = self._find_office()
        return None

    def _build_header(self) -> None:
        """Создать заголовок карточки: модель, адрес и бейдж статуса."""
        header = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=0)
        header.pack(fill="x")

        line = ctk.CTkFrame(header, fg_color="transparent")
        line.pack(fill="x", padx=16, pady=(12, 0))
        self._title_label = ctk.CTkLabel(
            line,
            text=NO_VALUE,
            anchor="w",
            font=("Segoe UI", 18, "bold"),
            text_color=theme.TEXT_PRIMARY,
        )
        self._title_label.pack(side="left")

        self._status_badge = ctk.CTkLabel(
            line,
            text="",
            width=120,
            height=26,
            corner_radius=13,
            font=("Segoe UI", 11, "bold"),
            text_color=theme.TEXT_PRIMARY,
            fg_color=theme.SURFACE_ALT,
        )
        self._status_badge.pack(side="right")

        self._subtitle_label = ctk.CTkLabel(
            header,
            text="",
            anchor="w",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        )
        self._subtitle_label.pack(fill="x", padx=18, pady=(0, 10))

    def _card(self, title: str) -> ctk.CTkFrame:
        """Создать карточку-секцию с заголовком и вернуть её контейнер."""
        card = ctk.CTkFrame(self._body, fg_color=theme.SURFACE, corner_radius=10)
        card.pack(fill="x", padx=16, pady=(0, 10))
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
            columnspan=2,
            sticky="w",
            padx=14,
            pady=(10, 6),
        )
        return card

    def _build_body(self) -> None:
        """Создать прокручиваемую область карточки и её секции."""
        self._body = ctk.CTkScrollableFrame(self, fg_color=theme.BACKGROUND)
        self._body.pack(fill="both", expand=True, pady=(10, 0))

        self._build_passport()
        self._build_consumables()
        self._build_wear()
        self._build_errors()
        self._build_knowledge()
        self._build_notes()

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        self._footer = footer
        self._status_label = ctk.CTkLabel(
            footer,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status_label.pack(side="left")
        ctk.CTkButton(
            footer,
            text="Закрыть",
            width=120,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self.destroy,
        ).pack(side="right")
        self._build_actions(footer)

    def _build_passport(self) -> None:
        """Создать блок паспорта устройства: модель, номера и контакты.

        Значения выводятся borderless-полями `CTkEntry` с прозрачным фоном
        и `border_width=0`: они выглядят как подписи, но позволяют
        выделить текст мышью и скопировать его через `Ctrl+C`.
        Заполнение выполняется в `_fill_passport`, после чего поле
        переводится в режим `readonly`.
        """
        card = self._card("Паспорт устройства")
        self._passport_entries: dict[str, ctk.CTkEntry] = {}
        for value_column in (1, 3):
            card.grid_columnconfigure(value_column, weight=1)
        fields = (
            ("model", "Модель"),
            ("serial", "Серийный номер"),
            ("mac", "MAC-адрес"),
            ("ip", "IP-адрес"),
            ("office", "Филиал / Город"),
            ("address", "Адрес"),
            ("phone", "Телефон"),
            ("firmware", "Прошивка"),
        )
        for index, (key, title) in enumerate(fields):
            row = 1 + index // 2
            column = (index % 2) * 2
            ctk.CTkLabel(
                card,
                text=f"{title}:",
                anchor="w",
                width=140,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=row, column=column, sticky="w", padx=(14, 6), pady=3)
            entry = ctk.CTkEntry(
                card,
                width=180,
                height=24,
                fg_color="transparent",
                border_width=0,
                text_color=theme.TEXT_PRIMARY,
                font=("Segoe UI", 11),
            )
            entry.grid(
                row=row,
                column=column + 1,
                sticky="ew",
                padx=(0, 14),
                pady=3,
            )
            self._passport_entries[key] = entry

    def _build_consumables(self) -> None:
        """Создать блок расходных материалов с полосами уровней."""
        card = self._card("Расходные материалы")
        self._consumables_frame = ctk.CTkFrame(card, fg_color="transparent")
        self._consumables_frame.grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=14,
            pady=(0, 12),
        )
        self._consumables_frame.grid_columnconfigure(1, weight=1)

    def _build_wear(self) -> None:
        """Создать блок аналитики износа и нагрузки аппарата."""
        card = self._card("Износ и нагрузка")
        self._wear_labels: dict[str, ctk.CTkLabel] = {}
        fields = (
            ("total", "Общий пробег (с завода)"),
            ("daily", "Средний пробег в день"),
            ("monthly", "Прогноз в месяц"),
            ("load", "Нагрузка к нормативу"),
            ("tier", "Класс техники"),
            ("fuser_pct", "Остаток ресурса печки"),
            ("fuser_days", "Дней до ТО печки"),
            ("fuser_used", "Пробег с последнего ТО"),
            ("hint", "Рекомендация"),
        )
        for index, (key, title) in enumerate(fields):
            row = 1 + index // 2
            column = (index % 2) * 2
            ctk.CTkLabel(
                card,
                text=f"{title}:",
                anchor="w",
                width=180,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=row, column=column, sticky="w", padx=(14, 6), pady=3)
            label = ctk.CTkLabel(
                card,
                text=NO_VALUE,
                anchor="w",
                font=("Segoe UI", 11, "bold"),
                text_color=theme.TEXT_PRIMARY,
                wraplength=240,
            )
            label.grid(
                row=row,
                column=column + 1,
                sticky="w",
                padx=(0, 14),
                pady=3,
            )
            self._wear_labels[key] = label

        # Полосы ресурса печки и нагрузки идут сразу под последней парой
        # строк: номер строки считается от числа полей блока износа.
        bars_row = 1 + (len(fields) + 1) // 2
        bars = ctk.CTkFrame(card, fg_color="transparent")
        bars.grid(
            row=bars_row,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=14,
            pady=(6, 12),
        )
        bars.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            bars,
            text="Ресурс печки:",
            anchor="w",
            width=180,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w")
        self._fuser_bar = ctk.CTkProgressBar(
            bars,
            height=10,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.ACCENT,
        )
        self._fuser_bar.grid(row=0, column=1, sticky="ew")
        self._fuser_bar.set(0)

        ctk.CTkLabel(
            bars,
            text="Нагрузка к нормативу:",
            anchor="w",
            width=180,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(6, 0))
        self._load_bar = ctk.CTkProgressBar(
            bars,
            height=10,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.ACCENT,
        )
        self._load_bar.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        self._load_bar.set(0)

    def _build_errors(self) -> None:
        """Создать таблицу расшифрованного журнала аппаратных ошибок."""
        card = self._card("Последние аппаратные ошибки")
        columns = (
            ("code", "Код", 90),
            ("description", "Расшифровка", 420),
            ("pages", "Страниц", 110),
            ("date", "Дата", 150),
        )
        self._errors_tree = ttk.Treeview(
            card,
            columns=tuple(key for key, _title, _width in columns),
            show="headings",
            height=6,
            selectmode="browse",
        )
        for key, title, width in columns:
            self._errors_tree.heading(key, text=title, anchor="w")
            self._errors_tree.column(
                key,
                width=width,
                minwidth=60,
                anchor="w",
                stretch=key == "description",
            )
        colors = theme.row_colors()
        self._errors_tree.tag_configure("even", background=colors["alternate"])
        self._errors_tree.tag_configure(
            "critical",
            foreground=theme.status_colors("OFFLINE")["text"],
        )
        self._errors_tree.grid(
            row=1, column=0, sticky="nsew", padx=(14, 0), pady=(0, 12)
        )
        scrollbar = ctk.CTkScrollbar(card, command=self._errors_tree.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 14), pady=(0, 12))
        self._errors_tree.configure(yscrollcommand=scrollbar.set)
        # Щелчок по строке журнала переносит код ошибки в поиск по мануалам.
        self._errors_tree.bind("<<TreeviewSelect>>", self._on_error_select)

    def _build_knowledge(self) -> None:
        """Создать блок «База знаний и диагностика».

        Секция объединяет локальный поиск по PDF-мануалам и подготовку
        промпта для внешней LLM: строка запроса предзаполняется кодом
        ошибки журнала, результаты поиска показывают файл, страницу и
        сниппет с кнопкой «Открыть PDF», а кнопка «Скопировать промпт для
        ИИ» кладёт структурированный текст в буфер обмена. Пустой запрос
        не ищется: список результатов остаётся пустым, пока инженер не
        введёт код ошибки или узел. Строка состояния одна и стоит над
        кнопкой промпта. Флажок «Искать по всем мануалам» снят по
        умолчанию: поиск строго по мануалу модели аппарата, а включение
        флажка расширяет его на все PDF индекса.
        """
        card = self._card("База знаний и диагностика")
        ctk.CTkLabel(
            card,
            text="Запрос (код ошибки или узел):",
            anchor="w",
            width=180,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", padx=(14, 6), pady=3)

        self._kb_query = ctk.CTkEntry(
            card,
            height=28,
            placeholder_text="13.05, fuser jam, tray 1",
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        )
        self._kb_query.grid(row=1, column=1, sticky="ew", padx=(0, 6), pady=3)
        self._kb_query.bind(
            "<Return>", lambda _event: self._search_knowledge()
        )

        self._kb_search_button = ctk.CTkButton(
            card,
            text="Найти в мануалах",
            width=170,
            height=28,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._search_knowledge,
        )
        self._kb_search_button.grid(
            row=1, column=2, sticky="e", padx=(0, 8), pady=3
        )

        # Флажок снят по умолчанию: поиск строго по мануалу модели.
        self._kb_all_manuals_var = ctk.BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            card,
            text="Искать по всем мануалам",
            variable=self._kb_all_manuals_var,
            command=self._on_manuals_scope_change,
            height=24,
            checkbox_width=18,
            checkbox_height=18,
            corner_radius=4,
            border_width=2,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
        ).grid(row=1, column=3, sticky="e", padx=(0, 14), pady=3)

        self._kb_results_frame = ctk.CTkFrame(card, fg_color="transparent")
        self._kb_results_frame.grid(
            row=2,
            column=0,
            columnspan=4,
            sticky="ew",
            padx=14,
            pady=(4, 0),
        )
        self._kb_results_frame.grid_columnconfigure(0, weight=1)

        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(
            row=4,
            column=0,
            columnspan=4,
            sticky="ew",
            padx=14,
            pady=(8, 12),
        )
        ctk.CTkButton(
            actions,
            text="Скопировать промпт для ИИ",
            width=290,
            height=34,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            font=("Segoe UI", 12, "bold"),
            command=self._copy_ai_prompt,
        ).pack(side="left")

        # Единственная строка состояния поиска идёт над кнопкой промпта.
        self._kb_status = ctk.CTkLabel(
            card,
            text="",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=_KB_WRAP_LENGTH,
        )
        self._kb_status.grid(
            row=3,
            column=0,
            columnspan=4,
            sticky="w",
            padx=14,
            pady=(4, 0),
        )

        if self._run_coroutine is None:
            self._kb_search_button.configure(state="disabled")
            self._set_kb_status(
                "Поиск по мануалам недоступен без цикла событий"
            )

    def _render_kb_results(self, results: list[dict[str, Any]]) -> None:
        """Показать найденные страницы мануалов с кнопкой «Открыть PDF».

        При пустом списке результатов блок очищается полностью: сообщение
        о поиске выводит единственная строка состояния над кнопкой
        промпта, поэтому дублирующей подписи в области результатов нет.
        """
        for child in self._kb_results_frame.winfo_children():
            child.destroy()
        self._kb_results = list(results)
        if not results:
            return

        for index, match in enumerate(results):
            name = str(match.get("file_name") or "мануал")
            raw_page = match.get("page_num")
            page_num = (
                raw_page
                if isinstance(raw_page, int) and not isinstance(raw_page, bool)
                else 0
            )
            header = f"{name} · стр. {page_num}" if page_num else name
            if match.get("is_model_match"):
                header += " · мануал этой модели"

            row = ctk.CTkFrame(
                self._kb_results_frame,
                fg_color=theme.BACKGROUND,
                corner_radius=8,
            )
            row.grid(row=index, column=0, sticky="ew", pady=3)
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                row,
                text=header,
                anchor="w",
                font=("Segoe UI", 11, "bold"),
                text_color=theme.TEXT_PRIMARY,
            ).grid(row=0, column=0, sticky="w", padx=10, pady=(6, 0))
            ctk.CTkLabel(
                row,
                text=str(match.get("snippet") or NO_VALUE),
                anchor="w",
                justify="left",
                wraplength=_KB_WRAP_LENGTH,
                font=("Segoe UI", 10),
                text_color=theme.TEXT_MUTED,
            ).grid(row=1, column=0, sticky="w", padx=10, pady=(0, 6))
            ctk.CTkButton(
                row,
                text="Открыть PDF",
                width=130,
                height=26,
                fg_color=theme.SURFACE,
                hover_color=theme.BORDER,
                border_width=1,
                border_color=theme.BORDER,
                text_color=theme.TEXT_PRIMARY,
                command=(
                    lambda file_name=name, page=page_num: self._open_pdf(
                        file_name, page
                    )
                ),
            ).grid(row=0, column=1, rowspan=2, sticky="e", padx=10, pady=6)

    def _on_error_select(self, _event: Any) -> None:
        """Запустить поиск по мануалам для выбранной строки журнала ошибок.

        Щелчок по строке таблицы аппаратных ошибок переносит её код в
        строку запроса «Базы знаний», делает ошибку активной для кнопки
        «Скопировать промпт для ИИ» и сразу запускает поиск по индексу
        PDF-мануалов.
        """
        selection = self._errors_tree.selection()
        if not selection:
            return
        values = self._errors_tree.item(selection[0], "values")
        code = str(values[0]).strip() if values else ""
        if not code:
            return
        self._active_error = code
        self._kb_query.delete(0, "end")
        self._kb_query.insert(0, code)
        self._search_knowledge()

    def _search_knowledge(self) -> None:
        """Найти совпадения по коду ошибки или запросу в индексе FTS5.

        Поиск выполняется только по непустому запросу: при пустой строке
        результаты очищаются, а промпт для ИИ собирается без выдержек из
        мануалов (`manual_snippets=[]`), пока инженер не введёт код
        ошибки или узел. Пока флажок «Искать по всем мануалам» снят,
        поиск идёт строго по мануалу модели аппарата; включённый флажок
        расширяет его на все PDF индекса. Путь к индексу берётся из
        настроек (`manuals_db_path`), поэтому общий индекс на сетевой
        папке используется без правки кода.
        """
        query = self._kb_query.get().strip()
        if not query:
            self._render_kb_results([])
            self._set_kb_status(
                "Введите код ошибки или запрос: пустой запрос по мануалам "
                "не ищется"
            )
            return

        model_hint = self._model_text()
        strict_model = not self._kb_all_manuals_var.get()
        db_path = Path(load_user_settings().manuals_db_path)
        self._kb_search_button.configure(state="disabled")
        self._set_kb_status("Поиск по базе сервис-мануалов...")
        if self._run_coroutine is None:
            try:
                results = search_manuals(
                    query,
                    model_hint,
                    _KB_LIMIT,
                    db_path=db_path,
                    strict_model=strict_model,
                )
            except (OSError, sqlite3.Error, ValueError) as exc:
                self._kb_search_button.configure(state="normal")
                self._set_kb_status(f"Поиск: {exc}", error=True)
                return
            self._on_search_done((results, None))
            return
        self._run_coroutine(
            self._search_task(query, model_hint, db_path, strict_model),
            self._on_search_done,
        )

    def _on_manuals_scope_change(self) -> None:
        """Повторить поиск при смене области поиска по мануалам.

        Флажок «Искать по всем мануалам» меняет набор PDF, поэтому по уже
        введённому запросу поиск выполняется заново; пустой запрос
        остаётся без изменений.
        """
        if self._kb_query.get().strip():
            self._search_knowledge()

    async def _search_task(
        self,
        query: str,
        model_hint: str,
        db_path: Path,
        strict_model: bool,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Выполнить поиск по индексу мануалов в отдельном потоке."""
        try:
            results = await asyncio.to_thread(
                search_manuals,
                query,
                model_hint,
                _KB_LIMIT,
                db_path,
                strict_model,
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            return [], f"{type(exc).__name__}: {exc}"
        return results, None

    def _on_search_done(
        self, result: tuple[list[dict[str, Any]], str | None]
    ) -> None:
        """Показать результаты поиска по мануалам в секции знаний."""
        if not self.winfo_exists():
            return
        self._kb_search_button.configure(state="normal")
        results, error = result
        if error is not None:
            self._set_kb_status(f"Поиск не выполнен: {error}", error=True)
            return
        self._render_kb_results(results)
        scope = (
            ""
            if self._kb_all_manuals_var.get()
            else " · строго по модели аппарата"
        )
        if results:
            self._set_kb_status(
                f"Найдено страниц мануалов: {len(results)}{scope}"
            )
        else:
            self._set_kb_status(
                "Совпадений нет: измените запрос, включите «Искать по всем "
                "мануалам» или проиндексируйте папку мануалов"
            )

    def _open_pdf(self, file_name: str, page_num: int) -> None:
        """Открыть PDF-мануал на найденной странице обработчиком Windows.

        Обработчик `.pdf` определяется по реестру
        (`_registry_pdf_command`): `UserChoice` → `ProgId` →
        `HKCR\\<ProgId>\\shell\\open\\command` с откатом на `HKCR\\.pdf`.
        Adobe Acrobat/Reader открывается с `/A page=N`, SumatraPDF — с
        `-page N`, Chromium/Mozilla браузер — ссылкой
        `file:///...#page=N`; неизвестная программа или ошибка запуска
        открывают файл через `os.startfile`. Папка мануалов берётся из
        настроек (`manuals_dir`), поэтому работает и для сетевой
        библиотеки.
        """
        path = Path(load_user_settings().manuals_dir) / str(file_name)
        if not path.is_file():
            self._set_kb_status(
                f"Файл мануала не найден: {path}", error=True
            )
            return

        page = max(int(page_num), 1)
        opened, message = _open_pdf_at_page(path, page)
        self._set_kb_status(message, error=not opened)

    def _copy_ai_prompt(self) -> None:
        """Собрать промпт для внешней LLM и скопировать его в буфер.

        Промпт включает паспорт и износ аппарата, код и расшифровку
        ошибки, частоту её повторения и найденные выдержки из локального
        индекса мануалов: текст готов к вставке в ChatGPT, DeepSeek,
        Gemini или Алису без доработки.
        """
        code, description = self._primary_error()
        prompt = build_ai_diagnostic_prompt(
            self._prompt_device_info(), code, description, self._kb_results
        )
        try:
            self.clipboard_clear()
            self.clipboard_append(prompt)
            self.update_idletasks()
        except TclError as exc:
            self._set_kb_status(
                f"Буфер обмена недоступен: {exc}", error=True
            )
            return
        self._set_kb_status(
            f"Промпт скопирован ({len(prompt)} символов). Вставьте его в "
            "ChatGPT, DeepSeek или Gemini."
        )

    def _primary_error(self) -> tuple[str | None, str | None]:
        """Вернуть код и расшифровку активной аппаратной ошибки.

        Активной считается ошибка, выбранная щелчком в таблице журнала
        (`_active_error`); если строка не выбрана, берётся первая ошибка
        журнала, затем — введённый вручную запрос из «Базы знаний».
        """
        if self._active_error:
            return self._active_error, resolve_error_code(self._active_error)
        for event in self._events:
            if not isinstance(event, dict):
                continue
            code = str(event.get("code") or "").strip()
            if code:
                return code, resolve_error_code(code)
        query = self._kb_query.get().strip()
        if query:
            return query, resolve_error_code(query)
        return None, None

    def _prompt_device_info(self) -> dict[str, Any]:
        """Собрать паспорт и износ аппарата для промпта внешней LLM."""
        info: dict[str, Any] = dict(self._device)
        model = self._model_text()
        if model != NO_VALUE:
            info["model"] = model

        pages = info.get("last_page_count")
        if isinstance(pages, bool) or not isinstance(pages, (int, float)):
            snapshot_pages = _snapshot_pages(self._snapshot)
            if snapshot_pages is not None:
                info["last_page_count"] = snapshot_pages
        if not str(info.get("last_ip") or "").strip():
            info["last_ip"] = self._ip

        serial = self._serial()
        if serial != NO_VALUE and not str(
            info.get("serial_number") or ""
        ).strip():
            info["serial_number"] = serial
        if not str(info.get("last_status") or "").strip():
            info["last_status"] = "ONLINE" if self._snapshot else NO_VALUE

        hardware_errors = self._stats.get("hardware_errors_count")
        if isinstance(hardware_errors, int) and not isinstance(
            hardware_errors, bool
        ):
            info.setdefault("error_count", hardware_errors)
        period_days = self._stats.get("period_days")
        if isinstance(period_days, int) and not isinstance(period_days, bool):
            info.setdefault("period_days", period_days)
        return info

    def _initial_query(self) -> str:
        """Вернуть код первой ошибки журнала для предзаполнения поиска."""
        for event in self._events:
            if isinstance(event, dict):
                code = str(event.get("code") or "").strip()
                if code:
                    return code
        return ""

    def _set_kb_status(self, text: str, error: bool = False) -> None:
        """Показать состояние поиска по мануалам и копирования промпта."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._kb_status.configure(text=text, text_color=color)

    def _build_notes(self) -> None:
        """Создать блок заметки инженера и кнопки обслуживания."""
        card = self._card("Заметка инженера")
        self._notes_box = ctk.CTkTextbox(
            card,
            height=90,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
            border_width=1,
            wrap="word",
        )
        self._notes_box.grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=14,
            pady=(0, 6),
        )

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.grid(
            row=2,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=14,
            pady=(0, 12),
        )
        state = "normal" if self._device_key is not None else "disabled"
        self._save_notes_button = ctk.CTkButton(
            row,
            text="Сохранить заметку",
            width=180,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            state=state,
            command=self._save_notes,
        )
        self._save_notes_button.pack(side="left")
        self._maintenance_button = ctk.CTkButton(
            row,
            text="Выполнено ТО / Замена печки",
            width=250,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            state=state,
            command=self._record_maintenance,
        )
        self._maintenance_button.pack(side="left", padx=(8, 0))

    def _build_actions(self, footer: ctk.CTkFrame) -> None:
        """Создать кнопки действий: удаление, EWS, печать и HTML-паспорт."""
        self._delete_button = ctk.CTkButton(
            footer,
            text="Удалить устройство",
            width=180,
            fg_color=theme.DANGER,
            hover_color=theme.BORDER,
            text_color=theme.ON_ACCENT,
            command=self._delete_device,
        )
        self._delete_button.pack(side="right", padx=(0, 8))
        if self._device_key is None:
            self._delete_button.configure(state="disabled")
        ctk.CTkButton(
            footer,
            text="Сохранить паспорт (HTML)",
            width=200,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._save_passport,
        ).pack(side="right", padx=(0, 8))
        self._print_button = ctk.CTkButton(
            footer,
            text="Печать сервисного листа (RAW 9100)",
            width=250,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._print_service_sheet,
        )
        self._print_button.pack(side="right", padx=(0, 8))
        if self._submit_coroutine is None:
            self._print_button.configure(state="disabled")
        ctk.CTkButton(
            footer,
            text="Открыть EWS в браузере",
            width=190,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._open_ews,
        ).pack(side="right", padx=(0, 8))
        self._fingerprint_button = ctk.CTkButton(
            footer,
            text="Снять отпечаток (Debug)",
            width=210,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._collect_fingerprint,
        )
        self._fingerprint_button.pack(side="right", padx=(0, 8))
        if self._run_coroutine is None:
            self._fingerprint_button.configure(state="disabled")

    def _fill(self) -> None:
        """Заполнить все секции карточки текущими данными устройства."""
        self._fill_header()
        self._fill_passport()
        self._fill_consumables()
        self._fill_wear()
        self._fill_errors()
        self._notes_box.delete("1.0", "end")
        self._notes_box.insert("1.0", str(self._device.get("notes") or ""))
        # Пустой журнал ошибок не запускает поиск: строка запроса остаётся
        # пустой, результаты очищены, а промпт ИИ собирается без выдержек
        # из мануалов (`manual_snippets=[]`).
        self._kb_query.delete(0, "end")
        initial_query = self._initial_query()
        if initial_query:
            self._kb_query.insert(0, initial_query)
        self._render_kb_results([])
        if self._run_coroutine is not None and initial_query:
            self._search_knowledge()

    def _model_text(self) -> str:
        """Вернуть модель аппарата из снимка либо из строки базы."""
        model = str(
            self._snapshot.get("model") or self._device.get("model") or ""
        ).strip()
        return model or NO_VALUE

    def _device_info(self) -> dict[str, Any]:
        """Вернуть блок идентификации аппарата из снимка состояния."""
        info = self._snapshot.get("device_info")
        return info if isinstance(info, dict) else {}

    def _serial(self) -> str:
        """Вернуть серийный номер аппарата или прочерк."""
        return _text(
            self._device_info().get("serial_number")
            or self._device.get("serial_number")
        )

    def _mac(self) -> str:
        """Вернуть MAC-адрес аппарата или прочерк."""
        return _text(
            self._device_info().get("mac_address")
            or self._device.get("mac_address")
        )

    def _firmware(self) -> str:
        """Вернуть версию прошивки аппарата или прочерк."""
        return _text(
            self._device_info().get("firmware")
            or self._device.get("firmware")
        )

    def _fill_header(self) -> None:
        """Обновить заголовок карточки: модель, адрес и бейдж статуса."""
        self._title_label.configure(text=self._model_text())

        status = str(self._device.get("last_status") or "").strip().upper()
        if status not in theme.STATUS_COLORS:
            status = "ONLINE" if self._snapshot else "ARCHIVE"
        palette = theme.status_colors(status)
        self._status_badge.configure(
            text=f"{theme.STATUS_DOT} {palette['label']}",
            text_color=palette["text"],
            fg_color=palette["bg"],
        )

        parts = [self._ip or NO_VALUE]
        if self._office is not None:
            parts.append(self._office.code)
            if self._office.city:
                parts.append(self._office.city)
        serial = self._serial()
        if serial != NO_VALUE:
            parts.append(f"S/N {serial}")
        self._subtitle_label.configure(text=" · ".join(parts))

    def _fill_passport(self) -> None:
        """Заполнить паспорт устройства и контактные данные филиала."""
        office = self._office
        office_text = NO_VALUE
        if office is not None:
            office_text = (
                f"{office.code} — {office.city}" if office.city else office.code
            )
        values = {
            "model": self._model_text(),
            "serial": self._serial(),
            "mac": self._mac(),
            "ip": self._ip or NO_VALUE,
            "office": office_text,
            "address": _text(office.address if office else None),
            "phone": _text(office.phone if office else None),
            "firmware": self._firmware(),
        }
        for key, entry in self._passport_entries.items():
            self._set_passport_value(entry, values.get(key, NO_VALUE))

    @staticmethod
    def _set_passport_value(entry: ctk.CTkEntry, value: str) -> None:
        """Записать значение в поле паспорта и вернуть режим `readonly`.

        Поле временно переводится в `normal`, потому что в состоянии
        `readonly` tkinter игнорирует ввод; затем оно снова становится
        `readonly` — значение нельзя изменить с клавиатуры, но можно
        выделить мышью и скопировать через `Ctrl+C`.
        """
        entry.configure(state="normal")
        entry.delete(0, "end")
        entry.insert(0, value)
        entry.configure(state="readonly")

    def _fill_consumables(self) -> None:
        """Перерисовать полосы уровней расходных материалов из снимка."""
        for child in self._consumables_frame.winfo_children():
            child.destroy()

        toner = self._snapshot.get("toner")
        items = toner if isinstance(toner, dict) else {}
        if not items:
            ctk.CTkLabel(
                self._consumables_frame,
                text="Нет данных о расходных материалах.",
                anchor="w",
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=0, column=0, columnspan=3, sticky="w")
            return

        for row, (consumable_id, info) in enumerate(items.items()):
            key = str(consumable_id).strip().lower()
            title = _CONSUMABLE_LABELS.get(key, f"Материал {consumable_id}")
            level = info.get("level") if isinstance(info, dict) else info
            percent: int | None = None
            if isinstance(level, (int, float)) and not isinstance(level, bool):
                percent = min(max(int(level), 0), 100)

            ctk.CTkLabel(
                self._consumables_frame,
                text=title,
                anchor="w",
                width=180,
                font=("Segoe UI", 11),
                text_color=theme.TEXT_MUTED,
            ).grid(row=row, column=0, sticky="w", pady=2)

            low = percent is not None and percent < theme.LOW_TONER_THRESHOLD
            bar = ctk.CTkProgressBar(
                self._consumables_frame,
                height=8,
                fg_color=theme.SURFACE_ALT,
                progress_color=theme.DANGER if low else theme.SUCCESS,
            )
            bar.grid(row=row, column=1, sticky="ew", padx=(0, 10), pady=2)
            bar.set(0 if percent is None else percent / 100)

            ctk.CTkLabel(
                self._consumables_frame,
                text=f"{percent}%" if percent is not None else _toner_state(info),
                anchor="e",
                width=100,
                font=("Segoe UI", 11, "bold"),
                text_color=theme.TEXT_PRIMARY,
            ).grid(row=row, column=2, sticky="e", pady=2)

    def _fill_wear(self) -> None:
        """Обновить износ аппарата, ресурс печки и полосу нагрузки."""
        device_row: dict[str, Any] = (
            dict(self._device)
            if self._device
            else {
                "model": self._snapshot.get("model"),
                "last_page_count": _snapshot_pages(self._snapshot),
                "fuser_reset_pages": 0,
                "fuser_limit": 0,
            }
        )
        period_pages = self._stats.get("page_delta")
        period_days = self._stats.get("period_days")
        hardware_errors = self._stats.get("hardware_errors_count")
        metrics = compute_device_health_metrics(
            device_row,
            period_pages if isinstance(period_pages, (int, float)) else None,
            period_days if isinstance(period_days, int) else _ANALYTICS_DAYS,
            hardware_errors if isinstance(hardware_errors, int) else None,
        )

        tier_labels = {
            "entry": "Начальный",
            "mid": "Средний",
            "enterprise": "Высокий",
        }
        # Общий пробег с завода берётся из `last_page_count` строки базы
        # (для снимка стенда — из счётчика страниц снимка) и не зависит
        # от счётчика ТО `fuser_reset_pages`.
        total_pages = device_row.get("last_page_count")
        total_text = (
            f"{_format_count(total_pages)} стр."
            if isinstance(total_pages, (int, float))
            and not isinstance(total_pages, bool)
            else NO_VALUE
        )
        values = {
            "total": total_text,
            "daily": f"{_format_decimal(metrics.get('daily_pages'))} стр.",
            "monthly": f"{_format_count(metrics.get('monthly_est'))} стр.",
            "load": f"×{_format_decimal(metrics.get('load_ratio'), 2)}",
            "tier": tier_labels.get(
                str(metrics.get("tier") or ""), _text(metrics.get("tier"))
            ),
            "fuser_pct": f"{_format_decimal(metrics.get('fuser_remaining_pct'))} %",
            "fuser_days": _format_count(metrics.get("fuser_days_left")),
            "fuser_used": f"{_format_count(metrics.get('fuser_used'))} стр.",
            "hint": _text(metrics.get("rotation_hint")),
        }
        for key, label in self._wear_labels.items():
            label.configure(text=values.get(key, NO_VALUE))

        fuser_pct = float(metrics.get("fuser_remaining_pct") or 0.0)
        self._fuser_bar.set(min(max(fuser_pct / 100.0, 0.0), 1.0))
        self._fuser_bar.configure(
            progress_color=(
                theme.DANGER
                if fuser_pct < theme.LOW_TONER_THRESHOLD
                else theme.SUCCESS
            )
        )

        ratio = float(metrics.get("load_ratio") or 0.0)
        self._load_bar.set(min(max(ratio, 0.0), 1.0))
        self._load_bar.configure(
            progress_color=theme.WARNING if ratio > 1.5 else theme.ACCENT
        )

    def _fill_errors(self) -> None:
        """Заполнить таблицу последних аппаратных ошибок с расшифровкой."""
        children = self._errors_tree.get_children()
        if children:
            self._errors_tree.delete(*children)

        for index, event in enumerate(self._events[:_MAX_ERRORS]):
            if not isinstance(event, dict):
                continue
            code = str(event.get("code") or "").strip()
            if not code:
                continue
            tags: list[str] = []
            if index % 2 == 1:
                tags.append("even")
            if code.upper().startswith(_CRITICAL_PREFIXES):
                tags.append("critical")
            self._errors_tree.insert(
                "",
                "end",
                values=(
                    code,
                    resolve_error_code(code),
                    _format_count(event.get("page_count")),
                    _format_timestamp(event.get("timestamp")),
                ),
                tags=tuple(tags),
            )

    def _save_notes(self) -> None:
        """Сохранить заметку инженера в базу и уведомить представление."""
        if self._device_key is None:
            self._set_status("Заметка доступна только для устройств из базы", True)
            return
        notes = self._notes_box.get("1.0", "end").strip()
        try:
            update_device_notes(self._device_key, notes)
        except (OSError, sqlite3.Error) as exc:
            self._set_status(f"Заметка не сохранена: {exc}", error=True)
            return

        self._device["notes"] = notes
        self._set_status("Заметка сохранена")
        if self._on_changed is not None:
            self._on_changed()

    def _reload_device(self) -> None:
        """Перечитать строку устройства из базы после изменения состояния."""
        if self._device_key is None:
            return
        try:
            devices = list_devices(include_archived=True)
        except (OSError, sqlite3.Error) as exc:
            self._set_status(f"База принтеров: {exc}", error=True)
            return
        stored = next(
            (
                item
                for item in devices
                if str(item.get("device_key")) == self._device_key
            ),
            None,
        )
        if stored is not None:
            self._device = stored

    def _record_maintenance(self) -> None:
        """Отметить выполненное ТО печки и обновить износ и заметку.

        `storage.db.record_fuser_maintenance` меняет только виртуальный
        счётчик печки `fuser_reset_pages` (пробег на момент ТО) и
        комментарий: общий пробег аппарата `last_page_count` («Общий
        пробег (с завода)») не сбрасывается, поэтому после отметки ТО
        обнуляется лишь «Пробег с последнего ТО».
        """
        if self._device_key is None:
            self._set_status("Отметка ТО доступна только для устройств из базы", True)
            return
        try:
            updated = record_fuser_maintenance(self._device_key)
        except (OSError, sqlite3.Error) as exc:
            self._set_status(f"ТО не отмечено: {exc}", error=True)
            return
        if not updated:
            self._set_status("Устройство не найдено в базе", error=True)
            return

        self._reload_device()
        self._fill_wear()
        self._notes_box.delete("1.0", "end")
        self._notes_box.insert("1.0", str(self._device.get("notes") or ""))
        self._set_status("Отмечено выполненное ТО / замена печки")
        if self._on_changed is not None:
            self._on_changed()

    def _delete_device(self) -> None:
        """Удалить устройство из базы после подтверждения и закрыть карточку.

        Удаление выполняется `storage.db.delete_device` (строки `devices`,
        `snapshots` и `device_events`), затем вызывается родительский
        обратный вызов `on_changed` — главное окно перечитывает реестр,
        аналитику и KPI-счётчики. Событие пишется в журнал сканирования,
        после чего карточка закрывается.
        """
        if self._device_key is None:
            self._set_status(
                "Удаление доступно только для устройств из базы", error=True
            )
            return

        label = self._model_text()
        address = str(self._device.get("last_ip") or "").strip() or self._ip
        if address:
            label = f"{label} ({address})"
        confirmed = messagebox.askyesno(
            "Удаление устройства",
            f"Удалить «{label}» из базы?\n\n"
            "Вместе с аппаратом удаляются его снимки и журнал ошибок. "
            "Действие необратимо.",
            parent=self,
        )
        if not confirmed:
            return

        try:
            deleted = delete_device(self._device_key)
        except (OSError, sqlite3.Error) as exc:
            self._set_status(f"Удаление: {exc}", error=True)
            return
        if not deleted:
            self._set_status("Устройство не найдено в базе", error=True)
            return

        self._log_action(f"Удалено устройство: {label}")
        if self._on_changed is not None:
            self._on_changed()
        self.destroy()

    def _log_action(self, text: str) -> None:
        """Дописать строку в журнал сканирования главного окна приложения.

        Карточка открывается из окна `PrintDoctorApp` (`master`), которое
        ведёт общий журнал; если у родителя метода `log_line` нет, запись
        просто пропускается.
        """
        log = getattr(self.master, "log_line", None)
        if callable(log):
            log(text)

    def _open_ews(self) -> None:
        """Открыть веб-интерфейс (EWS) аппарата в браузере."""
        if not self._ip:
            self._set_status("У устройства нет IP-адреса", error=True)
            return
        webbrowser.open(f"http://{self._ip}")
        self._set_status(f"Открыт EWS: http://{self._ip}")

    def _print_service_sheet(self) -> None:
        """Отправить сервисный лист на принтер по RAW TCP 9100."""
        if self._submit_coroutine is None or not self._ip:
            self._set_status("Печать недоступна: нет адреса или цикла событий", True)
            return
        report = build_printer_report(
            self._ip, self._snapshot, self._events, ascii_only=True
        )
        self._print_button.configure(state="disabled")
        self._set_status(f"Отправка сервисного листа на {self._ip}...")
        self._print_future = self._submit_coroutine(
            send_raw_print(self._ip, report)
        )
        self.after(_POLL_DELAY_MS, self._poll_print)

    def _poll_print(self) -> None:
        """Дождаться результата прямой печати и вернуть кнопку в работу."""
        if not self.winfo_exists():
            return
        future = self._print_future
        if future is None:
            return
        if not future.done():
            self.after(_POLL_DELAY_MS, self._poll_print)
            return

        self._print_future = None
        ok, message = future.result()
        self._print_button.configure(state="normal")
        self._set_status(message, error=not ok)

    def _collect_fingerprint(self) -> None:
        """Снять «сырой отпечаток» устройства в фоне (режим Debug).

        Функция `connectors.ews_hp.save_raw_fingerprint` собирает статусы
        и заголовки HTTP/HTTPS по путям EWS/LEDM/SWS, фрагменты HTML/JSON,
        состояние портов 80/443/9100 и ответы базовых SNMP OID, а затем
        пишет `reports/fingerprint_<ip>.txt`. Запросы идут в цикле событий
        приложения, поэтому интерфейс карточки не замирает; по готовности
        показывается баннер «Открыть файл» / «Открыть папку».
        """
        if self._run_coroutine is None or not self._ip:
            self._set_status(
                "Отпечаток недоступен: нет адреса или цикла событий", True
            )
            return

        self._fingerprint_button.configure(state="disabled")
        self._set_status(f"Снятие отпечатка с {self._ip}...")
        self._run_coroutine(
            self._fingerprint_task(), self._on_fingerprint_done
        )

    async def _fingerprint_task(self) -> tuple[Path | None, str | None]:
        """Снять отпечаток устройства и вернуть путь к файлу либо ошибку."""
        try:
            path = await save_raw_fingerprint(self._ip)
        except OSError as exc:
            return None, f"Не удалось сохранить отпечаток: {exc}"
        return path, None

    def _on_fingerprint_done(
        self, result: tuple[Path | None, str | None]
    ) -> None:
        """Показать сохранённый отпечаток и предложить открыть файл."""
        if not self.winfo_exists():
            return
        self._fingerprint_button.configure(state="normal")
        path, error = result
        if error is not None or path is None:
            self._set_status(error or "Отпечаток не сохранён", error=True)
            return

        self._set_status(f"Отпечаток сохранён: {path}")
        self._log_action(f"Сырой отпечаток {self._ip}: {path}")
        self._show_export_banner(path)

    def _save_passport(self) -> None:
        """Сохранить автономный HTML-паспорт аппарата и показать баннер."""
        directory = Path(load_user_settings().reports_dir)
        model = _sanitize(
            self._snapshot.get("model") or self._device.get("model")
        )
        name = (
            f"passport_{model}_{_sanitize(self._serial())}_"
            f"{_sanitize(self._ip)}_{datetime.now():%Y-%m-%d_%H-%M}.html"
        )
        path = directory / name
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_text(self._build_passport_html(), encoding="utf-8")
        except OSError as exc:
            self._set_status(f"Паспорт не сохранён: {exc}", error=True)
            return

        self._set_status(f"Паспорт сохранён: {path}")
        self._show_export_banner(path)

    def _html_rows(self) -> str:
        """Собрать строки HTML-таблицы паспорта по подписям карточки."""
        rows: list[str] = []
        for key, title in _PASSPORT_HTML_FIELDS:
            value = self._passport_entries[key].get()
            rows.append(
                f"<tr><th>{html.escape(title)}</th>"
                f"<td>{html.escape(str(value))}</td></tr>"
            )
        return "".join(rows)

    def _html_wear_rows(self) -> str:
        """Собрать строки HTML-таблицы износа и нагрузки."""
        rows: list[str] = []
        for key, title in _WEAR_HTML_FIELDS:
            value = self._wear_labels[key].cget("text")
            rows.append(
                f"<tr><th>{html.escape(title)}</th>"
                f"<td>{html.escape(str(value))}</td></tr>"
            )
        return "".join(rows)

    def _html_error_rows(self) -> str:
        """Собрать строки HTML-таблицы журнала аппаратных ошибок."""
        rows: list[str] = []
        for item in self._errors_tree.get_children():
            values = self._errors_tree.item(item, "values")
            cells = "".join(
                f"<td>{html.escape(str(value))}</td>" for value in values
            )
            rows.append(f"<tr>{cells}</tr>")
        if not rows:
            return '<tr><td colspan="4">Журнал пуст или недоступен.</td></tr>'
        return "".join(rows)

    def _build_passport_html(self) -> str:
        """Собрать автономный HTML-паспорт аппарата со встроенными стилями."""
        generated = datetime.now().strftime("%d.%m.%Y %H:%M")
        title = html.escape(f"Паспорт принтера {self._model_text()}")
        return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
body {{ font-family: "Segoe UI", Arial, sans-serif; margin: 24px; color: #1E293B; }}
h1 {{ font-size: 20px; margin: 0 0 4px 0; }}
.sub {{ color: #64748B; font-size: 12px; margin-bottom: 18px; }}
h2 {{ font-size: 14px; margin: 22px 0 8px 0; color: #1D4ED8; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
th, td {{ border: 1px solid #CBD5E1; padding: 6px 8px; text-align: left; }}
th {{ background: #F1F5F9; width: 260px; color: #334155; }}
.footer {{ margin-top: 22px; color: #94A3B8; font-size: 11px; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="sub">Сформирован: {generated}</div>
<h2>Паспорт устройства</h2>
<table>{self._html_rows()}</table>
<h2>Износ и нагрузка</h2>
<table>{self._html_wear_rows()}</table>
<h2>Последние аппаратные ошибки</h2>
<table>
<tr><th>Код</th><th>Расшифровка</th><th>Страниц</th><th>Дата</th></tr>
{self._html_error_rows()}
</table>
<div class="footer">Отчёт сформирован приложением PrintDoctor.</div>
</body>
</html>
"""

    def _show_export_banner(self, path: Path) -> None:
        """Показать баннер с путём к файлу и кнопками «Открыть файл/папку»."""
        if self._export_banner is not None and self._export_banner.winfo_exists():
            self._export_banner.destroy()

        banner = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        banner.pack(fill="x", padx=16, pady=(0, 8), before=self._footer)
        ctk.CTkLabel(
            banner,
            text=f"Файл сохранён: {path}",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).pack(side="left", padx=12, pady=8)
        ctk.CTkButton(
            banner,
            text="Открыть папку",
            width=150,
            fg_color=theme.SURFACE,
            hover_color=theme.BORDER,
            border_width=1,
            border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=lambda: self._open_folder(path),
        ).pack(side="right", padx=(0, 12), pady=8)
        ctk.CTkButton(
            banner,
            text="Открыть файл",
            width=150,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=lambda: self._open_file(path),
        ).pack(side="right", padx=(0, 8), pady=8)
        self._export_banner = banner

    def _open_file(self, path: Path) -> None:
        """Открыть сохранённый файл приложением, ассоциированным в Windows."""
        starter = getattr(os, "startfile", None)
        if starter is None:
            self._set_status("Открытие файлов доступно только в Windows", True)
            return
        try:
            starter(str(path))
        except OSError as exc:
            self._set_status(f"Не удалось открыть файл: {exc}", error=True)

    def _open_folder(self, path: Path) -> None:
        """Открыть проводник Windows с выделением сохранённого файла."""
        if os.name == "nt":
            try:
                subprocess.Popen(["explorer", "/select,", str(path)])
                return
            except OSError as exc:
                self._set_status(f"Не удалось открыть папку: {exc}", error=True)
                return
        self._open_file(path.parent)

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать сообщение о сохранении, ТО или печати в нижней строке."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._status_label.configure(text=text, text_color=color)

    def _snapshot_ip(self) -> str:
        """Определить IP-адрес снимка стенда (из `target` или поля `ip`)."""
        for key in ("ip", "last_ip", "address"):
            value = str(self._snapshot.get(key) or "").strip()
            if value:
                return value
        target = self._snapshot.get("target")
        if isinstance(target, dict):
            return str(target.get("ip") or "").strip()
        return ""

    def _find_office(self) -> OfficeLocation | None:
        """Найти офис устройства по коду из базы или по подсети IP."""
        settings = load_user_settings()
        try:
            offices = load_offices_table(Path(settings.offices_file))
        except (OSError, ValueError):
            return None

        code = str(self._device.get("last_office_code") or "").strip().upper()
        if code:
            for office in offices:
                if office.code == code:
                    return office
        if not self._ip:
            return None

        parts = self._ip.split(".")
        if len(parts) != 4:
            return None
        prefix = ".".join(parts[:3])
        for office in offices:
            if office.subnet.startswith(f"{prefix}.") or office.subnet == prefix:
                return office
        return None
