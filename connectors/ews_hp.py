# connectors/ews_hp.py
"""Асинхронные коннекторы к встроенному веб-серверу (EWS) принтеров HP."""

import asyncio
import xml.etree.ElementTree as ET
from typing import Any

import aiohttp
from aiohpprinter import HpPrinter, HpPrinterError

from config.settings import EWS_TIMEOUT


def _local_name(tag: str) -> str:
    """Вернуть локальное имя тега XML без namespace."""
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _index_texts(root: ET.Element | None) -> dict[str, list[str]]:
    """
    Собрать тексты элементов XML в индекс по локальному имени тега.

    Namespace игнорируется, ключи приводятся к нижнему регистру.
    Значение — список текстов в порядке обхода документа (пустая строка
    сохраняется, чтобы отличать отсутствие тега от пустого значения).
    Для `None` возвращает пустой индекс.
    """
    index: dict[str, list[str]] = {}
    if root is None:
        return index

    for element in root.iter():
        name = _local_name(element.tag).lower()
        if not name:
            continue
        index.setdefault(name, []).append((element.text or "").strip())

    return index


def _first_text(index: dict[str, list[str]], *names: str) -> str | None:
    """Вернуть первый непустой текст среди тегов `names` (без учёта регистра)."""
    for name in names:
        for text in index.get(name.lower(), []):
            if text:
                return text
    return None


def _first_int(index: dict[str, list[str]], *names: str) -> int | None:
    """Вернуть первое целое число среди тегов `names` или `None`."""
    text = _first_text(index, *names)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _sum_ints(index: dict[str, list[str]], *names: str) -> int | None:
    """
    Просуммировать целые значения всех найденных тегов `names`.

    Возвращает `None`, если ни один из тегов не присутствует в XML.
    """
    found = False
    total = 0
    for name in names:
        for text in index.get(name.lower(), []):
            if not text:
                continue
            try:
                value = int(text)
            except ValueError:
                continue
            total += value
            found = True
    return total if found else None


def _normalize_mac(raw: str | None) -> str | None:
    """
    Привести MAC-адрес к читаемому виду `AA:BB:CC:DD:EE:FF`.

    Сплошная строка из 12 hex-символов разбивается по две цифры,
    разделители `-` заменяются на `:`, остальные значения не меняются.
    """
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if ":" in value or "-" in value:
        return value.replace("-", ":").upper()
    if len(value) == 12 and all(ch in "0123456789abcdefABCDEF" for ch in value):
        return ":".join(value[i : i + 2] for i in range(0, 12, 2)).upper()
    return value


def _find_element(
    root: ET.Element | None,
    name: str,
    *,
    exclude_inside: str | None = None,
) -> ET.Element | None:
    """
    Найти первый элемент по локальному имени тега (без учёта namespace).

    `exclude_inside` задаёт контейнер, совпадения внутри которого
    игнорируются (например, `PreviousCartridgeData` в ProductUsageDyn.xml).
    Обход ведётся в порядке документа.
    """
    if root is None:
        return None
    target = name.lower()
    excluded = exclude_inside.lower() if exclude_inside is not None else None

    stack: list[tuple[ET.Element, bool]] = [(root, False)]
    while stack:
        element, inside_excluded = stack.pop()
        local = _local_name(element.tag).lower()
        if local == target and not inside_excluded:
            return element
        child_excluded = inside_excluded or (
            excluded is not None and local == excluded
        )
        for child in reversed(list(element)):
            stack.append((child, child_excluded))
    return None


def _mac_from_uuid(raw_uuid: str | None) -> str | None:
    """
    Извлечь MAC-адрес из UUID устройства.

    HP EWS формирует UUID из hex-кодов серийного номера и MAC-адреса,
    поэтому последняя группа UUID — это MAC без разделителей.
    """
    if raw_uuid is None:
        return None
    tail = raw_uuid.strip().replace(" ", "")[-12:]
    if len(tail) != 12:
        return None
    return _normalize_mac(tail)


def _hostname_from_domain(raw_domain: str | None) -> str | None:
    """
    Получить hostname из mDNS-домена вида `NPI191AE7.local.`.

    Отбрасываются завершающая точка и суффикс `.local`.
    """
    if raw_domain is None:
        return None
    value = raw_domain.strip().rstrip(".")
    if value.lower().endswith(".local"):
        value = value[: -len(".local")]
    return value or None


async def _fetch_xml(
    session: aiohttp.ClientSession, url: str
) -> ET.Element | None:
    """
    Загрузить и разобрать XML-документ EWS.

    Возвращает корневой элемент либо `None`, если эндпоинт ответил
    не-200 статусом, недоступен по сети или вернул некорректный XML.
    Ошибка дополнительного запроса не должна ломать основной снимок.
    """
    try:
        async with session.get(url, ssl=False) as response:
            if response.status != 200:
                return None
            xml_bytes = await response.read()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None

    try:
        return ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None


async def get_hp_snapshot(ip: str) -> dict[str, Any]:
    """
    Получить агрегированный снимок состояния принтера.

    Базовые данные берутся из aiohpprinter, дополнительные (идентификация
    устройства, детальные счётчики, замятия) — из XML-эндпоинтов HP EWS.

    Возвращает словарь с ключами:
      - model: str
      - status: str
      - toner: dict
      - page_count: int
      - device_info: dict[str, str | None] (serial_number, product_number,
        firmware, hostname, mac_address; если тегов MAC/hostname нет —
        hostname берётся из mDNS-домена, MAC — из UUID устройства)
      - usage: dict[str, int | None] (total_pages, duplex_sheets, copy_pages,
        scan_total, scan_flatbed, scan_adf)
      - capabilities: dict[str, bool] (is_mfp, has_adf)
      - jams: dict[str, int] (total и разбивка по зонам)

    Если принтер недоступен (сетевая ошибка, таймаут, ошибка HTTP),
    возвращает {"error": "offline"}.
    """
    # Библиотека aiohpprinter не управляет сессией: создаём и закрываем сами.
    timeout = aiohttp.ClientTimeout(total=EWS_TIMEOUT)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        printer = HpPrinter(ip, session)

        try:
            # update() — агрегированный вызов: собирает все доступные эндпоинты
            # и толерантен к отсутствию опциональных данных.
            data = await printer.update()
        except (HpPrinterError, aiohttp.ClientError, asyncio.TimeoutError):
            # Любая сетевая/транспортная ошибка или ошибка разбора — считаем offline
            return {"error": "offline"}

        # Если библиотека сообщает, что принтер не в сети — тоже offline
        if not data.online:
            return {"error": "offline"}

        # --- Дополнительные XML-эндпоинты EWS (параллельно) ---
        config_url = f"http://{ip}/DevMgmt/ProductConfigDyn.xml"
        usage_url = f"http://{ip}/DevMgmt/ProductUsageDyn.xml"
        wired_url = f"http://{ip}/IoMgmt/Adapters/Wired1/Profiles/Active"

        config_root, usage_root, network_root = await asyncio.gather(
            _fetch_xml(session, config_url),
            _fetch_xml(session, usage_url),
            _fetch_xml(session, wired_url),
        )

        # Профиль проводного адаптера поддерживают не все модели —
        # тогда сетевые параметры берём из NetAppsDyn.xml.
        if network_root is None:
            network_root = await _fetch_xml(
                session, f"http://{ip}/DevMgmt/NetAppsDyn.xml"
            )

        config_index = _index_texts(config_root)
        usage_index = _index_texts(usage_root)
        network_index = _index_texts(network_root)

        # Одинаковые имена тегов (TotalImpressions, FlatbedImages, JamEvents)
        # встречаются в разных субблоках ProductUsageDyn.xml, поэтому
        # счётчики извлекаются в контексте нужного субблока.
        printer_index = _index_texts(_find_element(usage_root, "PrinterSubunit"))
        scanner_index = _index_texts(
            _find_element(usage_root, "ScannerEngineSubunit")
        )
        scan_app_index = _index_texts(
            _find_element(usage_root, "ScanApplicationSubunit")
        )
        copy_index = _index_texts(
            _find_element(
                usage_root,
                "CopyApplicationSubunit",
                exclude_inside="PreviousCartridgeData",
            )
        )

        # --- Модель ---
        device = data.device
        model: str = ""
        if device is not None:
            model = device.make_and_model or ""

        # --- Статус ---
        status: str = ""
        if data.status is not None:
            # В aiohpprinter статус представлен строковым полем состояния;
            # если его нет — оставляем пустую строку.
            status = getattr(data.status, "status", "") or ""

        # --- Тонер (расходные материалы) ---
        toner: dict[str, Any] = {}
        for consumable_id, consumable in (data.consumables or {}).items():
            toner[consumable_id] = {
                "level": consumable.percentage_level_remaining,
                "state": getattr(consumable, "life_state", None),
            }

        # --- Счётчик страниц ---
        page_count: int = 0
        if data.printer_usage is not None:
            # Атрибут может называться total_pages или total_impressions
            # в зависимости от модели/версии библиотеки.
            page_count = (
                getattr(data.printer_usage, "total_pages", None)
                or getattr(data.printer_usage, "total_impressions", None)
                or 0
            )

        # --- Идентификация устройства ---
        serial_number = (
            _first_text(config_index, "SerialNumber")
            or _first_text(network_index, "SerialNumber")
            or (device.serial_number if device is not None else None)
        )
        product_number = (
            _first_text(config_index, "ProductNumber")
            or (device.product_number if device is not None else None)
        )
        firmware = (
            _first_text(
                config_index,
                "FirmwareRevision",
                "DeviceVersion",
                "FirmwareDateCode",
                "Revision",
                "Version",
            )
            or (device.firmware_revision if device is not None else None)
        )
        hostname = (
            _first_text(network_index, "HostName", "Hostname")
            or _first_text(config_index, "HostName", "Hostname")
            # В LEDM hostname часто есть только как mDNS-домен
            or _hostname_from_domain(_first_text(network_index, "DomainName"))
        )
        mac_address = _normalize_mac(
            _first_text(network_index, "HardwareAddress", "MacAddress")
            or _first_text(config_index, "HardwareAddress", "MacAddress")
        ) or _mac_from_uuid(_first_text(config_index, "UUID"))

        # --- Счётчики использования (ProductUsageDyn.xml) ---
        total_pages = _first_int(printer_index, "TotalImpressions")
        if total_pages is None:
            total_pages = _first_int(usage_index, "TotalImpressions")
        if total_pages is None:
            total_pages = int(page_count) if page_count else None

        duplex_sheets = _first_int(printer_index, "DuplexSheets")
        if duplex_sheets is None:
            duplex_sheets = _first_int(usage_index, "DuplexSheets")

        copy_pages = _first_int(copy_index, "CopyImpressions")
        if copy_pages is None:
            copy_pages = _first_int(usage_index, "CopyImpressions")
        if copy_pages is None:
            copy_pages = _sum_ints(
                copy_index, "FlatbedCopyImpressions", "AdfCopyImpressions"
            )
        if copy_pages is None:
            copy_pages = _sum_ints(
                usage_index, "FlatbedCopyImpressions", "AdfCopyImpressions"
            )
        if copy_pages is None:
            # HP LEDM: суммарные копии лежат в CopyApplicationSubunit
            copy_pages = _first_int(copy_index, "TotalImpressions")

        scan_flatbed = _first_int(scanner_index, "FlatbedImages")
        if scan_flatbed is None:
            scan_flatbed = _first_int(scan_app_index, "FlatbedImages")

        scan_adf = _first_int(scanner_index, "ADFImages")
        if scan_adf is None:
            scan_adf = _sum_ints(
                scanner_index, "AdfSimplexSheets", "AdfDuplexSheets"
            )
        if scan_adf is None:
            scan_adf = _first_int(scan_app_index, "ADFImages")

        scan_total = _first_int(scanner_index, "ScanImages")
        if scan_total is None:
            scan_total = _first_int(usage_index, "ScanImages")
        if scan_total is None:
            scan_total = _sum_ints(scanner_index, "FlatbedImages", "ADFImages")
        if scan_total is None:
            scan_total = _sum_ints(scan_app_index, "FlatbedImages", "ADFImages")

        # --- Возможности аппарата ---
        is_mfp = (
            any(
                value is not None
                for value in (scan_total, scan_flatbed, scan_adf, copy_pages)
            )
            or "MFP" in model.upper()
        )
        has_adf = scan_adf is not None or any(
            name.startswith("adf") for name in usage_index
        )

        # --- Замятия по зонам (ключи только для найденных тегов) ---
        zones: dict[str, int] = {}

        tray_jams = _sum_ints(
            usage_index,
            "Tray1JamEvents",
            "Tray2JamEvents",
            "Tray3JamEvents",
            "InputTrayJamEvents",
        )
        if tray_jams is not None:
            zones["В лотках подачи"] = tray_jams

        path_jams = _first_int(usage_index, "FuserJamEvents")
        if path_jams is None:
            path_jams = _first_int(usage_index, "InternalJamEvents")
        if path_jams is not None:
            zones["В печке / тракте"] = path_jams

        duplex_jams = _first_int(usage_index, "DuplexJamEvents")
        if duplex_jams is not None:
            zones["В дуплексе"] = duplex_jams

        adf_jams = _first_int(usage_index, "AdfJamEvents", "ADFJamEvents")
        if adf_jams is not None:
            zones["В автоподатчике (АПД)"] = adf_jams

        jam_total = _first_int(printer_index, "JamEvents")
        if jam_total is None:
            jam_total = _first_int(usage_index, "JamEvents")
        if jam_total is None:
            jam_total = sum(zones.values())
        jams: dict[str, int] = {"total": jam_total, **zones}

        return {
            "model": model,
            "status": status,
            "toner": toner,
            "page_count": int(page_count),
            "device_info": {
                "serial_number": serial_number,
                "product_number": product_number,
                "firmware": firmware,
                "hostname": hostname,
                "mac_address": mac_address,
            },
            "usage": {
                "total_pages": total_pages,
                "duplex_sheets": duplex_sheets,
                "copy_pages": copy_pages,
                "scan_total": scan_total,
                "scan_flatbed": scan_flatbed,
                "scan_adf": scan_adf,
            },
            "capabilities": {"is_mfp": is_mfp, "has_adf": has_adf},
            "jams": jams,
        }


async def get_event_log(ip: str) -> list[dict[str, Any]]:
    """
    Получить журнал событий через EWS (ProductLogsDyn.xml).

    Универсальный парсер: ищет элементы по локальному имени тега,
    игнорируя namespace (работает и для старых M1536dnf, и для новых 521).

    Возвращает список словарей:
      [{"code": "13.0000", "page_count": 234896, "timestamp": None}, ...]

    Если журнал пуст, эндпоинт вернул 404 или XML не распознан —
    возвращает пустой список [].
    """
    url = f"http://{ip}/DevMgmt/ProductLogsDyn.xml"
    timeout = aiohttp.ClientTimeout(total=EWS_TIMEOUT)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.get(url) as response:
                if response.status == 404:
                    return []
                response.raise_for_status()
                xml_bytes = await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return []

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    events: list[dict[str, Any]] = []

    # Ищем все элементы <Event> по локальному имени (без namespace)
    for event_elem in root.iter():
        local_name = event_elem.tag.split("}")[-1] if "}" in event_elem.tag else event_elem.tag
        if local_name != "Event":
            continue

        code: str | None = None
        page_count: int = 0
        timestamp: str | None = None

        # Обходим дочерние элементы <Event> и извлекаем нужные поля
        for child in event_elem:
            child_local = child.tag.split("}")[-1] if "}" in child.tag else child.tag
            text = (child.text or "").strip()
            if not text:
                continue

            if child_local == "EventCode":
                code = text
            elif child_local == "TotalImpressions":
                try:
                    page_count = int(text)
                except ValueError:
                    page_count = 0
            elif child_local in ("EventDateTime", "TimeStamp", "DateTime"):
                # Оставляем строку как есть — формат у разных принтеров отличается
                timestamp = text

        # Добавляем событие только если нашли хотя бы код
        if code is not None:
            events.append({
                "code": code,
                "page_count": page_count,
                "timestamp": timestamp,
            })

    return events