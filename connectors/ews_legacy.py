# connectors/ews_legacy.py
"""Легкий HTML-парсер старого веб-интерфейса (EWS) принтеров HP.

Старые модели (LaserJet Professional M1214nfh MFP, M1212, M1132, P1102,
M1536) не поддерживают LEDM/XML-эндпоинты `ProductConfigDyn.xml`, поэтому
данные (модель, статус, уровень тонера, счётчик отпечатков, серийный номер,
микропрограмма, имя хоста, MAC-адрес, счётчики замятий и журнал событий)
извлекаются регулярными выражениями из HTML-страниц EWS, включая
устаревшие `/SSI/*.htm`. Поддерживается английский и русский интерфейс.
"""

import asyncio
import html
import re
from collections.abc import Sequence
from typing import Any

import aiohttp

from config.settings import (
    EWS_TIMEOUT,
    NON_PRINTER_KEYWORDS,
    PRINTER_KEYWORDS,
)

# Содержимое тега <title> страницы (без учёта регистра).
_TITLE_RE: re.Pattern[str] = re.compile(
    r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL
)

# Завершающий IP-адрес в заголовке страницы, например
# "HP LaserJet Professional M1214nfh MFP 192.168.10.51".
_TRAILING_IP_RE: re.Pattern[str] = re.compile(
    r"(?:\s*\b\d{1,3}(?:\.\d{1,3}){3})\s*$"
)

# Служебные блоки страницы, содержимое которых не является данными.
_SKIP_BLOCK_RE: re.Pattern[str] = re.compile(
    r"<(script|style|head)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)

# Комментарии HTML.
_COMMENT_RE: re.Pattern[str] = re.compile(r"<!--.*?-->", re.DOTALL)

# Границы ячеек таблиц и блоков — превращаются в перевод строки.
_BLOCK_END_RE: re.Pattern[str] = re.compile(
    r"</?\s*(?:td|th|tr|div|p|li|br|h[1-6]|dt|dd)\b[^>]*>", re.IGNORECASE
)

# Любой оставшийся HTML-тег.
_TAG_RE: re.Pattern[str] = re.compile(r"<[^>]+>")

# Процентное значение (уровень тонера).
_PERCENT_RE: re.Pattern[str] = re.compile(r"(\d{1,3})\s*%")

# Первое целое число в строке с учётом разделителей тысяч.
_INT_RE: re.Pattern[str] = re.compile(r"\d{1,3}(?:[ \u00a0,.]\d{3})+|\d+")

# Признаки блока картриджа/тонера.
_TONER_CONTEXT_RE: re.Pattern[str] = re.compile(
    r"тонер|картридж|расходн|toner|cartridge|supply", re.IGNORECASE
)

# MAC-адрес в формате AA:BB:CC:DD:EE:FF или AA-BB-CC-DD-EE-FF.
_MAC_RE: re.Pattern[str] = re.compile(
    r"\b(?:[0-9A-F]{2}[:\-]){5}[0-9A-F]{2}\b", re.IGNORECASE
)

# Серийный номер: буквы, цифры и дефисы.
_SERIAL_VALUE_RE: re.Pattern[str] = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]{3,}")

# Строка таблицы HTML (журнал событий и страницы конфигурации).
_TABLE_ROW_RE: re.Pattern[str] = re.compile(
    r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL
)

# Код события в журнале старого EWS: «10.3300», «99.101F».
_EVENT_CODE_RE: re.Pattern[str] = re.compile(r"\d+\.\w+")

# Числовое значение счётчика страниц в строке журнала событий.
_EVENT_ROW_VALUE_RE: re.Pattern[str] = re.compile(
    r"\d{1,3}(?:[ \u00a0,.]\d{3})+|\d+"
)

# Сколько строк после заголовка/подписи просматривать в поисках значения.
_SECTION_WINDOW: int = 40

# Подписи счётчика отпечатков (английский и русский интерфейс).
_PAGE_COUNT_LABELS: tuple[str, ...] = (
    "Total Impressions",
    "Total Pages Printed",
    "Total Pages",
    "Всего отпечатков",
    "Отпечатано страниц",
    "Всего страниц",
)

# Заголовки раздела счётчиков страниц на странице конфигурации.
_PAGE_COUNTS_HEADINGS: tuple[str, ...] = (
    "Число страниц",
    "Количество страниц",
    "Page Counts",
)

# Подписи счётчика страниц внутри раздела «Число страниц» / «Page Counts».
_CARTRIDGE_PAGE_LABELS: tuple[str, ...] = (
    "Черный картридж",
    "Чёрный картридж",
    "Black Cartridge",
)

# Подписи серийного номера.
_SERIAL_LABELS: tuple[str, ...] = (
    "Серийный номер продукта",
    "Product Serial Number",
    "Serial Number",
    "Серийный номер",
)

# Подписи даты/версии микропрограммы.
_FIRMWARE_LABELS: tuple[str, ...] = (
    "Код даты микропрограммы",
    "Дата микропрограммы",
    "Firmware Datecode",
    "Firmware Date Code",
    "Firmware Revision",
)

# Подписи имени хоста.
_HOSTNAME_LABELS: tuple[str, ...] = (
    "Имя хоста",
    "Host Name",
    "Hostname",
)

# Подписи аппаратного (MAC) адреса.
_MAC_LABELS: tuple[str, ...] = (
    "Аппаратный адрес",
    "Физический адрес",
    "Hardware Address",
    "MAC Address",
)

# Подписи процента тонера на странице `supply_status.htm`.
_TONER_LEVEL_LABELS: tuple[str, ...] = (
    "Приблизительный уровень",
    "Оставшийся ресурс",
    "Уровень тонера",
    "Approximate Level",
    "Approximate",
)

# Подписи счётчиков замятий по зонам: ключ отчёта → варианты подписи.
_JAM_LABELS: dict[str, tuple[str, ...]] = {
    "В лотках подачи": ("Всего замятий на входе", "Total Input Jams"),
    "На выходе": ("Всего замятий на выходе", "Total Output Jams"),
    "В области картриджа": (
        "Всего замятий в обл.карт.",
        "Всего замятий в обл. карт.",
        "Total Cartridge Area Jams",
    ),
}

# Подписи строки состояния аппарата.
_STATUS_LABELS: tuple[str, ...] = (
    "Device Status",
    "Printer Status",
    "Состояние аппарата",
    "Состояние устройства",
    "Статус устройства",
    "Status",
    "Состояние",
    "Статус",
)

# Известные строки состояния — резервный вариант, когда подписи нет.
_STATUS_WORDS: tuple[str, ...] = (
    "Ready",
    "Printing",
    "Processing",
    "Sleep",
    "Idle",
    "Offline",
    "Error",
    "Готов",
    "Печать",
    "Обработка",
    "Спящий режим",
    "Не в сети",
    "Ошибка",
    "Замятие",
)

# Служебные заголовки страниц, не являющиеся названием модели.
_NON_MODEL_TITLES: frozenset[str] = frozenset(
    {
        "hp embedded web server",
        "embedded web server",
        "hp ews",
        "ews",
        "home",
        "главная",
        "встроенный веб-сервер hp",
    }
)


def _decode_page(raw: bytes, charset: str | None) -> str:
    """
    Декодировать HTML-страницу старого EWS.

    Приоритет: кодировка из заголовка ответа, затем UTF-8, затем cp1251
    (старые прошивки HP отдают русский интерфейс в windows-1251).
    """
    if charset:
        try:
            return raw.decode(charset, errors="ignore")
        except LookupError:
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="ignore")


async def _fetch_page(session: aiohttp.ClientSession, url: str) -> str | None:
    """
    Загрузить HTML-страницу старого EWS.

    Возвращает текст страницы либо `None`, если страница недоступна:
    не-200 статус (включая 404), таймаут или сетевая ошибка. Ошибка одной
    страницы не должна ломать сбор остальных данных.
    """
    try:
        async with session.get(url, ssl=False) as response:
            if response.status != 200:
                return None
            raw = await response.read()
            charset = response.charset
    except (TimeoutError, aiohttp.ClientError, OSError):
        return None

    return _decode_page(raw, charset)


def _text_lines(page: str) -> list[str]:
    """
    Преобразовать HTML-страницу в список строк плоского текста.

    Удаляются блоки `<script>`/`<style>`/`<head>`, комментарии и все теги.
    Границы ячеек таблиц и блоков заменяются переводами строк, чтобы
    подпись и значение оставались разделимыми; `&nbsp;` и прочие HTML-сущности
    раскрываются, повторные пробелы схлопываются, пустые строки отбрасываются.
    """
    text = _SKIP_BLOCK_RE.sub(" ", page)
    text = _COMMENT_RE.sub(" ", text)
    text = _BLOCK_END_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return [line.strip() for line in text.split("\n") if line.strip()]


def _clean_value(value: str) -> str:
    """Убрать ведущие разделители (двоеточие, тире) и лишние пробелы."""
    return value.strip().lstrip(":—-–—").strip()


def _longest_label(line: str, labels: Sequence[str]) -> str | None:
    """
    Вернуть самую длинную подпись из `labels`, входящую в строку `line`.

    Длинная подпись приоритетнее короткой, чтобы «Состояние устройства»
    не распознавалось как «Состояние» с хвостом «устройства».
    """
    best: str | None = None
    for label in labels:
        if label.lower() in line and (best is None or len(label) > len(best)):
            best = label
    return best


def _value_after_label(
    lines: Sequence[str], labels: Sequence[str]
) -> str | None:
    """
    Найти значение после подписи в строках страницы.

    Подпись может стоять в одной строке со значением (`Status: Ready`) или
    в отдельной ячейке таблицы — тогда берётся следующая непустая строка.
    Значение в той же строке приоритетнее. Регистр не важен, ведущие
    двоеточия и тире отбрасываются.
    """
    inline: str | None = None
    separate: str | None = None

    for index, line in enumerate(lines):
        lowered = line.lower()
        label = _longest_label(lowered, labels)
        if label is None:
            continue

        position = lowered.find(label.lower())
        tail = _clean_value(line[position + len(label):])
        if tail:
            if inline is None:
                inline = tail
            continue

        if separate is not None:
            continue
        for following in lines[index + 1:]:
            candidate = _clean_value(following)
            if candidate:
                separate = candidate
                break

    return inline if inline is not None else separate


def page_title(page: str | None) -> str | None:
    """
    Вернуть очищенный заголовок тега `<title>` страницы.

    Теги внутри заголовка удаляются, HTML-сущности раскрываются, пробелы и
    табуляции схлопываются, завершающий IP-адрес отбрасывается. Пустая
    страница или отсутствие тега дают `None`.
    """
    if not page:
        return None

    match = _TITLE_RE.search(page)
    if match is None:
        return None

    title = _TAG_RE.sub(" ", match.group(1))
    title = html.unescape(title).replace("\xa0", " ")
    title = re.sub(r"\s+", " ", title).strip()
    title = _TRAILING_IP_RE.sub("", title).strip()
    return title or None


def title_is_printer(title: str | None) -> bool:
    """
    Проверить, что заголовок страницы относится к принтеру.

    Заголовок принимается за название модели, только если он не содержит ни
    одного ключевого слова `NON_PRINTER_KEYWORDS` (IP-камеры, видеорегистраторы,
    сетевое оборудование) и содержит хотя бы одно слово из `PRINTER_KEYWORDS`
    (оба списка — из `config.settings`, регистр не важен). Списки
    централизованы, поэтому новые вендоры принтеров подключаются без правки
    парсера.
    """
    text = str(title or "").strip().casefold()
    if not text:
        return False
    if any(keyword in text for keyword in NON_PRINTER_KEYWORDS):
        return False
    return any(keyword in text for keyword in PRINTER_KEYWORDS)


def is_non_printer_page(page: str | None) -> bool:
    """
    Проверить, что страница отдала заголовок известного не-принтера.

    Используется фильтром сканирования: если на порту 80 ответила IP-камера
    или сетевое устройство, а телеметрии принтера нет, адрес считается
    оффлайн и не попадает в базу принтеров.
    """
    title = page_title(page)
    if title is None:
        return False
    lowered = title.casefold()
    return any(keyword in lowered for keyword in NON_PRINTER_KEYWORDS)


def _title_model(page: str | None) -> str | None:
    """
    Извлечь название модели принтера из тега `<title>` страницы.

    Служебные заголовки («HP Embedded Web Server») и заголовки, не
    прошедшие проверку `title_is_printer`, отбрасываются, поэтому камера,
    роутер или видеорегистратор никогда не сохраняются как модель принтера.
    """
    title = page_title(page)
    if title is None or title.lower() in _NON_MODEL_TITLES:
        return None
    if not title_is_printer(title):
        return None
    return title


def _status_text(lines: Sequence[str]) -> str | None:
    """
    Определить строку состояния аппарата.

    Сначала ищется значение после подписи (`Device Status`, `Состояние`
    и т.п.), затем — известные слова состояния (`Ready`, `Готов`, ...).
    Слишком длинные значения обрезаются по первому предложению.
    """
    value = _value_after_label(lines, _STATUS_LABELS)
    if value:
        return re.split(r"[.;|]", value, maxsplit=1)[0].strip()[:120] or None

    for line in lines:
        lowered = line.lower()
        for word in _STATUS_WORDS:
            if lowered == word.lower():
                return line

    for line in lines:
        lowered = line.lower()
        for word in _STATUS_WORDS:
            if word.lower() in lowered:
                return line[:120]

    return None


def _toner_level(lines: Sequence[str]) -> int | None:
    """
    Найти уровень тонера в процентах.

    Приоритет у процентов в блоке картриджа/тонера: подпись
    (`Черный картридж`, `Toner`, `Расходные материалы`, ...) должна стоять
    в пределах трёх строк выше или ниже значения. Проценты без такой
    подписи уровнем тонера не считаются — иначе за тонер принимались бы
    проценты заполнения лотка или масштабирования. Если подписанных
    процентов нет, значение берётся после подписи
    `Приблизительный уровень` / `Approximate Level` на странице
    `supply_status.htm`. Без подписей картриджа/тонера на странице уровень
    не определяется. Значения больше 100% игнорируются.
    """
    labelled = _value_after_label(lines, _TONER_LEVEL_LABELS)
    if not any(_TONER_CONTEXT_RE.search(line) for line in lines) and (
        labelled is None
    ):
        return None

    for index, line in enumerate(lines):
        # Подпись картриджа/тонера ищется в окне ±3 строк: значение может
        # стоять как под подписью (строка ниже), так и над ней.
        window = lines[max(0, index - 3): index + 4]
        if not any(_TONER_CONTEXT_RE.search(item) for item in window):
            continue
        for raw in _PERCENT_RE.findall(line):
            level = int(raw)
            if level > 100:
                continue
            return level

    if labelled is None:
        return None

    match = _PERCENT_RE.search(labelled)
    if match is not None:
        level = int(match.group(1))
        return level if level <= 100 else None

    # Знак «%» может стоять в соседней ячейке — тогда берётся само число.
    level = _parse_int(labelled)
    if level is None or level > 100:
        return None
    return level


def _parse_int(value: str | None) -> int | None:
    """
    Извлечь первое целое число из строки.

    Разделители тысяч (пробел, `&nbsp;`, запятая, точка) отбрасываются:
    «12 345», «12,345» и «12.345» дают `12345`.
    """
    if value is None:
        return None

    match = _INT_RE.search(value)
    if match is None:
        return None

    digits = re.sub(r"\D", "", match.group(0))
    return int(digits) if digits else None


def _int_after_label(
    lines: Sequence[str], labels: Sequence[str]
) -> int | None:
    """
    Найти первое целое значение после подписи из `labels`.

    Подпись может встречаться на странице несколько раз (в разных разделах),
    поэтому перебираются все вхождения, пока значение не разберётся как
    целое число. Значение в той же строке (`Total Impressions: 164184`)
    приоритетнее значения в следующей строке (ячейка таблицы).
    """
    for index, line in enumerate(lines):
        label = _longest_label(line.lower(), labels)
        if label is None:
            continue

        position = line.lower().find(label.lower())
        tail = _clean_value(line[position + len(label):])
        candidates: list[str] = [tail] if tail else []
        if not tail:
            for following in lines[index + 1:]:
                candidate = _clean_value(following)
                if candidate:
                    candidates.append(candidate)
                    break

        for candidate in candidates:
            value = _parse_int(candidate)
            if value is not None:
                return value
    return None


def _int_after_label_in_section(
    lines: Sequence[str],
    headings: Sequence[str],
    labels: Sequence[str],
) -> int | None:
    """
    Найти целое значение после подписи внутри раздела страницы конфигурации.

    Раздел начинается строкой заголовка (`Число страниц` / `Page Counts`),
    подпись (`Черный картридж` / `Black Cartridge`) ищется в следующих
    `_SECTION_WINDOW` строках. Значения с процентом (`75%`) и пустые ячейки
    игнорируются, чтобы уровень тонера не был принят за счётчик страниц.
    """
    for heading in headings:
        for index, line in enumerate(lines):
            if heading.lower() not in line.lower():
                continue

            stop = min(len(lines), index + 1 + _SECTION_WINDOW)
            for offset in range(index + 1, stop):
                candidate = lines[offset]
                label = _longest_label(candidate.lower(), labels)
                if label is None:
                    continue

                position = candidate.lower().find(label.lower())
                tail = _clean_value(candidate[position + len(label):])
                if not tail and offset + 1 < len(lines):
                    tail = _clean_value(lines[offset + 1])
                if not tail or "%" in tail:
                    continue

                value = _parse_int(tail)
                if value is not None:
                    return value
    return None


def _serial_from(lines: Sequence[str]) -> str | None:
    """Найти серийный номер после подписи `Serial Number`/`Серийный номер`."""
    value = _value_after_label(lines, _SERIAL_LABELS)
    if value is None:
        return None

    match = _SERIAL_VALUE_RE.search(value)
    return match.group(0) if match else None


def _firmware_from(lines: Sequence[str]) -> str | None:
    """
    Найти дату/версию микропрограммы после подписи.

    Поддерживаются `Код даты микропрограммы`, `Firmware Datecode` и
    `Firmware Revision`. Из значения берётся первый токен без времени:
    «V20130703 01.02» → «V20130703».
    """
    value = _value_after_label(lines, _FIRMWARE_LABELS)
    if value is None:
        return None

    token = re.split(r"\s+", value, maxsplit=1)[0]
    return token[:60] or None


def _hostname_from(lines: Sequence[str]) -> str | None:
    """
    Найти имя хоста после подписи `Имя хоста` / `Host Name` / `Hostname`.

    Из значения берётся первый токен с отброшенной завершающей точкой и
    суффиксом `.local`: «NPI8851FB.local.» → «NPI8851FB».
    """
    value = _value_after_label(lines, _HOSTNAME_LABELS)
    if value is None:
        return None

    token = re.split(r"\s+", value, maxsplit=1)[0].rstrip(".")
    if token.lower().endswith(".local"):
        token = token[: -len(".local")]
    return token or None


def _jams_from(lines: Sequence[str]) -> dict[str, int]:
    """
    Найти счётчики замятий по зонам на странице конфигурации.

    Для каждой зоны берётся первое целое значение после её подписи;
    отсутствующие зоны в результат не попадают, ключ `total` — сумма
    найденных зон. Пустой словарь означает, что счётчиков замятий на
    странице нет.
    """
    zones: dict[str, int] = {}
    for zone, labels in _JAM_LABELS.items():
        value = _int_after_label(lines, labels)
        if value is not None:
            zones[zone] = value

    if zones:
        zones["total"] = sum(zones.values())
    return zones


def _mac_from(lines: Sequence[str]) -> str | None:
    """
    Найти MAC-адрес на странице и привести к виду `AA:BB:CC:DD:EE:FF`.

    Сначала адрес ищется после подписи (`Аппаратный адрес`,
    `Hardware Address`, `MAC Address`), затем — в любой строке страницы.
    Адрес из одних нулей (шаблон-заглушка) игнорируется.
    """
    candidates: list[str] = []
    labelled = _value_after_label(lines, _MAC_LABELS)
    if labelled:
        candidates.append(labelled)
    candidates.extend(lines)

    for line in candidates:
        match = _MAC_RE.search(line)
        if match is None:
            continue
        value = match.group(0).replace("-", ":").upper()
        if value == "00:00:00:00:00:00":
            continue
        return value
    return None


async def get_legacy_hp_data(
    session: aiohttp.ClientSession, ip: str
) -> dict[str, Any]:
    """
    Собрать данные со страниц старого веб-интерфейса (EWS) принтеров HP.

    Параллельно запрашиваются страницы двух поколений интерфейса
    (старые модели M1214nfh, M1212, M1132, P1102, M1536):
      - `http://{ip}/` и `http://{ip}/SSI/index.htm` — модель из тега
        `<title>` и статус аппарата;
      - `http://{ip}/SSI/supply_status.htm` и
        `http://{ip}/info_deviceStatus.html` — уровень тонера в процентах
        (`0..100`) рядом с `Черный картридж` / `Black Cartridge` /
        `Приблизительный уровень` / `Approximate`;
      - `http://{ip}/SSI/info_configuration.htm` и
        `http://{ip}/info_configuration.html` — серийный номер,
        микропрограмма, имя хоста, MAC-адрес, счётчик страниц и счётчики
        замятий по зонам.

    Недоступные страницы (404, таймаут, сетевая ошибка) игнорируются —
    по ним просто не находится данных. Значения извлекаются после подписей
    на плоском тексте страницы (HTML-теги и `&nbsp;` удалены),
    поддерживается английский и русский интерфейс.

    Возвращает словарь только с найденными полями:
      - model: str
      - status: str
      - toner_level: int (проценты, 0–100)
      - page_count: int
      - serial_number: str
      - firmware: str
      - hostname: str
      - mac_address: str (AA:BB:CC:DD:EE:FF)
      - jams: dict[str, int] (зоны замятий и ключ `total`)
      - non_printer: bool (`True`, если заголовок главной страницы принадлежит
        IP-камере, видеорегистратору или сетевому оборудованию)
    """
    (
        root_page,
        index_page,
        supply_page,
        status_page,
        ssi_config_page,
        config_page,
    ) = await asyncio.gather(
        _fetch_page(session, f"http://{ip}/"),
        _fetch_page(session, f"http://{ip}/SSI/index.htm"),
        _fetch_page(session, f"http://{ip}/SSI/supply_status.htm"),
        _fetch_page(session, f"http://{ip}/info_deviceStatus.html"),
        _fetch_page(session, f"http://{ip}/SSI/info_configuration.htm"),
        _fetch_page(session, f"http://{ip}/info_configuration.html"),
    )

    root_lines = _text_lines(root_page) if root_page else []
    index_lines = _text_lines(index_page) if index_page else []
    supply_lines = _text_lines(supply_page) if supply_page else []
    status_lines = _text_lines(status_page) if status_page else []

    config_lines: list[str] = []
    for page in (ssi_config_page, config_page):
        if page:
            config_lines.extend(_text_lines(page))

    data: dict[str, Any] = {}

    model = (
        _title_model(root_page)
        or _title_model(index_page)
        or _title_model(status_page)
        or _title_model(ssi_config_page)
        or _title_model(config_page)
    )
    if model:
        data["model"] = model

    status = (
        _status_text(index_lines)
        or _status_text(status_lines)
        or _status_text(root_lines)
    )
    if status:
        data["status"] = status

    toner_level = _toner_level(supply_lines)
    if toner_level is None:
        toner_level = _toner_level(status_lines)
    if toner_level is None:
        toner_level = _toner_level(index_lines)
    if toner_level is None:
        toner_level = _toner_level(root_lines)
    if toner_level is not None:
        data["toner_level"] = toner_level

    page_count = _int_after_label_in_section(
        config_lines, _PAGE_COUNTS_HEADINGS, _CARTRIDGE_PAGE_LABELS
    )
    if page_count is None:
        page_count = _int_after_label(config_lines, _PAGE_COUNT_LABELS)
    if page_count is None:
        page_count = _int_after_label(status_lines, _PAGE_COUNT_LABELS)
    if page_count is not None:
        data["page_count"] = page_count

    serial_number = (
        _serial_from(config_lines)
        or _serial_from(status_lines)
        or _serial_from(index_lines)
        or _serial_from(root_lines)
    )
    if serial_number:
        data["serial_number"] = serial_number

    firmware = _firmware_from(config_lines)
    if firmware:
        data["firmware"] = firmware

    hostname = _hostname_from(config_lines)
    if hostname:
        data["hostname"] = hostname

    mac_address = (
        _mac_from(config_lines)
        or _mac_from(status_lines)
        or _mac_from(index_lines)
        or _mac_from(root_lines)
    )
    if mac_address:
        data["mac_address"] = mac_address

    jams = _jams_from(config_lines)
    if jams:
        data["jams"] = jams

    # Заголовок страницы принадлежит камере, регистратору или сетевому
    # оборудованию — сигнал вызывающему коду не сохранять адрес как принтер.
    if is_non_printer_page(root_page) or is_non_printer_page(index_page):
        data["non_printer"] = True

    return data


def _event_from_cells(cells: Sequence[str]) -> dict[str, Any] | None:
    """
    Собрать событие журнала из ячеек одной строки таблицы.

    Код события (`10.3300`, `99.101F`) ищется по шаблону `\\d+\\.\\w+`,
    счётчик страниц — первое числовое значение в ячейках после кода. Если
    код не найден (строка заголовка или служебная разметка), возвращается
    `None`; при отсутствии счётчика страниц он равен нулю.
    """
    code: str | None = None
    code_position = -1
    for position, cell in enumerate(cells):
        if _EVENT_CODE_RE.fullmatch(cell):
            code = cell
            code_position = position
            break

    if code is None:
        return None

    page_count = 0
    for cell in cells[code_position + 1:]:
        if _EVENT_ROW_VALUE_RE.fullmatch(cell):
            page_count = _parse_int(cell) or 0
            break

    return {"code": code, "page_count": page_count, "timestamp": None}


def _parse_event_log(page: str) -> list[dict[str, Any]]:
    """
    Разобрать журнал событий старого EWS (`/SSI/info_eventlog.htm`).

    Страница содержит таблицу `Index | Event Code | Page Count`, например
    `10 | 10.3300 | 164184`. Сначала разбираются строки `<tr>` таблицы;
    если таблица не распознана (данные выведены блоками `<div>`),
    используется плоский текст страницы.

    Возвращает события в порядке появления на странице:
      [{"code": "10.3300", "page_count": 164184, "timestamp": None}, ...]
    """
    events: list[dict[str, Any]] = []

    for row_html in _TABLE_ROW_RE.findall(page):
        event = _event_from_cells(_text_lines(row_html))
        if event is not None:
            events.append(event)
    if events:
        return events

    lines = _text_lines(page)
    for index, line in enumerate(lines):
        if _EVENT_CODE_RE.fullmatch(line) is None:
            continue
        event = _event_from_cells([line, *lines[index + 1:index + 3]])
        if event is not None:
            events.append(event)
    return events


async def get_legacy_event_log(ip: str) -> list[dict[str, Any]]:
    """
    Получить журнал событий со страницы старого EWS `/SSI/info_eventlog.htm`.

    Используется для моделей без LEDM-эндпоинта `ProductLogsDyn.xml`
    (LaserJet Professional M1214nfh, M1212, M1132, M1536): таблица
    `Index | Event Code | Page Count` разбирается на события
    `{"code", "page_count", "timestamp"}`. Запрос ограничен `EWS_TIMEOUT`.

    Если страница недоступна, ответила не-200 статусом или таблица не
    распознана — возвращает пустой список [].

    Сессия создаётся с `aiohttp.TCPConnector(ssl=False)`: часть прошивок
    отвечает только по HTTPS с самоподписанным сертификатом, и проверка
    сертификата не должна блокировать чтение журнала.
    """
    url = f"http://{ip}/SSI/info_eventlog.htm"
    timeout = aiohttp.ClientTimeout(total=EWS_TIMEOUT)

    async with aiohttp.ClientSession(
        timeout=timeout, connector=aiohttp.TCPConnector(ssl=False)
    ) as session:
        page = await _fetch_page(session, url)

    if not page:
        return []

    return _parse_event_log(page)
