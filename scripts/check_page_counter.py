# scripts/check_page_counter.py
"""Headless-проверка защиты счётчика страниц PrintDoctor (v1.2.3).

Скрипт не запускает GUI и не собирает PyInstaller: он работает с
временными файлами SQLite из `tempfile` и проверяет сценарии бага
«счётчик страниц сбрасывается в 0»:

1. первый опрос сохраняет валидный пробег `22 606`;
2. Deep Sleep / закрытый EWS (`page_count=None`) и нулевое показание
   (`page_count=0`) не затирают `22 606` и не пишут нулевую точку в
   историю `snapshots`;
3. следующий валидный опрос `22 610` даёт дельту `+4` в «Реестре
   принтеров» и в аналитике периода;
4. первое валидное показание `1 998` после нулевого опроса даёт дельту
   `0`, а не ложный всплеск `+1 998`;
5. одноразовая миграция (`repair_page_count_anomalies`) восстанавливает
   пробег аппарата и чистит нулевые точки истории, повторный запуск
   ничего не меняет.

Запуск из корня репозитория: `python -m scripts.check_page_counter`.
Код выхода `0` — все проверки пройдены, `1` — первая же неудача.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from connectors.ews_hp import DEEP_SLEEP_STATUS, minimal_online_snapshot
from connectors.registry import OfficeLocation, PrinterScanResult, PrinterTarget
from storage.db import (
    compute_page_delta,
    get_period_analytics,
    init_db,
    list_devices,
    repair_page_count_anomalies,
    save_scan_results,
)

# Локация и адреса тестовых аппаратов.
_OFFICE: OfficeLocation = OfficeLocation(code="MSK1", subnet="192.168.1.0/24")
_IP: str = "192.168.1.50"
_SECOND_IP: str = "192.168.1.51"

# Серийные номера и ключи тестовых аппаратов.
_SERIAL: str = "CN12345"
_SECOND_SERIAL: str = "CN777"
_KEY: str = f"sn:{_SERIAL}"
_SECOND_KEY: str = f"sn:{_SECOND_SERIAL}"

# Пробег из отчёта о баге: 22 606 страниц, затем «1 998» после нуля.
_BASE_PAGES: int = 22_606
_NEXT_PAGES: int = 22_610
_SPIKE_PAGES: int = 1_998


def _snapshot(pages: int | None, serial: str = _SERIAL) -> dict[str, Any]:
    """Собрать снимок ONLINE-опроса с заданным счётчиком страниц.

    `pages=None` повторяет ответ Deep Sleep / закрытого EWS (телеметрии
    нет), `pages=0` — страховочный вариант, когда коннектор всё же отдал
    ноль вместо `None`.
    """
    return {
        "model": "HP LaserJet Pro M428fdw",
        "status": "",
        "toner": {"black": {"level": 45}},
        "page_count": pages,
        "device_info": {
            "serial_number": serial,
            "product_number": "W1A28A",
            "firmware": "002.2306A",
            "hostname": "printer-1",
            "mac_address": "AA:BB:CC:00:11:22",
        },
        "usage": {
            "total_pages": pages,
            "duplex_sheets": 120,
            "copy_pages": 0,
            "scan_total": 0,
            "scan_flatbed": None,
            "scan_adf": None,
        },
        "capabilities": {"is_mfp": True, "has_adf": True},
        "jams": {"total": 3},
    }


def _save(
    db_path: Path,
    pages: int | None,
    ip: str = _IP,
    serial: str = _SERIAL,
) -> None:
    """Сохранить один ONLINE-результат опроса в базу принтеров."""
    result = PrinterScanResult(
        target=PrinterTarget(ip=ip, office=_OFFICE),
        status="ONLINE",
        data=_snapshot(pages, serial),
    )
    save_scan_results([result], db_path=db_path)


def _save_deep_sleep(db_path: Path) -> None:
    """Сохранить минимальный снимок глубокого сна (без телеметрии).

    Серийный номер в таком снимке неизвестен, поэтому аппарат адресуется
    ключом `ip:`: запись `sn:` не должна пострадать от пустого снимка.
    """
    result = PrinterScanResult(
        target=PrinterTarget(ip=_IP, office=_OFFICE),
        status="ONLINE",
        data=minimal_online_snapshot(DEEP_SLEEP_STATUS),
    )
    save_scan_results([result], db_path=db_path)


def _device(db_path: Path, device_key: str) -> dict[str, Any]:
    """Вернуть запись аппарата из `devices` по ключу устройства."""
    for device in list_devices(include_archived=True, db_path=db_path):
        if str(device.get("device_key") or "") == device_key:
            return device
    raise SystemExit(f"FAIL: аппарат {device_key} не найден в базе")


def _page_history(db_path: Path, device_key: str) -> list[int | None]:
    """Вернуть историю счётчика страниц аппарата в порядке вставки."""
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT page_count FROM snapshots WHERE device_key = ? "
            "ORDER BY id",
            (device_key,),
        ).fetchall()
    return [row[0] for row in rows]


def _period_delta(db_path: Path, device_key: str) -> Any:
    """Вернуть дельту периода «за всё время» для указанного аппарата."""
    analytics = get_period_analytics(days=None, db_path=db_path)
    for item in analytics.get("devices") or []:
        if str(item.get("device_key")) == device_key:
            return item.get("page_delta")
    return None


def _expect(actual: Any, expected: Any, title: str) -> None:
    """Сравнить фактическое значение с ожидаемым и напечатать результат."""
    status = "OK" if actual == expected else "FAIL"
    print(f"[{status}] {title}: получено {actual!r}, ожидалось {expected!r}")
    if actual != expected:
        raise SystemExit(1)


def _corrupt_history(db_path: Path) -> None:
    """Смоделировать повреждённые данные версии 1.2.1 напрямую в SQLite.

    Пробег аппарата обнуляется, а в историю дописывается аномальная
    нулевая точка — так выглядели записи после опроса спящего принтера.
    """
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "UPDATE devices SET last_page_count = 0 WHERE device_key = ?",
            (_KEY,),
        )
        connection.execute(
            "INSERT INTO snapshots ("
            "device_key, office_code, ip, scanned_at, page_count"
            ") VALUES (?, ?, ?, ?, 0)",
            (_KEY, _OFFICE.code, _IP, "2026-12-09T10:00:00"),
        )
        connection.commit()


def _check_delta_rules() -> None:
    """Проверить граничные случаи расчёта прироста пробега."""
    _expect(
        compute_page_delta(_BASE_PAGES, _NEXT_PAGES),
        4,
        "Обычный прирост от 22 606 к 22 610",
    )
    _expect(
        compute_page_delta(0, _SPIKE_PAGES),
        0,
        "Прирост от нуля не даёт +1 998",
    )
    _expect(
        compute_page_delta(None, _SPIKE_PAGES),
        0,
        "Прирост от неизвестного значения равен 0",
    )
    _expect(
        compute_page_delta(_BASE_PAGES, 0),
        0,
        "Обнуление счётчика не даёт отрицательную дельту",
    )
    _expect(
        compute_page_delta(_NEXT_PAGES, _BASE_PAGES),
        0,
        "Замена платы форматтера не даёт отрицательную дельту",
    )


def _check_scan_cycle(db_path: Path) -> None:
    """Проверить, что нулевые и пустые ответы не ломают пробег и дельту."""
    _save(db_path, _BASE_PAGES)
    _expect(
        _device(db_path, _KEY)["last_page_count"],
        _BASE_PAGES,
        "Первый опрос сохранил пробег",
    )
    _expect(
        _device(db_path, _KEY)["page_delta"],
        None,
        "После единственного показания дельта не считается",
    )

    # Deep Sleep: минимальный снимок без счётчика страниц.
    _save_deep_sleep(db_path)
    # Закрытый EWS: коннектор отдал `None` вместо нуля.
    _save(db_path, None)
    # Страховка: даже если коннектор отдал `0`, хранилище его не запишет.
    _save(db_path, 0)

    _expect(
        _device(db_path, _KEY)["last_page_count"],
        _BASE_PAGES,
        "Deep Sleep не обнулил 22 606",
    )
    _expect(
        _page_history(db_path, _KEY),
        [_BASE_PAGES, None, None, None],
        "История содержит только положительное показание и пустые точки",
    )

    # Следующий валидный опрос: 22 606 → 22 610.
    _save(db_path, _NEXT_PAGES)
    _expect(
        _device(db_path, _KEY)["last_page_count"],
        _NEXT_PAGES,
        "Валидный опрос обновил пробег",
    )
    _expect(
        _device(db_path, _KEY)["page_delta"],
        4,
        "Прирост пробега между 22 606 и 22 610",
    )
    _expect(_period_delta(db_path, _KEY), 4, "Аналитика периода: напечатано 4")

    # Повторный нулевой опрос не даёт падения дельты.
    _save(db_path, 0)
    _expect(
        _device(db_path, _KEY)["page_delta"],
        4,
        "Нулевой опрос сохранил дельту +4",
    )


def _check_spike_after_zero(db_path: Path) -> None:
    """Проверить, что 1 998 после нуля не даёт ложный всплеск +1 998."""
    _save(db_path, 0, ip=_SECOND_IP, serial=_SECOND_SERIAL)
    _expect(
        _device(db_path, _SECOND_KEY)["last_page_count"],
        None,
        "Нулевой снимок не записал пробег 0",
    )
    _save(db_path, _SPIKE_PAGES, ip=_SECOND_IP, serial=_SECOND_SERIAL)
    _expect(
        _device(db_path, _SECOND_KEY)["last_page_count"],
        _SPIKE_PAGES,
        "Первое валидное показание сохранено",
    )
    _expect(
        _device(db_path, _SECOND_KEY)["page_delta"],
        0,
        "Первое валидное 1 998 после нуля даёт прирост 0, а не +1 998",
    )


def _check_repair(db_path: Path) -> None:
    """Проверить одноразовую миграцию: восстановление и идемпотентность."""
    _corrupt_history(db_path)
    _expect(
        _device(db_path, _KEY)["last_page_count"],
        0,
        "Повреждённая запись обнулена перед миграцией",
    )

    restored = repair_page_count_anomalies(db_path)
    _expect(restored >= 1, True, "Миграция восстановила запись аппарата")
    _expect(
        _device(db_path, _KEY)["last_page_count"],
        _NEXT_PAGES,
        "Миграция вернула последний положительный пробег",
    )
    history = _page_history(db_path, _KEY)
    _expect(
        [value for value in history if value is not None and value <= 0],
        [],
        "Нулевые точки истории вычищены",
    )
    _expect(
        repair_page_count_anomalies(db_path),
        0,
        "Повторный запуск миграции ничего не меняет",
    )


def _check_startup_migration(db_path: Path) -> None:
    """Проверить, что очистка выполняется прозрачно при инициализации базы."""
    _corrupt_history(db_path)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA user_version = 1")
        connection.commit()

    init_db(db_path)
    _expect(
        _device(db_path, _KEY)["last_page_count"],
        _NEXT_PAGES,
        "Стартовая миграция вернула пробег без ручного вызова",
    )
    with closing(sqlite3.connect(db_path)) as connection:
        version = int(
            connection.execute("PRAGMA user_version").fetchone()[0] or 0
        )
    _expect(version, 2, "Версия схемы базы повышена до 2")


def main() -> int:
    """Прогнать все сценарии на временной базе и вернуть код выхода."""
    with tempfile.TemporaryDirectory(prefix="printdoctor_v123_") as tmp:
        db_path = Path(tmp) / "printdoctor.db"
        init_db(db_path)

        _check_delta_rules()
        _check_scan_cycle(db_path)
        _check_spike_after_zero(db_path)
        _check_repair(db_path)
        _check_startup_migration(db_path)

    print("Все проверки счётчика страниц пройдены.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
