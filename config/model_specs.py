# config/model_specs.py
"""Реестр нормативов моделей HP: нагрузка и ресурс печки.

Модуль хранит предзаполненный справочник моделей
(`config/default_model_specs.json`, отслеживается Git) и самообучающийся
реестр (`data/model_specs.json`, создаётся локально и не попадает в
репозиторий). При первом обращении реестр копируется из seed-файла, а
неизвестные модели классифицируются по эвристикам серий HP и дописываются
в реестр, поэтому новые аппараты парка сразу получают нормативы `tier`,
`rec_monthly_pages` и `fuser_limit`.

Нормативы seed-файла имеют приоритет над локальным реестром
(`_merge_seed_specs`): файл обновляется вместе с программой, поэтому
исправленный ресурс печки (например, `M521dn` и `M528` — 150 000 страниц)
доходит до уже существующих установок, а модели, зарегистрированные
автоматически, сохраняются без изменений.

Поиск нормативов выполняется в два шага: точное совпадение названия без
учёта регистра, затем совпадение по токену серии (`521`, `137`, `1536`,
`135`, `107`, `404`, `428`, `4003`) — берётся самый длинный совпавший
токен, поэтому `M1536dnf` не путается с начальной серией `M15`.

Чтение и запись файла защищены модульной блокировкой: одновременные
обращения из GUI и опроса парка не портят JSON. `print()` и `input()` не
используются — модуль возвращает данные вызывающему коду.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from config.settings import DEFAULT_MODEL_SPECS_FILE, WORK_DIR

# Каталог локальных данных приложения (реестр нормативов создаётся здесь).
# Каталог берётся из `WORK_DIR`: при защищённой от записи папке программы
# файл попадает в профиль пользователя `%LOCALAPPDATA%\PrintDoctor`.
DATA_DIR: Path = WORK_DIR / "data"

# Встроенный seed-файл с нормативами распространённых моделей HP.
# Файл только читается, поэтому в сборке PyInstaller берётся из
# `RESOURCE_DIR` (`sys._MEIPASS`) и не зависит от каталога `.exe`.
DEFAULT_MODEL_SPECS_PATH: Path = DEFAULT_MODEL_SPECS_FILE

# Самообучающийся реестр нормативов (локальный файл, не отслеживается Git).
# Приложение дописывает в него новые модели, поэтому файл лежит в рабочем
# каталоге данных (`WORK_DIR`).
MODEL_SPECS_PATH: Path = DATA_DIR / "model_specs.json"

# Нормативы уровней техники: tier → (tier, rec_monthly_pages, fuser_limit).
_TIER_DEFAULTS: dict[str, tuple[str, int, int]] = {
    "entry": ("entry", 1500, 40000),
    "mid": ("mid", 4500, 100000),
    "enterprise": ("enterprise", 12000, 225000),
}

# Серии начального уровня: HP Laser 107/135/137, LaserJet M15/M28/M111/M141.
_ENTRY_TOKENS: tuple[str, ...] = (
    "107",
    "135",
    "137",
    "m111",
    "m141",
    "m15",
    "m28",
)

# Серии корпоративного уровня: LaserJet Pro/Enterprise M501–M528, M607/M608,
# E526. Проверяются раньше начального уровня, потому что их токены длиннее.
_ENTERPRISE_TOKENS: tuple[str, ...] = (
    "m501",
    "m506",
    "m507",
    "m521",
    "m527",
    "m528",
    "m607",
    "m608",
    "e526",
)

# Минимальная длина числового токена модели для матчинга по подстроке,
# чтобы `40` не совпадал с любой моделью серии `M40x`.
_MIN_TOKEN_LENGTH: int = 3

# Токены длиной до этого значения проверяются с цифровой границей:
# `m15` распознаёт `M15a`, но не `M1536dnf`.
_BOUNDARY_TOKEN_LENGTH: int = 3

# Блокировка чтения и записи реестра нормативов.
_LOCK: threading.RLock = threading.RLock()


def _normalize(text: Any) -> str:
    """Нормализовать название модели: нижний регистр, только буквы и цифры."""
    return re.sub(r"[^0-9a-zа-я]", "", str(text or "").casefold())


def _spec_of(tier: str) -> dict[str, Any]:
    """Собрать нормативы уровня техники (используется при автоклассификации)."""
    tier_name, rec_monthly_pages, fuser_limit = _TIER_DEFAULTS[tier]
    return {
        "tier": tier_name,
        "rec_monthly_pages": rec_monthly_pages,
        "fuser_limit": fuser_limit,
    }


def _has_token(compact: str, token: str) -> bool:
    """Проверить вхождение токена серии в упрощённое название модели.

    Короткие токены (`107`, `135`, `m15`, `m28`) проверяются с цифровой
    границей: `m15` находит `M15a`, но не `M1536dnf`, поэтому средние
    модели не попадают в начальный уровень. Длинные токены (`m501`,
    `e526`) сравниваются как обычная подстрока.
    """
    if len(token) > _BOUNDARY_TOKEN_LENGTH:
        return token in compact
    start = compact.find(token)
    while start != -1:
        end = start + len(token)
        if end >= len(compact) or not compact[end].isdigit():
            return True
        start = compact.find(token, start + 1)
    return False


def _tokens_of(name: str) -> list[str]:
    """Вернуть числовые токены названия модели (`M404dn` → `404`)."""
    compact = _normalize(name)
    return [
        token
        for token in re.findall(r"\d+", compact)
        if len(token) >= _MIN_TOKEN_LENGTH
    ]


def _classify_model(model_name: str) -> dict[str, Any]:
    """Определить нормативы неизвестной модели по эвристикам серий HP.

    Серии `107/135/137/M111/M141/M15/M28` относятся к начальному уровню
    (`entry`), серии `M501/M506/M507/M521/M527/M528/M607/M608/E526` — к
    корпоративному (`enterprise`), остальные модели считаются средним
    уровнем (`mid`). Нормативы уровня берутся из `_TIER_DEFAULTS`.
    """
    compact = _normalize(model_name)
    if any(_has_token(compact, token) for token in _ENTERPRISE_TOKENS):
        return _spec_of("enterprise")
    if any(_has_token(compact, token) for token in _ENTRY_TOKENS):
        return _spec_of("entry")
    return _spec_of("mid")


def _read_json(path: Path) -> dict[str, dict[str, Any]]:
    """Прочитать JSON-справочник моделей; отсутствующий файл даёт пустой словарь."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(name): dict(value)
        for name, value in data.items()
        if isinstance(value, dict)
    }


def _write_json(path: Path, specs: dict[str, dict[str, Any]]) -> None:
    """Записать справочник моделей в UTF-8 с отступами и сортировкой ключей."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(specs, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _ensure_registry_file() -> None:
    """Создать `data/model_specs.json` из seed-файла при первом обращении."""
    if MODEL_SPECS_PATH.exists():
        return
    _write_json(MODEL_SPECS_PATH, _read_json(DEFAULT_MODEL_SPECS_PATH))


def _merge_seed_specs(
    local_specs: dict[str, dict[str, Any]],
    seed_specs: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Слить локальный реестр нормативов с seed-справочником.

    Записи seed-файла (`config/default_model_specs.json`) важнее локальных:
    справочник обновляется вместе с программой, поэтому исправленный
    ресурс печки (`HP LaserJet Pro MFP M521dn`, `HP LaserJet MFP M528` —
    150 000 страниц) и новые модели доходят до уже существующих установок,
    где `data/model_specs.json` был создан из прежней версии seed-файла.
    Модели, зарегистрированные автоматически (`_classify_model`), в
    seed-файле отсутствуют и сохраняются как есть.
    """
    merged = dict(local_specs)
    merged.update(seed_specs)
    return merged


def load_model_specs() -> dict[str, dict[str, Any]]:
    """Прочитать реестр нормативов моделей с приоритетом seed-справочника.

    Если локальный реестр отсутствует, он создаётся копией
    `config/default_model_specs.json`. Пустой или повреждённый JSON
    заменяется содержимым seed-файла, поэтому аналитика всегда получает
    нормативы распространённых моделей HP. Нормативы seed-файла
    перекрывают одноимённые записи локального реестра (`_merge_seed_specs`):
    автоматически зарегистрированные модели остаются, а исправленные
    значения ресурса печки применяются без ручного удаления
    `data/model_specs.json`.
    """
    with _LOCK:
        _ensure_registry_file()
        seed_specs = _read_json(DEFAULT_MODEL_SPECS_PATH)
        return _merge_seed_specs(_read_json(MODEL_SPECS_PATH), seed_specs)


def _match_model(
    specs: dict[str, dict[str, Any]], model_name: str
) -> tuple[str, dict[str, Any]] | None:
    """Найти нормативы модели: точное совпадение, затем токен серии.

    Возвращает пару «ключ реестра + нормативы» либо `None`. При матчинге
    по токену побеждает самый длинный совпавший токен, поэтому
    `HP LaserJet M1536dnf MFP` не путается с серией `M15`.
    """
    lowered = model_name.strip().casefold()
    for name, spec in specs.items():
        if name.strip().casefold() == lowered:
            return name, spec

    compact = _normalize(model_name)
    best: tuple[str, dict[str, Any], int] | None = None
    for name, spec in specs.items():
        for token in _tokens_of(name):
            if not _has_token(compact, token):
                continue
            if best is None or len(token) > best[2]:
                best = (name, spec, len(token))
    if best is None:
        return None
    return best[0], best[1]


def get_or_register_model_spec(model_name: str) -> dict[str, Any]:
    """Вернуть нормативы модели, при необходимости зарегистрировав её.

    Порядок работы:

    1. Точное совпадение названия с реестром без учёта регистра.
    2. Совпадение по токену серии (`521`, `137`, `1536`, `135`, `107`,
       `404`, `428`, `4003`).
    3. Для неизвестной модели уровень определяется эвристиками HP
       (`_classify_model`), нормативы дописываются в
       `data/model_specs.json` и возвращаются вызывающему коду.

    Чтение, поиск и запись выполняются под модульной блокировкой, поэтому
    одновременные обращения из GUI и опроса парка не теряют записи. Для
    пустого названия регистрация не выполняется — возвращаются нормативы
    среднего уровня.
    """
    text = str(model_name or "").strip()
    if not text:
        return _spec_of("mid")

    with _LOCK:
        specs = load_model_specs()
        matched = _match_model(specs, text)
        if matched is not None:
            return dict(matched[1])
        spec = _classify_model(text)
        specs[text] = spec
        _write_json(MODEL_SPECS_PATH, specs)
        return dict(spec)
