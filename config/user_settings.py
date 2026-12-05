# config/user_settings.py
"""Пользовательские настройки PrintDoctor в файле `data/user_settings.json`.

Модуль хранит пути к базе принтеров, каталогу отчётов, реестру офисов,
папке PDF-сервис-мануалов и файлу их полнотекстового индекса SQLite FTS5,
режим оформления интерфейса (`Light`/`Dark`), а также параметры тихого
сбора парка: начальный последний октет подсети, количество опрашиваемых
адресов, диапазон паузы между офисами и таймаут быстрой проверки
локального стенда.

Файл настроек расположен рядом с каталогом приложения (`APP_DIR`), поэтому
настройки работают и в исходном дереве проекта, и в автономной сборке
PyInstaller `--onedir`. При отсутствии файла или повреждённом JSON
возвращаются значения по умолчанию, а некорректные значения отдельных
ключей заменяются безопасными. `print()` и `input()` не используются.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from config.settings import (
    DB_FILE_PATH,
    MANUALS_DB_PATH,
    MANUALS_DIR,
    OFFICES_FILE_PATH,
    REPORTS_DIR,
    USER_SETTINGS_FILE,
)

# Активный путь к файлу пользовательских настроек.
USER_SETTINGS_PATH: Path = USER_SETTINGS_FILE

# Значения по умолчанию для путей и параметров опроса.
# Пути берутся из `config.settings`, где они привязаны к `APP_DIR` (каталог
# рядом с `.exe` в сборке PyInstaller), поэтому все значения абсолютные.
_DEFAULT_DB_PATH: str = str(DB_FILE_PATH)
_DEFAULT_REPORTS_DIR: str = str(REPORTS_DIR)
_DEFAULT_OFFICES_FILE: str = str(OFFICES_FILE_PATH)
# Папка PDF-мануалов и файл индекса FTS5 по умолчанию; оба пути можно
# перенести на общую сетевую папку, чтобы библиотека и готовый индекс были
# доступны всем рабочим местам.
_DEFAULT_MANUALS_DIR: str = str(MANUALS_DIR)
_DEFAULT_MANUALS_DB_PATH: str = str(MANUALS_DB_PATH)
_DEFAULT_START_OCTET: int = 50
_DEFAULT_SCAN_COUNT: int = 4
_DEFAULT_GENTLE_DELAY_MIN: float = 2.0
_DEFAULT_GENTLE_DELAY_MAX: float = 3.5
_DEFAULT_THEME: str = "Dark"
_DEFAULT_SCAN_TIMEOUT: float = 0.8

# Допустимые границы последнего октета адреса в подсети /24.
_MIN_OCTET: int = 1
_MAX_OCTET: int = 254

# Количество адресов опроса: не меньше одного и не более всей подсети.
_MIN_SCAN_COUNT: int = 1
_MAX_SCAN_COUNT: int = _MAX_OCTET

# Минимально допустимая пауза между офисами, секунды.
_MIN_DELAY_SECONDS: float = 0.0

# Границы таймаута быстрой проверки одного адреса, секунды.
_MIN_SCAN_TIMEOUT: float = 0.2
_MAX_SCAN_TIMEOUT: float = 10.0

# Режимы оформления интерфейса и их русские подписи.
THEME_LIGHT: str = "Light"
THEME_DARK: str = "Dark"
THEME_LABELS: dict[str, str] = {THEME_LIGHT: "Светлая", THEME_DARK: "Тёмная"}
_THEME_ALIASES: dict[str, str] = {
    "light": THEME_LIGHT,
    "светлая": THEME_LIGHT,
    "dark": THEME_DARK,
    "тёмная": THEME_DARK,
    "темная": THEME_DARK,
}


@dataclass(slots=True)
class UserSettings:
    """Пользовательские настройки PrintDoctor.

    Хранятся пути к базе принтеров, отчётам, реестру офисов, папке
    PDF-мануалов и файлу индекса FTS5, тема оформления и параметры тихого
    сбора парка.
    """

    db_path: str = _DEFAULT_DB_PATH
    reports_dir: str = _DEFAULT_REPORTS_DIR
    offices_file: str = _DEFAULT_OFFICES_FILE
    manuals_dir: str = _DEFAULT_MANUALS_DIR
    manuals_db_path: str = _DEFAULT_MANUALS_DB_PATH
    start_octet: int = _DEFAULT_START_OCTET
    scan_count: int = _DEFAULT_SCAN_COUNT
    gentle_delay_min: float = _DEFAULT_GENTLE_DELAY_MIN
    gentle_delay_max: float = _DEFAULT_GENTLE_DELAY_MAX
    scan_timeout: float = _DEFAULT_SCAN_TIMEOUT
    theme: str = _DEFAULT_THEME


def _text(value: Any, fallback: str) -> str:
    """Вернуть непустую строку значения либо значение по умолчанию."""
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _integer(
    value: Any, fallback: int, minimum: int, maximum: int
) -> int:
    """Разобрать целое число и уложить его в границы `minimum..maximum`."""
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value) if not isinstance(value, str) else int(value.strip())
    except (TypeError, ValueError):
        return fallback
    return min(max(number, minimum), maximum)


def _number(value: Any, fallback: float, minimum: float) -> float:
    """Разобрать дробное число и ограничить его снизу значением `minimum`."""
    if isinstance(value, bool):
        return fallback
    try:
        number = (
            float(str(value).strip().replace(",", "."))
            if isinstance(value, str)
            else float(value)
        )
    except (TypeError, ValueError):
        return fallback
    return max(number, minimum)


def _bounded_number(
    value: Any, fallback: float, minimum: float, maximum: float
) -> float:
    """Разобрать дробное число и уложить его в границы `minimum..maximum`."""
    if isinstance(value, bool):
        return fallback
    try:
        number = (
            float(str(value).strip().replace(",", "."))
            if isinstance(value, str)
            else float(value)
        )
    except (TypeError, ValueError):
        return fallback
    return min(max(number, minimum), maximum)


def _theme(value: Any, fallback: str) -> str:
    """Нормализовать режим оформления интерфейса (`Light` или `Dark`).

    Принимаются английские значения `light`/`dark` и русские подписи
    «Светлая»/«Тёмная»; любое другое значение заменяется `fallback`.
    """
    if value is None:
        return fallback
    return _THEME_ALIASES.get(str(value).strip().casefold(), fallback)


def _normalize(settings: UserSettings) -> UserSettings:
    """Привести настройки к безопасным значениям и упорядочить паузы.

    Пустые пути заменяются значениями по умолчанию (в том числе папка
    мануалов и файл индекса FTS5), последний октет
    ограничивается диапазоном `1–254`, количество адресов — размером
    подсети, таймаут проверки адреса — диапазоном `0,2–10` секунд, а
    режим оформления приводится к `Light` или `Dark`. Если максимум паузы
    меньше минимума, он поднимается до минимума, чтобы параметры сбора
    оставались корректными.
    """
    defaults = UserSettings()
    minimum = _number(
        settings.gentle_delay_min,
        defaults.gentle_delay_min,
        _MIN_DELAY_SECONDS,
    )
    maximum = _number(
        settings.gentle_delay_max,
        defaults.gentle_delay_max,
        _MIN_DELAY_SECONDS,
    )
    maximum = max(maximum, minimum)
    return UserSettings(
        db_path=_text(settings.db_path, defaults.db_path),
        reports_dir=_text(settings.reports_dir, defaults.reports_dir),
        offices_file=_text(settings.offices_file, defaults.offices_file),
        manuals_dir=_text(settings.manuals_dir, defaults.manuals_dir),
        manuals_db_path=_text(
            settings.manuals_db_path, defaults.manuals_db_path
        ),
        start_octet=_integer(
            settings.start_octet,
            defaults.start_octet,
            _MIN_OCTET,
            _MAX_OCTET,
        ),
        scan_count=_integer(
            settings.scan_count,
            defaults.scan_count,
            _MIN_SCAN_COUNT,
            _MAX_SCAN_COUNT,
        ),
        gentle_delay_min=minimum,
        gentle_delay_max=maximum,
        scan_timeout=_bounded_number(
            settings.scan_timeout,
            defaults.scan_timeout,
            _MIN_SCAN_TIMEOUT,
            _MAX_SCAN_TIMEOUT,
        ),
        theme=_theme(settings.theme, defaults.theme),
    )


def default_user_settings() -> UserSettings:
    """Вернуть новые настройки со значениями по умолчанию."""
    return UserSettings()


def load_user_settings() -> UserSettings:
    """Прочитать пользовательские настройки из `data/user_settings.json`.

    Если файл отсутствует, недоступен для чтения или содержит
    повреждённый JSON, возвращаются значения по умолчанию: приложение
    продолжает работать даже при удалённом или испорченном файле.
    """
    try:
        raw = USER_SETTINGS_PATH.read_text(encoding="utf-8")
    except OSError:
        return default_user_settings()

    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return default_user_settings()
    if not isinstance(data, dict):
        return default_user_settings()

    defaults = default_user_settings()
    return _normalize(
        UserSettings(
            db_path=_text(data.get("db_path"), defaults.db_path),
            reports_dir=_text(data.get("reports_dir"), defaults.reports_dir),
            offices_file=_text(
                data.get("offices_file"), defaults.offices_file
            ),
            manuals_dir=_text(data.get("manuals_dir"), defaults.manuals_dir),
            manuals_db_path=_text(
                data.get("manuals_db_path"), defaults.manuals_db_path
            ),
            start_octet=_integer(
                data.get("start_octet"),
                defaults.start_octet,
                _MIN_OCTET,
                _MAX_OCTET,
            ),
            scan_count=_integer(
                data.get("scan_count"),
                defaults.scan_count,
                _MIN_SCAN_COUNT,
                _MAX_SCAN_COUNT,
            ),
            gentle_delay_min=_number(
                data.get("gentle_delay_min"),
                defaults.gentle_delay_min,
                _MIN_DELAY_SECONDS,
            ),
            gentle_delay_max=_number(
                data.get("gentle_delay_max"),
                defaults.gentle_delay_max,
                _MIN_DELAY_SECONDS,
            ),
            scan_timeout=_bounded_number(
                data.get("scan_timeout"),
                defaults.scan_timeout,
                _MIN_SCAN_TIMEOUT,
                _MAX_SCAN_TIMEOUT,
            ),
            theme=_theme(data.get("theme"), defaults.theme),
        )
    )


def save_user_settings(settings: UserSettings) -> None:
    """Сохранить настройки в `data/user_settings.json` в формате UTF-8.

    Каталог `data/` создаётся автоматически. Значения предварительно
    нормализуются, поэтому в файл не попадают пустые пути и некорректные
    числа. Ошибки записи (`OSError`) пробрасываются вызывающему коду,
    чтобы окно «Настройки» показало их пользователю.
    """
    payload = asdict(_normalize(settings))
    USER_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_SETTINGS_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
