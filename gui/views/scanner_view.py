# gui/views/scanner_view.py
"""Представление «Сканер и Стенд»: корпоративный поиск и прямой стенд.

Модуль содержит `ScannerView` с двумя режимами:

* **Режим A «Корпоративный поиск»** — мультивыбор офисов из
  `data/offices.csv`, ручной ввод IP-адресов и флажок `Deep Scan (1–254)`.
  Найденные аппараты сохраняются в общую базу SQLite
  (`storage.db.save_scan_results`).
* **Режим B «Локальный стенд / Прямое подключение»** — быстрая проверка
  без длинных пауз: приложение само определяет локальную подсеть (включая
  APIPA `169.254.x.x`), сканирует её и опрашивает выбранный адрес. Флажок
  «Сохранять в общую базу» по умолчанию снят: карточка открывается с
  эфемерным снимком и не засоряет SQLite.

Во время работы кнопка запуска превращается в «Остановить» и использует
общий `threading.Event` приложения, поэтому сканирование можно прервать,
сохранив уже собранные результаты. В правой части заголовка карточки
«Корпоративный поиск» показан компактный индикатор задачи — полоса
прогресса и подпись `Готово` / `Опрос: X / Y`; щелчок по ним открывает
журнал сканирования (`PrintDoctorApp.open_log_dialog`).

Таблица результатов работает как журнал находок: кнопка
**«Очистить таблицу»** очищает её вручную, а настройка
`auto_clear_scan_table` (флажок «Очищать таблицу перед новым сканом» в
блоке «Параметры сетевого сканера») решает, чистить ли таблицу
автоматически перед стартом опроса. Недоступные и пустые хосты
(`OFFLINE`/`NO_ROUTE`, нет модели, серийного номера и телеметрии) в
таблицу не добавляются; при прямом опросе одного адреса неудача
пишется в «Журнал событий» с понятной причиной.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import sqlite3
from pathlib import Path
from tkinter import BooleanVar, StringVar, ttk
from typing import TYPE_CHECKING, Any

import customtkinter as ctk

from config.user_settings import load_user_settings
from connectors.local_discovery import discover_local_subnet_printers
from connectors.registry import (
    DEEP_SCAN_CONCURRENCY,
    OfficeLocation,
    PrinterScanResult,
    PrinterTarget,
    check_targets_batch,
    expand_office_targets,
    load_offices_table,
    parse_ips_argument,
)
from gui import theme
from gui.widgets import OfficeMultiSelect
from storage.db import save_scan_results

if TYPE_CHECKING:
    from gui.app import PrintDoctorApp

# Прочерк для пустых значений таблицы.
NO_VALUE: str = "—"

# Режимы представления.
_MODE_CORPORATE: str = "Корпоративный поиск"
_MODE_BENCH: str = "Локальный стенд / Прямое подключение"

# Размер порции опроса и одновременность в корпоративном режиме.
_SCAN_CHUNK_SIZE: int = 8
_SCAN_CONCURRENCY: int = 6

# Одновременность быстрой проверки локального стенда.
_BENCH_CONCURRENCY: int = 1

# Колонки таблицы результатов сканирования.
_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("ip", "IP-адрес", 140),
    ("status", "Статус", 110),
    ("model", "Модель", 240),
    ("serial", "S/N", 150),
    ("toner", "Тонер", 90),
    ("pages", "Пробег", 120),
)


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


def _snapshot_toner(snapshot: dict[str, Any]) -> int | None:
    """Достать уровень чёрного тонера (в процентах) из снимка состояния."""
    toner = snapshot.get("toner") or {}
    if not isinstance(toner, dict):
        return None
    for consumable_id, info in toner.items():
        if str(consumable_id).strip().lower() not in ("black", "k", "blk"):
            continue
        level = info.get("level") if isinstance(info, dict) else info
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            continue
        return int(level)
    return None


def _snapshot_pages(snapshot: dict[str, Any]) -> int | None:
    """Достать счётчик страниц из снимка либо из блока `usage`."""
    value = snapshot.get("page_count")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        usage = snapshot.get("usage")
        value = usage.get("total_pages") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _has_device_data(result: PrinterScanResult) -> bool:
    """Проверить, что опрос вернул реальные данные устройства.

    Недоступные и пустые хосты (`status` = `OFFLINE`/`NO_ROUTE`, закрытый
    TCP 9100, таймаут SNMP/EWS) в таблицу сканера не попадают — строка
    появляется только у аппарата, который ответил паспортом (модель или
    серийный номер), телеметрией (пробег, тонер, замятия) либо служебным
    статусом `Deep Sleep (TCP 9100)` / `EWS Locked (401/403)`. Снимок с
    явной ошибкой `offline` тоже считается пустым.
    """
    if result.status != "ONLINE":
        return False
    snapshot = result.data if isinstance(result.data, dict) else None
    if snapshot is None or snapshot.get("error") == "offline":
        return False

    info = snapshot.get("device_info")
    device_info = info if isinstance(info, dict) else {}
    has_passport = bool(str(snapshot.get("model") or "").strip()) or bool(
        str(device_info.get("serial_number") or "").strip()
    )
    has_telemetry = (
        _snapshot_pages(snapshot) is not None
        or _snapshot_toner(snapshot) is not None
        or bool(snapshot.get("jams"))
    )
    has_status = bool(str(snapshot.get("status") or "").strip())
    return has_passport or has_telemetry or has_status


def _local_network_hint() -> str:
    """Определить локальную подсеть или APIPA-адрес для режима стенда.

    Адрес интерфейса получается UDP-«подключением» к `8.8.8.8:80`: пакеты
    не отправляются, но операционная система выбирает маршрут по
    умолчанию. Адрес `169.254.x.x` означает APIPA (автоматическую
    самосборку), когда DHCP-сервер недоступен.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("8.8.8.8", 80))
            address = probe.getsockname()[0]
        except OSError:
            return "Локальная подсеть не определена"

    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return "Локальная подсеть не определена"

    if str(parsed).startswith("169.254."):
        return f"APIPA {parsed} — DHCP недоступен, опрос только этой подсети"
    network = ipaddress.IPv4Network(f"{parsed}/24", strict=False)
    return f"Локальная подсеть: {network.network_address}/24"


def _persist_results(results: list[PrinterScanResult]) -> str | None:
    """Сохранить результаты опроса в SQLite и вернуть текст ошибки."""
    events_by_ip = {
        result.target.ip: result.events
        for result in results
        if result.status == "ONLINE" and result.events
    }
    try:
        save_scan_results(results, events_by_ip)
    except (OSError, sqlite3.Error) as exc:
        return str(exc)
    return None


class ScannerView(ctk.CTkFrame):
    """Сканер сети: корпоративный поиск и локальный стенд."""

    def __init__(self, master: Any, app: PrintDoctorApp) -> None:
        """Создать панели обоих режимов и таблицу результатов."""
        super().__init__(master, fg_color="transparent")
        self._app = app
        self._offices: list[OfficeLocation] = []
        self._results: dict[str, PrinterScanResult] = {}
        self._bench_printers: list[dict[str, str]] = []
        self._running: bool = False
        self._cancel: Any = None
        self._save_results: bool = True
        self._mode: str = _MODE_CORPORATE
        # Адреса, которые пользователь опрашивает напрямую (поле ручного
        # ввода и режим стенда): их неудачный опрос пишется в журнал.
        self._direct_ips: set[str] = set()

        self._ip_var = StringVar(master=self, value="")
        self._bench_ip_var = StringVar(master=self, value="")

        self._build()
        self.reload_offices()

    def _build(self) -> None:
        """Собрать панель режимов, таблицу результатов и строку статуса."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._build_corporate()
        self._build_bench()
        self._build_table()

        self._summary_label = ctk.CTkLabel(
            self,
            text="",
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._summary_label.grid(row=3, column=0, sticky="w", pady=(6, 0))

    def _build_corporate(self) -> None:
        """Создать панель режима «Корпоративный поиск»."""
        card = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        card.grid_columnconfigure(3, weight=1)

        header = ctk.CTkFrame(card, fg_color="transparent")
        header.grid(
            row=0, column=0, columnspan=5, sticky="ew", padx=14, pady=(10, 6)
        )
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            header,
            text=_MODE_CORPORATE,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w")

        # Компактный индикатор состояния задачи в правой части заголовка:
        # щелчок по полосе или подписи открывает журнал сканирования.
        self._task_progress = ctk.CTkProgressBar(
            header,
            width=120,
            height=8,
            corner_radius=4,
            fg_color=theme.SURFACE_ALT,
            progress_color=theme.ACCENT,
            cursor="hand2",
        )
        self._task_progress.grid(row=0, column=1, sticky="e", padx=(8, 8))
        self._task_progress.set(0)
        self._task_progress.bind("<Button-1>", lambda _event: self._open_log())

        self._task_label = ctk.CTkLabel(
            header,
            text="Готово",
            anchor="e",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            cursor="hand2",
        )
        self._task_label.grid(row=0, column=2, sticky="e")
        self._task_label.bind("<Button-1>", lambda _event: self._open_log())

        self._office_select = OfficeMultiSelect(card, offices=[], width=250)
        self._office_select.grid(row=1, column=0, padx=(14, 8), pady=(0, 12))

        self._deep_var = BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            card,
            text="Deep Scan (1–254)",
            variable=self._deep_var,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).grid(row=1, column=1, padx=(0, 10), pady=(0, 12))

        self._ip_entry = ctk.CTkEntry(
            card,
            textvariable=self._ip_var,
            placeholder_text="192.168.10.50, 192.168.20.51...",
            height=34,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        )
        self._ip_entry.grid(
            row=1, column=2, columnspan=2, sticky="ew", pady=(0, 12)
        )

        self._corporate_button = ctk.CTkButton(
            card,
            text="Начать поиск",
            width=180,
            height=34,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._on_corporate_clicked,
        )
        self._corporate_button.grid(
            row=1, column=4, padx=(0, 14), pady=(0, 12)
        )

    def _build_bench(self) -> None:
        """Создать панель режима «Локальный стенд / Прямое подключение»."""
        card = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        card.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            card,
            text=_MODE_BENCH,
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(
            row=0,
            column=0,
            columnspan=6,
            sticky="w",
            padx=14,
            pady=(10, 0),
        )
        self._hint_label = ctk.CTkLabel(
            card,
            text=_local_network_hint(),
            anchor="w",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._hint_label.grid(
            row=1,
            column=0,
            columnspan=6,
            sticky="w",
            padx=14,
            pady=(0, 6),
        )

        self._bench_scan_button = ctk.CTkButton(
            card,
            text="Сканировать локальную сеть",
            width=230,
            height=34,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._on_bench_scan,
        )
        self._bench_scan_button.grid(row=2, column=0, padx=(14, 8), pady=(0, 12))

        self._bench_menu = ctk.CTkOptionMenu(
            card,
            values=["Сначала отсканируйте сеть"],
            height=34,
            fg_color=theme.BACKGROUND,
            button_color=theme.BORDER,
            button_hover_color=theme.ACCENT,
            state="disabled",
        )
        self._bench_menu.set("Сначала отсканируйте сеть")
        self._bench_menu.grid(
            row=2, column=1, columnspan=2, sticky="ew", pady=(0, 12)
        )

        ctk.CTkEntry(
            card,
            textvariable=self._bench_ip_var,
            placeholder_text="IP для прямого подключения",
            height=34,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).grid(row=2, column=3, sticky="ew", padx=(8, 8), pady=(0, 12))

        self._bench_save_var = BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            card,
            text="Сохранять в общую базу",
            variable=self._bench_save_var,
            height=28,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER,
            checkbox_width=18,
            checkbox_height=18,
        ).grid(row=2, column=4, padx=(0, 10), pady=(0, 12))

        self._bench_probe_button = ctk.CTkButton(
            card,
            text="Проверить адрес",
            width=180,
            height=34,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._on_bench_probe,
        )
        self._bench_probe_button.grid(row=2, column=5, padx=(0, 14), pady=(0, 12))

    def _build_table(self) -> None:
        """Создать панель инструментов и таблицу результатов сканирования.

        Над таблицей находится панель с заголовком «Результаты опроса» и
        кнопкой **«Очистить таблицу»**: она удаляет все накопленные строки
        вручную, не дожидаясь нового скана.
        """
        frame = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        frame.grid(row=2, column=0, sticky="nsew")
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        toolbar = ctk.CTkFrame(frame, fg_color="transparent")
        toolbar.grid(
            row=0,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=14,
            pady=(10, 0),
        )
        toolbar.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            toolbar,
            text="Результаты опроса",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w")
        self._clear_button = ctk.CTkButton(
            toolbar,
            text="Очистить таблицу",
            width=170,
            height=30,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._on_clear_table,
        )
        self._clear_button.grid(row=0, column=1, sticky="e")

        self._tree = ttk.Treeview(
            frame,
            columns=tuple(key for key, _title, _width in _COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _COLUMNS:
            self._tree.heading(key, text=title, anchor="w")
            self._tree.column(
                key,
                width=width,
                minwidth=70,
                anchor="w",
                stretch=key == "model",
            )
        self._apply_theme()
        self._tree.grid(row=1, column=0, sticky="nsew", padx=(8, 0), pady=8)
        self._tree.bind("<Double-1>", self._on_double_click)

        scrollbar = ctk.CTkScrollbar(frame, command=self._tree.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 8), pady=8)
        self._tree.configure(yscrollcommand=scrollbar.set)

    def _apply_theme(self) -> None:
        """Перекрасить теги результатов под текущую тему оформления."""
        self._tree.tag_configure("even", background=theme.row_colors()["alternate"])
        for status in ("ONLINE", "WARNING", "OFFLINE", "ARCHIVE"):
            self._tree.tag_configure(
                status, foreground=theme.status_colors(status)["text"]
            )

    def reload_offices(self) -> None:
        """Перечитать реестр офисов и обновить мультивыбор."""
        settings = load_user_settings()
        try:
            self._offices = load_offices_table(Path(settings.offices_file))
        except (OSError, ValueError) as exc:
            self._app.set_status(f"Реестр офисов: {exc}")
            self._offices = []
        self._office_select.set_offices(self._offices)

    def _selected_offices(self) -> list[OfficeLocation]:
        """Вернуть локации реестра, выбранные в мультивыборе."""
        codes = set(self._office_select.get_selected_codes())
        return [office for office in self._offices if office.code in codes]

    def _corporate_targets(self) -> list[PrinterTarget]:
        """Собрать цели корпоративного поиска: офисы, подсети и ручные IP.

        Для выбранных офисов разворачивается настроенный диапазон адресов,
        при включённом `Deep Scan` — вся подсеть `.1–.254`. IP-адреса из
        поля ручного ввода добавляются в конец списка; дубликаты удаляются
        с сохранением порядка, некорректный адрес даёт `ValueError`.
        """
        settings = load_user_settings()
        deep = bool(self._deep_var.get())
        targets: list[PrinterTarget] = []
        for office in self._selected_offices():
            if deep:
                targets.extend(expand_office_targets(office, deep_scan=True))
                continue
            targets.extend(
                expand_office_targets(
                    office,
                    start_octet=settings.start_octet,
                    count=settings.scan_count,
                )
            )

        manual = self._ip_var.get().strip()
        if manual:
            targets.extend(parse_ips_argument(manual))

        unique: dict[str, PrinterTarget] = {}
        for target in targets:
            unique.setdefault(target.ip, target)
        return list(unique.values())

    def _direct_target_ips(self, targets: list[PrinterTarget]) -> set[str]:
        """Вернуть адреса, которые пользователь опрашивает напрямую.

        В режиме стенда напрямую опрашивается единственная цель («Проверить
        адрес» или выбор из списка найденных), в корпоративном режиме —
        IP-адреса из поля ручного ввода (`192.168.10.50, 192.168.20.51`).
        Адреса офисных диапазонов и `Deep Scan (1–254)` прямыми не
        считаются: их недоступные хосты просто не попадают в таблицу, тогда
        как неудачный прямой опрос пишется в «Журнал событий» отдельной
        строкой. Поле ручного ввода уже проверено `_corporate_targets`,
        поэтому `ValueError` от `parse_ips_argument` здесь не ожидается.
        """
        if self._mode == _MODE_BENCH:
            return {target.ip for target in targets}
        text = self._ip_var.get().strip()
        if not text:
            return set()
        known = {target.ip for target in targets}
        return {
            target.ip
            for target in parse_ips_argument(text)
            if target.ip in known
        }

    def _on_corporate_clicked(self) -> None:
        """Запустить корпоративный поиск либо остановить активный опрос."""
        if self._running:
            self._request_stop()
            return
        if self._app.task_running:
            self._app.set_status("Дождитесь завершения текущей задачи")
            return
        if self._deep_var.get() and len(self._selected_offices()) != 1:
            self._app.set_status(
                "Deep Scan (1–254) выполняется только для одного офиса"
            )
            return
        try:
            targets = self._corporate_targets()
        except (OSError, sqlite3.Error, ValueError) as exc:
            self._app.set_status(f"Поиск: {exc}")
            return
        if not targets:
            self._app.set_status("Цели для опроса не заданы")
            return

        self._mode = _MODE_CORPORATE
        self._save_results = True
        concurrency = (
            DEEP_SCAN_CONCURRENCY
            if self._deep_var.get()
            else _SCAN_CONCURRENCY
        )
        self._start_scan(targets, concurrency)

    def _on_bench_scan(self) -> None:
        """Просканировать локальные подсети в режиме стенда."""
        if self._running:
            self._request_stop()
            return
        if self._app.task_running:
            self._app.set_status("Дождитесь завершения текущей задачи")
            return

        self._mode = _MODE_BENCH
        self._running = True
        self._cancel = self._app.begin_task("Стенд: поиск принтеров в локальной сети")
        self._set_buttons_running(True)
        self._app.log_line(f"Стенд: {_local_network_hint()}")
        settings = load_user_settings()
        self._app.run_coroutine(
            discover_local_subnet_printers(timeout=settings.scan_timeout),
            self._on_bench_scan_done,
        )

    def _on_bench_scan_done(self, printers: list[dict[str, str]]) -> None:
        """Заполнить список найденных в локальной сети принтеров."""
        self._running = False
        self._cancel = None
        self._set_buttons_running(False)
        self._bench_printers = list(printers)

        if printers:
            labels = [printer["label"] for printer in printers]
            self._bench_menu.configure(values=labels, state="normal")
            self._bench_menu.set(labels[0])
            self._bench_ip_var.set(printers[0]["ip"])
            for printer in printers:
                self._app.log_line(f"Найден: {printer['label']}")
            self._app.end_task(f"Стенд: найдено принтеров {len(printers)}")
            return

        self._bench_menu.configure(
            values=["Принтеры не найдены"], state="disabled"
        )
        self._bench_menu.set("Принтеры не найдены")
        self._app.end_task("Стенд: принтеры в локальной сети не найдены")

    def _on_bench_probe(self) -> None:
        """Проверить один адрес стенда и открыть карточку устройства."""
        if self._running:
            self._request_stop()
            return
        if self._app.task_running:
            self._app.set_status("Дождитесь завершения текущей задачи")
            return

        address = self._bench_ip_var.get().strip()
        if not address:
            label = self._bench_menu.get()
            address = next(
                (
                    printer["ip"]
                    for printer in self._bench_printers
                    if printer["label"] == label
                ),
                "",
            )
        try:
            target = PrinterTarget(ip=address)
        except ValueError as exc:
            self._app.set_status(f"Стенд: {exc}")
            return

        self._mode = _MODE_BENCH
        self._save_results = bool(self._bench_save_var.get())
        self._start_scan([target], _BENCH_CONCURRENCY)

    def _start_scan(
        self, targets: list[PrinterTarget], concurrency: int
    ) -> None:
        """Запустить опрос целей и перевести кнопки в режим «Остановить».

        Перед запуском читается настройка `auto_clear_scan_table`: при
        включённом флажке «Очищать таблицу перед новым сканом» таблица
        результатов очищается, иначе новые строки дописываются к уже
        найденным устройствам (совпадения по IP обновляются, а повторно
        опрошенный недоступный адрес убирает устаревшую строку).
        """
        settings = load_user_settings()
        self._direct_ips = self._direct_target_ips(targets)
        if settings.auto_clear_scan_table:
            self._clear_results()
            self._app.log_line(
                "Таблица результатов очищена перед новым сканом"
            )
        self._running = True
        self._cancel = self._app.begin_task(
            f"{self._mode}: 0 из {len(targets)}"
        )
        self._set_buttons_running(True)
        suffix = "" if self._save_results else " (без записи в базу)"
        self._app.log_line(
            f"{self._mode}: целей {len(targets)}{suffix}"
        )
        self._app.run_coroutine(
            self._run_scan(targets, concurrency), self._on_scan_done
        )

    async def _run_scan(
        self, targets: list[PrinterTarget], concurrency: int
    ) -> tuple[list[PrinterScanResult], str | None]:
        """Опросить цели порциями, при необходимости сохранить в SQLite."""
        collected: list[PrinterScanResult] = []
        error: str | None = None
        total = len(targets)
        for start in range(0, total, _SCAN_CHUNK_SIZE):
            if self._cancel is not None and self._cancel.is_set():
                break
            chunk = targets[start:start + _SCAN_CHUNK_SIZE]
            results = await check_targets_batch(
                chunk,
                concurrency=concurrency,
                include_events=True,
                check_db_delta=self._save_results,
            )
            if self._save_results:
                db_error = await asyncio.to_thread(_persist_results, results)
                if db_error is not None:
                    error = db_error
            collected.extend(results)
            self.after(
                0,
                lambda items=results, done=len(collected): self._apply_results(  # noqa: B008
                    items, done, total
                ),
            )
        return collected, error

    def _apply_results(
        self, results: list[PrinterScanResult], done: int, total: int
    ) -> None:
        """Добавить порцию результатов в таблицу и в журнал сканирования.

        В таблицу попадают только аппараты с реальными данными
        (`_has_device_data`): недоступные и пустые хосты пропускаются, а
        уже показанная строка такого адреса удаляется как устаревшая.
        Неудачный прямой опрос (адрес из поля ручного ввода или стенда)
        дополнительно пишется в «Журнал событий» понятной причиной.
        """
        for result in results:
            ip = result.target.ip
            if _has_device_data(result):
                self._results[ip] = result
                self._app.log_line(f"{ip}: {result.status}")
                continue

            self._results.pop(ip, None)
            if ip in self._direct_ips:
                self._app.log_line(
                    f"Прямой опрос {ip}: устройство недоступно "
                    "(порт 9100 закрыт или нет ответа)"
                )
            else:
                self._app.log_line(
                    f"{ip}: {result.status} — в таблицу не добавлен"
                )
        self._render_results()
        self._app.set_status(f"Опрос: {done} из {total}")
        self._app.set_progress(done / max(total, 1))

    def _on_scan_done(
        self, outcome: tuple[list[PrinterScanResult], str | None]
    ) -> None:
        """Завершить сканирование: вернуть кнопки и показать итог."""
        results, error = outcome
        cancelled = self._cancel is not None and self._cancel.is_set()
        self._running = False
        self._cancel = None
        self._set_buttons_running(False)
        found = sum(1 for item in results if _has_device_data(item))

        if error is not None:
            self._app.end_task(f"{self._mode}: ошибка записи — {error}")
        elif cancelled:
            self._app.end_task(f"{self._mode} остановлен · найдено {found}")
        else:
            self._app.end_task(
                f"{self._mode} завершён · найдено {found} из {len(results)}"
            )

        if not results:
            return
        if self._save_results:
            self._app.database_changed(origin=self)
            return
        online = next(
            (item for item in results if _has_device_data(item)), None
        )
        if online is None:
            return
        self._open_result_card(online)

    def _request_stop(self) -> None:
        """Попросить активное сканирование остановиться после порции."""
        if self._cancel is not None:
            self._cancel.set()
        self._corporate_button.configure(text="Остановка…", state="disabled")
        self._bench_scan_button.configure(state="disabled")
        self._bench_probe_button.configure(state="disabled")
        self._app.set_status(
            f"{self._mode}: остановка после текущей порции…"
        )

    def _set_buttons_running(self, running: bool) -> None:
        """Переключить кнопки запуска в режим «Остановить» и обратно."""
        if running:
            self._corporate_button.configure(
                text="Остановить",
                fg_color=theme.DANGER,
                hover_color=theme.BORDER,
                state="normal",
            )
            self._bench_scan_button.configure(
                text="Остановить", state="normal"
            )
            self._bench_probe_button.configure(state="disabled")
            self._clear_button.configure(state="disabled")
            return

        self._corporate_button.configure(
            text="Начать поиск",
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            state="normal",
        )
        self._bench_scan_button.configure(
            text="Сканировать локальную сеть", state="normal"
        )
        self._bench_probe_button.configure(state="normal")
        self._clear_button.configure(state="normal")

    def apply_theme(self) -> None:
        """Обновить цвета тегов таблицы после смены темы оформления."""
        self._apply_theme()

    def set_task_status(
        self,
        text: str,
        color: tuple[str, str] | None = None,
    ) -> None:
        """Показать состояние фоновой задачи в заголовке «Корпоративный поиск»."""
        self._task_label.configure(
            text=text, text_color=color or theme.TEXT_MUTED
        )

    def set_task_progress(self, value: float) -> None:
        """Обновить компактную полосу прогресса в заголовке карточки."""
        self._task_progress.set(min(max(float(value), 0.0), 1.0))

    def _open_log(self) -> None:
        """Открыть журнал сканирования щелчком по индикатору состояния."""
        self._app.open_log_dialog()

    def _clear_results(self) -> None:
        """Очистить таблицу результатов и накопленные строки опроса.

        Вызывается кнопкой «Очистить таблицу» и автоматической очисткой
        перед новым сканом (`auto_clear_scan_table`). Словарь результатов
        очищается вместе с таблицей, иначе следующая перерисовка вернула бы
        удалённые строки.
        """
        self._results.clear()
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)
        self._summary_label.configure(
            text=(
                "Таблица пуста · «Начать поиск» заполнит её найденными "
                "устройствами"
            )
        )

    def _on_clear_table(self) -> None:
        """Очистить таблицу результатов по кнопке «Очистить таблицу»."""
        if self._running:
            self._app.set_status(
                "Дождитесь завершения сканирования, чтобы очистить таблицу"
            )
            return
        self._clear_results()
        self._app.log_line("Таблица результатов сканера очищена вручную")

    def _render_results(self) -> None:
        """Перерисовать таблицу результатов в порядке возрастания адресов."""
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        ordered = sorted(
            self._results.values(),
            key=lambda item: ipaddress.IPv4Address(item.target.ip),
        )
        for index, result in enumerate(ordered):
            status = self._display_status(result)
            tags: list[str] = [status]
            if index % 2 == 1:
                tags.append("even")
            self._tree.insert(
                "",
                "end",
                iid=result.target.ip,
                values=self._row_values(result, status),
                tags=tuple(tags),
            )

        online = sum(
            1 for item in self._results.values() if item.status == "ONLINE"
        )
        self._summary_label.configure(
            text=(
                f"Найдено устройств: {len(ordered)} · ONLINE: {online} · "
                "двойной щелчок открывает карточку"
            )
        )

    @staticmethod
    def _display_status(result: PrinterScanResult) -> str:
        """Вернуть ключ статуса строки для цвета текста таблицы."""
        if result.status == "ONLINE":
            return "WARNING" if result.new_errors else "ONLINE"
        return "OFFLINE"

    @staticmethod
    def _row_values(
        result: PrinterScanResult, status: str
    ) -> tuple[str, ...]:
        """Собрать значения шести колонок строки результата опроса."""
        snapshot = result.data if isinstance(result.data, dict) else {}
        info = snapshot.get("device_info")
        device_info = info if isinstance(info, dict) else {}
        toner = _snapshot_toner(snapshot)
        pages = _snapshot_pages(snapshot)
        label = theme.status_colors(status)["label"]
        return (
            result.target.ip,
            f"{theme.STATUS_DOT} {label}",
            _text(snapshot.get("model")),
            _text(device_info.get("serial_number")),
            f"{toner}%" if toner is not None else NO_VALUE,
            _format_count(pages),
        )

    def _on_double_click(self, event: Any) -> None:
        """Открыть карточку устройства по двойному щелчку на строке."""
        row = self._tree.identify_row(event.y)
        if not row:
            return
        result = self._results.get(row)
        if result is None:
            return
        self._tree.selection_set(row)
        self._open_result_card(result)

    def _open_result_card(self, result: PrinterScanResult) -> None:
        """Открыть карточку с эфемерным снимком результата опроса."""
        snapshot = dict(result.data or {})
        snapshot.setdefault("ip", result.target.ip)
        self._app.open_printer_card(
            snapshot=snapshot,
            events=result.events,
        )
