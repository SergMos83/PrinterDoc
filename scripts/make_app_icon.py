# scripts/make_app_icon.py
"""Подготовка иконки приложения PrintDoctor из PNG-логотипа пользователя.

Скрипт однократно конвертирует исходную картинку из `assets/icons/`
(файл `image_*.png` или `logo*.png`) в два файла, которые читает GUI:

* `assets/icons/app_icon.ico` — многослойная иконка Windows (16, 32, 48 и
  256 px) для заголовка окна и панели задач;
* `assets/icons/logo_32.png` — мини-логотип 32×32 px для заголовка боковой
  панели.

Светлый фон по краям картинки вырезается flood-fill, прозрачность
сохраняется. Если оба файла уже собраны и не старше исходника, скрипт
ничего не делает, поэтому его можно безопасно запускать повторно.

Запуск: `python scripts/make_app_icon.py` (пересборка — `--force`).
"""

from __future__ import annotations

import sys
from argparse import ArgumentParser
from collections import deque
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PIL import Image  # noqa: E402

from config.settings import (  # noqa: E402
    APP_ICON_FILE,
    APP_LOGO_FILE,
    ICONS_DIR,
)

# Размеры слоёв многослойной иконки Windows, px.
ICO_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (32, 32),
    (48, 48),
    (256, 256),
)

# Размер мини-логотипа боковой панели, px.
LOGO_SIZE: tuple[int, int] = (32, 32)

# Имена PNG-файлов в `assets/icons/`, которые могут быть логотипом пользователя.
_SOURCE_GLOBS: tuple[str, ...] = ("image_*.png", "logo*.png")

# Дополнительные исходники: сырой логотип и картинка из `scripts/`.
_EXTRA_SOURCES: tuple[Path, ...] = (
    PROJECT_ROOT / "assets" / "logo_raw.png",
    PROJECT_ROOT / "scripts" / "ico.jpg",
)

# Порог «светлого» фона при вырезании краёв (0–255).
_LIGHT_THRESHOLD: int = 240


def _remove_outer_light_background(
    image: Image.Image, threshold: int = _LIGHT_THRESHOLD
) -> Image.Image:
    """Убрать внешний светлый фон по краям картинки в прозрачность (flood-fill)."""
    rgba = image.convert("RGBA")
    width, height = rgba.size
    pixels = rgba.load()
    if pixels is None:
        return rgba

    visited: set[tuple[int, int]] = set()
    queue: deque[tuple[int, int]] = deque()

    def is_light(x: int, y: int) -> bool:
        r, g, b, a = pixels[x, y]
        if a < 10:
            return True
        return r >= threshold and g >= threshold and b >= threshold

    for x in range(width):
        for y in (0, height - 1):
            if is_light(x, y) and (x, y) not in visited:
                visited.add((x, y))
                queue.append((x, y))

    for y in range(height):
        for x in (0, width - 1):
            if is_light(x, y) and (x, y) not in visited:
                visited.add((x, y))
                queue.append((x, y))

    while queue:
        cx, cy = queue.popleft()
        pixels[cx, cy] = (255, 255, 255, 0)
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < width and 0 <= ny < height and (nx, ny) not in visited:
                if is_light(nx, ny):
                    visited.add((nx, ny))
                    queue.append((nx, ny))

    return rgba


def _make_square_centered(image: Image.Image) -> Image.Image:
    """Обрезать прозрачные края и вписать изображение в квадратный холст."""
    bbox = image.getbbox()
    cropped = image.crop(bbox) if bbox else image
    side = max(cropped.width, cropped.height)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    offset_x = (side - cropped.width) // 2
    offset_y = (side - cropped.height) // 2
    canvas.paste(cropped, (offset_x, offset_y), cropped)
    return canvas


def _find_source() -> Path | None:
    """Найти самый свежий исходный логотип в `assets/icons/` либо fallback.

    Собственные результаты скрипта (`app_icon.ico`, `logo_32.png`) из
    поиска исключаются, чтобы повторный запуск не конвертировал их самих.
    Если PNG-логотипа в `assets/icons/` нет, проверяются дополнительные
    пути `_EXTRA_SOURCES`.
    """
    excluded = {APP_ICON_FILE.name, APP_LOGO_FILE.name}
    candidates: list[Path] = []
    if ICONS_DIR.is_dir():
        for pattern in _SOURCE_GLOBS:
            candidates.extend(
                path
                for path in ICONS_DIR.glob(pattern)
                if path.is_file() and path.name not in excluded
            )
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_mtime)
    for path in _EXTRA_SOURCES:
        if path.is_file():
            return path
    return None


def _is_up_to_date(source: Path) -> bool:
    """Проверить, что обе иконки собраны из более свежего исходника."""
    if not APP_ICON_FILE.is_file() or not APP_LOGO_FILE.is_file():
        return False
    source_time = source.stat().st_mtime
    return (
        APP_ICON_FILE.stat().st_mtime >= source_time
        and APP_LOGO_FILE.stat().st_mtime >= source_time
    )


def build_icons(source: Path | None = None, force: bool = False) -> list[Path]:
    """Сконвертировать логотип в многослойный `.ico` и мини-PNG 32×32.

    Прозрачные края сохраняются: светлый фон вырезается flood-fill, а
    картинка вписывается в квадратный холст. Возвращает список созданных
    файлов; пустой список означает, что иконки уже актуальны.
    """
    raw_source = source if source is not None else _find_source()
    if raw_source is None:
        raise FileNotFoundError(
            "Исходный логотип не найден: положите image_*.png или "
            f"logo*.png в {ICONS_DIR}"
        )
    if not force and _is_up_to_date(raw_source):
        return []

    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    with Image.open(raw_source) as opened:
        cleaned = _remove_outer_light_background(opened.convert("RGBA"))
    square = _make_square_centered(cleaned)

    square.save(APP_ICON_FILE, format="ICO", sizes=ICO_SIZES)
    mini = square.resize(LOGO_SIZE, Image.Resampling.LANCZOS)
    mini.save(APP_LOGO_FILE, format="PNG", optimize=True)
    return [APP_ICON_FILE, APP_LOGO_FILE]


def main() -> None:
    """Найти исходник, подготовить иконки и напечатать результат."""
    parser = ArgumentParser(
        description="Подготовка иконки приложения PrintDoctor"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="пересобрать иконки даже при актуальных файлах",
    )
    args = parser.parse_args()

    written = build_icons(_find_source(), force=args.force)
    if not written:
        print(
            f"Иконки уже актуальны: {APP_ICON_FILE} и {APP_LOGO_FILE}"
        )
        return
    for path in written:
        print(f"Создан файл: {path}")


if __name__ == "__main__":
    main()
