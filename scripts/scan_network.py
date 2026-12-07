# scripts/scan_network.py
"""Интерактивный CLI-скрипт сканирования подсети и диагностики найденных принтеров."""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from connectors.ews_hp import get_event_log, get_hp_snapshot
from connectors.net_scan import PrinterCandidate, scan_auto, scan_ips, scan_subnet
from connectors.raw_print import send_raw_print
from reporting.builder import (
    build_printer_report,
    build_summary_report,
    save_report_to_file,
)
from scripts.check_printer import inspect_printer


def _build_parser() -> argparse.ArgumentParser:
    """
    Собрать парсер аргументов командной строки.

    Позиционный cidr необязателен: если он не задан и файл со списком
    адресов не указан, выполняется автопоиск локальных подсетей.
    """
    parser = argparse.ArgumentParser(
        prog="python -m scripts.scan_network",
        description=(
            "Поиск сетевых принтеров: автопоиск локальных подсетей, "
            "сканирование CIDR, пассивный режим по ARP-кэшу или список IP из файла."
        ),
    )
    parser.add_argument(
        "cidr",
        nargs="?",
        default=None,
        help="подсеть для сканирования, например 192.168.1.0/24",
    )
    parser.add_argument(
        "--passive",
        action="store_true",
        help="пассивный режим: проверять только адреса из ARP-кэша",
    )
    parser.add_argument(
        "--file",
        dest="file_path",
        metavar="PATH",
        default=None,
        help="текстовый файл со списком IPv4-адресов (по одному в строке)",
    )
    return parser


def _read_ips_from_file(path: str) -> list[str]:
    """
    Прочитать список IPv4-адресов из текстового файла.

    Пустые строки и строки, начинающиеся с #, пропускаются.
    Возвращает адреса в порядке их следования в файле.
    """
    ips: list[str] = []
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        ips.append(line)
    return ips


def _printer_status(snapshot: dict[str, Any]) -> str:
    """Вернуть текстовый статус принтера по снимку состояния."""
    if snapshot.get("error"):
        return "offline"

    status = str(snapshot.get("status") or "").strip()
    return status or "—"


async def _probe_printer(ip: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Запросить снимок состояния и журнал событий без вывода отчёта в консоль.

    Если аппарат недоступен (offline), журнал событий не запрашивается
    и возвращается пустой список.
    """
    snapshot = await get_hp_snapshot(ip)

    if snapshot.get("error") == "offline":
        return snapshot, []

    return snapshot, await get_event_log(ip)


async def _collect_summary_items(
    candidates: list[PrinterCandidate],
    cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    """
    Собрать элементы для build_summary_report с кэшированием опроса.

    Принтеры, которых нет в cache, опрашиваются параллельно через
    asyncio.gather, поэтому повторных запросов в рамках сеанса не бывает.
    Каждый элемент содержит IP-адрес, модель, счётчик страниц, статус
    и снимок состояния.
    """
    pending = [candidate for candidate in candidates if candidate.ip not in cache]
    if pending:
        responses = await asyncio.gather(
            *(_probe_printer(candidate.ip) for candidate in pending)
        )
        for candidate, response in zip(pending, responses):
            cache[candidate.ip] = response

    items: list[dict[str, Any]] = []
    for candidate in candidates:
        snapshot, _events = cache[candidate.ip]
        items.append(
            {
                "ip": candidate.ip,
                "model": snapshot.get("model") or candidate.model,
                "page_count": snapshot.get("page_count", 0),
                "status": _printer_status(snapshot),
                "snapshot": snapshot,
            }
        )

    return items


async def _print_printer_report(
    ip: str,
    snapshot: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    """
    Сформировать англоязычную ASCII-версию отчёта и отправить её на печать.

    Отчёт печатается в кодировке ASCII (`ascii_only=True`, `lang="en"`),
    чтобы не зависеть от наличия кириллических шрифтов в прошивке принтера.
    """
    print_text = build_printer_report(
        ip, snapshot, events, ascii_only=True, lang="en"
    )
    ok, message = await send_raw_print(ip, print_text)
    print(message if ok else f"Ошибка печати: {message}")


async def _save_summary(
    candidates: list[PrinterCandidate],
    cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]],
) -> None:
    """Сохранить общую сводку по всем принтерам в файл."""
    items = await _collect_summary_items(candidates, cache)
    summary_text = build_summary_report(items)
    path = save_report_to_file(summary_text, ip="all", prefix="Summary_All")
    print(f"Сводка сохранена: {path}")


async def _print_summary(
    candidates: list[PrinterCandidate],
    cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]],
) -> None:
    """
    Отправить общую англоязычную сводку на выбранный принтер.

    Пользователю показывается нумерованный список найденных принтеров
    со статусом и состоянием порта 9100; пустой ввод отменяет печать.
    Сводка печатается в кодировке ASCII (`lang="en"`), чтобы не зависеть
    от наличия кириллических шрифтов в прошивке принтера.
    """
    items = await _collect_summary_items(candidates, cache)
    summary_text = build_summary_report(items, lang="en")

    print("\nПринтеры для печати сводки:")
    for index, (candidate, item) in enumerate(zip(candidates, items), start=1):
        model = item.get("model") or "Неизвестный принтер"
        status = str(item.get("status") or "—")
        port_state = "открыт" if 9100 in candidate.open_ports else "закрыт"
        print(
            f"  [{index}] {candidate.ip} — {model}, "
            f"статус: {status}, порт 9100: {port_state}"
        )

    answer = input(
        "На какой принтер отправить сводку? [1..N, Enter — отмена]: "
    ).strip()
    if not answer:
        print("Печать сводки отменена.")
        return

    if not answer.isdigit() or not 1 <= int(answer) <= len(candidates):
        print("Некорректный номер принтера: сводка не отправлена.")
        return

    target = candidates[int(answer) - 1]
    ok, message = await send_raw_print(target.ip, summary_text)
    print(message if ok else f"Ошибка печати: {message}")


def _build_prompt(current_ip: str | None) -> str:
    """Собрать приглашение ввода с учётом выбранного принтера."""
    commands = (
        "0 / Enter — общая сводка, 1..N — отчёт по принтеру, "
        "sa — сохранить сводку, pa — печать сводки, q — выход"
    )
    if current_ip is not None:
        commands += (
            f", p — печать отчёта {current_ip}, "
            f"s — сохранить отчёт {current_ip}"
        )
    return f"\nВыберите пункт [{commands}]: "


async def main(
    cidr: str | None = None,
    passive: bool = False,
    file_path: str | None = None,
) -> None:
    """
    Просканировать подсеть, файл адресов или автонайденные сети и выбрать принтер.

    Если задан file_path, адреса читаются из файла и передаются в scan_ips.
    Если cidr не задан, сети определяются автоматически через scan_auto()
    (включая APIPA 169.254.0.0/16 при прямом подключении по кабелю).
    Флаг passive включает mode="passive": проверяются только адреса из
    ARP-кэша. Пункт [0] или Enter выводит общую сводку по всем принтерам,
    номер принтера — подробный отчёт через scripts.check_printer,
    sa — сохранение сводки в файл, pa — печать сводки на выбранный принтер,
    p — печать отчёта по текущему принтеру, s — сохранение этого отчёта
    в файл, q — выход из программы.
    """
    mode = "passive" if passive else "active"

    if file_path is not None:
        ips = _read_ips_from_file(file_path)
        print(f"Сканирование {len(ips)} адресов из файла {file_path}...")
        candidates = await scan_ips(ips)
    elif cidr is None:
        cidrs, candidates = await scan_auto(mode=mode)

        if not cidrs:
            print(
                "Локальные IPv4-сети не найдены. "
                "Укажите подсеть вручную: python -m scripts.scan_network <CIDR>"
            )
            return

        cidr_list = ", ".join(cidrs)
        print(f"=== Автопоиск принтеров в локальных сетях (режим {mode}) ===")
        print(f"Просканированные подсети ({len(cidrs)}): {cidr_list}")
    else:
        print(f"Сканирование подсети {cidr} (режим {mode})...")
        candidates = await scan_subnet(cidr, mode=mode)

    if not candidates:
        print("Принтеры не обнаружены.")
        return

    print(f"\nНайденные принтеры ({len(candidates)}):")
    for index, candidate in enumerate(candidates, start=1):
        model = candidate.model or "Неизвестный принтер"
        ports = ", ".join(str(port) for port in candidate.open_ports)
        print(
            f"  [{index}] {model} — {candidate.ip} "
            f"(порты: {ports} | {candidate.source})"
        )

    print("  [0] Общая сводка по всем принтерам (Enter)")
    print("  [1..N] Подробный отчёт по принтеру")
    print("  [sa] Сохранить общую сводку по всем принтерам в файл")
    print("  [pa] Распечатать общую сводку на выбранный принтер")
    print("  [q] Выход")

    cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    current_ip: str | None = None
    current_snapshot: dict[str, Any] | None = None
    current_events: list[dict[str, Any]] = []

    while True:
        choice = input(_build_prompt(current_ip)).strip().lower()

        if choice in ("q", "quit", "exit", "й"):
            break

        if choice in ("", "0"):
            items = await _collect_summary_items(candidates, cache)
            print()
            print(build_summary_report(items))
            print()
            continue

        if choice in ("sa", "ыф"):
            await _save_summary(candidates, cache)
            continue

        if choice in ("pa", "зф"):
            await _print_summary(candidates, cache)
            continue

        if choice in ("p", "з"):
            if current_ip is None or current_snapshot is None:
                print(
                    "Текущий принтер не выбран. Откройте отчёт по номеру 1..N "
                    "или используйте pa для печати общей сводки."
                )
                continue
            await _print_printer_report(
                current_ip, current_snapshot, current_events
            )
            continue

        if choice in ("s", "ы"):
            if current_ip is None or current_snapshot is None:
                print(
                    "Текущий принтер не выбран. Откройте отчёт по номеру 1..N "
                    "или используйте sa для сохранения общей сводки."
                )
                continue
            report_text = build_printer_report(
                current_ip, current_snapshot, current_events, ascii_only=False
            )
            path = save_report_to_file(
                report_text, current_ip, snapshot=current_snapshot
            )
            print(f"Отчёт сохранён: {path}")
            continue

        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            selected = candidates[int(choice) - 1]
            current_snapshot, current_events = await inspect_printer(selected.ip)
            current_ip = selected.ip
            cache[current_ip] = (current_snapshot, current_events)
            continue

        print(
            "Недопустимый выбор. Введите 0 или Enter — общая сводка, "
            "1..N — отчёт по принтеру, sa — сохранить сводку, "
            "pa — печать сводки, q — выход."
        )


if __name__ == "__main__":
    args = _build_parser().parse_args()

    if args.file_path is not None and not Path(args.file_path).is_file():
        print(
            f"Файл со списком адресов не найден: {args.file_path}",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        asyncio.run(
            main(cidr=args.cidr, passive=args.passive, file_path=args.file_path)
        )
    except ValueError as exc:
        print(f"Некорректная маска подсети: {exc}", file=sys.stderr)
        sys.exit(1)
