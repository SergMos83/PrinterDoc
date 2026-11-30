# gui/app.py
"""Главное окно PrintDoctor: мониторинг и диагностика парка принтеров HP.

Модуль координирует интерфейс: верхнюю панель навигации с заголовком,
панель управления режимами сети (`ControlBar`), рабочую область из двух
колонок — `FleetPanel` (парк принтеров) и `InspectorPanel` (инспектор).
Сетевые операции выполняются в отдельном потоке с циклом `asyncio`, а
обновление интерфейса возвращается в главный поток через `after`.
`print()` и `input()` не используются.
"""

import asyncio
import threading
import webbrowser
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import Any

import customtkinter as ctk

from config.settings import OFFICES_FILE_PATH
from connectors.local_discovery import discover_local_subnet_printers
from connectors.registry import (
    OfficeLocation,
    PrinterScanResult,
    PrinterTarget,
    check_targets_batch,
    expand_office_targets,
    load_offices_table,
    parse_ips_argument,
)
from gui import theme
from gui.views import ControlBar, FleetPanel, InspectorPanel, OfficesDialog
from gui.widgets import PrintDialog
from reporting.builder import build_printer_report, save_report_to_file
from storage.db import get_known_ips, init_db, save_snapshot

# Размер порции целей опроса: после неё обновляются прогресс и таблица.
_SCAN_CHUNK_SIZE: int = 6

# Одновременность опроса принтеров внутри порции.
_SCAN_CONCURRENCY: int = 6

# Период опроса результата фоновой операции из главного потока, мс.
_POLL_DELAY_MS: int = 120

# Доли ширины рабочей области: таблица парка шире инспектора.
_FLEET_WEIGHT: int = 53
_INSPECTOR_WEIGHT: int = 47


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
        self._scan_total: int = 0
        self._scan_done: int = 0
        self._offices_dialog: OfficesDialog | None = None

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
        header.grid_columnconfigure(5, weight=1)

        ctk.CTkLabel(
            header, text="PrintDoctor", anchor="w",
            font=("Segoe UI", 18, "bold"), text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w", padx=(16, 6), pady=10)
        ctk.CTkLabel(
            header, text="диагностика HP", font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=1, sticky="w", padx=(0, 22))
        ctk.CTkButton(
            header, text="Мониторинг", width=120, height=30,
            fg_color=theme.BORDER, hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
        ).grid(row=0, column=2, sticky="w", padx=4, pady=8)
        ctk.CTkButton(
            header, text="История и Дельта [Скоро]", width=200, height=30,
            state="disabled", fg_color="transparent", border_width=1,
            border_color=theme.BORDER, text_color=theme.TEXT_MUTED,
            text_color_disabled=theme.TEXT_MUTED,
        ).grid(row=0, column=3, sticky="w", padx=4)
        ctk.CTkButton(
            header, text="Справочник офисов", width=170, height=30,
            fg_color="transparent", hover_color=theme.BORDER,
            border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY, command=self._open_offices_dialog,
        ).grid(row=0, column=4, sticky="w", padx=4)
        ctk.CTkLabel(
            header, text="Stage 1.8", font=("Segoe UI", 9),
            text_color=theme.TEXT_MUTED,
        ).grid(row=0, column=6, sticky="e", padx=(0, 16))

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
        """Остановить фоновый цикл событий и закрыть приложение."""
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self.destroy()

    def _on_check_corporate(self) -> None:
        """Запустить проверку выбранных офисов и ручных IP-адресов."""
        try:
            targets, manual_ips = self._corporate_targets()
        except ValueError as exc:
            self._controls.set_progress_text(f"Ошибка: {exc}")
            return
        self._fleet.set_manual_ips(manual_ips)
        self._begin_scan(targets)

    def _corporate_targets(self) -> tuple[list[PrinterTarget], set[str]]:
        """
        Собрать цели опроса корпоративного режима и введённые вручную IP.

        Для каждого выбранного офиса разворачивается настроенный диапазон
        адресов (`expand_office_targets`), затем добавляются IP из поля
        ручного ввода. Дубликаты удаляются с сохранением порядка,
        некорректный IP приводит к `ValueError`.
        """
        targets: list[PrinterTarget] = []
        selected = set(self._controls.selected_codes())
        for office in self._offices:
            if office.code in selected:
                targets.extend(expand_office_targets(office))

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

    def _begin_scan(self, targets: list[PrinterTarget]) -> None:
        """Запустить опрос целей порциями в фоновом цикле событий."""
        if self._scan_running:
            return
        if not targets:
            self._controls.set_progress_text("Цели для опроса не заданы")
            return
        self._fleet.set_known_ips(get_known_ips())
        self._scan_running = True
        self._scan_total = len(targets)
        self._scan_done = 0
        self._controls.set_progress(0.0)
        self._controls.set_progress_text(f"Проверка: 0 из {self._scan_total}")
        self._controls.set_check_buttons_enabled(False)
        asyncio.run_coroutine_threadsafe(self._scan_targets(targets), self._loop)

    async def _scan_targets(self, targets: list[PrinterTarget]) -> None:
        """Опросить цели порциями и передать результаты в UI-поток."""
        for start in range(0, len(targets), _SCAN_CHUNK_SIZE):
            chunk = targets[start:start + _SCAN_CHUNK_SIZE]
            results = await check_targets_batch(
                chunk,
                concurrency=_SCAN_CONCURRENCY,
                include_events=True,
                check_db_delta=True,
            )
            self.after(0, lambda items=results: self._apply_scan_chunk(items))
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
        """Завершить опрос: обновить прогресс и вернуть кнопки в работу."""
        self._scan_running = False
        self._controls.set_progress(1.0)
        self._controls.set_progress_text("Готово")
        self._controls.set_check_buttons_enabled(True)
        self._refresh_save_all()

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
        """Сохранить отчёт принтера в файл и историю, вернуть путь к файлу."""
        snapshot = result.data or {}
        report = build_printer_report(result.target.ip, snapshot, result.events)
        path = save_report_to_file(report, result.target.ip, snapshot=snapshot)
        save_snapshot(
            result.target.ip,
            self._controls.office_code(result),
            snapshot,
            result.events,
        )
        return path

    def _on_save_report(self) -> None:
        """Сохранить отчёт выбранного принтера в файл и в историю SQLite."""
        result = self._fleet.selected_result()
        if result is None or result.status != "ONLINE":
            self._inspector.set_action_status(
                "Выберите ONLINE-принтер для сохранения"
            )
            return
        path = self._save_result(result)
        self._inspector.set_action_status(f"Отчёт сохранён: {path}")

    def _on_save_all(self) -> None:
        """Сохранить отчёты всех ONLINE-принтеров в файлы и в SQLite."""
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
        try:
            offices = load_offices_table(OFFICES_FILE_PATH)
        except (FileNotFoundError, ValueError) as exc:
            self._controls.set_progress_text(f"Реестр офисов: {exc}")
            return
        self._offices = offices
        self._controls.set_offices(offices)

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


def main() -> None:
    """Запустить десктопное приложение PrintDoctor."""
    theme.configure_appearance()
    app = PrintDoctorApp()
    app.mainloop()


if __name__ == "__main__":
    main()
