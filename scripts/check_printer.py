# scripts/check_printer.py
"""CLI-скрипт диагностики принтера HP по IP.

Снимок состояния и журнал событий запрашиваются через `connectors.ews_hp`,
текстовый сервисный отчёт формируется в `reporting.builder`, а по флагам
командной строки отчёт сохраняется в файл или отправляется на печать
по протоколу RAW (TCP 9100) через `connectors.raw_print`.
"""

import argparse
import asyncio
from typing import Any

from connectors.ews_hp import get_event_log, get_hp_snapshot
from connectors.raw_print import send_raw_print
from reporting.builder import build_printer_report, save_report_to_file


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


def _build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки."""
    parser = argparse.ArgumentParser(
        prog="python -m scripts.check_printer",
        description=(
            "Диагностика принтера HP по IP-адресу с сохранением отчёта "
            "в файл и отправкой отчёта на печать по TCP 9100."
        ),
    )
    parser.add_argument("ip", help="IP-адрес принтера, например 192.168.1.50")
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
    """Проверить принтер и выполнить запрошенные действия с отчётом."""
    snapshot, events = await inspect_printer(ip)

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
    args = _build_parser().parse_args()
    asyncio.run(_run_cli(ip=args.ip, save=args.save, do_print=args.do_print))
