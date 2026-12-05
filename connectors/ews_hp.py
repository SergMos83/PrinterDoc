# connectors/ews_hp.py
"""Асинхронные коннекторы к встроенному веб-серверу (EWS) принтеров HP.

XML-эндпоинты LEDM разбираются `defusedxml.ElementTree` (защита от
XML-бомб и внешних сущностей, снятие предупреждений Bandit B314/B405),
а ошибки разбора (`ET.ParseError`, `ValueError`, `KeyError`,
`AttributeError`) поглощаются на уровне снимка: повреждённый XML одной
прошивки не прерывает пакетный скан парка. `print()` и `input()` не
используются.

Когда HTTP/HTTPS парсеры EWS (LEDM, Marvell, Samsung SWS) не смогли
определить модель (интерфейс закрыт паролем `401/403`, отключён или
аппарат другого вендора), снимок дополняется точечным SNMPv1/v2c-запросом
`connectors.net_scan.get_snmp_printer_identity`: модель, общий пробег и
серийный номер берутся из стандартных OID Printer-MIB /
HOST-RESOURCES-MIB (`hrDeviceDescr`, `sysDescr`, `prtMarkerLifeCount`,
`prtGeneralSerialNumber`) вместо статуса «Неизвестная модель».

Функция `collect_raw_fingerprint` собирает «сырой отпечаток» незнакомого
устройства (статусы и заголовки HTTP/HTTPS, фрагменты HTML/JSON-ответов,
состояние портов и значения SNMP OID) в диагностический текст, который
`save_raw_fingerprint` сохраняет в `reports/fingerprint_<ip>.txt` для
быстрой разработки новых парсеров.
"""

from __future__ import annotations

import asyncio
import html
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
import defusedxml.ElementTree as ET
from aiohpprinter import HpPrinter, HpPrinterError

from config.settings import EWS_TIMEOUT, NON_PRINTER_KEYWORDS, PRINTER_KEYWORDS
from config.user_settings import load_user_settings
from connectors.ews_legacy import (
    get_legacy_event_log,
    get_legacy_hp_data,
    title_is_printer,
)
from connectors.ews_sws import get_sws_snapshot
from connectors.net_scan import (
    SNMP_FALLBACK_OIDS,
    get_snmp_printer_identity,
    query_snmp_values,
    tcp_probe,
)

# Содержимое тега <title> главной страницы EWS (без учёта регистра).
_HTML_TITLE_RE: re.Pattern[str] = re.compile(
    r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL
)

# Завершающий IP-адрес в заголовке, например
# "HP LaserJet Professional M1214nfh MFP\t10.15.21.51".
_TRAILING_IP_RE: re.Pattern[str] = re.compile(
    r"(?:\s*\b\d{1,3}(?:\.\d{1,3}){3})\s*$"
)

# Схемы опроса EWS: сначала HTTP (80), при сбое или пустом ответе — HTTPS
# (443, `ssl=False`). Часть прошивок отключает HTTP и отвечает только по
# защищённой схеме с самоподписанным сертификатом.
_SCHEMES: tuple[str, ...] = ("http", "https")

# LEDM-эндпоинты HP EWS, которые опрашиваются при каждом снимке.
_CONFIG_PATH: str = "/DevMgmt/ProductConfigDyn.xml"
_USAGE_PATH: str = "/DevMgmt/ProductUsageDyn.xml"
_LOGS_PATH: str = "/DevMgmt/ProductLogsDyn.xml"

# Порт прямой печати JetDirect: в глубоком сне EWS отключён, но порт открыт.
_JETDIRECT_PORT: int = 9100

# Таймаут быстрой проверки порта 9100, секунды.
_JETDIRECT_TIMEOUT: float = 1.5

# Статусы аппарата, который отвечает в сети, но не отдаёт телеметрию.
DEEP_SLEEP_STATUS: str = "Deep Sleep (TCP 9100)"
EWS_LOCKED_STATUS: str = "EWS Locked (401/403)"

# Заголовки ответа, по которым определяется принадлежность EWS принтеру
# при закрытом паролем доступе (401/403): имя сервера и realm авторизации.
_LOCK_EVIDENCE_HEADERS: tuple[str, ...] = (
    "Server",
    "WWW-Authenticate",
    "X-Powered-By",
)

# Сколько символов тела ответа 401/403 анализировать на признаки принтера.
_LOCK_BODY_LIMIT: int = 2000

# Таймаут одного HTTP-запроса при снятии «сырого отпечатка», секунды.
_FINGERPRINT_TIMEOUT: float = 4.0

# Таймауты TCP-проверки портов и SNMP-запроса отпечатка, секунды.
_FINGERPRINT_PORT_TIMEOUT: float = 1.0
_FINGERPRINT_SNMP_TIMEOUT: float = 1.0

# Порты, состояние которых фиксируется в отпечатке (EWS и прямая печать).
_FINGERPRINT_PORTS: tuple[int, ...] = (80, 443, 9100)

# Эндпоинты, ответы которых попадают в отпечаток: главная страница EWS,
# LEDM-документы HP, JSON Samsung SWS и HTML-журнал старого EWS.
_FINGERPRINT_PATHS: tuple[str, ...] = (
    "/",
    _CONFIG_PATH,
    _USAGE_PATH,
    _LOGS_PATH,
    "/sws/app/information/home/home.json",
    "/SSI/info_eventlog.htm",
)

# Заголовки ответа, которые сохраняются в отпечатке.
_FINGERPRINT_HEADERS: tuple[str, ...] = (
    "Server",
    "Content-Type",
    "WWW-Authenticate",
    "X-Powered-By",
    "Content-Length",
)

# Сколько символов тела ответа сохранять в отпечатке.
_FINGERPRINT_BODY_LIMIT: int = 1200

# Символы, недопустимые в имени файла отпечатка (IP-адрес пишется как есть).
_UNSAFE_FILE_CHARS_RE: re.Pattern[str] = re.compile(r"[^0-9A-Za-z._-]")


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

    Разбор выполняется `defusedxml.ElementTree` (защита от XML-бомб и
    внешних сущностей, Bandit B314/B405). Кроме `ET.ParseError`
    подавляются `ValueError` (базовый класс исключений `defusedxml`),
    `KeyError` и `AttributeError`: повреждённый XML прошивки принтера
    не должен прерывать пакетный скан парка.
    """
    try:
        async with session.get(url, ssl=False) as response:
            if response.status != 200:
                return None
            xml_bytes = await response.read()
    except (TimeoutError, aiohttp.ClientError):
        return None

    try:
        return ET.fromstring(xml_bytes)
    except (ET.ParseError, ValueError, KeyError, AttributeError):
        return None


async def _fetch_xml_endpoint(
    session: aiohttp.ClientSession, ip: str, path: str
) -> ET.Element | None:
    """Загрузить LEDM-эндпоинт EWS по HTTP, при неудаче — по HTTPS (443).

    Некоторые прошивки (в том числе Samsung-совместимые HP 137/135/107)
    отключают HTTP или отвечают на порту 80 пустой страницей. Повтор
    выполняется после сетевой ошибки, редиректа на HTTPS или не-200
    статуса, поэтому снимок не теряет данные на таких аппаратах.
    """
    for scheme in _SCHEMES:
        root = await _fetch_xml(session, f"{scheme}://{ip}{path}")
        if root is not None:
            return root
    return None


async def is_jetdirect_open(ip: str) -> bool:
    """Быстро проверить, открыт ли порт прямой печати 9100 (JetDirect).

    Используется защитой от глубокого сна: в спящем режиме принтер
    отключает встроенный веб-сервер, но продолжает слушать порт 9100.
    Открытый порт означает, что аппарат в сети, поэтому он получает
    статус `ONLINE` и не накапливает `missed_scans`. Ожидание соединения
    ограничено `_JETDIRECT_TIMEOUT` секундами (1,5 с).
    """
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, _JETDIRECT_PORT),
            timeout=_JETDIRECT_TIMEOUT,
        )
    except (TimeoutError, OSError):
        return False

    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        # Разрыв при закрытии пробного соединения не влияет на результат.
        pass
    return True


def minimal_online_snapshot(
    status: str, *, is_supported: bool | None = None
) -> dict[str, Any]:
    """Собрать минимальный ONLINE-снимок аппарата без телеметрии.

    Используется для устройств, которые отвечают в сети, но не отдают
    данные: закрытый паролем EWS (`401`/`403`) и глубокий сон (открыт
    только порт 9100). Модель, серийный номер, MAC и счётчик страниц
    остаются пустыми (`None`), поэтому в базе сохраняются ранее известные
    значения (смарт-слияние по `COALESCE`), а `missed_scans` сбрасывается.

    Параметр `is_supported` задаёт признак поддержки модели: `False` для
    закрытого EWS (телеметрия недоступна), `None` — не переопределять
    прежнее значение (глубокий сон).
    """
    snapshot: dict[str, Any] = {
        "model": "",
        "status": status,
        "toner": {},
        "page_count": None,
        "device_info": {
            "serial_number": None,
            "product_number": None,
            "firmware": None,
            "hostname": None,
            "mac_address": None,
        },
        "usage": {
            "total_pages": None,
            "duplex_sheets": None,
            "copy_pages": None,
            "scan_total": None,
            "scan_flatbed": None,
            "scan_adf": None,
        },
        "capabilities": {"is_mfp": False, "has_adf": False},
        "jams": {},
    }
    if is_supported is not None:
        snapshot["is_supported"] = is_supported
    return snapshot


async def _fill_from_snmp(
    snapshot: dict[str, Any],
    ip: str,
) -> dict[str, Any]:
    """Дополнить снимок моделью, пробегом и серийным номером из SNMPv1/v2c.

    Фоллбэк выполняется, когда HTTP/HTTPS парсеры EWS (LEDM, Marvell,
    Samsung SWS) не смогли определить модель: интерфейс закрыт паролем
    (401/403), отключён производителем или аппарат другого вендора.
    Запрашиваются стандартные OID Printer-MIB / HOST-RESOURCES-MIB
    (`hrDeviceDescr`, `sysDescr`, `prtMarkerLifeCount`,
    `prtGeneralSerialNumber`), поэтому вместо «Неизвестная модель» в
    `PrinterScanResult` попадает реальное название аппарата, а общий
    пробег и серийный номер сохраняются в истории `storage.db`.

    Уже известные значения не перезаписываются. Если устройство не
    ответило на SNMP-запросы, снимок возвращается без изменений.
    """
    model = str(snapshot.get("model") or "").strip()
    page_count = snapshot.get("page_count")
    has_pages = (
        isinstance(page_count, int)
        and not isinstance(page_count, bool)
        and page_count > 0
    )
    details = snapshot.get("device_info")
    device_info: dict[str, Any] = (
        dict(details) if isinstance(details, dict) else {}
    )
    serial_number = str(device_info.get("serial_number") or "").strip()

    if model and has_pages and serial_number:
        return snapshot

    identity = await get_snmp_printer_identity(ip)
    if identity is None:
        return snapshot

    if not model:
        snmp_model = str(identity.get("model") or "").strip()
        if snmp_model:
            snapshot["model"] = snmp_model

    snmp_pages = identity.get("page_count")
    if (
        not has_pages
        and isinstance(snmp_pages, int)
        and not isinstance(snmp_pages, bool)
        and snmp_pages > 0
    ):
        snapshot["page_count"] = snmp_pages
        usage = snapshot.get("usage")
        if isinstance(usage, dict) and not usage.get("total_pages"):
            usage["total_pages"] = snmp_pages

    if not serial_number:
        snmp_serial = str(identity.get("serial_number") or "").strip()
        if snmp_serial:
            device_info["serial_number"] = snmp_serial
            snapshot["device_info"] = device_info

    return snapshot


async def _read_http_status(
    session: aiohttp.ClientSession, url: str
) -> tuple[int, str]:
    """Запросить URL и вернуть HTTP-статус и признаки принадлежности принтеру.

    Для не-200 ответов вторым элементом возвращается текстовая «улика»:
    заголовки `Server`/`WWW-Authenticate`/`X-Powered-By` и первые
    `_LOCK_BODY_LIMIT` символов тела. Для 200 и при сетевой ошибке улика
    пустая — статус уже достаточен для решения.
    """
    try:
        async with session.get(url, ssl=False) as response:
            status = response.status
            if status == 200:
                return status, ""
            evidence = " ".join(
                str(response.headers.get(name) or "")
                for name in _LOCK_EVIDENCE_HEADERS
            )
            body = await response.text(errors="ignore")
    except (TimeoutError, aiohttp.ClientError, OSError):
        return 0, ""
    return status, f"{evidence} {body[:_LOCK_BODY_LIMIT]}"


def _looks_like_printer(text: str) -> bool:
    """Определить по заголовкам и телу ответа, что EWS принадлежит принтеру.

    Используются общие списки `NON_PRINTER_KEYWORDS` и `PRINTER_KEYWORDS`
    из `config.settings`: страницы IP-камер, видеорегистраторов и сетевого
    оборудования не принимаются за принтер, а незнакомые вендоры
    принтеров не блокируются.
    """
    lowered = str(text or "").casefold()
    if not lowered.strip():
        return False
    if any(keyword in lowered for keyword in NON_PRINTER_KEYWORDS):
        return False
    return any(keyword in lowered for keyword in PRINTER_KEYWORDS)


async def _locked_ews_snapshot(
    session: aiohttp.ClientSession, ip: str
) -> dict[str, Any] | None:
    """Собрать минимальный снимок, если EWS закрыт паролем (401/403).

    Сначала выполняется попытка прочитать незапароленные
    `/DevMgmt/ProductConfigDyn.xml` и `/DevMgmt/ProductUsageDyn.xml`
    (по HTTP, затем по HTTPS). Если оба эндпоинта ответили `401`/`403`,
    но заголовки или тело ответа указывают на принтер, возвращается
    минимальный снимок `ONLINE` со статусом `EWS Locked (401/403)` и
    `is_supported=False`: живой аппарат не должен накапливать
    `missed_scans` и уходить в архив из-за закрытого паролем интерфейса.

    Возвращает `None`, если хотя бы один эндпоинт отдал данные (это не
    «закрытый» EWS) либо ответ не опознан как принтер.
    """
    paths = (_CONFIG_PATH, _USAGE_PATH)
    for scheme in _SCHEMES:
        locked = 0
        evidence: list[str] = []
        for path in paths:
            status, text = await _read_http_status(
                session, f"{scheme}://{ip}{path}"
            )
            if status == 200:
                return None
            if status in (401, 403):
                locked += 1
                evidence.append(text)
        if locked == len(paths) and _looks_like_printer(" ".join(evidence)):
            return minimal_online_snapshot(
                EWS_LOCKED_STATUS, is_supported=False
            )
    return None


def _network_root_cause(error: BaseException) -> BaseException | None:
    """
    Найти исходную сетевую ошибку в цепочке причин исключения.

    Просматривает `__cause__`/`__context__` и возвращает первый
    `OSError`/`asyncio.TimeoutError` либо `None`, если сетевой ошибки
    в цепочке нет.
    """
    current: BaseException | None = error
    seen: set[int] = set()

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (OSError, asyncio.TimeoutError)):
            return current
        current = current.__cause__ or current.__context__

    return None


async def _fetch_html_title_model(
    session: aiohttp.ClientSession, ip: str
) -> str | None:
    """
    Получить название модели из заголовка главной страницы EWS принтера.

    Старые модели HP (например, LaserJet Professional M1214nfh MFP) не отдают
    название через `aiohpprinter` и `ProductConfigDyn.xml`, но выводят его
    в `<title>` страницы `http://{ip}/` вместе с IP-адресом. Из полученной
    строки убираются пробелы и табуляции, а завершающий IP-адрес
    отбрасывается: `"HP LaserJet Professional M1214nfh MFP\\t10.15.21.51"`
    превращается в `"HP LaserJet Professional M1214nfh MFP"`.

    Запрос выполняется с таймаутом сессии, сначала по HTTP, затем по HTTPS
    (прошивки с отключённым портом 80). Возвращает очищенное название
    модели либо `None`, если страница недоступна, ответила не-200 статусом
    или заголовок не распознан. Заголовок принимается только при прохождении
    проверки `connectors.ews_legacy.title_is_printer`: страницы IP-камер,
    видеорегистраторов и сетевого оборудования («NETSurveillance WEB»,
    «MikroTik RouterOS») моделью принтера не считаются.
    """
    for scheme in _SCHEMES:
        url = f"{scheme}://{ip}/"
        try:
            async with session.get(url, ssl=False) as response:
                if response.status != 200:
                    continue
                page = await response.text(errors="ignore")
        except (TimeoutError, aiohttp.ClientError):
            continue

        match = _HTML_TITLE_RE.search(page)
        if match is None:
            continue

        title = html.unescape(match.group(1))
        title = re.sub(r"\s+", " ", title).strip()
        title = _TRAILING_IP_RE.sub("", title).strip()
        if not title or not title_is_printer(title):
            continue
        return title
    return None


async def get_hp_snapshot(
    ip: str,
    raise_network_errors: bool = False,
) -> dict[str, Any]:
    """
    Получить агрегированный снимок состояния принтера.

    Базовые данные берутся из aiohpprinter, дополнительные (идентификация
    устройства, детальные счётчики, замятия) — из XML-эндпоинтов HP EWS.

    Возвращает словарь с ключами:
      - model: str (при отсутствии данных в aiohpprinter и
        ProductConfigDyn.xml берётся из `<title>` главной страницы EWS,
        затем из тегов MakeAndModel/ProductName конфигурации)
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

    Если критичные данные отсутствуют (нет модели либо одновременно нет
    счётчика страниц, тонера и серийного номера), выполняется разбор HTML-
    страниц старого EWS через `connectors.ews_legacy.get_legacy_hp_data`
    и найденные значения (прошивка, имя хоста, серийный номер, MAC-адрес,
    счётчик страниц, тонер, статус и счётчики замятий по зонам)
    подставляются в снимок (модели M1214nfh, M1132, P1102, M1536
    не поддерживают XML-эндпоинты LEDM).

    Samsung-совместимые модели (`HP Laser MFP 137fnw`, `135w`, `HP Laser
    107a`) не отдают LEDM-данные, но имеют JSON-интерфейс Samsung SWS:
    при отсутствии телеметрии вызывается
    `connectors.ews_sws.get_sws_snapshot`, и найденные поля (модель,
    серийный номер, MAC, прошивка, тонер, счётчики страниц, копий и
    сканирований) подставляются в снимок.

    Все запросы к EWS выполняются сессией с `aiohttp.TCPConnector(ssl=False)`
    и повторяются по HTTPS (443), если HTTP (80) ответил ошибкой соединения,
    редиректом или пустой страницей.

    Если принтер недоступен (сетевая ошибка, таймаут, ошибка HTTP),
    возвращает {"error": "offline"}. Тот же результат возвращается, когда на
    порту 80 ответила страница известного не-принтера (IP-камера,
    видеорегистратор, роутер — заголовок из `NON_PRINTER_KEYWORDS`), а
    телеметрии принтера нет: такие адреса игнорируются при сканировании,
    при этом другие вендоры принтеров не блокируются (`PRINTER_KEYWORDS`).

    Ошибки разбора XML (`ET.ParseError`, `ValueError`, `KeyError`,
    `AttributeError` от `defusedxml` и извлечения полей) обрабатываются
    так же, как ошибка HTTP: снимок не прерывает пакетный скан, а адрес
    проверяется через Samsung SWS, закрытый EWS и порт 9100.

    Два особых случая не считаются оффлайн-состоянием, чтобы живой аппарат
    не накапливал `missed_scans` и не уходил в автоархив:

    1. EWS закрыт паролем: эндпоинты ответили `401`/`403`, но заголовки или
       тело указывают на принтер — возвращается минимальный снимок
       `ONLINE` со статусом `EWS Locked (401/403)` и `is_supported=False`;
    2. глубокий сон: EWS не отвечает, но открыт порт прямой печати 9100 —
       возвращается минимальный снимок `ONLINE` со статусом
       `Deep Sleep (TCP 9100)`; ранее известные модель и серийный номер
       сохраняются в базе смарт-слиянием.

    Пустые модель, общий пробег и серийный номер дополняются
    SNMPv1/v2c-фоллбэком (`_fill_from_snmp`): если HTTP/HTTPS парсеры
    модель не дали (закрытый EWS `401/403`, аппарат другого вендора),
    стандартные OID `hrDeviceDescr`/`sysDescr`, `prtMarkerLifeCount` и
    `prtGeneralSerialNumber` заполняют снимок, поэтому в
    `PrinterScanResult` не попадает «Неизвестная модель».

    Параметр `raise_network_errors` управляет обработкой сетевых сбоев:
    при `True` исходное исключение (`aiohttp.ClientConnectorError`,
    `OSError`, `asyncio.TimeoutError`) пробрасывается вызывающему коду,
    чтобы пакетный опрос мог отличить `NO_ROUTE` от `OFFLINE`; при `False`
    (по умолчанию) сохраняется прежнее поведение с `{"error": "offline"}`.
    Открытый порт 9100 проверяется до проброса исключения.
    """
    # Библиотека aiohpprinter не управляет сессией: создаём и закрываем сами.
    # Самоподписанные сертификаты принтеров принимаются (`ssl=False`), иначе
    # повторные запросы по HTTPS (443) завершались бы ошибкой TLS.
    timeout = aiohttp.ClientTimeout(total=EWS_TIMEOUT)

    async with aiohttp.ClientSession(
        timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)
    ) as session:
        printer = HpPrinter(ip, session)

        try:
            # update() — агрегированный вызов: собирает все доступные эндпоинты
            # и толерантен к отсутствию опциональных данных.
            data = await printer.update()
        except (TimeoutError, aiohttp.ClientConnectorError, OSError):
            # Глубокий сон: EWS отключён, но порт прямой печати 9100 открыт.
            if await is_jetdirect_open(ip):
                return minimal_online_snapshot(DEEP_SLEEP_STATUS)
            # Сетевой сбой: пакетному опросу нужно исходное исключение,
            # чтобы отличить отсутствие маршрута (NO_ROUTE) от OFFLINE.
            if raise_network_errors:
                raise
            return {"error": "offline"}
        except (
            HpPrinterError,
            aiohttp.ClientError,
            ET.ParseError,
            ValueError,
            KeyError,
            AttributeError,
        ):
            # Ошибка разбора/HTTP: возможно, это Samsung SWS без LEDM либо
            # EWS, закрытый паролем (401/403). Обычные недоступные адреса
            # по-прежнему считаются оффлайн. Повреждённый XML (ParseError,
            # ValueError/KeyError/AttributeError от defusedxml и разбора
            # полей) не должен прерывать пакетный скан парка.
            sws_snapshot = await get_sws_snapshot(session, ip)
            if sws_snapshot is not None:
                return sws_snapshot
            locked_snapshot = await _locked_ews_snapshot(session, ip)
            if locked_snapshot is not None:
                # EWS закрыт паролем: модель, пробег и S/N добываются по SNMP.
                return await _fill_from_snmp(locked_snapshot, ip)
            return {"error": "offline"}

        # Если библиотека сообщает, что принтер не в сети — пробуем SWS
        # (Samsung), затем закрытый паролем EWS и глубокий сон. update()
        # поглощает ошибку обязательного status-эндпоинта, поэтому при
        # пакетном опросе повторяем запрос статуса, чтобы получить исходную
        # сетевую ошибку и корректно классифицировать её.
        if not data.online:
            sws_snapshot = await get_sws_snapshot(session, ip)
            if sws_snapshot is not None:
                return sws_snapshot
            locked_snapshot = await _locked_ews_snapshot(session, ip)
            if locked_snapshot is not None:
                # EWS закрыт паролем: модель, пробег и S/N добываются по SNMP.
                return await _fill_from_snmp(locked_snapshot, ip)
            if await is_jetdirect_open(ip):
                return minimal_online_snapshot(DEEP_SLEEP_STATUS)
            if raise_network_errors:
                try:
                    await printer.status()
                except HpPrinterError as exc:
                    root_cause = _network_root_cause(exc)
                    if root_cause is not None:
                        raise root_cause from exc
            return {"error": "offline"}

        # --- Дополнительные XML-эндпоинты EWS (параллельно) ---
        # Каждый запрос выполняется по HTTP с повтором по HTTPS (443).
        config_root, usage_root, network_root = await asyncio.gather(
            _fetch_xml_endpoint(session, ip, _CONFIG_PATH),
            _fetch_xml_endpoint(session, ip, _USAGE_PATH),
            _fetch_xml_endpoint(
                session, ip, "/IoMgmt/Adapters/Wired1/Profiles/Active"
            ),
        )

        # Профиль проводного адаптера поддерживают не все модели —
        # тогда сетевые параметры берём из NetAppsDyn.xml.
        if network_root is None:
            network_root = await _fetch_xml_endpoint(
                session, ip, "/DevMgmt/NetAppsDyn.xml"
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

        # Старые модели (например, HP M1214nfh) не отдают название ни через
        # aiohpprinter, ни через ProductConfigDyn.xml — пробуем заголовок
        # главной страницы EWS.
        if not model.strip():
            model = await _fetch_html_title_model(session, ip) or ""

        # Последний резерв — теги конфигурации устройства.
        if not model.strip():
            model = (
                _first_text(config_index, "MakeAndModel", "ProductName") or ""
            )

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

        # --- Старый EWS без LEDM/XML (M1214nfh, M1132, P1102, M1536) ---
        # Если критичных данных нет, добираем их из HTML-страниц EWS.
        non_printer_page: bool = False
        if not model.strip() or (
            page_count == 0 and not toner and not serial_number
        ):
            legacy = await get_legacy_hp_data(session, ip)
            non_printer_page = bool(legacy.get("non_printer"))

            legacy_model = str(legacy.get("model") or "").strip()
            if not model.strip() and legacy_model:
                model = legacy_model

            legacy_status = legacy.get("status")
            if not status and isinstance(legacy_status, str):
                status = legacy_status

            legacy_toner = legacy.get("toner_level")
            if isinstance(legacy_toner, int) and "black" not in toner:
                toner["black"] = {"level": legacy_toner, "state": None}

            legacy_pages = legacy.get("page_count")
            if page_count == 0 and isinstance(legacy_pages, int):
                page_count = legacy_pages
            if total_pages is None and page_count:
                total_pages = int(page_count)

            legacy_serial = legacy.get("serial_number")
            if not serial_number and isinstance(legacy_serial, str):
                serial_number = legacy_serial

            legacy_firmware = legacy.get("firmware")
            if not firmware and isinstance(legacy_firmware, str):
                firmware = legacy_firmware

            legacy_hostname = legacy.get("hostname")
            if not hostname and isinstance(legacy_hostname, str):
                hostname = legacy_hostname

            legacy_mac = legacy.get("mac_address")
            if not mac_address and isinstance(legacy_mac, str):
                mac_address = _normalize_mac(legacy_mac)

            # Счётчики замятий старого EWS приходят по зонам с ключом total.
            legacy_jams = legacy.get("jams")
            if isinstance(legacy_jams, dict) and legacy_jams:
                legacy_zones: dict[str, int] = {
                    str(zone): int(count)
                    for zone, count in legacy_jams.items()
                    if isinstance(count, int)
                }
                if legacy_zones:
                    jams = legacy_zones

            # Старые МФУ определяются по названию модели из HTML.
            if "MFP" in model.upper():
                is_mfp = True

        # --- Samsung SWS (HP Laser MFP 137fnw, 135w, HP Laser 107a) ---
        # У этих моделей нет LEDM-эндпоинтов: телеметрия добирается из
        # JSON-интерфейса SWS и подставляется только в пустые поля, поэтому
        # данные полноценного HP EWS не перезаписываются.
        if (
            not model.strip()
            or serial_number is None
            or page_count == 0
            or not toner
        ):
            sws = await get_sws_snapshot(session, ip)
            if sws is not None:
                sws_model = str(sws.get("model") or "").strip()
                if not model.strip() and sws_model:
                    model = sws_model

                sws_status = sws.get("status")
                if not status and isinstance(sws_status, str):
                    status = sws_status

                sws_toner = sws.get("toner")
                if isinstance(sws_toner, dict):
                    for key, info in sws_toner.items():
                        toner.setdefault(key, info)

                sws_pages = sws.get("page_count")
                if page_count == 0 and isinstance(sws_pages, int):
                    page_count = sws_pages

                sws_details = sws.get("device_info")
                details = sws_details if isinstance(sws_details, dict) else {}

                sws_serial = details.get("serial_number")
                if not serial_number and isinstance(sws_serial, str):
                    serial_number = sws_serial

                sws_mac = details.get("mac_address")
                if not mac_address and isinstance(sws_mac, str):
                    mac_address = _normalize_mac(sws_mac)

                sws_firmware = details.get("firmware")
                if not firmware and isinstance(sws_firmware, str):
                    firmware = sws_firmware

                sws_hostname = details.get("hostname")
                if not hostname and isinstance(sws_hostname, str):
                    hostname = sws_hostname

                sws_usage = sws.get("usage")
                counters = sws_usage if isinstance(sws_usage, dict) else {}
                if total_pages is None and isinstance(
                    counters.get("total_pages"), int
                ):
                    total_pages = counters["total_pages"]
                if copy_pages is None and isinstance(
                    counters.get("copy_pages"), int
                ):
                    copy_pages = counters["copy_pages"]
                if scan_total is None and isinstance(
                    counters.get("scan_total"), int
                ):
                    scan_total = counters["scan_total"]
                if scan_flatbed is None and isinstance(
                    counters.get("scan_flatbed"), int
                ):
                    scan_flatbed = counters["scan_flatbed"]
                if scan_adf is None and isinstance(
                    counters.get("scan_adf"), int
                ):
                    scan_adf = counters["scan_adf"]

                sws_capabilities = sws.get("capabilities")
                caps = (
                    sws_capabilities
                    if isinstance(sws_capabilities, dict)
                    else {}
                )
                if caps.get("is_mfp"):
                    is_mfp = True
                if caps.get("has_adf"):
                    has_adf = True

        snapshot: dict[str, Any] = {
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

        # --- SNMPv1/v2c фоллбэк (LEDM, Marvell и SWS модель не дали) ---
        # Аппарат ответил по сети, но модель осталась пустой: EWS закрыт
        # паролем, не поддерживает LEDM/SWS или принадлежит другому
        # вендору. Стандартные OID Printer-MIB / HOST-RESOURCES-MIB дают
        # модель, общий пробег и серийный номер, поэтому в
        # `PrinterScanResult` не попадает «Неизвестная модель».
        snapshot = await _fill_from_snmp(snapshot, ip)

        # IP-камера, видеорегистратор или сетевое оборудование ответили на
        # порту 80 HTML-страницей, но телеметрии принтера нет (в том числе
        # после SNMP-фоллбэка) — адрес считается оффлайн и не сохраняется
        # в базе как принтер.
        snapshot_details = snapshot.get("device_info")
        snapshot_serial = (
            snapshot_details.get("serial_number")
            if isinstance(snapshot_details, dict)
            else None
        )
        if (
            non_printer_page
            and not str(snapshot.get("model") or "").strip()
            and not snapshot.get("page_count")
            and not snapshot.get("toner")
            and not snapshot_serial
        ):
            return {"error": "offline"}

        return snapshot


async def get_event_log(ip: str) -> list[dict[str, Any]]:
    """
    Получить журнал событий через EWS.

    Сначала используется универсальный XML-эндпоинт
    `/DevMgmt/ProductLogsDyn.xml` (LEDM): элементы ищутся по локальному
    имени тега без учёта namespace, поэтому парсер работает и для старых
    M1536dnf, и для новых моделей.

    Возвращает список словарей:
      [{"code": "13.0000", "page_count": 234896, "timestamp": None}, ...]

    Если эндпоинт вернул 404, пустой журнал или некорректный XML (старые
    M1214nfh, M1212, M1132 отдают журнал только в HTML), выполняется разбор
    страницы `/SSI/info_eventlog.htm` через
    `connectors.ews_legacy.get_legacy_event_log`. Запрос выполняется по
    HTTP, при ошибке соединения или редиректе — по HTTPS (443, `ssl=False`).
    При сетевой ошибке на обеих схемах возвращает пустой список [].
    """
    timeout = aiohttp.ClientTimeout(total=EWS_TIMEOUT)

    xml_bytes: bytes | None = None
    answered: bool = False
    async with aiohttp.ClientSession(
        timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)
    ) as session:
        for scheme in _SCHEMES:
            url = f"{scheme}://{ip}{_LOGS_PATH}"
            try:
                async with session.get(url, ssl=False) as response:
                    answered = True
                    if response.status == 404:
                        continue
                    response.raise_for_status()
                    xml_bytes = await response.read()
                    break
            except (TimeoutError, aiohttp.ClientError):
                continue

    # Ни одна схема не ответила — сетевой сбой: журнала нет, повторный
    # разбор HTML старого EWS тоже не даст данных.
    if not answered:
        return []

    # 404 — журнала LEDM нет, пробуем HTML-страницу старого EWS.
    if xml_bytes is None:
        return await get_legacy_event_log(ip)

    try:
        root = ET.fromstring(xml_bytes)
    except (ET.ParseError, ValueError, KeyError, AttributeError):
        return await get_legacy_event_log(ip)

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

    # Пустой журнал LEDM — резервный разбор /SSI/info_eventlog.htm.
    if not events:
        return await get_legacy_event_log(ip)

    return events


def _fingerprint_snippet(text: str, limit: int = _FINGERPRINT_BODY_LIMIT) -> str:
    """Сжать тело ответа EWS в один читаемый фрагмент ограниченной длины.

    Переходы строк и повторяющиеся пробелы сворачиваются, чтобы в отпечатке
    поместилось начало HTML/JSON-ответа, а не разметка страницы целиком.
    """
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= limit:
        return compact
    return compact[:limit].rstrip() + " …[обрезано]"


async def _fingerprint_entry(
    session: aiohttp.ClientSession,
    url: str,
) -> str:
    """Собрать блок отпечатка по одному URL: статус, заголовки, фрагмент.

    Сетевые сбои (таймаут, разрыв соединения) не прерывают снятие
    отпечатка: в блок записывается имя исключения, а остальные эндпоинты
    опрашиваются дальше.
    """
    head = f"--- {url} ---"
    try:
        async with session.get(url, ssl=False) as response:
            status = response.status
            headers = " | ".join(
                f"{name}: {response.headers.get(name)}"
                for name in _FINGERPRINT_HEADERS
                if response.headers.get(name)
            )
            body = await response.text(errors="ignore")
    except (TimeoutError, aiohttp.ClientError, OSError) as exc:
        return "\n".join((head, f"Ответ: нет ({type(exc).__name__})", ""))

    return "\n".join(
        (
            head,
            f"Статус: {status}",
            f"Заголовки: {headers or '—'}",
            "Фрагмент ответа:",
            _fingerprint_snippet(body) or "—",
            "",
        )
    )


async def collect_raw_fingerprint(ip: str) -> str:
    """Собрать «сырой отпечаток» устройства для разработки новых парсеров.

    Выполняет параллельно три группы запросов и объединяет результат в
    форматированный диагностический текст:

    * состояние TCP-портов 80, 443 и 9100 (EWS и прямая печать);
    * ответы HTTP и HTTPS по ключевым путям — главная страница EWS,
      LEDM-документы `ProductConfigDyn.xml` / `ProductUsageDyn.xml` /
      `ProductLogsDyn.xml`, JSON Samsung SWS и HTML-журнал старого EWS
      (статус-код, заголовки `Server` / `Content-Type` /
      `WWW-Authenticate` / `X-Powered-By` и фрагмент тела ответа);
    * значения базовых OID `SNMP_FALLBACK_OIDS` (`hrDeviceDescr`,
      `sysDescr`, `prtMarkerLifeCount`, `prtGeneralSerialNumber`).

    Отпечаток сохраняется в `reports/fingerprint_<ip>.txt` функцией
    `save_raw_fingerprint`: по нему видно, какие эндпоинты и OID отвечают у
    незнакомой модели, и какой парсер нужно добавить. Сетевые сбои не
    считаются ошибкой — они попадают в текст отпечатка.
    """
    timeout = aiohttp.ClientTimeout(total=_FINGERPRINT_TIMEOUT)
    urls = [
        f"{scheme}://{ip}{path}"
        for scheme in _SCHEMES
        for path in _FINGERPRINT_PATHS
    ]

    async with aiohttp.ClientSession(
        timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)
    ) as session:
        http_blocks, ports, snmp_values = await asyncio.gather(
            asyncio.gather(
                *(_fingerprint_entry(session, url) for url in urls)
            ),
            asyncio.gather(
                *(
                    tcp_probe(ip, port, _FINGERPRINT_PORT_TIMEOUT)
                    for port in _FINGERPRINT_PORTS
                )
            ),
            query_snmp_values(ip, timeout=_FINGERPRINT_SNMP_TIMEOUT),
        )

    lines: list[str] = [
        f"PrintDoctor — сырой отпечаток устройства {ip}",
        f"Снято: {datetime.now():%Y-%m-%d %H:%M:%S}",
        "",
        "=== TCP-порты ===",
    ]
    for port, is_open in zip(_FINGERPRINT_PORTS, ports):
        lines.append(f"{port}/tcp: {'открыт' if is_open else 'закрыт'}")

    lines.extend(("", "=== SNMPv1/v2c (community public) ==="))
    if snmp_values:
        for name, oid in SNMP_FALLBACK_OIDS:
            value = snmp_values.get(oid) or "нет ответа"
            lines.append(f"{oid} ({name}): {value}")
    else:
        lines.append(
            "Устройство не ответило на SNMP-запросы: порт 161 закрыт или "
            "community отличается от public."
        )

    lines.extend(("", "=== Ответы HTTP/HTTPS ==="))
    lines.extend(http_blocks)
    return "\n".join(lines).rstrip() + "\n"


async def save_raw_fingerprint(
    ip: str,
    reports_dir: Path | None = None,
) -> Path:
    """Снять «сырой отпечаток» устройства и сохранить его в текстовый файл.

    Файл `reports/fingerprint_<ip>.txt` пишется в каталог отчётов из
    пользовательских настроек (`load_user_settings().reports_dir`) либо в
    явно переданный `reports_dir`; каталог создаётся автоматически.
    Возвращает путь к сохранённому файлу.
    """
    text = await collect_raw_fingerprint(ip)
    directory = (
        Path(reports_dir)
        if reports_dir is not None
        else Path(load_user_settings().reports_dir)
    )
    directory.mkdir(parents=True, exist_ok=True)
    safe_ip = _UNSAFE_FILE_CHARS_RE.sub("_", str(ip).strip()) or "device"
    path = directory / f"fingerprint_{safe_ip}.txt"
    path.write_text(text, encoding="utf-8")
    return path
