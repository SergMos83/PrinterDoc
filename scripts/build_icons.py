# scripts/build_icons.py
"""Генерация PNG-иконок панели навигации PrintDoctor.

Скрипт рисует минималистичные линейные иконки размером 20×20 px
библиотекой Pillow (`PIL.Image`, `PIL.ImageDraw`) в двух вариантах
оформления и складывает их в `assets/icons/`:

* `*_light.png` — тёмный штрих `#1E293B` для светлой темы;
* `*_dark.png` — светлый штрих `#F1F5F9` для тёмной темы.

Иконки рисуются на увеличенном холсте (суперсэмплинг) и уменьшаются
фильтром Ланцоша, поэтому линии остаются гладкими и чёткими. Каталог
назначения берётся из `config.settings.ICONS_DIR`.

Запуск: `python scripts/build_icons.py`. Скрипт только создаёт файлы
и печатает их список, сетевые операции не выполняются.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageDraw

# Корень проекта добавляется в sys.path, чтобы работал импорт `config.settings`
# при запуске файла напрямую: `python scripts/build_icons.py`.
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import ICONS_DIR  # noqa: E402

# Итоговый размер иконки в пикселях и коэффициент суперсэмплинга.
ICON_SIZE: int = 20
SUPERSAMPLE: int = 8
CANVAS: int = ICON_SIZE * SUPERSAMPLE

# Толщина штриха: ~1,5 px итоговой иконки.
STROKE: int = round(1.5 * SUPERSAMPLE)

# Цвета штриха для светлой и тёмной темы оформления.
STROKE_LIGHT_THEME: str = "#1E293B"
STROKE_DARK_THEME: str = "#F1F5F9"

# Варианты файлов: суффикс имени и цвет штриха.
_VARIANTS: tuple[tuple[str, str], ...] = (
    ("light", STROKE_LIGHT_THEME),
    ("dark", STROKE_DARK_THEME),
)

# Функция отрисовки одной иконки: холст и цвет штриха.
Drawer = Callable[[ImageDraw.ImageDraw, str], None]


def _scale(value: float) -> float:
    """Перевести координату итоговой иконки (0–20) в координату холста."""
    return value * SUPERSAMPLE


def _box(
    x1: float, y1: float, x2: float, y2: float
) -> tuple[float, float, float, float]:
    """Перевести прямоугольник итоговой иконки в прямоугольник холста."""
    return (_scale(x1), _scale(y1), _scale(x2), _scale(y2))


def _polyline(
    draw: ImageDraw.ImageDraw,
    points: list[tuple[float, float]],
    color: str,
    width: int = STROKE,
) -> None:
    """Нарисовать ломаную линию со скруглёнными стыками."""
    draw.line(
        [(_scale(x), _scale(y)) for x, y in points],
        fill=color,
        width=width,
        joint="curve",
    )


def _line(
    draw: ImageDraw.ImageDraw,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    color: str,
    width: int = STROKE,
) -> None:
    """Нарисовать одиночный прямолинейный штрих."""
    draw.line(
        [(_scale(x1), _scale(y1)), (_scale(x2), _scale(y2))],
        fill=color,
        width=width,
    )


def _circle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    color: str,
    width: int = STROKE,
) -> None:
    """Нарисовать контур окружности заданного радиуса."""
    draw.ellipse(
        _box(cx - radius, cy - radius, cx + radius, cy + radius),
        outline=color,
        width=width,
    )


def _rect(
    draw: ImageDraw.ImageDraw,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    color: str,
    radius: float = 0.0,
    width: int = STROKE,
) -> None:
    """Нарисовать контур прямоугольника (со скруглением при `radius` > 0)."""
    if radius > 0:
        draw.rounded_rectangle(
            _box(x1, y1, x2, y2),
            radius=_scale(radius),
            outline=color,
            width=width,
        )
        return
    draw.rectangle(_box(x1, y1, x2, y2), outline=color, width=width)


def _arc(
    draw: ImageDraw.ImageDraw,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    start: float,
    end: float,
    color: str,
    width: int = STROKE,
) -> None:
    """Нарисовать дугу окружности в границах прямоугольника."""
    draw.arc(
        _box(x1, y1, x2, y2), start=start, end=end, fill=color, width=width
    )


def _draw_registry(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Реестр принтеров: три строки списка с маркерами."""
    for row in (5.0, 10.0, 15.0):
        _circle(draw, 4.0, row, 1.3, color)
        _line(draw, 7.5, row, 17.0, row, color)


def _draw_scanner(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Сканер и стенд: корпус устройства с листом документа."""
    _rect(draw, 3.5, 8.0, 16.5, 16.5, color, radius=1.5)
    _line(draw, 7.0, 13.0, 13.0, 13.0, color)
    _polyline(draw, [(7.0, 8.0), (7.0, 3.5), (13.0, 3.5), (13.0, 8.0)], color)


def _draw_analytics(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Аналитика: три столбца диаграммы на базовой линии."""
    _line(draw, 3.5, 16.5, 16.5, 16.5, color)
    _line(draw, 6.0, 16.0, 6.0, 11.0, color)
    _line(draw, 10.0, 16.0, 10.0, 6.5, color)
    _line(draw, 14.0, 16.0, 14.0, 9.0, color)


def _draw_settings(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Настройки: два ползунка с регуляторами."""
    _line(draw, 3.5, 6.5, 16.5, 6.5, color)
    _circle(draw, 8.0, 6.5, 1.8, color)
    _line(draw, 3.5, 14.0, 16.5, 14.0, color)
    _circle(draw, 13.0, 14.0, 1.8, color)


def _draw_search(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Поиск: лупа с рукояткой."""
    _circle(draw, 8.5, 8.5, 4.8, color)
    _line(draw, 12.2, 12.2, 16.5, 16.5, color)


def _draw_export(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Экспорт: контейнер и стрелка выгрузки вверх."""
    _polyline(draw, [(3.5, 10.5), (3.5, 16.5), (16.5, 16.5), (16.5, 10.5)], color)
    _line(draw, 10.0, 13.5, 10.0, 4.0, color)
    _polyline(draw, [(6.8, 7.0), (10.0, 4.0), (13.2, 7.0)], color)


def _draw_stop(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Остановка: скруглённый квадрат."""
    _rect(draw, 4.0, 4.0, 16.0, 16.0, color, radius=2.5)


def _draw_refresh(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Обновление: круговая стрелка."""
    _arc(draw, 4.0, 4.0, 16.0, 16.0, 35.0, 310.0, color)
    _polyline(draw, [(13.2, 3.2), (15.6, 6.4), (11.8, 7.2)], color)


def _draw_wrench(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Сервис: гаечный ключ."""
    _line(draw, 4.5, 15.5, 11.0, 9.0, color)
    _arc(draw, 9.5, 2.5, 16.5, 9.5, 130.0, 400.0, color)
    _line(draw, 10.0, 8.5, 11.0, 9.0, color)


def _draw_archive(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Архив: контейнер с крышкой и ручкой."""
    _rect(draw, 4.0, 8.0, 16.0, 16.5, color, radius=1.2)
    _line(draw, 3.0, 5.5, 17.0, 5.5, color)
    _line(draw, 8.0, 11.5, 12.0, 11.5, color)


def _draw_printer(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Принтер: корпус, лоток и лист бумаги."""
    _rect(draw, 3.5, 8.5, 16.5, 16.5, color, radius=1.5)
    _polyline(draw, [(7.0, 8.5), (7.0, 3.5), (13.0, 3.5), (13.0, 8.5)], color)
    _line(draw, 7.0, 12.5, 13.0, 12.5, color)


def _draw_folder(draw: ImageDraw.ImageDraw, color: str) -> None:
    """Папка: контур каталога с язычком."""
    _polyline(
        draw,
        [
            (3.0, 16.5),
            (3.0, 6.0),
            (8.5, 6.0),
            (10.5, 8.5),
            (17.0, 8.5),
            (17.0, 16.5),
            (3.0, 16.5),
        ],
        color,
    )


# Состав иконок: имя файла без суффикса темы и функция отрисовки.
_ICONS: dict[str, Drawer] = {
    "registry": _draw_registry,
    "scanner": _draw_scanner,
    "analytics": _draw_analytics,
    "settings": _draw_settings,
    "search": _draw_search,
    "export": _draw_export,
    "stop": _draw_stop,
    "refresh": _draw_refresh,
    "wrench": _draw_wrench,
    "archive": _draw_archive,
    "printer": _draw_printer,
    "folder": _draw_folder,
}


def render_icon(drawer: Drawer, color: str) -> Image.Image:
    """Нарисовать иконку на увеличенном холсте и уменьшить до 20×20 px.

    Суперсэмплинг сглаживает тонкие штрихи: холст `160×160` уменьшается
    фильтром Ланцоша до итоговых `20×20` пикселей, поэтому линии остаются
    чёткими на экранах с высоким DPI.
    """
    canvas = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    drawer(draw, color)
    resampling = getattr(Image, "Resampling", Image)
    return canvas.resize((ICON_SIZE, ICON_SIZE), resampling.LANCZOS)


def main() -> None:
    """Сгенерировать все PNG-иконки и напечатать список созданных файлов."""
    ICONS_DIR.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for name, drawer in _ICONS.items():
        for suffix, color in _VARIANTS:
            path = ICONS_DIR / f"{name}_{suffix}.png"
            render_icon(drawer, color).save(
                path, format="PNG", optimize=True
            )
            written.append(path)

    print(f"Иконки сгенерированы: {len(written)} файлов в {ICONS_DIR}")
    for path in written:
        print(f" · {path.name}")


if __name__ == "__main__":
    main()
