# storage/manuals_db.py
"""Локальный индекс PDF-сервис-мануалов PrintDoctor на базе SQLite FTS5.

Модуль реализует Этап 3.0 без локальных нейросетей и GPU: все `.pdf` из
папки `WORK_DIR / "manuals"` (рядом с `PrintDoctor.exe`, а при защищённой от
записи папке программы — в профиле пользователя) читаются постранично лёгкой
библиотекой `pypdf` и складываются в виртуальную таблицу FTS5 `manual_pages`
(`file_name`, `detected_models`, `page_num`, `content`), поэтому поиск по
инженерным мануалам работает мгновенно и полностью офлайн.

При индексации анализируются первые `_MODEL_SCAN_PAGES` (5) страниц
каждого PDF: титул и оглавление содержат обозначение аппарата, поэтому
токены моделей (`M521`, `M1536`, `137fnw`, `M1214`) становятся тегами
файла (`detected_models`) и приоритезируют поиск мануала для конкретной
модели (`search_manuals` с `model_hint`). Теги берутся и из имени файла
(`hp_laserjet_pro_mfp_m521_sm.pdf` → `M521`): инженер называет мануал по
аппарату, даже если титул PDF распознан без кода модели. Служебные токены
(`1200dpi`, `600mm`, `2GB`) отбрасываются, одиночные упоминания в тексте —
тоже.

Разметка работает не только для HP: распознаются коды Kyocera (`M2040`,
`M2540`, `P2235`, `FS1040`, `FS1120`, `TASKALFA`), Brother (`HL`, `DCP`,
`MFC`, `L2350DW`), Canon (`LBP`, `MF`, `MF4410`), Pantum (`M6500`,
`P2500`) и Xerox (`B205`, `B215`, `3020`, `3260`). Семейные обозначения
без цифр (`HL`, `MFC`, `LBP`, `FS`, `TASKALFA`) и числовые серии Xerox
принимаются только при наличии названия вендора в том же тексте, поэтому
«MF» или «1200» из чужого мануала тегом модели не становятся.

Поиск по умолчанию строгий (`search_manuals(strict_model=True)`): если в
индексе есть мануал самой модели аппарата, в выдаче остаются только его
страницы, поэтому мануал чужого принтера (например, CP4025) не засоряет
результаты для `M521dn`. Расширить поиск на все PDF можно флажком
«Искать по всем мануалам» в карточке принтера.

Код ошибки с точкой (`50.4000`, `30.0023`) ищется «умным каскадом»: если
точное совпадение не найдено, `search_manuals` сокращает подгруппу
(`50.4`, `50.40`, `30.00`), а затем ищет группу кода вместе с английским
диагностическим словом (`"50" AND "fuser"`, `"30" AND "scanner"`), потому
что в мануалах HP код часто записан без полной подгруппы.

Индекс хранится в `WORK_DIR / "data" / "manuals.db"`. Для локального файла
журнал SQLite работает в режиме `WAL`, а на сетевом ресурсе (UNC-путь или
подключённый диск SMB) переключается в `DELETE`, а таймаут блокировки
повышается: папку `manuals/` можно держать на общем диске и индексировать
с нескольких рабочих мест. Повторное индексирование пропускает файлы, у
которых не изменились размер и время правки, поэтому `manuals/` с
десятками мануалов обрабатывается за секунды.

Функция `build_ai_diagnostic_prompt` собирает готовый к копированию
русский инженерный промпт для внешних LLM (ChatGPT, DeepSeek, Gemini):
точная модель, общий пробег (счётчик с завода), код и частота ошибки,
краткие выдержки из локального индекса и требования выдать пошаговый план
проверки датчиков с парт-номерами запчастей для 220 V.

Все операции потокобезопасны: доступ к индексу сериализуется модульной
блокировкой, каждый вызов открывает короткоживущее соединение. `print()`
и `input()` не используются.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from config.settings import MANUALS_DB_PATH, MANUALS_DIR

# Количество первых страниц PDF, по которым определяются модели аппаратов.
_MODEL_SCAN_PAGES: int = 5

# Минимальное количество страниц с упоминанием токена, чтобы он стал тегом
# модели: одиночные совпадения обычно относятся к расходникам и бумаге.
_MIN_MODEL_HITS: int = 2

# Максимум тегов моделей на один PDF.
_MAX_MODEL_TAGS: int = 20

# Максимум слов запроса в выражении FTS5 MATCH.
_MAX_QUERY_TOKENS: int = 12

# Сколько строк FTS5 вычитывать перед сортировкой по приоритету модели.
_MAX_SEARCH_FETCH: int = 200

# Длина сниппета: количество токенов FTS5 и предел в символах.
_SNIPPET_TOKENS: int = 18
_SNIPPET_MAX_CHARS: int = 400

# Запрос поиска страниц мануалов: сниппет собирает FTS5, релевантность — bm25.
_SEARCH_SQL: str = (
    "SELECT file_name, page_num, detected_models, "
    f"snippet(manual_pages, 3, '[', ']', ' … ', {_SNIPPET_TOKENS}) "
    "AS snippet, bm25(manual_pages) AS rank "
    "FROM manual_pages WHERE manual_pages MATCH ? "
    "ORDER BY rank LIMIT ?"
)

# Код ошибки HP с точкой (`13.0000`, `30.0023`, `50.4`): группа и подгруппа.
_HP_ERROR_CODE_RE: re.Pattern[str] = re.compile(r"^(\d{2})\.(\d{1,6})$")

# Английские диагностические ключевые слова групп кодов HP: последний шаг
# каскада, когда точный код в мануалах не встречается.
_ERROR_GROUP_KEYWORDS: dict[str, str] = {
    "13": "jam",
    "30": "scanner",
    "41": "paper",
    "49": "error",
    "50": "fuser",
    "51": "laser",
    "52": "laser",
}

# Минимальная длина общего префикса токенов модели (`M521` ↔ `M521DN`).
_MIN_TOKEN_PREFIX: int = 3

# Сколько выдержек из мануалов включать в промпт для внешней LLM.
_MAX_PROMPT_SNIPPETS: int = 5

# Прочерк для отсутствующих значений в промпте.
_NO_VALUE: str = "—"

# Вступление и требования промпта для внешней LLM (ChatGPT, DeepSeek,
# Gemini): используются функцией `build_ai_diagnostic_prompt`.
_PROMPT_INTRO: str = (
    "Ты — сервисный инженер по ремонту офисной печатной техники "
    "(лазерные принтеры и МФУ). Ниже — данные конкретного аппарата из "
    "системы мониторинга PrintDoctor и выдержки из локальной базы "
    "сервис-мануалов."
)

_PROMPT_TASKS: tuple[str, ...] = (
    (
        "1. Дай пошаговый план диагностики: какие датчики, узлы и разъёмы "
        "проверять по порядку и что именно измерять (мультиметр, тестовые "
        "отпечатки, коды самодиагностики)."
    ),
    (
        "2. Для каждого шага укажи признак исправности и вероятную причину "
        "отказа, если признак не выполняется."
    ),
    (
        "3. Назови точные парт-номера (P/N) запчастей для версии аппарата "
        "220 V / 50 Hz и отметь узлы, которые меняются только в сборе."
    ),
    (
        "4. Учти «Общий пробег (счётчик с завода)» при оценке износа "
        "роликов, печки и узлов сканера: если счётчик близок к "
        "заявленному ресурсу узла, предложи замену вместо регулировки."
    ),
    (
        "5. Отдельно перечисли действия, которые могут повредить аппарат, "
        "и меры безопасности при разборке."
    ),
    (
        "6. Не выдумывай P/N: если номер не подтверждён каталогом, помечай "
        "его как «требует проверки по сервис-каталогу»."
    ),
    (
        "7. Если данных о коде ошибки недостаточно, задай не более трёх "
        "уточняющих вопросов."
    ),
)

# Таймауты ожидания блокировки SQLite: локальный файл и сетевой ресурс.
_BUSY_TIMEOUT_SECONDS: float = 5.0
_NETWORK_BUSY_TIMEOUT_SECONDS: float = 15.0

# Признак сетевого диска Windows (`DRIVE_REMOTE`).
_DRIVE_TYPE_REMOTE: int = 4

# Расширение файлов мануалов, которые попадают в индекс.
_PDF_SUFFIXES: frozenset[str] = frozenset({".pdf"})

# Журнал модуля: нечитаемый PDF фиксируется здесь и не прерывает
# индексирование остальных мануалов.
_LOGGER: logging.Logger = logging.getLogger(__name__)

# Блокировка: SQLite не разделяет соединения между потоками, поэтому
# чтение и запись индекса сериализуются внутри модуля.
_LOCK: threading.RLock = threading.RLock()

# Коды моделей с буквенным префиксом: M521, M1536dnf, P1102w, M428fdw.
_MODEL_CODE_RE: re.Pattern[str] = re.compile(
    r"\b[A-Z]{1,3}\d{2,4}[A-Za-z]{0,4}\b", re.IGNORECASE
)

# Числовые серии бюджетных моделей: 137fnw, 135w, 4003dn, 1502nw.
_SERIES_CODE_RE: re.Pattern[str] = re.compile(r"\b\d{3,4}[A-Za-z]{1,4}\b")

# Разбор токена на буквенный префикс, цифры и буквенный суффикс.
_MODEL_TOKEN_PARTS_RE: re.Pattern[str] = re.compile(r"([A-Za-z]*)(\d+)([A-Za-z]*)")

# Семейные обозначения линеек без цифр: Brother HL/DCP/MFC, Canon LBP/MF,
# Kyocera FS/ECOSYS/TASKALFA. Тег принимается, только если в том же тексте
# есть название вендора линейки, поэтому «MF» или «FS» из документации
# другого производителя тегом модели не становятся.
_FAMILY_TAG_VENDORS: dict[str, tuple[str, ...]] = {
    "HL": ("brother",),
    "DCP": ("brother",),
    "MFC": ("brother",),
    "LBP": ("canon", "i-sensys"),
    "MF": ("canon", "i-sensys"),
    "FS": ("kyocera",),
    "ECOSYS": ("kyocera",),
    "TASKALFA": ("kyocera",),
}

# Регулярное выражение семейных тегов: длинные обозначения проверяются
# первыми, чтобы «MFC» не распознавалось как «MF». Lookaround вместо `\b`,
# потому что в именах файлов тег стоит рядом с «_» (`brother_mfc_...`).
_FAMILY_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    + "|".join(sorted(_FAMILY_TAG_VENDORS, key=len, reverse=True))
    + r")(?![0-9A-Za-z])",
    re.IGNORECASE,
)

# Семейный код модели: префикс линейки и цифры через дефис или слитно —
# `FS-1040`, `MFC-L2750DW`, `LBP2900`. Пробел разделителем не считается:
# иначе «FS 1200 листов» из характеристик становилось бы тегом модели.
# Границы заданы lookaround-проверками, потому что `\b` в именах файлов
# (`kyocera_fs-1040_sm`) не срабатывает: «_» тоже символ слова.
_FAMILY_MODEL_RE: re.Pattern[str] = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(HL|DCP|MFC|LBP|MF|FS|ECOSYS|TASKALFA)"
    r"[-_]?(\d{2,4}[A-Za-z]{0,4})"
    r"(?![0-9A-Za-z])",
    re.IGNORECASE,
)

# Вендоры, у которых модель может обозначаться только цифрами (Xerox
# 3020, 3260). Числовые серии других производителей неоднозначны, поэтому
# принимаются только при наличии этого названия в тексте.
_NUMERIC_MODEL_VENDORS: tuple[str, ...] = ("xerox",)

# Числовой код модели: ровно четыре цифры (3020, 3260, 3610). Lookaround
# вместо `\b`: в именах файлов цифры стоят рядом с «_» (`xerox_3020_sm`).
_NUMERIC_MODEL_RE: re.Pattern[str] = re.compile(
    r"(?<![0-9A-Za-z])\d{4}(?![0-9A-Za-z])"
)

# Диапазон годов: «2024» в колофоне мануала — не модель аппарата.
_NUMERIC_YEAR_RANGE: tuple[int, int] = (1900, 2099)

# Слова пользовательского запроса: всё, кроме букв и цифр, — разделитель.
_QUERY_SPLIT_RE: re.Pattern[str] = re.compile(r"[\W_]+", re.UNICODE)

# Служебные слова FTS5, которые не должны попадать в выражение MATCH:
# они подставляются как обычные фразы и ломают семантику запроса.
_FTS_OPERATOR_WORDS: frozenset[str] = frozenset(
    {"and", "or", "not", "near"}
)

# Служебные буквенные суффиксы числовых токенов (единицы измерения,
# разрешение печати, объёмы памяти): «1200dpi» и «600mm» — не модели.
_NON_MODEL_SUFFIXES: frozenset[str] = frozenset(
    {
        "dpi",
        "ppm",
        "cpm",
        "gb",
        "mb",
        "kb",
        "tb",
        "hz",
        "mhz",
        "ghz",
        "mm",
        "cm",
        "km",
        "kg",
        "kv",
        "mv",
        "va",
        "w",
        "btu",
        "rpm",
        "ms",
        "sec",
        "min",
        "hr",
    }
)


# SQL создания таблиц индекса (выполняется при каждом открытии базы).
_SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS manual_pages USING fts5(
        file_name,
        detected_models,
        page_num UNINDEXED,
        content,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manual_files (
        file_name TEXT PRIMARY KEY,
        pages INTEGER NOT NULL DEFAULT 0,
        indexed_pages INTEGER NOT NULL DEFAULT 0,
        detected_models TEXT NOT NULL DEFAULT '',
        size_bytes INTEGER NOT NULL DEFAULT 0,
        modified_at REAL NOT NULL DEFAULT 0,
        indexed_at TEXT NOT NULL
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_manual_files_models "
        "ON manual_files(detected_models)"
    ),
)


def resolve_manuals_dir(manuals_dir: Path | str | None = None) -> Path:
    """Вернуть путь к папке PDF-мануалов.

    Без явного аргумента возвращается `MANUALS_DIR` из `config.settings`
    (`WORK_DIR / "manuals"`, то есть каталог рядом с `PrintDoctor.exe` или
    профиль пользователя при защищённой от записи папке программы).
    Явный путь имеет приоритет: им пользуются тесты и повторное
    индексирование переносимой папки.
    """
    if manuals_dir is None:
        return MANUALS_DIR
    return Path(manuals_dir)


def resolve_db_path(db_path: Path | str | None = None) -> Path:
    """Вернуть путь к файлу индекса мануалов.

    Без явного аргумента возвращается `MANUALS_DB_PATH` из
    `config.settings` (`WORK_DIR / "data" / "manuals.db"`).
    """
    if db_path is None:
        return MANUALS_DB_PATH
    return Path(db_path)


def _drive_is_remote(drive: str) -> bool:
    """Проверить, что диск подключён как сетевой ресурс Windows.

    Используется `GetDriveTypeW`: значение `DRIVE_REMOTE` (4) означает
    подключённый сетевой диск (`Z:` → `\\\\server\\share`). На платформах
    без Win32 API и при любой ошибке вызова возвращается `False`.
    """
    if not hasattr(ctypes, "windll"):
        return False
    try:
        root = drive if drive.endswith("\\") else f"{drive}\\"
        return int(ctypes.windll.kernel32.GetDriveTypeW(root)) == (
            _DRIVE_TYPE_REMOTE
        )
    except (AttributeError, OSError, ValueError):
        return False


def _is_network_path(db_path: Path) -> bool:
    """Определить, лежит ли файл индекса на сетевом ресурсе (SMB/UNC).

    Сетевым считается путь, начинающийся с `\\\\` или `//`, путь, который
    после `resolve` превращается в UNC-адрес, а также файл на
    подключённом сетевом диске Windows (`DRIVE_REMOTE`).
    """
    text = str(db_path)
    if text.startswith(("\\\\", "//")):
        return True
    try:
        resolved = str(Path(db_path).resolve())
    except (OSError, RuntimeError):
        resolved = text
    if resolved.startswith(("\\\\", "//")):
        return True
    drive, _rest = os.path.splitdrive(resolved or text)
    if not drive:
        return False
    return _drive_is_remote(drive)


def _connect(db_path: Path) -> sqlite3.Connection:
    """Открыть соединение с индексом, создав каталог `data/` при необходимости.

    Для локального файла журнал SQLite работает в режиме `WAL`, а на
    сетевой папке (SMB/UNC) переключается в `DELETE`: WAL на общем диске
    приводит к блокировкам и «битым» файлам `-wal`/`-shm`. Таймаут
    ожидания блокировки на сетевом ресурсе повышен до
    `_NETWORK_BUSY_TIMEOUT_SECONDS`, поэтому индексирование с двух рабочих
    мест не падает с ошибкой «database is locked».
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    network = _is_network_path(path)
    timeout = (
        _NETWORK_BUSY_TIMEOUT_SECONDS if network else _BUSY_TIMEOUT_SECONDS
    )
    connection = sqlite3.connect(path, timeout=timeout)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    connection.execute(
        "PRAGMA journal_mode = " + ("DELETE" if network else "WAL")
    )
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    """Создать виртуальную таблицу FTS5 и служебную таблицу файлов."""
    for statement in _SCHEMA_SQL:
        connection.execute(statement)


@contextmanager
def _session(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть соединение с готовой схемой и управлять транзакцией.

    Изменения фиксируются при успешном завершении блока, при любой ошибке
    выполняется откат. Откат и закрытие обёрнуты в `try/except
    sqlite3.Error`: на сетевом файле соединение может быть уже разорвано,
    и ошибка очистки не должна подменять исходное исключение операции.
    """
    connection = _connect(db_path)
    try:
        _ensure_schema(connection)
        yield connection
        connection.commit()
    except Exception:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _is_plausible_model_token(token: str) -> bool:
    """Проверить, что токен похож на обозначение модели принтера.

    Отбрасываются служебные токены мануалов — единицы измерения и
    разрешение печати (`1200dpi`, `600mm`, `2gb`), а также значения без
    цифр. Обозначение модели содержит 2–4 цифры и не более трёх букв в
    префиксе (`M521`, `M1536dnf`, `137fnw`, `P1102w`).
    """
    match = _MODEL_TOKEN_PARTS_RE.fullmatch(token)
    if match is None:
        return False
    prefix, digits, suffix = match.groups()
    if not 2 <= len(digits) <= 4:
        return False
    if len(prefix) > 3:
        return False
    return suffix.lower() not in _NON_MODEL_SUFFIXES


def _is_numeric_model_token(token: str) -> bool:
    """Проверить, что четырёхзначное число похоже на код модели (Xerox).

    Отбрасываются года (1900–2099) и круглые значения (1200, 2400, 3000):
    они встречаются в характеристиках печати и объёме лотка чаще, чем в
    обозначении аппарата. Оставшиеся числа (`3020`, `3260`, `3610`) —
    теги числовых серий Xerox.
    """
    text = str(token).strip()
    if len(text) != 4 or not text.isdigit():
        return False
    value = int(text)
    if _NUMERIC_YEAR_RANGE[0] <= value <= _NUMERIC_YEAR_RANGE[1]:
        return False
    return value % 100 != 0


def _family_tokens(text: str) -> set[str]:
    """Извлечь семейные теги линеек: `HL`, `DCP`, `MFC`, `LBP`, `MF`, `FS`.

    Тег принимается, только если в том же тексте есть название вендора
    линейки (`Brother`, `Canon`, `Kyocera`): так «HL» из мануала Brother
    становится тегом, а случайное «MF» в документации другого
    производителя — нет.
    """
    lowered = str(text or "").casefold()
    tokens: set[str] = set()
    for token in _FAMILY_TOKEN_RE.findall(lowered):
        upper = token.upper()
        vendors = _FAMILY_TAG_VENDORS.get(upper, ())
        if any(vendor in lowered for vendor in vendors):
            tokens.add(upper)
    return tokens


def _family_model_tokens(text: str) -> set[str]:
    """Собрать теги семейных кодов моделей (`FS-1040` → `FS1040`).

    Часть производителей пишет код через дефис (`FS-1040`,
    `MFC-L2750DW`), часть слитно (`FS1040`). Пробел разделителем не
    считается, иначе «FS 1200 листов» из характеристик превращалось бы в
    тег модели.
    """
    return {
        f"{family}{digits}".upper()
        for family, digits in _FAMILY_MODEL_RE.findall(str(text or ""))
    }


def _numeric_model_tokens(text: str) -> set[str]:
    """Извлечь числовые коды моделей Xerox (`3020`, `3260`) из текста.

    Чисто числовые обозначения неоднозначны (разрешение печати, объём
    лотка, год), поэтому такие теги принимаются только в мануалах Xerox.
    """
    lowered = str(text or "").casefold()
    if not any(vendor in lowered for vendor in _NUMERIC_MODEL_VENDORS):
        return set()
    return {
        token
        for token in _NUMERIC_MODEL_RE.findall(str(text or ""))
        if _is_numeric_model_token(token)
    }


def _is_model_tag(token: str) -> bool:
    """Проверить, что токен — тег модели любого поддерживаемого вендора.

    Поддерживаются коды с буквенным префиксом (`M2040`, `FS1040`, `B205`),
    семейные обозначения (`HL`, `MFC`, `LBP`, `TASKALFA`), семейные коды
    через дефис (`FS1040`, `MFCL2750DW`) и числовые серии Xerox (`3020`).
    """
    upper = str(token).strip().upper()
    if not upper:
        return False
    if upper in _FAMILY_TAG_VENDORS:
        return True
    if _FAMILY_MODEL_RE.fullmatch(upper) is not None:
        return True
    if _is_plausible_model_token(upper):
        return True
    return _is_numeric_model_token(upper)


def extract_model_tokens(pages: Sequence[str]) -> list[str]:
    """Извлечь теги моделей принтеров из текста первых страниц PDF.

    Токены ищутся шаблонами кодов с буквенным префиксом (`M521`,
    `M1536dnf`, `M2040`, `FS1040`, `B205`), числовых серий (`137fnw`,
    `4003dn`), семейных обозначений (`HL`, `DCP`, `MFC`, `LBP`, `MF`,
    `FS`, `TASKALFA`) и числовых серий Xerox (`3020`, `3260`). Тегом
    становится только токен, встретившийся минимум на `_MIN_MODEL_HITS`
    страницах: одиночные упоминания обычно относятся к расходным
    материалам и форматам бумаги. Возвращается не более
    `_MAX_MODEL_TAGS` тегов в порядке убывания частоты, в верхнем
    регистре.
    """
    counts: Counter[str] = Counter()
    for text in pages:
        page_tokens: set[str] = {
            token.upper() for token in _MODEL_CODE_RE.findall(text)
        }
        page_tokens.update(
            token.upper() for token in _SERIES_CODE_RE.findall(text)
        )
        page_tokens.update(_family_tokens(text))
        page_tokens.update(_family_model_tokens(text))
        page_tokens.update(_numeric_model_tokens(text))
        for token in page_tokens:
            if _is_model_tag(token):
                counts[token] += 1

    ranked = [
        token
        for token, hits in counts.most_common()
        if hits >= _MIN_MODEL_HITS
    ]
    return ranked[:_MAX_MODEL_TAGS]


def _normalize_page_text(text: str) -> str:
    """Свернуть пробелы страницы в одну строку для индекса и сниппетов."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _filename_model_tokens(pdf_path: Path) -> list[str]:
    """Извлечь теги моделей из имени PDF-файла.

    Имя разбирается как текст: разделители `_`, `-`, точки и пробелы
    заменяются пробелами, поэтому `hp_laserjet_pro_mfp_m521_sm.pdf` даёт
    тег `M521`, `kyocera_fs-1040_sm.pdf` — `FS1040`, а
    `brother_mfc_l2750dw_sm.pdf` — `MFC` и `L2750DW`. Распознаются коды
    HP, Kyocera, Brother, Canon, Pantum, Xerox и Ricoh. Теги файла
    приоритетнее тегов текста: инженер называет мануал по модели
    аппарата, даже если титул PDF распознан без кода. Возвращается не
    более `_MAX_MODEL_TAGS` тегов в верхнем регистре.
    """
    stem = re.sub(r"[\W_]+", " ", pdf_path.stem, flags=re.UNICODE)
    tokens: list[str] = []
    for token in (
        *_MODEL_CODE_RE.findall(stem),
        *_SERIES_CODE_RE.findall(stem),
        *sorted(_family_tokens(pdf_path.stem)),
        *sorted(_family_model_tokens(pdf_path.stem)),
        *sorted(_numeric_model_tokens(pdf_path.stem)),
    ):
        upper = token.upper()
        if _is_model_tag(upper) and upper not in tokens:
            tokens.append(upper)
    return tokens[:_MAX_MODEL_TAGS]


def _merge_model_tokens(
    primary: Sequence[str], secondary: Sequence[str]
) -> list[str]:
    """Объединить теги моделей файла и текста без повторов.

    Теги `primary` (имя файла) идут первыми, затем добавляются теги
    `secondary` (первые страницы PDF): при совпадении приоритет остаётся
    за тегом файла. Результат ограничен `_MAX_MODEL_TAGS` тегами.
    """
    merged: list[str] = []
    for token in (*primary, *secondary):
        key = token.strip().upper()
        if not key or key in merged:
            continue
        merged.append(key)
    return merged[:_MAX_MODEL_TAGS]


def _read_pdf_pages(pdf_path: Path) -> tuple[list[tuple[int, str]], list[str]]:
    """Прочитать PDF постранично и извлечь теги моделей.

    Возвращает пары `(номер_страницы, текст)` только для страниц с
    извлечённым текстом (сканы без OCR пропускаются) и список тегов
    моделей: сначала теги имени файла (`hp_laserjet_pro_mfp_m521_sm.pdf` →
    `M521`), затем теги первых `_MODEL_SCAN_PAGES` страниц.

    Ошибки чтения (`PdfReadError`, `OSError`, `ValueError`, `KeyError`,
    `TypeError`, `NotImplementedError`) пробрасываются вызывающему коду:
    индексирование помечает такой файл неудачным и продолжает работу с
    остальными мануалами.
    """
    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        reader.decrypt("")

    pages: list[tuple[int, str]] = []
    sample_texts: list[str] = []
    for page_num, page in enumerate(reader.pages, start=1):
        try:
            raw_text = page.extract_text() or ""
        except (PdfReadError, KeyError, ValueError, TypeError):
            raw_text = ""
        text = _normalize_page_text(raw_text)
        if not text:
            continue
        if page_num <= _MODEL_SCAN_PAGES:
            sample_texts.append(text)
        pages.append((page_num, text))

    models = _merge_model_tokens(
        _filename_model_tokens(pdf_path), extract_model_tokens(sample_texts)
    )
    return pages, models


def _pdf_files(manuals_dir: Path) -> list[Path]:
    """Вернуть PDF-файлы папки мануалов, упорядоченные по имени.

    Вложенные каталоги не обходятся: мануалы складываются плоско. Если
    папки нет, возвращается пустой список — индексирование не считается
    ошибкой, база знаний ещё не заполнена.
    """
    if not manuals_dir.is_dir():
        return []
    return sorted(
        (
            path
            for path in manuals_dir.iterdir()
            if path.is_file() and path.suffix.lower() in _PDF_SUFFIXES
        ),
        key=lambda path: path.name.casefold(),
    )


def _known_files(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Вернуть уже проиндексированные файлы по имени (для инкремента)."""
    rows = connection.execute(
        "SELECT file_name, size_bytes, modified_at, indexed_pages "
        "FROM manual_files"
    ).fetchall()
    return {str(row["file_name"]): row for row in rows}


def _store_pdf(
    connection: sqlite3.Connection,
    pdf_path: Path,
    pages: list[tuple[int, str]],
    models: list[str],
    size_bytes: int,
    modified_at: float,
) -> None:
    """Заменить страницы одного PDF в таблице FTS5 и в списке файлов.

    Теги моделей файла записываются в каждую страницу
    (`detected_models`), поэтому поиск с `model_hint` приоритезирует
    мануал аппарата без дополнительного запроса к `manual_files`.
    """
    file_name = pdf_path.name
    models_text = ", ".join(models)
    connection.execute(
        "DELETE FROM manual_pages WHERE file_name = ?", (file_name,)
    )
    connection.executemany(
        "INSERT INTO manual_pages "
        "(file_name, detected_models, page_num, content) "
        "VALUES (?, ?, ?, ?)",
        [
            (file_name, models_text, page_num, content)
            for page_num, content in pages
        ],
    )
    connection.execute(
        "INSERT INTO manual_files (file_name, pages, indexed_pages, "
        "detected_models, size_bytes, modified_at, indexed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(file_name) DO UPDATE SET "
        "pages = excluded.pages, "
        "indexed_pages = excluded.indexed_pages, "
        "detected_models = excluded.detected_models, "
        "size_bytes = excluded.size_bytes, "
        "modified_at = excluded.modified_at, "
        "indexed_at = excluded.indexed_at",
        (
            file_name,
            max((page_num for page_num, _text in pages), default=0),
            len(pages),
            models_text,
            size_bytes,
            modified_at,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )


def index_manuals_dir(
    manuals_dir: Path | None = None,
    db_path: Path | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    force: bool = False,
) -> dict[str, int]:
    """Проиндексировать папку `manuals/` постранично в SQLite FTS5.

    Каждый PDF читается `pypdf`, текст страниц пишется в виртуальную
    таблицу `manual_pages`, а теги моделей — из имени файла и с первых
    `_MODEL_SCAN_PAGES` страниц — в колонку `detected_models` каждой
    страницы и в служебную таблицу `manual_files`. Файлы, удалённые из
    папки, убираются из индекса.

    Повторный вызов по умолчанию инкрементальный: PDF с прежними
    размером и временем правки пропускаются (`skipped`), поэтому кнопка
    «Проиндексировать папку мануалов» в «Настройках» отрабатывает быстро.
    `force=True` перечитывает все файлы. `progress_callback` вызывается
    после каждого файла с аргументами `(обработано, всего, имя_файла)`.

    Возвращаемый словарь счётчиков: `pdf_files` — найдено PDF,
    `indexed` — проиндексировано в этом запуске, `skipped` — не
    изменились, `failed` — не удалось прочитать, `removed` — удалено из
    индекса, `pages` — страниц с распознанным текстом.
    """
    source_dir = resolve_manuals_dir(manuals_dir)
    pdf_files = _pdf_files(source_dir)
    total = len(pdf_files)
    stats: dict[str, int] = {
        "pdf_files": total,
        "indexed": 0,
        "skipped": 0,
        "failed": 0,
        "removed": 0,
        "pages": 0,
    }

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        known = _known_files(connection)
        seen: set[str] = set()

        for index, pdf_path in enumerate(pdf_files, start=1):
            if progress_callback is not None:
                progress_callback(index, total, pdf_path.name)

            try:
                file_stat = pdf_path.stat()
            except OSError as exc:
                _LOGGER.warning(
                    "Файл мануала недоступен %s: %s", pdf_path, exc
                )
                stats["failed"] += 1
                continue

            seen.add(pdf_path.name)
            previous = known.get(pdf_path.name)
            if (
                not force
                and previous is not None
                and int(previous["size_bytes"]) == file_stat.st_size
                and abs(
                    float(previous["modified_at"]) - file_stat.st_mtime
                )
                < 1e-6
            ):
                stats["skipped"] += 1
                stats["pages"] += int(previous["indexed_pages"])
                continue

            try:
                pages, models = _read_pdf_pages(pdf_path)
            except (
                PdfReadError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                NotImplementedError,
            ) as exc:
                _LOGGER.warning(
                    "PDF не прочитан %s: %s: %s",
                    pdf_path.name,
                    type(exc).__name__,
                    exc,
                )
                stats["failed"] += 1
                continue

            _store_pdf(
                connection,
                pdf_path,
                pages,
                models,
                file_stat.st_size,
                file_stat.st_mtime,
            )
            stats["indexed"] += 1
            stats["pages"] += len(pages)

        # Удалённые из папки мануалы убираются из индекса, иначе поиск
        # предлагал бы страницы несуществующих файлов.
        for file_name in sorted(set(known) - seen):
            connection.execute(
                "DELETE FROM manual_pages WHERE file_name = ?", (file_name,)
            )
            connection.execute(
                "DELETE FROM manual_files WHERE file_name = ?", (file_name,)
            )
            stats["removed"] += 1

    return stats


def _build_match_query(text: str, operator: str = " AND ") -> str:
    """Собрать безопасное выражение FTS5 MATCH из пользовательского запроса.

    Запрос инженера не должен ломать синтаксис FTS5: `13.05`, `(50.0)` и
    кавычки приводятся к списку слов, каждое слово подставляется как
    фраза в кавычках. Служебные слова FTS5 (`AND`, `OR`, `NOT`, `NEAR`)
    отбрасываются, используется не более `_MAX_QUERY_TOKENS` слов.

    Код ошибки без пробелов (`13.05`, `50.01`) склеивается в одну фразу
    `"13 05"`: на странице мануала токены стоят рядом, поэтому ложных
    совпадений по отдельной цифре не возникает. Остальные запросы
    объединяются через `operator`.
    """
    raw = str(text or "").strip()
    tokens = [
        token
        for token in _QUERY_SPLIT_RE.split(raw)
        if token and token.lower() not in _FTS_OPERATOR_WORDS
    ][:_MAX_QUERY_TOKENS]
    if not tokens:
        return ""
    if len(tokens) > 1 and not re.search(r"\s", raw):
        return '"' + " ".join(tokens) + '"'
    return operator.join(f'"{token}"' for token in tokens)


def _model_tokens_from_hint(model_hint: str | None) -> list[str]:
    """Выделить токены модели из подписи аппарата.

    `"HP LaserJet Pro M521dn"` превращается в `["M521DN"]`, а
    `"Brother MFC-L2750DW"` — в `["MFC", "MFCL2750DW", "L2750DW"]`:
    служебные слова без цифр моделью не считаются, но семейные
    обозначения линеек (`HL`, `DCP`, `MFC`, `LBP`, `MF`, `FS`,
    `TASKALFA`) сохраняются, чтобы мануал, названный только по линейке,
    совпадал с аппаратом. Токены используются для приоритезации мануалов
    своей модели в `search_manuals`.
    """
    text = str(model_hint or "")
    if not text.strip():
        return []
    tokens = {
        *_MODEL_CODE_RE.findall(text),
        *_SERIES_CODE_RE.findall(text),
        *_family_tokens(text),
        *_family_model_tokens(text),
        *_numeric_model_tokens(text),
    }
    return [
        token.upper()
        for token in tokens
        if _is_model_tag(token.upper())
    ]


def _matches_model(tags: str, hint_tokens: Sequence[str]) -> bool:
    """Проверить, привязан ли мануал к модели аппарата (`model_hint`).

    Теги файла (`detected_models`) сравниваются с токенами модели точно,
    а при несовпадении — по общему префиксу длиной от `_MIN_TOKEN_PREFIX`
    символов: подсказка `M521` находит мануал с тегом `M521DN`.
    """
    if not hint_tokens:
        return False
    file_tokens = [
        tag.strip().upper() for tag in tags.split(",") if tag.strip()
    ]
    for hint in hint_tokens:
        for token in file_tokens:
            if token == hint:
                return True
            shorter = min(len(token), len(hint))
            if shorter >= _MIN_TOKEN_PREFIX and (
                token.startswith(hint) or hint.startswith(token)
            ):
                return True
    return False


def _model_files(
    connection: sqlite3.Connection, hint_tokens: Sequence[str]
) -> set[str]:
    """Вернуть имена мануалов, привязанных к модели аппарата (`model_hint`).

    Сравнение выполняется по тегам `detected_models` служебной таблицы
    `manual_files` тем же правилом, что и в `_matches_model` (точное
    совпадение либо общий префикс). Пустое множество означает, что в
    индексе нет мануала этой модели, поэтому строгая фильтрация в
    `search_manuals` не применяется.
    """
    if not hint_tokens:
        return set()
    rows = connection.execute(
        "SELECT file_name, detected_models FROM manual_files"
    ).fetchall()
    return {
        str(row["file_name"])
        for row in rows
        if _matches_model(str(row["detected_models"] or ""), hint_tokens)
    }


def _clean_snippet(text: str) -> str:
    """Свернуть пробелы сниппета FTS5 и обрезать его до читаемой длины."""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= _SNIPPET_MAX_CHARS:
        return compact
    return compact[:_SNIPPET_MAX_CHARS].rstrip() + " …"


def _hp_error_code_parts(query: str) -> tuple[str, str] | None:
    """Разобрать код ошибки HP вида `50.4000` на группу и подгруппу.

    Возвращает пару `("50", "4000")` либо `None`, если запрос не является
    кодом с точкой: текстовый запрос (`fuser jam`) каскадом не расширяется.
    """
    match = _HP_ERROR_CODE_RE.fullmatch(str(query or "").strip())
    if match is None:
        return None
    return match.group(1), match.group(2)


def _error_code_cascade(query: str) -> list[str]:
    """Собрать расширяющиеся выражения FTS5 для кода ошибки HP.

    Каскад применяется, когда точный код (`50.4000`, `30.0023`) в индексе
    мануалов не найден.

    Шаг A прогрессивно отсекает цифры подгруппы: `50.4000` → `50.4` →
    `50.400` → `50.40`; `30.0023` → `30.002` → `30.00` → `30.0` →
    `30.1` / `30.01` (типовые подгруппы группы). Шаг B добавляет группу
    с английским диагностическим словом (`"50" AND "fuser"`,
    `"30" AND "scanner"`): в мануалах HP код часто описан без точной
    подгруппы.

    Возвращает готовые выражения FTS5 в порядке расширения запроса;
    пустой список означает, что каскад к запросу не применим.
    """
    parts = _hp_error_code_parts(query)
    if parts is None:
        return []

    major, minor = parts
    codes: list[str] = []
    seen: set[str] = set()

    def add(code: str) -> None:
        """Добавить код в каскад без повторов."""
        key = code.lower()
        if key in seen:
            return
        seen.add(key)
        codes.append(code)

    # Шаг A: отсечение хвостовых нулей и цифр подгруппы.
    stripped = minor.rstrip("0")
    if stripped:
        add(f"{major}.{stripped}")
    for length in range(len(minor) - 1, 0, -1):
        add(f"{major}.{minor[:length]}")
    add(f"{major}.1")
    add(f"{major}.01")

    expressions = [
        expression
        for expression in (_build_match_query(code) for code in codes)
        if expression
    ]

    # Шаг B: группа кода вместе с английским диагностическим словом.
    keyword = _ERROR_GROUP_KEYWORDS.get(major)
    if keyword:
        expression = _build_match_query(f"{major} {keyword}")
        if expression:
            expressions.append(expression)
    return expressions


def _fetch_match_rows(
    connection: sqlite3.Connection, match_expr: str, fetch_limit: int
) -> list[sqlite3.Row]:
    """Выполнить выражение FTS5 MATCH и вернуть строки до `fetch_limit`."""
    return connection.execute(
        _SEARCH_SQL, (match_expr, fetch_limit)
    ).fetchall()


def search_manuals(
    query: str,
    model_hint: str | None = None,
    limit: int = 10,
    db_path: Path | None = None,
    strict_model: bool = True,
) -> list[dict[str, Any]]:
    """Найти страницы сервис-мануалов по запросу с приоритетом модели.

    Запрос (обычно код ошибки — `13.05`, `50.0` — либо узел — `fuser jam`)
    разбирается `_build_match_query` и ищется в FTS5-индексе, релевантность
    считает `bm25`. Если запрос пуст, поиск идёт по токенам `model_hint`
    через `OR`: мануал аппарата находится даже без кода ошибки.

    Если запрос похож на код HP с точкой (`50.4000`, `30.0023`) и точное
    совпадение не дало строк, автоматически выполняется каскад
    `_error_code_cascade`: код сокращается до `50.4` / `30.00`, а затем
    ищется группа с английским диагностическим словом (`"50" AND "fuser"`).

    `strict_model=True` (по умолчанию) включает строгую фильтрацию: если
    в индексе есть хотя бы один PDF, привязанный к модели аппарата
    (`model_hint`), в выдаче остаются только его страницы. Поэтому мануал
    чужого принтера (CP4025) не попадает в результаты для `M521dn`.
    `strict_model=False` (флажок «Искать по всем мануалам») возвращает
    совпадения по всем PDF индекса.

    Мануалы, привязанные к модели аппарата (тег `detected_models` совпал с
    токенами `model_hint`), поднимаются в начало списка и помечаются
    `is_model_match=True`; остальные сортируются по `bm25`.

    Возвращает список словарей `{"file_name", "page_num", "snippet",
    "is_model_match"}` размером не больше `limit`. Путь к индексу берётся
    из аргумента либо из `MANUALS_DB_PATH`.
    """
    if limit < 1:
        raise ValueError(
            "Количество результатов поиска должно быть не меньше 1"
        )

    match_expr = _build_match_query(query) or _build_match_query(
        model_hint or "", " OR "
    )
    if not match_expr:
        return []

    hint_tokens = _model_tokens_from_hint(model_hint)
    fetch_limit = min(max(limit * 4, limit), _MAX_SEARCH_FETCH)

    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        rows = _fetch_match_rows(connection, match_expr, fetch_limit)
        # Точный код HP в мануалах записан короче (`50.4` вместо `50.4000`),
        # поэтому при нулевом результате запрос расширяется каскадом.
        for expression in _error_code_cascade(query):
            if rows:
                break
            if expression == match_expr:
                continue
            rows = _fetch_match_rows(connection, expression, fetch_limit)
        # Строгий режим: если в индексе есть мануал самой модели, страницы
        # чужих аппаратов отбрасываются (пустое множество — фильтра нет).
        model_files = (
            _model_files(connection, hint_tokens) if strict_model else set()
        )

    if model_files:
        rows = [row for row in rows if str(row["file_name"]) in model_files]

    ranked: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        is_model_match = _matches_model(
            str(row["detected_models"] or ""), hint_tokens
        )
        ranked.append(
            (
                float(row["rank"] or 0.0),
                {
                    "file_name": str(row["file_name"]),
                    "page_num": int(row["page_num"] or 0),
                    "snippet": _clean_snippet(str(row["snippet"] or "")),
                    "is_model_match": is_model_match,
                },
            )
        )

    # Мануалы своей модели идут первыми, внутри группы порядок задаёт bm25.
    ranked.sort(key=lambda item: (not item[1]["is_model_match"], item[0]))
    return [match for _rank, match in ranked[:limit]]


def get_manuals_stats(db_path: Path | None = None) -> dict[str, int]:
    """Вернуть размеры локального индекса сервис-мануалов.

    Ключи словаря: `pdf_files` — количество проиндексированных PDF,
    `pages` — количество страниц с текстом в FTS5-индексе, `models` —
    количество уникальных тегов моделей. Значения показываются в блоке
    «База Service Manuals» страницы «Настройки» и в карточке принтера.
    """
    with _LOCK, _session(resolve_db_path(db_path)) as connection:
        files_row = connection.execute(
            "SELECT COUNT(*) AS files FROM manual_files"
        ).fetchone()
        pages_row = connection.execute(
            "SELECT COUNT(*) AS pages FROM manual_pages"
        ).fetchone()
        model_rows = connection.execute(
            "SELECT detected_models FROM manual_files "
            "WHERE detected_models <> ''"
        ).fetchall()

    models: set[str] = set()
    for row in model_rows:
        models.update(
            tag.strip().upper()
            for tag in str(row["detected_models"] or "").split(",")
            if tag.strip()
        )

    return {
        "pdf_files": int(files_row["files"] or 0),
        "pages": int(pages_row["pages"] or 0),
        "models": len(models),
    }


def _first_value(source: dict[str, Any], *keys: str) -> Any:
    """Вернуть первое непустое значение словаря по списку ключей."""
    for key in keys:
        value = source.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _clean_text(value: Any, default: str = _NO_VALUE) -> str:
    """Привести значение к строке, пустое — к значению по умолчанию."""
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _int_value(source: dict[str, Any], *keys: str) -> int | None:
    """Вернуть целое значение словаря (строки с числом тоже разбираются)."""
    value = _first_value(source, *keys)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip().replace(" ", "")))
        except ValueError:
            return None
    return None


def _float_value(source: dict[str, Any], *keys: str) -> float | None:
    """Вернуть дробное значение словаря или `None`."""
    value = _first_value(source, *keys)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ".").replace(" ", ""))
        except ValueError:
            return None
    return None


def _pages_text(value: int | None) -> str:
    """Отформатировать счётчик страниц с разделителями тысяч."""
    if value is None:
        return _NO_VALUE
    return f"{value:,}".replace(",", " ") + " стр."


def _percent_text(value: float | None) -> str:
    """Отформатировать процент (тонер, остаток ресурса печки)."""
    if value is None:
        return _NO_VALUE
    if isinstance(value, int):
        return f"{value} %"
    return f"{value:.1f} %"


def build_ai_diagnostic_prompt(
    device_info: dict,
    error_code: str | None,
    error_desc: str | None,
    manual_snippets: list[dict],
) -> str:
    """Собрать готовый к копированию инженерный промпт для внешней LLM.

    `device_info` — строка устройства из `storage.db` (или снимок стенда):
    используются `model`, `last_ip`, `serial_number`, `last_office_code`,
    `last_page_count`, `last_toner_black`, `notes` и необязательные ключи
    статистики ошибок `error_count` / `period_days` / `errors_per_1k`.
    В блок «АППАРАТ» попадает только фактический счётчик страниц с завода
    (`last_page_count`): виртуальные величины вроде остатка ресурса печки
    не передаются, чтобы внешняя LLM не приняла их за показания SNMP.

    `manual_snippets` — результат `search_manuals` (в промпт попадают
    первые `_MAX_PROMPT_SNIPPETS` выдержек): файл, страница и фрагмент
    текста мануала.

    Возвращается структурированный русский текст: аппарат, ошибка с
    частотой повторения, выдержки из локального индекса и задание выдать
    пошаговый план проверки датчиков/узлов и точные парт-номера (P/N)
    запчастей для версии 220 V. Текст готов к вставке в любой веб-чат ИИ
    (ChatGPT, DeepSeek, Gemini).
    """
    info: dict[str, Any] = device_info if isinstance(device_info, dict) else {}

    total_pages = _int_value(
        info, "last_page_count", "total_pages", "page_count"
    )

    repeats = _int_value(
        info, "error_count", "error_occurrences", "occurrences", "repeats"
    )
    period_days = _int_value(info, "period_days", "days", "period")
    density = _float_value(info, "errors_per_1k")
    frequency_parts: list[str] = []
    if repeats is not None:
        if period_days:
            frequency_parts.append(f"{repeats} раз(а) за {period_days} дн.")
        else:
            frequency_parts.append(f"{repeats} раз(а)")
    if density is not None:
        frequency_parts.append(f"{density:.1f} на 1 000 стр.")
    frequency = ", ".join(frequency_parts) or "нет данных"

    snippet_lines: list[str] = []
    for index, item in enumerate(
        manual_snippets[:_MAX_PROMPT_SNIPPETS], start=1
    ):
        if not isinstance(item, dict):
            continue
        snippet = re.sub(r"\s+", " ", str(item.get("snippet") or "")).strip()
        if not snippet:
            continue
        file_name = _clean_text(item.get("file_name"), "мануал")
        page_num = item.get("page_num")
        page_text = (
            f", стр. {page_num}"
            if isinstance(page_num, int) and not isinstance(page_num, bool)
            else ""
        )
        snippet_lines.append(f"[{index}] {file_name}{page_text}: «{snippet}»")

    if not snippet_lines:
        snippet_lines.append(
            "Совпадений в локальном индексе нет — опирайся на официальный "
            "сервис-мануал этой модели, если он тебе известен, и отметь, "
            "каких данных не хватает."
        )

    lines: list[str] = [
        _PROMPT_INTRO,
        "",
        "=== АППАРАТ ===",
        (
            "Модель: "
            f"{_clean_text(_first_value(info, 'model'), 'не определена')}"
        ),
        f"IP-адрес: {_clean_text(_first_value(info, 'last_ip', 'ip'))}",
        (
            "Серийный номер: "
            f"{_clean_text(_first_value(info, 'serial_number'))}"
        ),
        (
            "Офис: "
            f"{_clean_text(_first_value(info, 'last_office_code', 'office_code'))}"
        ),
        f"Общий пробег (счётчик с завода): {_pages_text(total_pages)}",
        (
            "Уровень чёрного тонера: "
            f"{_percent_text(_int_value(info, 'last_toner_black', 'toner_black'))}"
        ),
        (
            "Комментарий инженера: "
            f"{_clean_text(_first_value(info, 'notes'))}"
        ),
        "",
        "=== ОШИБКА ===",
        f"Код: {_clean_text(error_code, 'не указан')}",
        f"Расшифровка: {_clean_text(error_desc, 'нет в справочнике')}",
        f"Частота повторения: {frequency}",
        "",
        "=== ВЫДЕРЖКИ ИЗ ЛОКАЛЬНЫХ СЕРВИС-МАНУАЛОВ ===",
        *snippet_lines,
        "",
        "=== ЗАДАЧА ===",
        *_PROMPT_TASKS,
    ]
    return "\n".join(lines).rstrip() + "\n"
