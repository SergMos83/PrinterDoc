# connectors/net_scan.py
"""Модуль асинхронного сканирования подсети и поиска сетевых принтеров.

XML-ответы EWS разбираются `defusedxml.ElementTree` (защита от XML-бомб и
внешних сущностей, снятие предупреждений Bandit B314/B405). Воркеры
`scan_ips` изолированы друг от друга, поэтому сбой одного узла не прерывает
`asyncio.gather` и не закрывает общий `SnmpEngine` под работающими
задачами.

Стандартные OID Printer-MIB / HOST-RESOURCES-MIB и SNMP-реквизиты по
умолчанию берутся из универсального сборщика `connectors.snmp_printer_mib`,
поэтому точечный фоллбэк и полный опрос по RFC 3805 используют один набор
констант. MAC-адрес найденного по SNMP аппарата читается из таблицы
`ifPhysAddress` функцией `query_printer_mac` и попадает в
`PrinterCandidate.mac`: инженер видит адрес ещё до открытия карточки.
"""

import asyncio
import contextlib
import ipaddress
import re
from collections.abc import Sequence
from typing import Any

import aiohttp
import defusedxml.ElementTree as ET
from pydantic import BaseModel, Field
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    get_cmd,
)

from connectors.snmp_printer_mib import (
    HR_DEVICE_DESCR_OID,
    PRT_GENERAL_SERIAL_NUMBER_OID,
    PRT_MARKER_LIFE_COUNT_INDEX_OID,
    SNMP_DEFAULT_COMMUNITY,
    SNMP_MIB_TIMEOUT,
    SNMP_MP_MODELS,
    SYS_DESCR_OID,
    query_printer_mac,
)

IDENTIFY_CONCURRENCY_DEFAULT: int = 20

# Индексированный OID `prtMarkerLifeCount` первого маркера: фоллбэк читает
# общий пробег точечным GET-запросом.
PRT_MARKER_LIFE_COUNT_OID: str = PRT_MARKER_LIFE_COUNT_INDEX_OID

# Порядок опроса OID фоллбэка и их подписи (используются в «сыром
# отпечатке» устройства и в диагностических выгрузках).
SNMP_FALLBACK_OIDS: tuple[tuple[str, str], ...] = (
    ("hrDeviceDescr", HR_DEVICE_DESCR_OID),
    ("sysDescr", SYS_DESCR_OID),
    ("prtMarkerLifeCount", PRT_MARKER_LIFE_COUNT_OID),
    ("prtGeneralSerialNumber", PRT_GENERAL_SERIAL_NUMBER_OID),
)

# Таймаут одного SNMP-запроса фоллбэка по умолчанию, секунды.
SNMP_FALLBACK_TIMEOUT: float = SNMP_MIB_TIMEOUT

# Тексты ответов pysnmp на отсутствующий OID: такие значения не являются
# данными принтера и не попадают в снимок.
_SNMP_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "no such object",
    "no such instance",
    "no more variables",
    "end of mib",
)

KNOWN_PRINTER_VENDORS: tuple[str, ...] = (
    "HP",
    "HEWLETT-PACKARD",
    "CANON",
    "KYOCERA",
    "BROTHER",
    "XEROX",
    "RICOH",
    "EPSON",
    "SAMSUNG",
    "LEXMARK",
    "KONICA",
    "SHARP",
    "PANTUM",
)

APIPA_NETWORK: ipaddress.IPv4Network = ipaddress.IPv4Network("169.254.0.0/16")

# Широковещательный адрес подсети APIPA: используется только в режиме "active"
APIPA_BROADCAST_IP: str = "169.254.255.255"

# Минимальный SNMPv2c GET-запрос sysDescr (1.3.6.1.2.1.1.1.0) с community "public":
# пробуждает HP JetDirect и заставляет Windows обновить ARP-таблицу
SNMP_PROBE_PAYLOAD: bytes = b"\x30\x29\x02\x01\x01\x04\x06public\xa0\x1c\x02\x04\x70\x72\x6e\x74\x02\x01\x00\x02\x01\x00\x30\x0e\x30\x0c\x06\x08\x2b\x06\x01\x02\x01\x01\x01\x00\x05\x00"

# Минимальный SLPv2 Service Request (тип сервиса "printer"):
# второй протокол пробуждения, который поддерживают сетевые принтеры HP
SLP_PROBE_PAYLOAD: bytes = b"\x02\x01\x00\x00\x1d\x00\x00\x00\x00\x00\x00\x01\x00\x02en\x00\x00\x00\x07printer\x00\x00\x00\x00"

# Служебные метки вывода ipconfig / arp -a (английская и русская локализация):
# по ним определяется, что вывод декодирован в правильной кодировке
_CONSOLE_LABEL_MARKERS: tuple[str, ...] = (
    "IPv4 Address",
    "Subnet Mask",
    "IP-адрес",
    "Маска подсети",
    "Interface:",
    "Интерфейс",
)

_ARP_SECTION_RE: re.Pattern[str] = re.compile(
    r"^(?:Интерфейс|Interface):\s*(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+---\s+0x[0-9a-fA-F]+"
)
# Запасной вариант разбора заголовка секции: на случай, когда кириллическая
# метка "Интерфейс" потерялась при декодировании вывода
_ARP_SECTION_FALLBACK_RE: re.Pattern[str] = re.compile(
    r"^(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+---\s+0x[0-9a-fA-F]+"
)
_ARP_ENTRY_RE: re.Pattern[str] = re.compile(
    r"^(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+[0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5}\b"
)
_IPCONFIG_FIELD_RE: re.Pattern[str] = re.compile(
    r"^(?P<label>[^:]+?)\s*:\s*(?P<value>.*)$"
)
_IPV4_RE: re.Pattern[str] = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")

_ADAPTER_BLUETOOTH_MARKERS: tuple[str, ...] = ("bluetooth", "блютуз", "блютус")
_ADAPTER_VIRTUAL_MARKERS: tuple[str, ...] = (
    "virtual",
    "виртуальн",
    "vmware",
    "hyper-v",
    "loopback",
    "pseudo",
    "tunnel",
    "isatap",
    "teredo",
)


class PrinterCandidate(BaseModel):
    """Модель обнаруженного в сети устройства-кандидата."""

    ip: str
    model: str | None = None
    mac: str | None = None
    vendor: str | None = None
    open_ports: list[int] = Field(default_factory=list)
    source: str  # "http" | "snmp" | "tcp"


async def tcp_probe(ip: str, port: int, timeout: float = 1.0) -> bool:
    """
    Открыть TCP-соединение через asyncio.open_connection.

    Возвращает True, если порт открыт, иначе False.
    """
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port),
            timeout=timeout,
        )
        return True
    except (TimeoutError, OSError):
        return False
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


def _detect_vendor(text: str) -> str | None:
    """
    Определить производителя принтера по текстовому описанию устройства.

    Возвращает нормализованное имя вендора ("HP", "Kyocera", ...)
    или None, если известный производитель не найден.
    """
    upper_text = text.upper()

    # "HEWLETT-PACKARD" — это тот же HP, поэтому проверяем раньше остальных
    if "HEWLETT-PACKARD" in upper_text:
        return "HP"

    for vendor in KNOWN_PRINTER_VENDORS:
        if vendor in upper_text:
            # Короткие аббревиатуры (HP) оставляем как есть,
            # полные имена приводим к виду "Kyocera", "Brother", ...
            return vendor if len(vendor) <= 2 else vendor.capitalize()

    return None


def _parse_snmp_model(sys_descr: str) -> str:
    """
    Извлечь модель принтера из строки SNMP sysDescr.

    Если строка содержит фрагмент "MODEL:", берётся значение до ближайшей
    запятой или точки с запятой. Иначе возвращается очищенная строка
    sys_descr[:100].
    """
    match = re.search(r"MODEL:\s*([^,;]+)", sys_descr, re.IGNORECASE)
    if match is not None:
        model = match.group(1).strip()
        if model:
            return model

    return sys_descr[:100].strip()


async def _query_snmp_sysdescr(
    ip: str,
    timeout: float,
    snmp_engine: SnmpEngine | None = None,
) -> str | None:
    """
    Запросить SNMPv2c sysDescr (UDP 161) у устройства по заданному IP.

    Возвращает строку sysDescr или None при таймауте, отсутствии ответа,
    SNMP-ошибке или сетевом исключении.

    Если внешний snmp_engine не передан, создаётся локальный SnmpEngine,
    диспетчер которого закрывается в блоке finally.
    """
    own_engine: SnmpEngine | None = None
    engine: SnmpEngine = snmp_engine if snmp_engine is not None else SnmpEngine()
    if snmp_engine is None:
        own_engine = engine

    try:
        transport_target = await UdpTransportTarget.create(
            (ip, 161), timeout=timeout, retries=0
        )
        error_indication, error_status, _error_index, var_binds = await get_cmd(
            engine,
            CommunityData("public", mpModel=1),
            transport_target,
            ContextData(),
            ObjectType(ObjectIdentity(SYS_DESCR_OID)),
        )

        if error_indication or error_status or not var_binds:
            return None

        return str(var_binds[0][1]).strip()
    except (TimeoutError, OSError):
        return None
    finally:
        # Закрываем диспетчер только собственного движка:
        # внешним SnmpEngine управляет вызывающий код.
        if own_engine is not None:
            own_engine.close_dispatcher()


async def _snmp_get_value(
    engine: SnmpEngine,
    transport_target: UdpTransportTarget,
    community: str,
    mp_model: int,
    oid: str,
) -> str | None:
    """
    Запросить один OID и вернуть текстовое значение либо None.

    Запрос выполняется переданной версией SNMP (`mp_model`: 1 — v2c,
    0 — v1). Кроме сетевых ошибок подавляются ответы SNMP об отсутствии
    объекта (`No Such Object`, `No Such Instance`, `end of Mib`): такие
    значения не являются данными принтера.
    """
    try:
        error_indication, error_status, _error_index, var_binds = await get_cmd(
            engine,
            CommunityData(community, mpModel=mp_model),
            transport_target,
            ContextData(),
            ObjectType(ObjectIdentity(oid)),
        )
    except (TimeoutError, OSError):
        return None

    if error_indication or error_status or not var_binds:
        return None

    value = str(var_binds[0][1]).strip()
    if not value:
        return None
    if any(marker in value.lower() for marker in _SNMP_PLACEHOLDER_MARKERS):
        return None
    return value


async def _snmp_get_all(
    ip: str,
    oids: Sequence[str],
    community: str,
    timeout: float,
    mp_model: int,
) -> dict[str, str]:
    """
    Прочитать список OID одной версией SNMP и вернуть найденные значения.

    Все OID запрашиваются параллельно одним `SnmpEngine`, поэтому фоллбэк
    занимает не больше одного таймаута, даже когда устройство не отвечает
    на часть запросов. Диспетчер движка закрывается в блоке `finally`.
    """
    engine = SnmpEngine()
    try:
        try:
            transport_target = await UdpTransportTarget.create(
                (ip, 161), timeout=timeout, retries=0
            )
        except (TimeoutError, OSError):
            return {}

        results = await asyncio.gather(
            *(
                _snmp_get_value(
                    engine, transport_target, community, mp_model, oid
                )
                for oid in oids
            )
        )
    finally:
        engine.close_dispatcher()

    return {
        oid: value for oid, value in zip(oids, results) if value is not None
    }


async def query_snmp_values(
    ip: str,
    oids: Sequence[str] | None = None,
    community: str = SNMP_DEFAULT_COMMUNITY,
    timeout: float = SNMP_FALLBACK_TIMEOUT,
) -> dict[str, str]:
    """
    Точечно прочитать значения OID по SNMPv2c, при неудаче — по SNMPv1.

    По умолчанию опрашиваются стандартные OID `SNMP_FALLBACK_OIDS`
    (`hrDeviceDescr`, `sysDescr`, `prtMarkerLifeCount`,
    `prtGeneralSerialNumber`). Возвращает словарь «OID → значение»;
    пустой словарь означает, что устройство не ответило ни по одной
    версии протокола (порт 161 закрыт, community отличается от `public`).
    """
    targets: tuple[str, ...] = (
        tuple(oids)
        if oids
        else tuple(oid for _name, oid in SNMP_FALLBACK_OIDS)
    )

    for mp_model in SNMP_MP_MODELS:
        values = await _snmp_get_all(ip, targets, community, timeout, mp_model)
        if values:
            return values
    return {}


def _parse_snmp_pages(value: str | None) -> int | None:
    """Разобрать счётчик страниц из значения `prtMarkerLifeCount`."""
    if value is None:
        return None
    text = value.strip().replace(" ", "").replace("\u00a0", "")
    if not text.isdigit():
        return None
    pages = int(text)
    return pages if pages > 0 else None


async def get_snmp_printer_identity(
    ip: str,
    timeout: float = SNMP_FALLBACK_TIMEOUT,
) -> dict[str, Any] | None:
    """
    Определить модель, пробег и серийный номер принтера точечным SNMP-запросом.

    Используется в цепочке опроса после HTTP/HTTPS парсеров EWS (LEDM,
    Marvell, Samsung SWS), когда модель осталась пустой: EWS закрыт
    паролем (401/403), отключён или аппарат другого вендора. Модель берётся
    из `hrDeviceDescr`, при его отсутствии — из `sysDescr` (фрагмент после
    `MODEL:` либо первые 100 символов), пробег — из `prtMarkerLifeCount`,
    серийный номер — из `prtGeneralSerialNumber`.

    Возвращает словарь `{"model", "page_count", "serial_number"}` либо
    `None`, если устройство не ответило на SNMP-запросы.
    """
    values = await query_snmp_values(ip, timeout=timeout)
    if not values:
        return None

    model = str(values.get(HR_DEVICE_DESCR_OID) or "").strip()
    if not model:
        sys_descr = values.get(SYS_DESCR_OID)
        if sys_descr:
            model = _parse_snmp_model(sys_descr)

    serial_number = (
        str(values.get(PRT_GENERAL_SERIAL_NUMBER_OID) or "").strip() or None
    )
    page_count = _parse_snmp_pages(values.get(PRT_MARKER_LIFE_COUNT_OID))

    if not model.strip() and serial_number is None and page_count is None:
        return None

    return {
        "model": model.strip() or None,
        "page_count": page_count,
        "serial_number": serial_number,
    }


async def _query_hp_ews_model(
    ip: str,
    ports: list[int],
    timeout: float,
) -> tuple[str, str] | None:
    """
    Получить MakeAndModel принтера HP из встроенного веб-сервера (EWS).

    Перебирает веб-порты из ports (443 -> https, 80 -> http) и запрашивает
    /DevMgmt/ProductConfigDyn.xml. Возвращает ("HP", model) либо None,
    если XML недоступен или не содержит непустой тег MakeAndModel.

    Разбор выполняется `defusedxml.ElementTree`; кроме `ET.ParseError`
    подавляются `ValueError` (базовый класс исключений `defusedxml`),
    `KeyError` и `AttributeError`, поэтому повреждённый XML прошивки не
    прерывает сканирование подсети.
    """
    timeout_settings = aiohttp.ClientTimeout(total=timeout)

    async with aiohttp.ClientSession(timeout=timeout_settings) as session:
        for port in ports:
            if port == 443:
                scheme = "https"
            elif port == 80:
                scheme = "http"
            else:
                continue

            url = f"{scheme}://{ip}/DevMgmt/ProductConfigDyn.xml"

            try:
                async with session.get(url, ssl=False) as response:
                    if response.status != 200:
                        continue
                    xml_bytes = await response.read()
            except (TimeoutError, aiohttp.ClientError):
                continue

            try:
                root = ET.fromstring(xml_bytes)
            except (ET.ParseError, ValueError, KeyError, AttributeError):
                continue

            # Ищем тег по локальному имени: namespace у разных прошивок отличается
            for element in root.iter():
                local_name = (
                    element.tag.split("}")[-1] if "}" in element.tag else element.tag
                )
                if local_name != "MakeAndModel":
                    continue

                model = (element.text or "").strip()
                if model:
                    return "HP", model

    return None


async def identify_printer(
    ip: str,
    known_open_ports: list[int] | None = None,
    timeout: float = 1.5,
    snmp_engine: SnmpEngine | None = None,
) -> PrinterCandidate | None:
    """
    Определить, является ли узел по заданному IP сетевым принтером.

    Порядок проверки:
    1. Если known_open_ports is None — проверить порты [80, 443, 9100] через tcp_probe.
    2. Опросить SNMP sysDescr (UDP 161). Если ответ содержит известного вендора
       или открыт порт 9100 — вернуть PrinterCandidate с source="snmp";
       MAC-адрес аппарата читается из таблицы `ifPhysAddress` (Printer-MIB /
       IF-MIB), чтобы инженер видел его ещё до открытия карточки.
    3. Если открыты порты 80 или 443 — попробовать получить MakeAndModel из HP EWS XML
       и вернуть PrinterCandidate с source="http".
    4. Если открыт порт 9100 (JetDirect), но SNMP/HTTP не ответили — вернуть
       PrinterCandidate с source="tcp" и model="Неизвестный принтер (порт 9100)".
    5. Иначе вернуть None (устройство не похоже на принтер).
    """
    if known_open_ports is None:
        probe_ports: list[int] = [80, 443, 9100]
        probe_results = await asyncio.gather(
            *(tcp_probe(ip, port, timeout) for port in probe_ports)
        )
        open_ports: list[int] = [
            port for port, is_open in zip(probe_ports, probe_results) if is_open
        ]
    else:
        open_ports = list(known_open_ports)

    port_9100_open = 9100 in open_ports
    # Сначала HTTPS (443): обычно EWS у принтеров доступен по нему
    web_ports: list[int] = [port for port in (443, 80) if port in open_ports]

    sys_descr = await _query_snmp_sysdescr(ip, timeout, snmp_engine)
    if sys_descr is not None:
        vendor = _detect_vendor(sys_descr)
        if vendor is not None or port_9100_open:
            # MAC берётся из стандартной таблицы ifPhysAddress: поле
            # `PrinterCandidate.mac` заполняется до открытия карточки, а
            # необязательный ответ не мешает опознанию аппарата.
            return PrinterCandidate(
                ip=ip,
                model=_parse_snmp_model(sys_descr),
                mac=await query_printer_mac(ip, timeout=timeout),
                vendor=vendor,
                open_ports=open_ports,
                source="snmp",
            )

    if web_ports:
        ews_result = await _query_hp_ews_model(ip, web_ports, timeout)
        if ews_result is not None:
            ews_vendor, ews_model = ews_result
            return PrinterCandidate(
                ip=ip,
                model=ews_model,
                vendor=ews_vendor,
                open_ports=open_ports,
                source="http",
            )

    if port_9100_open:
        return PrinterCandidate(
            ip=ip,
            model="Неизвестный принтер (порт 9100)",
            vendor=None,
            open_ports=open_ports,
            source="tcp",
        )

    return None


async def scan_ips(
    ips: list[str],
    ports: list[int] | None = None,
    probe_timeout: float = 0.8,
    identify_timeout: float = 1.5,
    concurrency: int = 100,
    identify_concurrency: int = IDENTIFY_CONCURRENCY_DEFAULT,
) -> list[PrinterCandidate]:
    """
    Просканировать явный список IPv4-адресов и вернуть найденные принтеры.

    Используется для APIPA-диапазона, режима "passive" и списка адресов из файла.

    1. Если ips пуст — вернуть пустой список.
    2. Если ports is None, использовать [80, 443, 9100].
    3. Под семафором concurrency параллельно проверить порты каждого IP
       через tcp_probe; сбой отдельного узла даёт пустой список портов и
       не прерывает скан остальных адресов.
    4. Для хостов с хотя бы одним открытым портом вызвать
       identify_printer(ip, known_open_ports=open_ports, timeout=identify_timeout,
       snmp_engine=engine) под вторым семафором identify_concurrency; ошибка
       опроса узла считается отсутствием принтера.
    5. Использовать один общий SnmpEngine() на весь скан и обязательно вызвать
       engine.close_dispatcher() в блоке finally. Воркеры изолированы
       безопасными обёртками, поэтому диспетчер не закрывается, пока
       задачи-соседи ещё используют движок.
    6. Вернуть список найденных PrinterCandidate, отсортированный по IPv4Address(c.ip).
    """
    if not ips:
        return []

    probe_ports: list[int] = list(ports) if ports is not None else [80, 443, 9100]

    probe_semaphore = asyncio.Semaphore(concurrency)
    identify_semaphore = asyncio.Semaphore(identify_concurrency)

    async def _probe_host(ip: str) -> tuple[str, list[int]]:
        """Проверить порты одного IP и вернуть адрес со списком открытых портов."""
        async with probe_semaphore:
            results = await asyncio.gather(
                *(tcp_probe(ip, port, probe_timeout) for port in probe_ports)
            )
        open_ports: list[int] = [
            port for port, is_open in zip(probe_ports, results) if is_open
        ]
        return ip, open_ports

    async def _identify_host(
        ip: str,
        open_ports: list[int],
        engine: SnmpEngine,
    ) -> PrinterCandidate | None:
        """Определить принтер на хосте с уже известными открытыми портами."""
        async with identify_semaphore:
            return await identify_printer(
                ip,
                known_open_ports=open_ports,
                timeout=identify_timeout,
                snmp_engine=engine,
            )

    async def _safe_probe_host(ip: str) -> tuple[str, list[int]]:
        """Проверить хост, не прерывая скан всей подсети при его сбое.

        Исключение одной корутины внутри `asyncio.gather` немедленно
        пробрасывается наружу, после чего блок `finally` закрывает
        `SnmpEngine.close_dispatcher()`, пока задачи-соседи ещё работают с
        движком. Поэтому ошибка узла превращается в пустой список портов.
        """
        try:
            return await _probe_host(ip)
        except Exception:  # noqa: BLE001 - один узел не должен ронять скан
            return ip, []

    async def _safe_identify_host(
        ip: str,
        open_ports: list[int],
        engine: SnmpEngine,
    ) -> PrinterCandidate | None:
        """Опознать хост, считая сбой узла отсутствием принтера.

        Сбой опроса одного узла (SNMP, EWS, TCP) не должен обрывать
        `asyncio.gather`: остальные кандидаты продолжают проверяться, а
        общий `SnmpEngine` не закрывается раньше времени.
        """
        try:
            return await _identify_host(ip, open_ports, engine)
        except Exception:  # noqa: BLE001 - один узел не должен ронять скан
            return None

    engine = SnmpEngine()
    try:
        probed = await asyncio.gather(*(_safe_probe_host(ip) for ip in ips))
        targets: list[tuple[str, list[int]]] = [
            (ip, open_ports) for ip, open_ports in probed if open_ports
        ]
        identified = await asyncio.gather(
            *(
                _safe_identify_host(ip, open_ports, engine)
                for ip, open_ports in targets
            )
        )
    finally:
        engine.close_dispatcher()

    candidates: list[PrinterCandidate] = [
        candidate for candidate in identified if candidate is not None
    ]
    candidates.sort(key=lambda candidate: ipaddress.IPv4Address(candidate.ip))
    return candidates


async def scan_subnet(
    cidr: str,
    ports: list[int] | None = None,
    probe_timeout: float = 0.8,
    identify_timeout: float = 1.5,
    concurrency: int = 100,
    identify_concurrency: int = IDENTIFY_CONCURRENCY_DEFAULT,
    mode: str = "active",
) -> list[PrinterCandidate]:
    """
    Асинхронно просканировать подсеть CIDR и вернуть список найденных принтеров.

    1. Проверить сеть через ipaddress.ip_network(cidr, strict=False).
       Если это не IPv4 — выбросить ValueError.
    2. Проверить режим mode: допустимы только "active" и "passive",
       иначе выбросить ValueError.
    3. В режиме "passive" цели берутся из таблицы ARP Windows (_get_arp_ips)
       и фильтруются по вхождению в подсеть: перебор не выполняется.
    4. В режиме "active" для APIPA 169.254.0.0/16 сначала выполняется
       широковещательное пробуждение соседей (_wake_apipa_neighbors по SNMP/SLP),
       затем цели берутся из ARP (принтер при прямом подключении по кабелю
       попадает в ARP-кэш), так как полный перебор /16 недопустим.
       Для остальных сетей префикс < 20 (слишком большая сеть) — ValueError.
    5. Сканирование целей выполняет scan_ips: два семафора
       (concurrency, identify_concurrency) и один общий SnmpEngine().
    6. Вернуть список найденных PrinterCandidate, отсортированный по IPv4Address(c.ip).
    """
    network = ipaddress.ip_network(cidr, strict=False)
    if not isinstance(network, ipaddress.IPv4Network):
        raise ValueError(f"Поддерживаются только IPv4-сети: {cidr}")  # noqa: TRY004

    if mode not in ("active", "passive"):
        raise ValueError(f"Неизвестный режим сканирования: {mode!r}")

    target_ips: list[str]

    if mode == "passive":
        # Пассивный режим: проверяем только тех, кто уже есть в ARP-кэше
        arp_ips = await _get_arp_ips()
        target_ips = [ip for ip in arp_ips if ipaddress.IPv4Address(ip) in network]
    elif mode == "active" and network == APIPA_NETWORK:
        # Перебирать 65 534 адреса APIPA бессмысленно: принтер по кабелю
        # виден в таблице ARP, поэтому сканируем только соседей 169.254.x.x.
        # Широковещательное пробуждение SNMP/SLP выполняется строго для APIPA
        # и только в режиме "active": в корпоративных сетях оно запрещено.
        await _wake_apipa_neighbors(local_ip=await _find_local_apipa_ip())
        arp_ips = await _get_arp_ips()
        target_ips = [
            ip for ip in arp_ips if ipaddress.IPv4Address(ip) in APIPA_NETWORK
        ]
    else:
        if network.prefixlen < 20:
            raise ValueError(
                f"Слишком большая сеть {cidr}: минимально допустимый префикс — /20"
            )
        target_ips = [str(host) for host in network.hosts()]

    return await scan_ips(
        target_ips,
        ports=ports,
        probe_timeout=probe_timeout,
        identify_timeout=identify_timeout,
        concurrency=concurrency,
        identify_concurrency=identify_concurrency,
    )


def _decode_console_output(data: bytes) -> str:
    """
    Декодировать вывод системной консольной команды Windows (ipconfig, arp).

    Команды пишут в OEM-кодировке текущей локали (для русской Windows — cp866).
    Сначала вывод пробуется декодировать как UTF-8: если служебные метки
    распознаны, значит кодировка совпала. Иначе используется cp866 с
    игнорированием непереводимых байтов.
    """
    utf8_text = data.decode("utf-8", errors="ignore")
    if any(marker in utf8_text for marker in _CONSOLE_LABEL_MARKERS):
        return utf8_text
    return data.decode("cp866", errors="ignore")


def _first_ipv4(text: str) -> str | None:
    """
    Найти первый корректный IPv4-адрес в строке.

    Возвращает строковое представление адреса или None, если адресов нет.
    """
    for match in _IPV4_RE.finditer(text):
        candidate = match.group(0)
        try:
            ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
        return candidate
    return None


def _is_ignored_neighbor(ip: str) -> bool:
    """
    Проверить, нужно ли пропустить IPv4-адрес соседа из таблицы ARP.

    Пропускаются широковещательные адреса (последний октет .255 и
    255.255.255.255) и мультикаст-адреса диапазона 224.0.0.0/4.
    """
    try:
        address = ipaddress.IPv4Address(ip)
    except ValueError:
        return True

    if address.is_multicast or address.is_unspecified:
        return True
    if address == ipaddress.IPv4Address("255.255.255.255"):
        return True
    return ip.endswith(".255")


async def _get_arp_ips(interface_ip: str | None = None) -> list[str]:
    """
    Прочитать IPv4-адреса соседей из таблицы ARP Windows (команда `arp -a`).

    Если interface_ip задан, берутся соседи только из секции этого интерфейса
    (строка вида "Интерфейс: 169.254.230.68 --- 0x11"). Широковещательные
    адреса (.255) и мультикаст 224.0.0.0/4 отбрасываются.

    Возвращает уникальный список IP-строк, отсортированный по возрастанию адреса.
    Если утилиты `arp` нет в системе (`FileNotFoundError`), возвращается
    пустой список: сканирование продолжается без таблицы соседей.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "arp",
            "-a",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await process.communicate()
    except FileNotFoundError:
        # Утилита отсутствует (не-Windows или урезанный PATH).
        return []
    output = _decode_console_output(stdout)

    neighbors: set[str] = set()
    current_interface: str | None = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith(("internet address", "интернет-адрес")):
            continue

        section_match = _ARP_SECTION_RE.match(line)
        if section_match is None:
            section_match = _ARP_SECTION_FALLBACK_RE.match(line)
        if section_match is not None:
            current_interface = section_match.group("ip")
            continue

        entry_match = _ARP_ENTRY_RE.match(line)
        if entry_match is None:
            continue
        if interface_ip is not None and current_interface != interface_ip:
            continue

        neighbor_ip = entry_match.group("ip")
        if _is_ignored_neighbor(neighbor_ip):
            continue
        neighbors.add(neighbor_ip)

    return sorted(neighbors, key=ipaddress.IPv4Address)


def _split_adapter_blocks(output: str) -> list[tuple[str, list[str]]]:
    """
    Разбить вывод `ipconfig` на блоки отдельных адаптеров.

    Заголовком блока считается непустая строка без ведущих пробелов.
    Возвращает список пар (заголовок блока, строки с параметрами).
    """
    blocks: list[tuple[str, list[str]]] = []
    header: str | None = None
    lines: list[str] = []

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        if not line.startswith((" ", "\t")):
            if header is not None:
                blocks.append((header, lines))
            header = line.strip()
            lines = []
            continue

        if header is not None:
            lines.append(line.strip())

    if header is not None:
        blocks.append((header, lines))

    return blocks


def _is_physical_adapter(header: str) -> bool:
    """
    Проверить, относится ли блок `ipconfig` к физическому адаптеру.

    Bluetooth-адаптеры и виртуальные устройства (Wi-Fi Direct, Hyper-V,
    VMware, туннели, loopback) физическими не считаются.
    """
    lowered = header.lower()
    if any(marker in lowered for marker in _ADAPTER_BLUETOOTH_MARKERS):
        return False
    return not any(marker in lowered for marker in _ADAPTER_VIRTUAL_MARKERS)


async def discover_local_subnets() -> list[str]:
    """
    Определить CIDR-сети активных локальных IPv4-интерфейсов текущей машины.

    Разбор вывода `ipconfig`: для каждого адаптера берутся IPv4-адрес и маска.
    Игнорируются loopback (127.0.0.0/8), отключённые, виртуальные и Bluetooth
    адаптеры, а также сети без шлюза. Исключение — APIPA (169.254.x.x) на
    физическом Ethernet/беспроводном адаптере: для него возвращается широкий
    диапазон "169.254.0.0/16", потому что соседи по кабелю могут иметь
    произвольные второй и третий октеты.

    Обычные сети включаются при маске /20../30 и приводятся к адресу сети
    (например, "192.168.1.0/24").

    Возвращает уникальный список CIDR-строк, отсортированный по адресу сети.
    Если утилиты `ipconfig` нет в системе (`FileNotFoundError`),
    возвращается пустой список.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "ipconfig",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await process.communicate()
    except FileNotFoundError:
        # Утилита отсутствует (не-Windows или урезанный PATH).
        return []
    output = _decode_console_output(stdout)

    cidrs: set[str] = set()

    for header, lines in _split_adapter_blocks(output):
        if not _is_physical_adapter(header):
            continue

        adapter_ip: str | None = None
        adapter_mask: str | None = None
        has_gateway = False
        media_disconnected = False

        for line in lines:
            lowered = line.lower()
            if "media disconnected" in lowered or "среда передачи недоступна" in lowered:
                media_disconnected = True
            if "носитель отключен" in lowered:
                media_disconnected = True

            field_match = _IPCONFIG_FIELD_RE.match(line)
            if field_match is None:
                continue

            label = field_match.group("label").lower()
            address = _first_ipv4(field_match.group("value"))
            if address is None:
                continue

            if "mask" in label or "маск" in label:
                adapter_mask = address
            elif "gateway" in label or "шлюз" in label:
                if address != "0.0.0.0":
                    has_gateway = True
            elif "ipv4" in label or "ip address" in label or "ip-адрес" in label:
                adapter_ip = address

        if adapter_ip is None or media_disconnected:
            continue

        address_obj = ipaddress.IPv4Address(adapter_ip)
        if address_obj.is_loopback or address_obj.is_unspecified:
            continue

        if address_obj in APIPA_NETWORK:
            cidrs.add(str(APIPA_NETWORK))
            continue

        if adapter_mask is None or not has_gateway:
            continue

        try:
            network = ipaddress.IPv4Network(
                f"{adapter_ip}/{adapter_mask}", strict=False
            )
        except ValueError:
            continue

        if 20 <= network.prefixlen <= 30:
            cidrs.add(str(network))

    return sorted(cidrs, key=_cidr_sort_key)


async def _find_local_apipa_ip() -> str | None:
    """
    Найти IPv4-адрес локального интерфейса в подсети APIPA (169.254.0.0/16).

    Разбор вывода `ipconfig`: учитываются только физические адаптеры (без
    Bluetooth, Wi-Fi Direct, Hyper-V, VMware и туннелей), у которых не помечено
    отключение носителя и указан адрес 169.254.x.x.

    Возвращает первый найденный APIPA-адрес или None, если такого интерфейса
    нет. Привязка широковещательного сокета к этому адресу гарантирует, что
    пакет уйдёт в кабель, а не в Wi-Fi с интернетом. Если утилиты `ipconfig`
    нет в системе (`FileNotFoundError`), возвращается `None`.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "ipconfig",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await process.communicate()
    except FileNotFoundError:
        # Утилита отсутствует (не-Windows или урезанный PATH).
        return None
    output = _decode_console_output(stdout)

    for header, lines in _split_adapter_blocks(output):
        if not _is_physical_adapter(header):
            continue

        adapter_ip: str | None = None
        media_disconnected = False

        for line in lines:
            lowered = line.lower()
            if "media disconnected" in lowered or "среда передачи недоступна" in lowered:
                media_disconnected = True
            if "носитель отключен" in lowered:
                media_disconnected = True

            field_match = _IPCONFIG_FIELD_RE.match(line)
            if field_match is None:
                continue

            label = field_match.group("label").lower()
            address = _first_ipv4(field_match.group("value"))
            if address is None:
                continue

            if "ipv4" in label or "ip address" in label or "ip-адрес" in label:
                adapter_ip = address

        if adapter_ip is None or media_disconnected:
            continue

        if ipaddress.IPv4Address(adapter_ip) in APIPA_NETWORK:
            return adapter_ip

    return None


async def _wake_apipa_neighbors(
    local_ip: str | None = None,
    wait_seconds: float = 0.4,
) -> None:
    """
    Разбудить соседей в подсети APIPA широковещательными UDP-запросами.

    Отправляет минимальные пакеты SNMP (UDP 161) и SLP (UDP 427) на
    APIPA_BROADCAST_IP через дейтаграммный транспорт asyncio с
    allow_broadcast=True, чтобы Windows обновила ARP-таблицу и принтер
    появился в выводе `arp -a` без ручного ping и переподключения кабеля.

    Если local_ip задан, сокет привязывается к этому адресу (иначе — к
    "0.0.0.0"), поэтому пакет уходит в нужный интерфейс. Сетевые ошибки и
    таймауты подавляются: пробуждение не должно ломать сканирование. После
    отправки ожидается wait_seconds, чтобы ОС успела обновить ARP-таблицу.
    """
    bind_addr: tuple[str, int] = (local_ip, 0) if local_ip else ("0.0.0.0", 0)
    transport: asyncio.DatagramTransport | None = None

    try:
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol,
            local_addr=bind_addr,
            allow_broadcast=True,
        )
        transport.sendto(SNMP_PROBE_PAYLOAD, (APIPA_BROADCAST_IP, 161))
        transport.sendto(SLP_PROBE_PAYLOAD, (APIPA_BROADCAST_IP, 427))
        await asyncio.sleep(wait_seconds)
    except (TimeoutError, OSError):
        return
    finally:
        if transport is not None:
            transport.close()


def _cidr_sort_key(cidr: str) -> tuple[int, int]:
    """
    Построить ключ сортировки CIDR-строк.

    Сети упорядочиваются по адресу сети, затем по длине префикса.
    """
    network = ipaddress.IPv4Network(cidr)
    return int(network.network_address), network.prefixlen


async def scan_auto(
    mode: str = "active",
    ports: list[int] | None = None,
    probe_timeout: float = 0.8,
    identify_timeout: float = 1.5,
    concurrency: int = 100,
    identify_concurrency: int = IDENTIFY_CONCURRENCY_DEFAULT,
) -> tuple[list[str], list[PrinterCandidate]]:
    """
    Найти принтеры во всех локальных сетях, определённых автоматически.

    Сети берутся из discover_local_subnets() (включая APIPA 169.254.0.0/16),
    каждая сканируется через scan_subnet с переданным режимом mode
    ("active" или "passive"). Результаты объединяются без дубликатов по IP
    и сортируются по возрастанию адреса.

    Возвращает пару (список CIDR-сетей, список найденных принтеров).
    """
    cidrs = await discover_local_subnets()
    if not cidrs:
        return [], []

    results: list[list[PrinterCandidate]] = await asyncio.gather(
        *(
            scan_subnet(
                cidr,
                ports=ports,
                probe_timeout=probe_timeout,
                identify_timeout=identify_timeout,
                concurrency=concurrency,
                identify_concurrency=identify_concurrency,
                mode=mode,
            )
            for cidr in cidrs
        )
    )

    unique: dict[str, PrinterCandidate] = {}
    for candidates in results:
        for candidate in candidates:
            unique.setdefault(candidate.ip, candidate)

    merged: list[PrinterCandidate] = sorted(
        unique.values(), key=lambda candidate: ipaddress.IPv4Address(candidate.ip)
    )
    return cidrs, merged

