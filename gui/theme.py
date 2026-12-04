# gui/theme.py
"""Двухрежимная тема оформления GUI PrintDoctor (`Light` / `Dark`).

Модуль хранит палитру приложения строго в виде пар «светлый/тёмный» цвет
(`(light_hex, dark_hex)`): фоны, карточки, разделители, кнопки акцента и
бейджи статусов `ONLINE`/`WARNING`/`OFFLINE`/`ARCHIVE`. CustomTkinter сам
выбирает нужное значение пары при переключении режима оформления, поэтому
одни и те же константы работают в обеих темах.

Дополнительно модуль умеет:

* загружать PNG-иконки панели навигации в `CTkImage` (`load_icon`) с
  безопасным откатом `None`, если файл иконки отсутствует;
* перекрашивать `ttk.Treeview` и его заголовки при смене темы
  (`apply_treeview_theme`), потому что ttk не понимает пары цветов;
* возвращать разрешённые (одноцветные) значения палитры для ttk-тегов и
  canvas-отрисовки (`resolve`, `row_colors`, `status_colors`).
"""

from __future__ import annotations

from tkinter import ttk
from typing import Any

import customtkinter as ctk
from PIL import Image

from config.settings import ICONS_DIR

# Режимы оформления интерфейса.
MODE_LIGHT: str = "Light"
MODE_DARK: str = "Dark"

# Палитра приложения: (светлая тема, тёмная тема).
BACKGROUND = ("#F1F5F9", "#0F172A")
SURFACE = ("#FFFFFF", "#1B2436")
SURFACE_ALT = ("#E2E8F0", "#232C40")
BORDER = ("#CBD5E1", "#334155")
TEXT_PRIMARY = ("#1E293B", "#F1F5F9")
TEXT_MUTED = ("#64748B", "#94A3B8")
ACCENT = ("#2563EB", "#3B82F6")
ACCENT_HOVER = ("#1D4ED8", "#60A5FA")
ON_ACCENT = ("#FFFFFF", "#FFFFFF")
SUCCESS = ("#047857", "#34D399")
WARNING = ("#B45309", "#FBBF24")
DANGER = ("#B91C1C", "#F87171")

# Цвета строк таблиц `ttk.Treeview`.
ROW_BACKGROUND = ("#FFFFFF", "#1B2436")
ROW_ALTERNATE = ("#F1F5F9", "#222B3D")
ROW_SELECTED = ("#DBEAFE", "#334155")
HEADER_BACKGROUND = ("#E2E8F0", "#232C40")

# Порог уровня тонера (%), при котором ONLINE-принтер даёт предупреждение.
LOW_TONER_THRESHOLD: int = 15

# Индикатор статуса в таблице реестра принтеров.
STATUS_DOT: str = "●"

# Палитра статусов: цвет текста, фон бейджа и короткая русская подпись.
STATUS_COLORS: dict[str, dict[str, Any]] = {
    "ONLINE": {
        "text": ("#047857", "#34D399"),
        "bg": ("#D1FAE5", "#143624"),
        "label": "Онлайн",
    },
    "WARNING": {
        "text": ("#B45309", "#FBBF24"),
        "bg": ("#FEF3C7", "#3B2814"),
        "label": "Требует ТО",
    },
    "OFFLINE": {
        "text": ("#B91C1C", "#F87171"),
        "bg": ("#FEE2E2", "#3F1D24"),
        "label": "Офлайн",
    },
    "ARCHIVE": {
        "text": ("#475569", "#94A3B8"),
        "bg": ("#E2E8F0", "#1F2937"),
        "label": "Архив",
    },
}


def _mode_index(mode: str | None = None) -> int:
    """Вернуть индекс палитры: 0 — светлая тема, 1 — тёмная.

    Если режим не передан, используется текущий режим CustomTkinter,
    поэтому разрешение цветов всегда совпадает с фактическим оформлением.
    """
    value = mode if mode is not None else ctk.get_appearance_mode()
    return 0 if str(value).strip().lower().startswith("light") else 1


def resolve(color: Any, mode: str | None = None) -> str:
    """Разрешить пару `(светлый, тёмный)` в один цвет для выбранного режима.

    Строки и `None` возвращаются без изменений: функция удобна для
    ttk-тегов, canvas-элементов и стилей, где пара цветов недопустима.
    """
    if isinstance(color, (tuple, list)) and len(color) == 2:
        return str(color[_mode_index(mode)])
    return str(color) if color is not None else ""


def current_mode() -> str:
    """Вернуть текущий режим оформления (`Light` или `Dark`)."""
    return MODE_LIGHT if _mode_index() == 0 else MODE_DARK


def apply_appearance(mode: str) -> str:
    """Включить светлую или тёмную тему и вернуть нормализованный режим."""
    normalized = (
        MODE_LIGHT
        if str(mode).strip().lower().startswith("light")
        else MODE_DARK
    )
    ctk.set_appearance_mode(normalized)
    return normalized


def status_colors(status: str, mode: str | None = None) -> dict[str, str]:
    """Вернуть разрешённые цвета текста и фона бейджа статуса принтера.

    Для неизвестного статуса используется палитра `ONLINE`, чтобы таблицы
    и карточки всегда оставались читаемыми.
    """
    palette = STATUS_COLORS.get(status, STATUS_COLORS["ONLINE"])
    return {
        "text": resolve(palette["text"], mode),
        "bg": resolve(palette["bg"], mode),
        "label": str(palette["label"]),
    }


def row_colors(mode: str | None = None) -> dict[str, str]:
    """Вернуть разрешённые цвета строк таблицы для ttk-тегов и canvas."""
    return {
        "row": resolve(ROW_BACKGROUND, mode),
        "alternate": resolve(ROW_ALTERNATE, mode),
        "selected": resolve(ROW_SELECTED, mode),
        "header": resolve(HEADER_BACKGROUND, mode),
        "text": resolve(TEXT_PRIMARY, mode),
        "muted": resolve(TEXT_MUTED, mode),
        "border": resolve(BORDER, mode),
        "surface": resolve(SURFACE, mode),
        "background": resolve(BACKGROUND, mode),
        "accent": resolve(ACCENT, mode),
    }


def load_icon(
    name: str, size: tuple[int, int] = (18, 18)
) -> ctk.CTkImage | None:
    """Загрузить иконку панели навигации в `CTkImage` или вернуть `None`.

    Иконки генерируются скриптом `scripts/build_icons.py` в двух вариантах
    (`*_light.png` и `*_dark.png`), поэтому одна `CTkImage` сразу содержит
    картинки для обеих тем и переключается вместе с оформлением. Если
    файлов нет (сборка без каталога `assets/`), возвращается `None`, и
    кнопка панели показывается без иконки — интерфейс продолжает работать.
    """
    light_path = ICONS_DIR / f"{name}_light.png"
    dark_path = ICONS_DIR / f"{name}_dark.png"
    try:
        with Image.open(light_path) as light_source:
            light_image = light_source.convert("RGBA").copy()
        with Image.open(dark_path) as dark_source:
            dark_image = dark_source.convert("RGBA").copy()
    except (OSError, ValueError):
        return None
    return ctk.CTkImage(
        light_image=light_image, dark_image=dark_image, size=size
    )


def apply_treeview_theme(style: ttk.Style, mode: str) -> None:
    """Перекрасить `ttk.Treeview` и заголовки под выбранную тему.

    Вызывается при старте приложения и при каждом переключении
    «Светлая»/«Тёмная» в окне «Настройки»: тема `clam` — единственная,
    которая стабильно принимает цвета фона и заголовков в Windows.
    Высота строки — 28 px, шрифт строк — 11 pt, заголовок — 11 pt полужирный.
    """
    index = _mode_index(mode)
    style.theme_use("clam")

    style.configure(
        "Treeview",
        background=ROW_BACKGROUND[index],
        fieldbackground=ROW_BACKGROUND[index],
        foreground=TEXT_PRIMARY[index],
        bordercolor=BORDER[index],
        borderwidth=0,
        relief="flat",
        rowheight=28,
        font=("Segoe UI", 11),
    )
    style.map(
        "Treeview",
        background=[
            ("selected", ROW_SELECTED[index]),
            ("active", ROW_ALTERNATE[index]),
        ],
        foreground=[("selected", TEXT_PRIMARY[index])],
    )
    style.configure(
        "Treeview.Heading",
        background=HEADER_BACKGROUND[index],
        foreground=TEXT_MUTED[index],
        bordercolor=BORDER[index],
        borderwidth=0,
        relief="flat",
        padding=(8, 6),
        font=("Segoe UI", 11, "bold"),
    )
    style.map(
        "Treeview.Heading",
        background=[("active", BORDER[index])],
        relief=[("pressed", "flat"), ("active", "flat")],
    )


def is_warning_state(
    status: str,
    toner_black: float | None,
    has_jam: bool,
    new_errors: list[str],
) -> bool:
    """Определить, нужно ли показывать принтер в статусе `WARNING`.

    Предупреждение выставляется только для ONLINE-принтера, если выполнено
    хотя бы одно условие: уровень чёрного тонера ниже `LOW_TONER_THRESHOLD`,
    активное замятие бумаги или есть новые ошибки относительно сохранённого
    снимка (`new_errors`).
    """
    if status != "ONLINE":
        return False
    if new_errors:
        return True
    if has_jam:
        return True
    if toner_black is not None and toner_black < LOW_TONER_THRESHOLD:
        return True
    return False
