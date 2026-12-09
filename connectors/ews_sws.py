# connectors/ews_sws.py
"""Коннектор к JSON-интерфейсу Samsung SWS (HP Laser MFP 137fnw, 135w, 107a).

Модели `HP Laser MFP 137fnw`, `HP Laser MFP 135w` и `HP Laser 107a` собраны
на платформе Samsung и не поддерживают LEDM/XML-эндпоинты HP EWS. Их
телеметрия отдаётся JSON-страницами Samsung SWS:

  - `/sws/app/information/home/home.json` — модель, серийный номер,
    MAC-адрес, прошивка, имя хоста, состояние и уровень тонера;
  - `/sws/app/information/counters/counters.json` — счётчики страниц,
    копий и сканирований.

Прошивка возвращает нестрогий JS/JSON (одинарные кавычки, ключи без
кавычек, запятые перед закрывающей скобкой), поэтому ответ сначала
нормализуется регулярными выражениями (без `eval()`) и только затем
разбирается `json.loads`.

Снимок повторяет схему `connectors.ews_hp.get_hp_snapshot`, поэтому
смарт-слияние «S/N → MAC → IP» в `storage/db.py` объединяет историю этих
аппаратов с уже накопленной статистикой. `print()` и `input()` не
используются.
"""

import asyncio
import json
import re
from collections.abc import Iterator
from typing import Any

import aiohttp

from config.settings import NON_PRINTER_KEYWORDS

# Эндпоинты Samsung SWS (JSON).
HOME_PATH: str = "/sws/app/information/home/home.json"
COUNTERS_PATH: str = "/sws/app/information/counters/counters.json"

# Схемы опроса: сначала HTTP (80), при пустом ответе — HTTPS (443, ssl=False).
_SCHEMES: tuple[str, ...] = ("http", "https")

# Одинарные кавычки вокруг JS-строки (с учётом экранирования внутри).
_SINGLE_QUOTED_RE: re.Pattern[str] = re.compile(r"'((?:[^'\\]|\\.)*)'")

# Ключи объекта без кавычек: `{model: 'HP 137fnw'}` → `{"model": "HP 137fnw"}`.
_UNQUOTED_KEY_RE: re.Pattern[str] = re.compile(
    r"([{,]\s*)([A-Za-z_$][\w$]*)(\s*:)"
)

# Запятая перед закрывающей скобкой недопустима в строгом JSON.
_TRAILING_COMMA_RE: re.Pattern[str] = re.compile(r",(\s*[}\]])")

# Первое целое число в строке с учётом разделителей тысяч.
_INT_RE: re.Pattern[str] = re.compile(r"\d{1,3}(?:[ \u00a0,.]\d{3})+|\d+")

# Поля элемента-«пары» списка счётчиков: `{"name": ..., "value": ...}`.
_NAME_FIELDS: tuple[str, ...] = (
    "name",
    "label",
    "title",
    "caption",
    "description",
    "key",
    "type",
)
_VALUE_FIELDS: tuple[str, ...] = (
    "value",
    "count",
    "total",
    "current",
    "amount",
    "val",
    "cnt",
)

# Минимальная длина имени поля для поиска по частичному совпадению:
# короткие алиасы («adf», «mac») ищутся только точно, иначе они дают
# ложные срабатывания на служебных ключах вроде «adfjamcount».
_PARTIAL_MIN_LENGTH: int = 5

# Имена полей модели, идентификации и состояния аппарата.
_MODEL_ALIASES: tuple[str, ...] = (
    "modelname",
    "model",
    "productname",
    "machinename",
    "devicename",
)
_SERIAL_ALIASES: tuple[str, ...] = (
    "serialnumber",
    "deviceserialnumber",
    "serialno",
    "serial",
)
_MAC_ALIASES: tuple[str, ...] = (
    "macaddress",
    "ethernetmacaddress",
    "hardwareaddress",
    "macaddr",
    "mac",
)
_FIRMWARE_ALIASES: tuple[str, ...] = (
    "firmwareversion",
    "firmwarever",
    "firmware",
    "swversion",
    "softwareversion",
)
_HOSTNAME_ALIASES: tuple[str, ...] = (
    "hostname",
    "sysname",
    "mdnsname",
    "bonjourname",
)
_STATUS_ALIASES: tuple[str, ...] = (
    "statusmessage",
    "devicestatus",
    "printerstatus",
    "currentstatus",
    "status",
)

# Имена полей тонера и счётчиков страниц.
_TONER_LEVEL_ALIASES: tuple[str, ...] = (
    "blacktonerlevel",
    "tonerblacklevel",
    "blacktonerremaining",
    "blacktonerpercent",
    "tonerlevel",
    "tonerremaining",
)
_TONER_STATE_ALIASES: tuple[str, ...] = (
    "blacktonerstatus",
    "tonerstatus",
    "blacktonerstate",
    "tonerstate",
)
_TOTAL_PAGES_ALIASES: tuple[str, ...] = (
    "totalpages",
    "totalprintedpages",
    "totalprintpages",
    "totalimpressions",
    "totalpagecount",
    "totalsheetcount",
    "totalcounter",
    "printedpages",
)
_COPY_PAGES_ALIASES: tuple[str, ...] = (
    "copypages",
    "totalcopies",
    "totalcopypages",
    "copycount",
)
_SCAN_TOTAL_ALIASES: tuple[str, ...] = (
    "scantotal",
    "totalscans",
    "totalscanpages",
    "scanpages",
)
_SCAN_FLATBED_ALIASES: tuple[str, ...] = (
    "flatbedscan",
    "flatbedimages",
    "flatbedcount",
    "scannerflatbed",
    "flatbedpages",
)
_SCAN_ADF_ALIASES: tuple[str, ...] = (
    "adfscan",
    "adfimages",
    "adfcount",
    "adfpages",
    "scanneradf",
    "documentfeeder",
)


def _double_quote(match: re.Match[str]) -> str:
    """Превратить JS-строку в кавычках в строку JSON с экранированием."""
    return '"' + match.group(1).replace('"', '\\"') + '"'


def _normalize_js_json(text: str) -> str:
    """Привести нестрогий JS/JSON Samsung SWS к синтаксису `json.loads`.

    Одинарные кавычки заменяются двойными, ключи объектов получают кавычки,
    запятые перед `}`/`]` удаляются. Преобразование выполняется только
    регулярными выражениями — `eval()` и `exec()` не используются, поэтому
    ответ прошивки не может выполнить код на рабочей станции инженера.
    """
    normalized = _SINGLE_QUOTED_RE.sub(_double_quote, text)
    normalized = normalized.replace("\\'", "'")
    normalized = _UNQUOTED_KEY_RE.sub(r'\1"\2"\3', normalized)
    return _TRAILING_COMMA_RE.sub(r"\1", normalized)


def _loads_relaxed(text: str) -> Any | None:
    """Разобрать ответ SWS: сначала как строгий JSON, затем после нормализации.

    Возвращает разобранную структуру либо `None`, если ответ пуст или не
    разбирается ни как JSON, ни как нестрогий JS-объект.
    """
    payload = str(text or "").strip()
    if not payload:
        return None
    for candidate in (payload, _normalize_js_json(payload)):
        try:
            return json.loads(candidate)
        except (TypeError, json.JSONDecodeError):
            continue
    return None


def _key_token(value: Any) -> str:
    """Нормализовать имя поля: нижний регистр, только буквы и цифры."""
    return re.sub(r"[^0-9a-zа-я]", "", str(value or "").casefold())


def _scalar_text(value: Any) -> str | None:
    """Вернуть непустое строковое значение скалярного поля или `None`."""
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    return text or None


def _pair_value(item: dict[str, Any]) -> tuple[str, str] | None:
    """Достать пару «название → значение» из элемента списка счётчиков.

    Прошивки Samsung отдают часть счётчиков списком вида
    `[{"name": "Total Pages", "value": 1234}, ...]`. Такая пара
    индексируется по названию, поэтому счётчик находится по тем же
    алиасам, что и поле обычного словаря.
    """
    name: str | None = None
    value: str | None = None
    for key, raw in item.items():
        token = _key_token(key)
        if name is None and token in _NAME_FIELDS:
            name = _scalar_text(raw)
        elif value is None and token in _VALUE_FIELDS:
            value = _scalar_text(raw)
    if name and value:
        return name, value
    return None


def _index_fields(node: Any) -> dict[str, list[str]]:
    """Собрать скалярные поля JSON-ответа в индекс по нормализованному имени.

    Обходятся все уровни вложенности: значения словарей попадают под ключ
    своего поля, элементы списков-«пар» (`{"name": ..., "value": ...}`) —
    под ключ из названия. Значение `None` в индекс не попадает, поэтому
    отсутствие тега отличается от пустого значения.
    """
    index: dict[str, list[str]] = {}
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            pair = _pair_value(current)
            if pair is not None:
                name, value = pair
                index.setdefault(_key_token(name), []).append(value)
            for key, value in current.items():
                if isinstance(value, (dict, list)):
                    stack.append(value)
                    continue
                text = _scalar_text(value)
                if text is not None:
                    index.setdefault(_key_token(key), []).append(text)
        elif isinstance(current, list):
            stack.extend(current)
    return index


def _iter_values(index: dict[str, list[str]], *aliases: str) -> Iterator[str]:
    """Перебрать значения полей по алиасам: сначала точные, затем частичные.

    Алиасы проверяются в порядке приоритета: специфичные имена
    (`totalprintedpages`) важнее общих. Частичное совпадение применяется
    только к алиасам длиной `_PARTIAL_MIN_LENGTH` и больше, чтобы короткие
    токены не задевали служебные ключи прошивки вроде `adfjamcount`.
    """
    tokens = [
        token for token in (_key_token(alias) for alias in aliases) if token
    ]

    for token in tokens:
        for value in index.get(token, []):
            if value:
                yield value

    for token in tokens:
        if len(token) < _PARTIAL_MIN_LENGTH:
            continue
        for key, values in index.items():
            if token not in key or key == token:
                continue
            for value in values:
                if value:
                    yield value


def _lookup(index: dict[str, list[str]], *aliases: str) -> str | None:
    """Вернуть первое непустое значение по списку алиасов или `None`."""
    for value in _iter_values(index, *aliases):
        return value
    return None


def _parse_int(value: str | None) -> int | None:
    """Извлечь первое целое число из значения счётчика.

    Разделители тысяч (пробел, `&nbsp;`, запятая, точка) отбрасываются:
    «12 345» и «12,345» дают `12345`. Нечисловые значения («Low», «Ready»)
    возвращают `None`, чтобы их можно было пропустить при поиске счётчика.
    """
    if value is None:
        return None
    match = _INT_RE.search(value)
    if match is None:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    return int(digits) if digits else None


def _int_lookup(index: dict[str, list[str]], *aliases: str) -> int | None:
    """Найти первое числовое значение по алиасам (нечисловые пропускаются)."""
    for value in _iter_values(index, *aliases):
        parsed = _parse_int(value)
        if parsed is not None:
            return parsed
    return None


def _normalize_mac(raw: str | None) -> str | None:
    """Привести MAC-адрес к читаемому виду `AA:BB:CC:DD:EE:FF`.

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
    compact = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(compact) == 12:
        return ":".join(
            compact[index : index + 2] for index in range(0, 12, 2)
        ).upper()
    return value


def _normalize_hostname(raw: str | None) -> str | None:
    """Отбросить завершающую точку и суффикс `.local` у имени хоста."""
    if raw is None:
        return None
    value = raw.strip().rstrip(".")
    if value.lower().endswith(".local"):
        value = value[: -len(".local")]
    return value or None


def _is_non_printer_model(model: str) -> bool:
    """Проверить, что название модели принадлежит не-принтеру.

    Используется общий список `NON_PRINTER_KEYWORDS` из `config.settings`:
    IP-камеры, видеорегистраторы и сетевое оборудование («NETSurveillance
    WEB», «MikroTik RouterOS») не сохраняются в базу принтеров.
    """
    text = str(model or "").casefold()
    return any(keyword in text for keyword in NON_PRINTER_KEYWORDS)


def _sws_snapshot(index: dict[str, list[str]]) -> dict[str, Any] | None:
    """Собрать снимок в схеме `get_hp_snapshot` из индекса полей SWS.

    Возвращает `None`, если ответ не содержит ни модели, ни серийного
    номера, ни MAC-адреса, ни счётчиков (значит, JSON принадлежит не
    принтеру), а также если модель опознана как не-принтер (IP-камера,
    видеорегистратор, сетевое оборудование).
    """
    model = _lookup(index, *_MODEL_ALIASES) or ""
    if model and _is_non_printer_model(model):
        return None

    serial_number = _lookup(index, *_SERIAL_ALIASES)
    mac_address = _normalize_mac(_lookup(index, *_MAC_ALIASES))
    firmware = _lookup(index, *_FIRMWARE_ALIASES)
    hostname = _normalize_hostname(_lookup(index, *_HOSTNAME_ALIASES))
    status = _lookup(index, *_STATUS_ALIASES) or ""

    toner_level = _int_lookup(index, *_TONER_LEVEL_ALIASES)
    if toner_level is not None and not 0 <= toner_level <= 100:
        toner_level = None
    toner_state = _lookup(index, *_TONER_STATE_ALIASES)
    toner: dict[str, Any] = {}
    if toner_level is not None or toner_state is not None:
        toner["black"] = {"level": toner_level, "state": toner_state}

    total_pages = _int_lookup(index, *_TOTAL_PAGES_ALIASES)
    copy_pages = _int_lookup(index, *_COPY_PAGES_ALIASES)
    scan_total = _int_lookup(index, *_SCAN_TOTAL_ALIASES)
    scan_flatbed = _int_lookup(index, *_SCAN_FLATBED_ALIASES)
    scan_adf = _int_lookup(index, *_SCAN_ADF_ALIASES)

    if (
        not model
        and serial_number is None
        and mac_address is None
        and total_pages is None
        and not toner
    ):
        return None

    is_mfp = (
        any(
            value is not None
            for value in (scan_total, scan_flatbed, scan_adf, copy_pages)
        )
        or "mfp" in model.casefold()
    )

    return {
        "model": model,
        "status": status,
        "toner": toner,
        # Отсутствующий счётчик страниц отдаётся как `None`, а не `0`:
        # в базе такое показание не должно обнулять известный пробег.
        "page_count": int(total_pages) if total_pages else None,
        "device_info": {
            "serial_number": serial_number,
            "product_number": None,
            "firmware": firmware,
            "hostname": hostname,
            "mac_address": mac_address,
        },
        "usage": {
            "total_pages": total_pages,
            "duplex_sheets": None,
            "copy_pages": copy_pages,
            "scan_total": scan_total,
            "scan_flatbed": scan_flatbed,
            "scan_adf": scan_adf,
        },
        "capabilities": {"is_mfp": is_mfp, "has_adf": scan_adf is not None},
        "jams": {},
    }


async def _fetch_json(
    session: aiohttp.ClientSession, ip: str, path: str
) -> Any | None:
    """Запросить JSON-страницу Samsung SWS по HTTP, затем по HTTPS.

    Некоторые прошивки отвечают только по HTTPS (443), поэтому при
    недоступности порта 80, редиректе или не-200 статусе запрос
    повторяется по защищённой схеме (`ssl=False` — самоподписанный
    сертификат принтера). Ошибка одной страницы не ломает сбор остальных
    данных: возвращается `None`, и вызывающий код продолжает работу.
    """
    for scheme in _SCHEMES:
        url = f"{scheme}://{ip}{path}"
        try:
            async with session.get(url, ssl=False) as response:
                if response.status != 200:
                    continue
                text = await response.text(errors="ignore")
        except (TimeoutError, aiohttp.ClientError, OSError):
            continue
        parsed = _loads_relaxed(text)
        if parsed is not None:
            return parsed
    return None


async def get_sws_snapshot(
    session: aiohttp.ClientSession, ip: str
) -> dict[str, Any] | None:
    """Получить снимок состояния принтера через JSON-интерфейс Samsung SWS.

    Запрашиваются две страницы (параллельно):
      - `/sws/app/information/home/home.json` — модель, серийный номер,
        MAC-адрес, прошивка, имя хоста, статус и уровень тонера;
      - `/sws/app/information/counters/counters.json` — счётчики страниц,
        копий и сканирований.
    Обе страницы пробуются по HTTP (80) с резервным HTTPS (443, `ssl=False`).
    Нестрогий JS-синтаксис ответа нормализуется регулярными выражениями
    (`eval()` не используется).

    Возвращает словарь в схеме `connectors.ews_hp.get_hp_snapshot`:
      - model: str (`HP Laser MFP 137fnw`, `HP Laser MFP 135w`, `HP Laser 107a`)
      - status: str
      - toner: dict (`{"black": {"level": int | None, "state": str | None}}`)
      - page_count: int
      - device_info: dict[str, str | None] (serial_number, firmware,
        hostname, mac_address, product_number)
      - usage: dict[str, int | None] (total_pages, copy_pages, scan_total,
        scan_flatbed, scan_adf)
      - capabilities: dict[str, bool] (is_mfp, has_adf)
      - jams: dict[str, int] (у SWS счётчиков замятий нет — пустой словарь)

    Возвращает `None`, если оба эндпоинта недоступны, ответ не разобран
    как JSON либо не содержит признаков принтера: такие адреса (IP-камеры,
    видеорегистраторы, сетевое оборудование) не сохраняются в базу.
    """
    address = str(ip or "").strip()
    if not address:
        return None

    home, counters = await asyncio.gather(
        _fetch_json(session, address, HOME_PATH),
        _fetch_json(session, address, COUNTERS_PATH),
    )
    # Счётчики приоритетнее: значения counters.json — источник истины по
    # пробегу, а home.json используется для идентификации устройства.
    pages = [page for page in (counters, home) if page is not None]
    if not pages:
        return None

    index: dict[str, list[str]] = {}
    for page in pages:
        for key, values in _index_fields(page).items():
            index.setdefault(key, []).extend(values)
    return _sws_snapshot(index)
