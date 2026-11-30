# gui/theme.py
"""Тёмная тема оформления GUI PrintDoctor и стили ttk.Treeview.

Модуль содержит палитру приложения (фон, карточки, разделители, цвета
статусов), порог предупреждения по тонеру, вспомогательные функции выбора
цветов и настройку стиля `ttk.Treeview` для тёмного фона.
"""

from tkinter import ttk

import customtkinter as ctk

# Базовые цвета тёмной темы.
BACKGROUND: str = "#1A1A1A"
SURFACE: str = "#242424"
BORDER: str = "#333333"

# Цвета текста и акцентов.
TEXT_PRIMARY: str = "#E5E7EB"
TEXT_MUTED: str = "#9CA3AF"
ACCENT: str = "#2F80ED"
ACCENT_HOVER: str = "#1F6BD0"

# Цвета строк таблицы парка принтеров.
ROW_BACKGROUND: str = "#1E1E1E"
ROW_ALTERNATE: str = "#2A2A2A"
ROW_SELECTED: str = "#3B4252"
HEADER_BACKGROUND: str = "#2A2A2A"

# Порог уровня тонера (%), при котором ONLINE-принтер даёт предупреждение.
LOW_TONER_THRESHOLD: int = 15

# Палитра статусов: цвет текста и фон бейджа.
STATUS_COLORS: dict[str, dict[str, str]] = {
    "ONLINE": {"text": "#34D399", "bg": "#143624"},
    "OFFLINE": {"text": "#F87171", "bg": "#3F1D24"},
    "NO_ROUTE": {"text": "#FBBF24", "bg": "#3B2814"},
    "WARNING": {"text": "#FBBF24", "bg": "#3B2814"},
}


def configure_appearance() -> None:
    """Включить тёмный режим оформления CustomTkinter."""
    ctk.set_appearance_mode("dark")


def status_colors(status: str) -> dict[str, str]:
    """
    Вернуть цвета текста и фона бейджа для статуса принтера.

    Для неизвестного статуса используется палитра `ONLINE`, чтобы таблица
    и карточки всегда оставались читаемыми.
    """
    return STATUS_COLORS.get(status, STATUS_COLORS["ONLINE"])


def is_warning_state(
    status: str,
    toner_black: float | None,
    has_jam: bool,
    new_errors: list[str],
) -> bool:
    """
    Определить, нужно ли показывать принтер в статусе `WARNING`.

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


def configure_treeview_style() -> None:
    """
    Настроить стиль `ttk.Treeview` под тёмную тему.

    Используется тема `clam` (единственная, которая стабильно принимает
    цвета фона и заголовков в Windows): фон строк `#1E1E1E`, чередование и
    наведение `#2A2A2A`, выделение `#3B4252`, аккуратный заголовок без
    объёмной рамки. Основной шрифт строк — 11 pt, заголовок — 11 pt полужирный,
    высота строки — 28 px для читаемости на 16-дюймовых экранах. Вызывается
    после создания главного окна.
    """
    style = ttk.Style()
    style.theme_use("clam")

    style.configure(
        "Treeview",
        background=ROW_BACKGROUND,
        fieldbackground=ROW_BACKGROUND,
        foreground=TEXT_PRIMARY,
        bordercolor=BORDER,
        borderwidth=0,
        relief="flat",
        rowheight=28,
        font=("Segoe UI", 11),
    )
    style.map(
        "Treeview",
        background=[
            ("selected", ROW_SELECTED),
            ("active", ROW_ALTERNATE),
        ],
        foreground=[("selected", "#FFFFFF")],
    )
    style.configure(
        "Treeview.Heading",
        background=HEADER_BACKGROUND,
        foreground=TEXT_MUTED,
        bordercolor=BORDER,
        borderwidth=0,
        relief="flat",
        padding=(8, 6),
        font=("Segoe UI", 11, "bold"),
    )
    style.map(
        "Treeview.Heading",
        background=[("active", BORDER)],
        relief=[("pressed", "flat"), ("active", "flat")],
    )
