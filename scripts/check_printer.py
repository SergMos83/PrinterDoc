# scripts/check_printer.py
"""CLI-скрипт диагностики принтера HP по IP.

Снимок состояния и журнал событий запрашиваются через `connectors.ews_hp`,
текстовый сервисный отчёт формируется в `reporting.builder`, а по флагам
командной строки отчёт сохраняется в файл или отправляется на печать
по протоколу RAW (TCP 9100) через `connectors.raw_print`.

После каждого ручного опроса результаты записываются в локальную базу
принтеров (`storage.db.save_scan_results`) и в консоль выводится краткая
сводка: обновлённые устройства, оффлайн-аппараты и новые ошибки.
"""

import argparse
import asyncio
import ipaddress
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from connectors.ews_hp import get_event_log, get_hp_snapshot
from connectors.raw_print import send_raw_print
from connectors.registry import (
    DEEP_SCAN_CONCURRENCY,
    OfficeLocation,
    PrinterScanResult,
    PrinterTarget,
    check_targets_batch,
    expand_office_targets,
    find_offices_by_codes,
    load_offices_table,
    parse_ips_argument,
    split_cli_tokens,
)
from config.settings import (
    OFFICES_FILE_PATH,
    PRINTER_SCAN_COUNT,
    PRINTER_START_OCTET,
)
from reporting.builder import build_printer_report, save_report_to_file
from storage.db import get_known_ips_for_office, save_scan_results

# Одновременность обычного опроса диапазона офиса (без --deep).
_SCAN_CONCURRENCY: int = 10


async def inspect_printer(ip: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Опросить принтер, вывести сервисный отчёт в консоль и вернуть данные.

    Возвращает кортеж (снимок состояния, журнал событий). Если аппарат
    недоступен (offline), журнал событий не запрашивается и возвращается
    пустой список.
    """
    snapshot = await get_hp_snapshot(ip)

    events: list[dict[str, Any]]
    if snapshot.get("error") == "offline":
        events = []
    else:
        events = await get_event_log(ip)

    report_text = build_printer_report(ip, snapshot, events, ascii_only=False)
    print(report_text)
    return snapshot, events


async def main(ip: str) -> None:
    """Выполнить проверку принтера и вывести отчёт в консоль."""
    await inspect_printer(ip)


def _format_office(office: OfficeLocation) -> str:
    """Собрать строку с информацией о локации, пропуская пустые поля."""
    parts: list[str] = [
        f"Локация: {office.code}",
        f"Сеть: {office.subnet}/24",
    ]
    if office.city:
        parts.append(f"Город: {office.city}")
    if office.address:
        parts.append(f"Адрес: {office.address}")
    if office.phone:
        parts.append(f"Тел: {office.phone}")
    return " | ".join(parts)


def _subnet_of(result: PrinterScanResult) -> str:
    """Вернуть адрес сети /24, к которой относится цель результата."""
    if result.target.office is not None:
        return result.target.office.subnet
    network = ipaddress.IPv4Network(
        f"{result.target.ip}/24", strict=False
    )
    return str(network.network_address)


def _save_results_to_db(results: list[PrinterScanResult]) -> None:
    """
    Сохранить результаты ручного опроса в локальную базу SQLite.

    Журнал событий передаётся только по ONLINE-принтерам: для остальных
    статусов история ошибок не пишется. После записи выводится краткая
    сводка обновлённых устройств, оффлайн-аппаратов и новых ошибок. Ошибка
    записи в базу не прерывает диагностику — выводится предупреждение.
    """
    events_by_ip = {
        result.target.ip: result.events
        for result in results
        if result.status == "ONLINE" and result.events
    }
    try:
        summary = save_scan_results(results, events_by_ip)
    except (OSError, sqlite3.Error) as exc:
        print(f"[DB] Ошибка записи в базу: {exc}", file=sys.stderr)
        return

    print(
        f"[DB] Обновлено: {summary.devices_updated} | "
        f"Оффлайн: {summary.offline_marked} | "
        f"Новых ошибок: {summary.new_events}"
    )


async def _print_online_reports(
    results: list[PrinterScanResult],
) -> int:
    """
    Вывести полные сервисные отчёты по всем ONLINE-принтерам.

    Журнал событий берётся из результата опроса (если он уже запрошен)
    либо запрашивается дополнительно. Возвращает количество напечатанных
    отчётов (0, если ONLINE-целей нет).
    """
    printed = 0
    for result in results:
        if result.status != "ONLINE":
            continue
        snapshot = result.data or {}
        events = result.events or await get_event_log(result.target.ip)
        print(
            build_printer_report(
                result.target.ip, snapshot, events, ascii_only=False
            )
        )
        print()
        printed += 1
    return printed


async def _print_scan_results(
    results: list[PrinterScanResult],
    offline_range: tuple[int, int] | None = None,
) -> None:
    """
    Вывести отчёты по найденным принтерам и предупреждения по статусам.

    Для статуса `ONLINE` печатается полный сервисный отчёт. Если все цели
    вернули `NO_ROUTE`, выводится предупреждение по каждой подсети; если все
    вернули `OFFLINE` — сообщение о диапазоне (когда он задан).
    """
    if await _print_online_reports(results):
        return

    if not results:
        print("Цели для опроса не заданы.")
        return

    if all(result.status == "NO_ROUTE" for result in results):
        subnets = sorted(
            {_subnet_of(result) for result in results},
            key=ipaddress.IPv4Address,
        )
        for subnet in subnets:
            print(
                f"[NO_ROUTE] Нет маршрута до подсети {subnet}/24 "
                "(проверьте VPN или маршрутизацию)"
            )
        return

    if all(result.status == "OFFLINE" for result in results):
        if offline_range is not None:
            start_octet, end_octet = offline_range
            print(
                f"[OFFLINE] В диапазоне .{start_octet}–.{end_octet} "
                "активных принтеров не найдено"
            )
        else:
            print(
                "[OFFLINE] Активных принтеров не найдено среди указанных IP"
            )
        return

    for result in results:
        detail = (
            f" ({result.error_detail})" if result.error_detail else ""
        )
        print(f"[{result.status}] {result.target.ip}{detail}")


async def _print_office_results(
    office: OfficeLocation,
    results: list[PrinterScanResult],
    offline_range: tuple[int, int],
) -> None:
    """
    Вывести карточку офиса и результаты опроса его подсети.

    Сначала печатается карточка локации, затем полные отчёты по всем
    найденным ONLINE-принтерам. Если ONLINE-принтеров нет, выводится
    единый статус подсети: `NO_ROUTE` при отсутствии маршрута хотя бы
    к одному адресу, иначе `OFFLINE` с указанием проверенного диапазона.
    """
    print(_format_office(office))

    if await _print_online_reports(results):
        return

    if any(result.status == "NO_ROUTE" for result in results):
        print(
            f"[NO_ROUTE] Нет маршрута до подсети {office.subnet}/24 "
            "(проверьте VPN или маршрутизацию)"
        )
        print()
        return

    start_octet, end_octet = offline_range
    print(
        f"[OFFLINE] В диапазоне .{start_octet}–.{end_octet} "
        "активных принтеров не найдено"
    )
    print()


async def _run_registry(
    file_path: Path,
    office_code: str | Sequence[str] | None,
    count: int,
    raw_ips: str | Sequence[str] | None,
    deep: bool = False,
) -> None:
    """
    Выполнить пакетный опрос принтеров по явным IP или по кодам локаций.

    При заданном `raw_ips` опрашиваются только перечисленные адреса.
    Иначе из `file_path` загружается реестр, по `office_code` находятся
    одна или несколько локаций, для каждой разворачивается диапазон от
    `PRINTER_START_OCTET` длиной `count` адресов, выполняется единый
    пакетный опрос, а результаты выводятся отдельно по каждому офису.

    В обычном режиме к диапазону добавляются известные базе адреса офиса
    (`get_known_ips_for_office`), поэтому ранее найденные DHCP-принтеры с
    адресами `.80`, `.81`, `.151` опрашиваются автоматически. При
    `deep=True` разворачивается вся подсеть `.1–.254` единственного офиса
    с одновременностью `DEEP_SCAN_CONCURRENCY`.

    Ненайденные коды выводятся предупреждением, опрос найденных
    продолжается. Результаты записываются в базу принтеров, после чего
    выводится краткая сводка `[DB]`.
    """
    if raw_ips is not None:
        targets = parse_ips_argument(raw_ips)
        results = await check_targets_batch(
            targets, concurrency=_SCAN_CONCURRENCY, include_events=True
        )
        _save_results_to_db(results)
        await _print_scan_results(results)
        return

    offices = load_offices_table(file_path)
    if not offices:
        print(f"Реестр локаций пуст: {file_path}")
        return

    if office_code is None:
        print("Код локации не задан.", file=sys.stderr)
        return

    found_offices, missing_codes = find_offices_by_codes(
        offices, office_code
    )
    if missing_codes:
        print(
            "[WARNING] Локации не найдены в реестре: "
            f"{', '.join(missing_codes)}",
            file=sys.stderr,
        )
    if not found_offices:
        available = ", ".join(item.code for item in offices)
        print(f"Доступные коды: {available}", file=sys.stderr)
        return

    targets: list[PrinterTarget] = []
    for office in found_offices:
        if deep:
            targets.extend(expand_office_targets(office, deep_scan=True))
            continue
        targets.extend(
            expand_office_targets(
                office,
                start_octet=PRINTER_START_OCTET,
                count=count,
                extra_ips=get_known_ips_for_office(office.code),
            )
        )

    results = await check_targets_batch(
        targets,
        concurrency=DEEP_SCAN_CONCURRENCY if deep else _SCAN_CONCURRENCY,
        include_events=True,
    )
    _save_results_to_db(results)

    grouped: dict[str, list[PrinterScanResult]] = {
        office.code: [] for office in found_offices
    }
    for result in results:
        if result.target.office is not None:
            grouped.setdefault(result.target.office.code, []).append(result)

    offline_range = (
        (1, 254)
        if deep
        else (PRINTER_START_OCTET, PRINTER_START_OCTET + count - 1)
    )
    for office in found_offices:
        await _print_office_results(
            office,
            grouped.get(office.code, []),
            offline_range,
        )


def _build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки."""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.check_printer",
        description=(
            "Диагностика принтера HP по IP-адресу, опрос диапазона "
            "принтеров в подсети офиса из реестра или явных IP."
        ),
    )
    parser.add_argument(
        "ip",
        nargs="?",
        default=None,
        help="IP-адрес принтера, например 192.168.1.50",
    )
    parser.add_argument(
        "--file",
        dest="file_path",
        type=Path,
        default=OFFICES_FILE_PATH,
        metavar="PATH",
        help=(
            "путь к файлу реестра локаций "
            f"(по умолчанию {OFFICES_FILE_PATH})"
        ),
    )
    parser.add_argument(
        "--office",
        nargs="+",
        default=None,
        metavar="CODE",
        help=(
            "коды локаций (2–32 символа) через пробел или запятую "
            "(поиск без учёта регистра)"
        ),
    )
    parser.add_argument(
        "--count",
        type=int,
        default=PRINTER_SCAN_COUNT,
        metavar="N",
        help=(
            "количество проверяемых IP в 50-м диапазоне "
            f"(по умолчанию {PRINTER_SCAN_COUNT})"
        ),
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help=(
            "полный опрос подсети офиса .1–.254 (только один код "
            f"локации, одновременность {DEEP_SCAN_CONCURRENCY})"
        ),
    )
    parser.add_argument(
        "--ips",
        nargs="+",
        default=None,
        metavar="IP",
        help="прямой опрос конкретных IP через пробел или запятую",
    )
    parser.add_argument(
        "--save",
        "-s",
        action="store_true",
        help="сохранить отчёт в файл в папке reports",
    )
    parser.add_argument(
        "--print",
        "-p",
        dest="do_print",
        action="store_true",
        help="отправить отчёт на печать по протоколу RAW (TCP 9100)",
    )
    return parser


async def _run_cli(ip: str, save: bool, do_print: bool) -> None:
    """Проверить принтер, записать результат в базу и выполнить действия."""
    snapshot, events = await inspect_printer(ip)

    status: Literal["ONLINE", "OFFLINE"] = (
        "OFFLINE" if snapshot.get("error") == "offline" else "ONLINE"
    )
    _save_results_to_db(
        [
            PrinterScanResult(
                target=PrinterTarget(ip=ip),
                status=status,
                data=None if status == "OFFLINE" else snapshot,
                events=events,
            )
        ]
    )

    if save:
        report_text = build_printer_report(ip, snapshot, events, ascii_only=False)
        path = save_report_to_file(report_text, ip, snapshot=snapshot)
        print(f"Отчёт сохранён: {path}")

    if do_print:
        print_text = build_printer_report(
            ip, snapshot, events, ascii_only=True, lang="en"
        )
        ok, message = await send_raw_print(ip, print_text)
        print(message if ok else f"Ошибка печати: {message}")


if __name__ == "__main__":
    parser = _build_parser()
    args = parser.parse_args()

    if args.ip is not None and (args.office is not None or args.ips is not None):
        parser.error("позиционный IP нельзя сочетать с --office или --ips")
    if args.office is not None and args.ips is not None:
        parser.error("аргументы --office и --ips взаимоисключающие")
    if args.ip is None and args.office is None and args.ips is None:
        parser.error("укажите IP-адрес, --office или --ips")
    if args.deep and args.office is None:
        parser.error("аргумент --deep используется только вместе с --office")
    if args.deep and len(split_cli_tokens(args.office)) != 1:
        parser.error(
            "--deep требует ровно один код локации, "
            "чтобы не перебирать несколько подсетей"
        )

    try:
        if args.ip is not None:
            asyncio.run(
                _run_cli(ip=args.ip, save=args.save, do_print=args.do_print)
            )
        else:
            asyncio.run(
                _run_registry(
                    file_path=args.file_path,
                    office_code=args.office,
                    count=args.count,
                    raw_ips=args.ips,
                    deep=args.deep,
                )
            )
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(1)
