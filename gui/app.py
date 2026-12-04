# gui/app.py
"""Главное окно PrintDoctor: мониторинг и диагностика парка принтеров HP.

Модуль координирует интерфейс: верхнюю панель навигации с заголовком,
панель управления режимами сети (`ControlBar`), рабочую область из двух
колонок — `FleetPanel` (парк принтеров) и `InspectorPanel` (инспектор), а
также окна «База принтеров» (`DeviceDatabaseDialog`), «История и Дельта»
(`HistoryAnalyticsDialog`) и «Настройки» (`SettingsDialog`). Кнопка
«Мониторинг» запускает тихий сбор парка через `connectors.collector` с
выгрузкой сводки в Excel и модальным окном результата
`ExportSuccessDialog` («Открыть файл» / «Открыть папку» / «Закрыть»).

Пути к базе, каталогу отчётов и реестру офисов, а также диапазон адресов
и пауза между офисами берутся из пользовательских настроек
(`config.user_settings`), поэтому правятся в окне «Настройки» без
перезапуска. Сетевые операции выполняются в отдельном потоке с циклом
`asyncio`; результаты каждого опроса сохраняются в локальную базу SQLite
(`storage.db.save_scan_results`) в фоновом потоке, а обновление интерфейса
и строки состояния возвращается в главный поток через `after`. `print()`
и `input()` не используются.
"""

import asyncio
import sqlite3
import threading
import webbrowser
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from pathlib import Path
from tkinter import messagebox
from typing import Any

import customtkinter as ctk

from config.user_settings import UserSettings, load_user_settings
from connectors.collector import collect_fleet_gently, export_fleet_to_excel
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
from gui.views import (
    ControlBar,
    DeviceDatabaseDialog,
    ExportSuccessDialog,
    FleetPanel,
    HistoryAnalyticsDialog,
    InspectorPanel,
    OfficesDialog,
    SettingsDialog,
)
from gui.views.fleet_panel import NO_VALUE
from gui.widgets import PrintDialog
from reporting.builder import build_printer_report, save_report_to_file
from storage.db import (
    DbSaveSummary,
    get_device_latest_report_data,
    get_known_ips,
    get_known_ips_for_office,
    init_db,
    save_scan_results,
)

# Размер порции целей опроса: после неё обновляются прогресс и таблица.
_SCAN_CHUNK_SIZE: int = 6

# Одновременность опроса принтеров внутри порции.
_SCAN_CONCURRENCY: int = 6

# Период опроса результата фоновой операции из главного потока, мс.
_POLL_DELAY_MS: int = 120

# Доли ширины рабочей области: таблица парка шире инспектора.
_FLEET_WEIGHT: int = 53
_INSPECTOR_WEIGHT: int = 47

# Одновременность тихого сбора парка (Этап 2.2): два потока на офис.
_MONITOR_CONCURRENCY: int = 2

# Оценка длительности сбора на один офис при пустой настройке паузы, сек.
_MONITOR_SECONDS_PER_OFFICE: float = 3.5


def _persist_scan_results(
    results: list[PrinterScanResult],
) -> tuple[DbSaveSummary | None, str | None]:
    """Сохранить порцию результатов опроса в локальную базу SQLite.

    Вызывается из фонового потока (`asyncio.to_thread`), поэтому не
    блокирует интерфейс. Журнал событий передаётся только по ONLINE-
    принтерам. Возвращает сводку изменений и текст ошибки записи
    (при успехе — `None`).
    """
    events_by_ip = {
        result.target.ip: result.events
        for result in results
        if result.status == "ONLINE" and result.events
    }
    try:
        return save_scan_results(results, events_by_ip), None
    except (OSError, sqlite3.Error) as exc:
        return None, str(exc)


class PrintDoctorApp(ctk.CTk):
    """Главное окно PrintDoctor: мониторинг и диагностика парка принтеров."""

    def __init__(self) -> None:
        """Создать окно приложения, панели интерфейса и фоновый цикл."""
        super().__init__()
        theme.configure_appearance()
        self.title("PrintDoctor — Диагностика парка принтеров HP")
        self.geometry("1440x860")
        self.minsize(1280, 760)
        self.configure(fg_color=theme.BACKGROUND)
        theme.configure_treeview_style()

        # Состояние приложения.
        self._offices: list[OfficeLocation] = []
        self._scan_running: bool = False
        self._local_scan_running: bool = False
        self._deep_scan_active: bool = False
        self._scan_total: int = 0
        self._scan_done: int = 0
        self._offices_dialog: OfficesDialog | None = None
        self._devices_dialog: DeviceDatabaseDialog | None = None
        self._history_dialog: HistoryAnalyticsDialog | None = None
        self._settings_dialog: SettingsDialog | None = None
        self._monitor_running: bool = False
        self._monitor_cancel: threading.Event | None = None

        # Диапазон паузы между офисами, применённый к текущему сбору.
        settings = load_user_settings()
        self._monitor_delay_range: tuple[float, float] = (
            settings.gentle_delay_min,
            settings.gentle_delay_max,
        )

        # Накопительная сводка записи опроса в базу принтеров.
        self._db_updated: int = 0
        self._db_offline: int = 0
        self._db_new_events: int = 0
        self._db_relocated: list[str] = []
        self._db_error: str | None = None

        # Отдельный цикл событий для всех сетевых операций.
        self._loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()

        init_db()
        self._build_layout()
        self._start_async_loop()
        self._reload_offices()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_layout(self) -> None:
        """Собрать верхнюю панель, панель управления и рабочую область."""
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self._build_header()
        self._controls = ControlBar(
            self,
            on_check_corporate=self._on_check_corporate,
            on_check_local=self._on_check_local,
            on_scan_local=self._on_scan_local,
        )
        self._controls.grid(row=1, column=0, sticky="ew", padx=16, pady=(12, 8))
        self._build_workspace()

    def _build_header(self) -> None:
        """Создать верхнюю панель с заголовком и горизонтальной навигацией."""
        header = ctk.CTkFrame(self, corner_radius=0, fg_color=theme.SURFACE)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(7, weight=1)

        ctk.CTkLabel(
            header, text="PrintDoctor", anchor="w",
            font=("Segoe UI", 18, "bold"), text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w", padx=(16, 6), pady=10)
        ctk.CTkLabel(
            header, text="диагностика HP", font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=1, sticky="w", padx=(0, 22))
        self._monitor_button = ctk.CTkButton(
            header, text="Мониторинг", width=120, height=30,
            fg_color=theme.BORDER, hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._on_monitor_clicked,
        )
        self._monitor_button.grid(
            row=0, column=2, sticky="w", padx=4, pady=8
        )
        ctk.CTkButton(
            header, text="База принтеров", width=160, height=30,
            fg_color="transparent", hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._open_devices_dialog,
        ).grid(row=0, column=3, sticky="w", padx=4)
        ctk.CTkButton(
            header, text="История и Дельта", width=200, height=30,
            fg_color="transparent", hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._open_history_dialog,
        ).grid(row=0, column=4, sticky="w", padx=4)
        ctk.CTkButton(
            header, text="Справочник офисов", width=170, height=30,
            fg_color="transparent", hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._open_offices_dialog,
        ).grid(row=0, column=5, sticky="w", padx=4)
        ctk.CTkButton(
            header, text="Настройки", width=140, height=30,
            fg_color="transparent", hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._open_settings_dialog,
        ).grid(row=0, column=6, sticky="w", padx=4)
        ctk.CTkLabel(
            header, text="Stage 2.5", font=("Segoe UI", 9),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=8, sticky="e", padx=(0, 16))

    def _build_workspace(self) -> None:
        """Создать рабочую область: таблица парка и инспектор (Zone C, D)."""
        workspace = ctk.CTkFrame(self, fg_color="transparent")
        workspace.grid(row=2, column=0, sticky="nsew", padx=16, pady=(8, 16))
        workspace.grid_rowconfigure(0, weight=1)
        workspace.grid_columnconfigure(0, weight=_FLEET_WEIGHT, uniform="workspace")
        workspace.grid_columnconfigure(
            1, weight=_INSPECTOR_WEIGHT, uniform="workspace"
        )

        self._fleet = FleetPanel(
            workspace,
            office_code=self._controls.office_code,
            on_select=self._on_printer_selected,
            on_clear=self._on_fleet_cleared,
        )
        self._fleet.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        self._inspector = InspectorPanel(
            workspace,
            on_open_ews=self._on_open_ews,
            on_save_report=self._on_save_report,
            on_save_all=self._on_save_all,
            on_print_report=self._on_print_report,
        )
        self._inspector.grid(row=0, column=1, sticky="nsew")

    def _start_async_loop(self) -> None:
        """Запустить фоновый поток с отдельным циклом событий asyncio."""
        def run() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.run_forever()

        threading.Thread(target=run, name="printdoctor-async", daemon=True).start()

    def _run_in_loop(
        self,
        coroutine: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
    ) -> None:
        """
        Выполнить корутину в фоновом цикле и вернуть результат в UI-поток.

        Готовность результата проверяется из главного потока методом
        `after`, поэтому обработчик `on_done` всегда выполняется в потоке
        интерфейса.
        """
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)

        def poll() -> None:
            if not future.done():
                self.after(_POLL_DELAY_MS, poll)
                return
            on_done(future.result())

        self.after(_POLL_DELAY_MS, poll)

    def _submit_coroutine(
        self, coroutine: Coroutine[Any, Any, tuple[bool, str]]
    ) -> Future[tuple[bool, str]]:
        """Передать корутину печати в фоновый цикл и вернуть Future."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    def _on_close(self) -> None:
        """Остановить фоновые операции, цикл событий и закрыть приложение."""
        if self._monitor_cancel is not None:
            self._monitor_cancel.set()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self.destroy()

    def _on_check_corporate(self) -> None:
        """Запустить проверку выбранных офисов и ручных IP-адресов.

        Флажок «Полная подсеть (1–254)» включает глубокий опрос всех
        адресов одного офиса. Если при этом выбрано несколько локаций,
        выводится предупреждение и опрос не начинается: полный перебор
        нескольких подсетей сразу создаёт лишнюю нагрузку. После
        завершения глубокого опроса флажок снимается автоматически.
        """
        deep = self._controls.deep_scan_checked()
        if deep and len(self._selected_offices()) != 1:
            messagebox.showwarning(
                "Полная подсеть (1–254)",
                "Полный опрос подсети 1–254 выполняется только для одного "
                "офиса. Оставьте выбранным ровно один код локации.",
                parent=self,
            )
            return
        try:
            targets, manual_ips = self._corporate_targets(deep_scan=deep)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self._controls.set_progress_text(f"Ошибка: {exc}")
            return
        self._fleet.set_manual_ips(manual_ips)
        self._begin_scan(targets, deep_scan=deep)

    def _selected_offices(self) -> list[OfficeLocation]:
        """Вернуть локации реестра, выбранные в мультивыборе офисов."""
        selected = set(self._controls.selected_codes())
        return [office for office in self._offices if office.code in selected]

    def _corporate_targets(
        self, deep_scan: bool = False
    ) -> tuple[list[PrinterTarget], set[str]]:
        """
        Собрать цели опроса корпоративного режима и введённые вручную IP.

        Для каждого выбранного офиса разворачивается настроенный диапазон
        адресов (`expand_office_targets`) с добавлением известных базе
        адресов офиса (`get_known_ips_for_office`), поэтому DHCP-принтеры
        с нестандартными адресами (`.80`, `.81`, `.151`) опрашиваются
        вместе с диапазоном `.50–.5x`. При `deep_scan=True` разворачивается
        вся подсеть офиса `.1–.254`, а известные адреса не нужны. Затем
        добавляются IP из поля ручного ввода. Дубликаты удаляются с
        сохранением порядка, некорректный IP приводит к `ValueError`.
        """
        targets: list[PrinterTarget] = []
        settings = load_user_settings()
        for office in self._selected_offices():
            if deep_scan:
                targets.extend(expand_office_targets(office, deep_scan=True))
                continue
            targets.extend(
                expand_office_targets(
                    office,
                    start_octet=settings.start_octet,
                    count=settings.scan_count,
                    extra_ips=get_known_ips_for_office(office.code),
                )
            )

        manual_ips: set[str] = set()
        manual = self._controls.manual_ip_text()
        if manual:
            parsed = parse_ips_argument(manual)
            manual_ips = {target.ip for target in parsed}
            targets.extend(parsed)

        unique: dict[str, PrinterTarget] = {}
        for target in targets:
            unique.setdefault(target.ip, target)
        return list(unique.values()), manual_ips

    def _on_check_local(self) -> None:
        """Проверить принтер, выбранный в списке локальной сети."""
        printer = self._controls.selected_local_printer()
        if printer is None:
            self._controls.set_progress_text("Сначала отсканируйте локальную сеть")
            return
        self._fleet.set_manual_ips({printer["ip"]})
        self._begin_scan([PrinterTarget(ip=printer["ip"])])

    def _on_scan_local(self) -> None:
        """Запустить поиск принтеров в локальной сети в фоновом цикле."""
        if self._local_scan_running:
            return
        self._local_scan_running = True
        self._controls.set_local_scan_running(True)
        self._controls.set_progress(0.0)
        self._controls.set_progress_text("Сканирование локальной сети...")
        self._run_in_loop(
            discover_local_subnet_printers(), self._on_local_discovered
        )

    def _on_local_discovered(self, printers: list[dict[str, str]]) -> None:
        """Заполнить список принтеров, найденных в локальной сети."""
        self._local_scan_running = False
        self._controls.set_local_scan_running(False)
        self._controls.show_local_printers(printers)
        self._controls.set_progress(1.0)
        self._controls.set_progress_text(f"Найдено принтеров: {len(printers)}")

    def _begin_scan(
        self, targets: list[PrinterTarget], deep_scan: bool = False
    ) -> None:
        """Запустить опрос целей порциями в фоновом цикле событий.

        При `deep_scan=True` (полная подсеть `.1–.254`) одновременность
        снижается до `DEEP_SCAN_CONCURRENCY`, а признак активного
        глубокого опроса запоминается, чтобы по завершении автоматически
        снять флажок «Полная подсеть (1–254)».
        """
        if self._scan_running:
            return
        if not targets:
            self._controls.set_progress_text("Цели для опроса не заданы")
            return
        self._fleet.set_known_ips(get_known_ips())
        self._scan_running = True
        self._deep_scan_active = deep_scan
        self._scan_total = len(targets)
        self._scan_done = 0
        self._db_updated = 0
        self._db_offline = 0
        self._db_new_events = 0
        self._db_relocated = []
        self._db_error = None
        self._controls.set_progress(0.0)
        self._controls.set_progress_text(f"Проверка: 0 из {self._scan_total}")
        self._controls.set_check_buttons_enabled(False)
        concurrency = DEEP_SCAN_CONCURRENCY if deep_scan else _SCAN_CONCURRENCY
        asyncio.run_coroutine_threadsafe(
            self._scan_targets(targets, concurrency), self._loop
        )

    async def _scan_targets(
        self, targets: list[PrinterTarget], concurrency: int = _SCAN_CONCURRENCY
    ) -> None:
        """Опросить цели порциями, сохранить результаты в базу и в UI.

        Каждая порция сначала записывается в SQLite в отдельном потоке
        (`asyncio.to_thread`), затем результаты и сводка базы передаются в
        главный поток через `after`. Одновременность задаёт вызывающий код:
        быстрый диапазон офиса — `_SCAN_CONCURRENCY`, полная подсеть —
        `DEEP_SCAN_CONCURRENCY`.
        """
        for start in range(0, len(targets), _SCAN_CHUNK_SIZE):
            chunk = targets[start:start + _SCAN_CHUNK_SIZE]
            results = await check_targets_batch(
                chunk,
                concurrency=concurrency,
                include_events=True,
                check_db_delta=True,
            )
            summary, db_error = await asyncio.to_thread(
                _persist_scan_results, results
            )
            self.after(0, lambda items=results: self._apply_scan_chunk(items))
            self.after(
                0,
                lambda data=summary, error=db_error: self._apply_db_summary(
                    data, error
                ),
            )
        self.after(0, self._finish_scan)

    def _apply_scan_chunk(self, results: list[PrinterScanResult]) -> None:
        """Добавить порцию результатов опроса в таблицу и прогресс."""
        self._fleet.add_results(results)
        self._scan_done += len(results)
        total = max(self._scan_total, 1)
        self._controls.set_progress(min(self._scan_done / total, 1.0))
        self._controls.set_progress_text(
            f"Проверка: {self._scan_done} из {self._scan_total}"
        )
        self._refresh_save_all()
        if self._fleet.selected_result() is None:
            first_online = next(
                (item for item in results if item.status == "ONLINE"), None
            )
            if first_online is not None:
                self._fleet.select(first_online.target.ip)

    def _finish_scan(self) -> None:
        """Завершить опрос: показать сводку базы и вернуть кнопки в работу.

        Если опрос был глубоким (вся подсеть `.1–.254`), флажок «Полная
        подсеть (1–254)» снимается, поэтому следующее нажатие «Проверить»
        снова работает в быстром режиме.
        """
        self._scan_running = False
        if self._deep_scan_active:
            self._deep_scan_active = False
            self._controls.set_deep_scan(False)
        self._controls.set_progress(1.0)
        self._controls.set_progress_text(self._db_status_text())
        self._controls.set_check_buttons_enabled(True)
        self._refresh_save_all()
        self._refresh_devices_dialog()
        self._refresh_history_dialog()

    def _apply_db_summary(
        self, summary: DbSaveSummary | None, error: str | None
    ) -> None:
        """Накопить сводку сохранения в SQLite для строки состояния."""
        if error is not None:
            self._db_error = error
            return
        if summary is None:
            return
        self._db_updated += summary.devices_updated
        self._db_offline += summary.offline_marked
        self._db_new_events += summary.new_events
        for device_key in summary.relocated_devices:
            if device_key not in self._db_relocated:
                self._db_relocated.append(device_key)

    def _db_status_text(self) -> str:
        """Собрать строку состояния с итогами записи в базу принтеров."""
        if self._db_error is not None:
            return f"Готово · БД: ошибка записи — {self._db_error}"
        text = (
            f"Готово · БД: обновлено {self._db_updated} · "
            f"оффлайн {self._db_offline} · "
            f"новых ошибок {self._db_new_events}"
        )
        if self._db_relocated:
            text += f" · переехало {len(self._db_relocated)}"
        return text

    def _on_monitor_clicked(self) -> None:
        """Запустить тихий сбор парка или остановить уже идущий."""
        if self._monitor_running:
            self._cancel_monitoring()
            return
        self._start_monitoring()

    def _start_monitoring(self) -> None:
        """Подтвердить и запустить фоновый тихий сбор по всем офисам."""
        settings = load_user_settings()
        try:
            offices = load_offices_table(settings.offices_file)
        except (FileNotFoundError, ValueError) as exc:
            self._controls.set_progress_text(f"Реестр офисов: {exc}")
            return
        if not offices:
            self._controls.set_progress_text("В реестре офисов нет локаций")
            return

        self._monitor_delay_range = (
            settings.gentle_delay_min,
            settings.gentle_delay_max,
        )
        seconds_per_office = max(
            _MONITOR_SECONDS_PER_OFFICE, settings.gentle_delay_max
        )
        estimated = max(
            1,
            round(len(offices) * seconds_per_office / 60),
        )
        question = (
            f"Запустить тихий сбор по всем офисам ({len(offices)} локаций)?\n"
            "Опрос идёт в 2 потока с паузой "
            f"{settings.gentle_delay_min:g}–{settings.gentle_delay_max:g} сек "
            f"(~{estimated} мин.), обновляет базу и сохраняет сводку в Excel."
            "\n\nПродолжить?"
        )
        if not messagebox.askyesno("Мониторинг парка", question, parent=self):
            return

        self._offices = offices
        self._controls.set_offices(offices)
        self._monitor_running = True
        self._monitor_cancel = threading.Event()
        self._monitor_button.configure(
            text="Остановить",
            state="normal",
            fg_color=theme.STATUS_COLORS["OFFLINE"]["bg"],
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._controls.set_progress(0.0)
        self._controls.set_progress_text(f"Мониторинг: 0 / {len(offices)}")
        self._controls.set_check_buttons_enabled(False)
        self._run_in_loop(
            self._monitor_fleet(offices), self._on_monitor_finished
        )

    async def _monitor_fleet(
        self, offices: list[OfficeLocation]
    ) -> tuple[list[PrinterScanResult], Path | None, str | None]:
        """Выполнить тихий сбор и выгрузку сводки в фоновом цикле событий."""
        cancel_event = self._monitor_cancel

        def progress(done: int, total: int, code: str) -> None:
            self.after(
                0,
                lambda: self._apply_monitor_progress(done, total, code),
            )

        try:
            results = await collect_fleet_gently(
                offices,
                concurrency=_MONITOR_CONCURRENCY,
                delay_range=self._monitor_delay_range,
                progress_callback=progress,
                cancel_event=cancel_event,
            )
            path: Path | None = None
            if results:
                path = await asyncio.to_thread(
                    export_fleet_to_excel, results
                )
            return results, path, None
        except (OSError, sqlite3.Error) as exc:
            return [], None, str(exc)

    def _apply_monitor_progress(
        self, done: int, total: int, code: str
    ) -> None:
        """Обновить полосу и строку состояния тихого сбора."""
        if not self._monitor_running:
            return
        total = max(total, 1)
        self._controls.set_progress(min(done / total, 1.0))
        self._controls.set_progress_text(
            f"Мониторинг: {done} / {total} ({code})"
        )

    def _cancel_monitoring(self) -> None:
        """Попросить тихий сбор остановиться после текущего офиса."""
        if not self._monitor_running or self._monitor_cancel is None:
            return
        self._monitor_cancel.set()
        self._monitor_button.configure(text="Остановка…", state="disabled")
        self._controls.set_progress_text(
            "Мониторинг: остановка после текущего офиса…"
        )

    def _on_monitor_finished(
        self, outcome: tuple[list[PrinterScanResult], Path | None, str | None]
    ) -> None:
        """Обработать итог тихого сбора в главном потоке интерфейса."""
        results, path, error = outcome
        cancelled = (
            self._monitor_cancel is not None
            and self._monitor_cancel.is_set()
        )
        self._monitor_running = False
        self._monitor_cancel = None
        self._monitor_button.configure(
            text="Мониторинг",
            state="normal",
            fg_color=theme.BORDER,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        )
        self._controls.set_check_buttons_enabled(True)

        if error is not None:
            self._controls.set_progress(1.0)
            self._controls.set_progress_text(f"Мониторинг: ошибка — {error}")
            return

        if results:
            self._fleet.set_known_ips(get_known_ips())
            self._fleet.add_results(results)
            self._refresh_save_all()
        self._refresh_devices_dialog()
        self._refresh_history_dialog()

        if not results:
            self._controls.set_progress(0.0)
            text = (
                "Мониторинг остановлен"
                if cancelled
                else "Мониторинг: нет отвечающих принтеров"
            )
            self._controls.set_progress_text(text)
            return

        self._controls.set_progress(1.0)
        prefix = (
            "Мониторинг остановлен" if cancelled else "Мониторинг завершён"
        )
        text = f"{prefix} · принтеров: {len(results)}"
        if path is not None:
            text += f" · сводка: {path}"
        self._controls.set_progress_text(text)
        if path is not None:
            ExportSuccessDialog(self, path)

    def _refresh_history_dialog(self) -> None:
        """Обновить открытое окно «История и Дельта» после сбора."""
        dialog = self._history_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.refresh()

    def _refresh_devices_dialog(self) -> None:
        """Обновить открытое окно базы принтеров после опроса."""
        dialog = self._devices_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.refresh()

    def _refresh_save_all(self) -> None:
        """Включить «Сохранить все», если есть ONLINE-принтеры."""
        self._inspector.set_save_all_enabled(bool(self._fleet.online_results()))

    def _on_printer_selected(self, result: PrinterScanResult | None) -> None:
        """Показать выбранный принтер в инспекторе или очистить его."""
        if result is None:
            self._inspector.clear()
            return
        snapshot = result.data or {"error": "offline"}
        office = self._controls.office_for(result)
        report = build_printer_report(result.target.ip, snapshot, result.events)
        self._inspector.show_result(
            result, self._controls.office_text(office), report
        )

    def _on_fleet_cleared(self) -> None:
        """Сбросить инспектор и прогресс после очистки таблицы парка."""
        self._inspector.clear()
        self._inspector.set_save_all_enabled(False)
        self._controls.set_progress(0.0)
        self._controls.set_progress_text("Готово")

    def _on_open_ews(self) -> None:
        """Открыть веб-интерфейс (EWS) выбранного принтера в браузере."""
        result = self._fleet.selected_result()
        if result is not None:
            webbrowser.open(f"http://{result.target.ip}")

    def _save_result(self, result: PrinterScanResult) -> str:
        """Сохранить сервисный отчёт принтера в файл, вернуть путь к файлу.

        Снимок состояния и журнал событий уже записаны в SQLite при
        выполнении опроса (`save_scan_results`), поэтому повторная запись
        истории при сохранении отчёта не выполняется.
        """
        snapshot = result.data or {}
        report = build_printer_report(result.target.ip, snapshot, result.events)
        return save_report_to_file(
            report, result.target.ip, snapshot=snapshot
        )

    def _on_save_report(self) -> None:
        """Сохранить отчёт выбранного принтера в текстовый файл."""
        result = self._fleet.selected_result()
        if result is None or result.status != "ONLINE":
            self._inspector.set_action_status(
                "Выберите ONLINE-принтер для сохранения"
            )
            return
        path = self._save_result(result)
        self._inspector.set_action_status(f"Отчёт сохранён: {path}")

    def _on_save_all(self) -> None:
        """Сохранить отчёты всех ONLINE-принтеров в файлы."""
        online = self._fleet.online_results()
        if not online:
            self._inspector.set_action_status(
                "Нет ONLINE-принтеров для сохранения"
            )
            return
        for result in online:
            self._save_result(result)
        self._inspector.set_action_status(f"Сохранено отчётов: {len(online)}")

    def _on_print_report(self) -> None:
        """Открыть диалог печати сервисного отчёта выбранного принтера."""
        result = self._fleet.selected_result()
        if result is None:
            self._inspector.set_action_status(
                "Выберите принтер для печати отчёта"
            )
            return
        online_printers = [
            {"ip": item.target.ip, "label": self._fleet.printer_label(item)}
            for item in self._fleet.online_results()
        ]
        snapshot = result.data or {"error": "offline"}
        report = build_printer_report(result.target.ip, snapshot, result.events)
        default_ip = result.target.ip if result.status == "ONLINE" else None
        PrintDialog(self, online_printers, default_ip, report, self._submit_coroutine)

    def _reload_offices(self) -> None:
        """Перечитать реестр офисов из CSV и обновить мультивыбор."""
        offices_file = load_user_settings().offices_file
        try:
            offices = load_offices_table(offices_file)
        except (FileNotFoundError, ValueError) as exc:
            self._controls.set_progress_text(f"Реестр офисов: {exc}")
            return
        self._offices = offices
        self._controls.set_offices(offices)

    def _on_open_device_from_db(self, device_key: str) -> None:
        """Загрузить сохранённый снимок устройства из базы в инспектор.

        Вызывается окном «База принтеров» при двойном щелчке по строке или
        кнопке «Открыть в диагностике»: последний IP-адрес подставляется в
        поле ручного ввода, инспектор получает снимок состояния и журнал
        ошибок (`get_device_latest_report_data`), а строка состояния
        сообщает модель и адрес загруженного аппарата. Двойной щелчок
        открывает только диагностику (браузер запускается лишь кнопкой
        «Веб-морда (EWS)»), а главное окно через `after(150, ...)`
        поднимается поверх остальных окон Windows.
        """
        try:
            stored = get_device_latest_report_data(device_key)
        except (OSError, sqlite3.Error) as exc:
            self._controls.set_progress_text(f"База принтеров: {exc}")
            return
        if stored is None:
            self._controls.set_progress_text(
                "В базе нет сохранённого снимка выбранного устройства"
            )
            return

        ip, snapshot, events = stored
        try:
            result = PrinterScanResult(
                target=PrinterTarget(ip=ip),
                status="ONLINE",
                data=snapshot,
                events=events,
            )
        except ValueError as exc:
            self._controls.set_progress_text(f"База принтеров: {exc}")
            return

        self._controls.set_manual_ip_text(ip)
        office = self._controls.office_for(result)
        report = build_printer_report(ip, snapshot, events)
        self._inspector.show_result(
            result, self._controls.office_text(office), report
        )
        model = str(snapshot.get("model") or "").strip() or NO_VALUE
        self._controls.set_progress_text(
            f"Загружен снимок из базы: {model} ({ip})"
        )
        # Окно базы сворачивается при переходе, поэтому главное окно
        # поднимается поверх остальных приложений Windows.
        self.after(150, self._focus_main_window)

    def _focus_main_window(self) -> None:
        """Поднять главное окно PrintDoctor поверх остальных окон Windows."""
        self.lift()
        self.focus_force()

    def _on_device_deleted_from_db(self, ip: str) -> None:
        """Убрать строку удалённого из базы устройства из таблицы парка.

        Вызывается окном «База принтеров» после удаления тестового или
        не-принтерного аппарата: строка исчезает и из главного окна, а
        кнопка «Сохранить все» пересчитывает доступные ONLINE-принтеры.
        """
        if self._fleet.remove_result(ip):
            self._refresh_save_all()

    def _open_history_dialog(self) -> None:
        """Открыть окно «История и Дельта» или обновить уже открытое."""
        dialog = self._history_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.refresh()
            dialog.focus_force()
            return
        self._history_dialog = HistoryAnalyticsDialog(self)

    def _open_devices_dialog(self) -> None:
        """Открыть окно базы принтеров или обновить уже открытое."""
        dialog = self._devices_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.refresh()
            dialog.focus_force()
            return
        self._devices_dialog = DeviceDatabaseDialog(
            self,
            on_open_device=self._on_open_device_from_db,
            on_delete_device=self._on_device_deleted_from_db,
        )

    def _open_offices_dialog(self) -> None:
        """Открыть окно справочника офисов с перезагрузкой CSV."""
        dialog = self._offices_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.focus_force()
            return
        self._offices_dialog = OfficesDialog(
            self, self._offices, self._on_offices_reloaded
        )

    def _on_offices_reloaded(self, offices: list[OfficeLocation]) -> None:
        """Применить реестр офисов, перезагруженный из справочника."""
        self._offices = offices
        self._controls.set_offices(offices)
        self._controls.set_progress_text(f"Реестр офисов перезагружен: {len(offices)}")

    def _open_settings_dialog(self) -> None:
        """Открыть окно «Настройки» или поднять уже открытое."""
        dialog = self._settings_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.focus_force()
            return
        self._settings_dialog = SettingsDialog(
            self, on_saved=self._apply_user_settings
        )

    def _apply_user_settings(self, settings: UserSettings) -> None:
        """Применить сохранённые настройки к текущему сеансу работы.

        Пересоздаётся база по новому пути из настроек, перечитывается
        реестр офисов, обновляются окна базы и истории, а диапазон паузы
        сохраняется отдельно для следующего сбора. Строка состояния
        сообщает, где теперь лежат база и отчёты.
        """
        self._monitor_delay_range = (
            settings.gentle_delay_min,
            settings.gentle_delay_max,
        )
        try:
            init_db()
        except (OSError, sqlite3.Error) as exc:
            self._controls.set_progress_text(f"Настройки: ошибка базы — {exc}")
            return

        self._reload_offices()
        self._refresh_devices_dialog()
        self._refresh_history_dialog()
        self._controls.set_progress_text(
            f"Настройки применены · база: {settings.db_path} · "
            f"отчёты: {settings.reports_dir}"
        )



def main() -> None:
    """Запустить десктопное приложение PrintDoctor."""
    theme.configure_appearance()
    app = PrintDoctorApp()
    app.mainloop()


if __name__ == "__main__":
    main()
