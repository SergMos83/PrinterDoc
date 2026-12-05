# connectors/local_discovery.py
"""Поиск принтеров в локальной сети и печать через спулер Windows.

Модуль определяет подсети /24 активных интерфейсов текущей машины,
параллельно проверяет адреса `.1`–`.254` на открытые порты 80/9100,
опознаёт найденные устройства через EWS (`connectors.ews_hp`) и умеет
отправлять готовый отчёт в очередь системного принтера Windows.
`print()` и `input()` не используются.
"""

import asyncio
import contextlib
import ipaddress
import socket
import subprocess
import tempfile
from pathlib import Path

from connectors.ews_hp import get_hp_snapshot

# Порты, по которым определяется доступность сетевого принтера.
_PROBE_PORTS: tuple[int, ...] = (80, 9100)

# Порт прямой печати JetDirect: открытый 9100 подтверждает, что это принтер.
_JETDIRECT_PORT: int = 9100

# Название модели для устройств, которые не сообщили её через EWS.
_UNKNOWN_MODEL: str = "Неизвестная модель"

# Адрес для определения IP локального интерфейса: UDP-«подключение»
# не отправляет пакеты, но заставляет ОС выбрать интерфейс по умолчанию.
# 192.0.2.1 — TEST-NET-1 (RFC 5737): адрес зарезервирован для документации
# и гарантированно не принадлежит реальному сервису (вместо 8.8.8.8).
_PUBLIC_PROBE_TARGET: tuple[str, int] = ("192.0.2.1", 80)

# Флаг запуска PowerShell без окна консоли (на не-Windows равен нулю).
_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Команда получения списка установленных принтеров Windows.
_LIST_PRINTERS_COMMAND: str = "Get-Printer | Select-Object -ExpandProperty Name"

# Сообщение об успешной постановке задания в очередь печати Windows.
_PRINT_QUEUED_MESSAGE: str = "Отправлено в очередь Windows"


def _local_ipv4_addresses() -> list[str]:
    """
    Определить IPv4-адреса активных интерфейсов текущей машины.

    Основной адрес получается через UDP-«подключение» к `192.0.2.1:80`
    (TEST-NET-1 из RFC 5737 — пакеты не отправляются, но ОС выбирает
    интерфейс с маршрутом по умолчанию). Дополнительно добавляются адреса,
    сопоставленные имени компьютера. Loopback, неопределённые и групповые
    адреса отбрасываются, дубликаты убираются с сохранением порядка
    обнаружения.
    """
    addresses: list[str] = []

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(_PUBLIC_PROBE_TARGET)
            addresses.append(probe.getsockname()[0])
        except OSError:
            # Нет маршрута по умолчанию — останутся адреса из имени хоста.
            pass

    try:
        info_list = socket.getaddrinfo(
            socket.gethostname(), None, family=socket.AF_INET
        )
    except OSError:
        info_list = []
    addresses.extend(info[4][0] for info in info_list)

    unique: list[str] = []
    seen: set[str] = set()
    for raw in addresses:
        try:
            address = ipaddress.IPv4Address(raw)
        except ValueError:
            continue
        if address.is_loopback or address.is_unspecified or address.is_multicast:
            continue
        text = str(address)
        if text in seen:
            continue
        seen.add(text)
        unique.append(text)
    return unique


def _local_subnets() -> list[ipaddress.IPv4Network]:
    """
    Привести локальные IPv4-адреса машины к списку подсетей /24.

    Возвращается список уникальных сетей в порядке обнаружения адресов;
    пустой список означает, что активных интерфейсов не найдено.
    """
    subnets: list[ipaddress.IPv4Network] = []
    for address in _local_ipv4_addresses():
        network = ipaddress.IPv4Network(f"{address}/24", strict=False)
        if network not in subnets:
            subnets.append(network)
    return subnets


async def _open_ports(
    ip: str,
    ports: tuple[int, ...],
    timeout: float,
) -> frozenset[int]:
    """
    Проверить TCP-порты хоста и вернуть множество открытых портов.

    Для каждого порта выполняется одна попытка `asyncio.open_connection`
    с таймаутом `timeout`; таймауты и ошибки соединения игнорируются.
    Успешное соединение сразу закрывается.
    """
    opened: set[int] = set()
    for port in ports:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=timeout
            )
        except (TimeoutError, OSError):
            continue
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        opened.add(port)
    return frozenset(opened)


async def _probe_host(
    ip: str,
    semaphore: asyncio.Semaphore,
    timeout: float,
) -> frozenset[int]:
    """Проверить хост под семафором и вернуть множество открытых портов."""
    async with semaphore:
        return await _open_ports(ip, _PROBE_PORTS, timeout)


async def _identify_printer(
    ip: str,
    ports: frozenset[int],
    semaphore: asyncio.Semaphore,
) -> dict[str, str] | None:
    """
    Опознать принтер HP по EWS и собрать запись для списка найденных.

    Запрос снимка ограничен семафором. Устройство попадает в результат
    только при наличии одного из признаков принтера:

    * снимок EWS вернул непустое название модели;
    * открыт порт прямой печати 9100 (JetDirect) — такие аппараты печатают,
      но могут не отдавать EWS.

    Хосты только с открытым портом 80 (веб-камеры, роутеры, страницы ошибок
    HTTP) принтерами не считаются: минимальный ONLINE-снимок без модели и
    без порта 9100 отбрасывается, даже если EWS ответил `200`.
    """
    async with semaphore:
        snapshot = await get_hp_snapshot(ip)

    model = ""
    if snapshot.get("error") != "offline":
        model = str(snapshot.get("model") or "").strip()

    if not model and _JETDIRECT_PORT not in ports:
        # Ни модели, ни порта 9100 — это не принтер.
        return None
    if not model:
        model = _UNKNOWN_MODEL

    return {"ip": ip, "model": model, "label": f"{model} ({ip})"}


async def discover_local_subnet_printers(
    concurrency: int = 32,
    timeout: float = 0.8,
) -> list[dict[str, str]]:
    """
    Найти принтеры HP в подсетях /24 локальных интерфейсов текущей машины.

    Подсети определяются через `socket` (UDP-«подключение» к
    `192.0.2.1` — TEST-NET-1, плюс адреса имени компьютера). Все адреса
    `.1`–`.254` каждой подсети параллельно проверяются на TCP-порты 80 и
    9100 с таймаутом `timeout`; одновременность проверки ограничена
    `concurrency`. Для отозвавшихся хостов запрашивается снимок
    `get_hp_snapshot(ip)` (не более восьми запросов одновременно), чтобы
    получить название модели. Принтером хост считается только при
    непустой модели из EWS либо при открытом порте 9100.

    Возвращает список словарей `{"ip", "model", "label"}`, отсортированный
    по возрастанию IPv4-адреса. Если локальных интерфейсов нет, список
    пуст. При `concurrency < 1` выбрасывается `ValueError`.
    """
    if concurrency < 1:
        raise ValueError("Одновременность проверки должна быть не меньше 1")

    candidates: list[str] = []
    seen: set[str] = set()
    for subnet in _local_subnets():
        for host in subnet.hosts():
            ip = str(host)
            if ip in seen:
                continue
            seen.add(ip)
            candidates.append(ip)

    if not candidates:
        return []

    probe_semaphore = asyncio.Semaphore(concurrency)
    probe_results = await asyncio.gather(
        *(_probe_host(ip, probe_semaphore, timeout) for ip in candidates)
    )
    responsive = [
        (ip, ports)
        for ip, ports in zip(candidates, probe_results)
        if ports
    ]
    if not responsive:
        return []

    identify_semaphore = asyncio.Semaphore(min(concurrency, 8))
    identified = await asyncio.gather(
        *(
            _identify_printer(ip, ports, identify_semaphore)
            for ip, ports in responsive
        )
    )

    printers = [item for item in identified if item is not None]
    printers.sort(key=lambda item: ipaddress.IPv4Address(item["ip"]))
    return printers


def get_windows_installed_printers() -> list[str]:
    """
    Получить имена принтеров, установленных в системе Windows.

    Список запрашивается через PowerShell (`Get-Printer`) без окна консоли
    (`CREATE_NO_WINDOW`). Пустые строки отбрасываются, дубликаты убираются
    с сохранением порядка вывода. Если PowerShell недоступен или завершился
    с ошибкой, возвращается пустой список.
    """
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _LIST_PRINTERS_COMMAND],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError:
        return []

    if completed.returncode != 0:
        return []

    printers: list[str] = []
    for line in completed.stdout.splitlines():
        name = line.strip()
        if name and name not in printers:
            printers.append(name)
    return printers


def _escape_ps(value: str) -> str:
    """Экранировать одинарные кавычки для строкового литерала PowerShell."""
    return value.replace("'", "''")


def print_text_to_windows_printer(
    printer_name: str,
    text: str,
) -> tuple[bool, str]:
    """
    Отправить текстовый отчёт на системный принтер Windows.

    Текст сохраняется во временный файл в UTF-8 с BOM, затем PowerShell
    читает его (`Get-Content -Encoding UTF8`) и передаёт в очередь печати
    выбранного принтера (`Out-Printer -Name`). PowerShell запускается без
    окна консоли, временный файл удаляется в любом случае.

    Возвращает `(True, "Отправлено в очередь Windows")` при успешной
    постановке задания либо `(False, текст_ошибки)`.
    """
    name = str(printer_name or "").strip()
    if not name:
        return (False, "Не выбран системный принтер Windows")

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            suffix=".txt",
            encoding="utf-8-sig",
            delete=False,
        ) as stream:
            stream.write(text)
            temp_path = Path(stream.name)

        command = (
            f"Get-Content -LiteralPath '{_escape_ps(str(temp_path))}' "
            "-Encoding UTF8 | "
            f"Out-Printer -Name '{_escape_ps(name)}'"
        )
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        return (False, f"Ошибка запуска PowerShell: {exc}")
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return (False, detail or "Не удалось отправить задание на печать")

    return (True, _PRINT_QUEUED_MESSAGE)
