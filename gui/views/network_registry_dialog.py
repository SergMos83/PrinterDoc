# gui/views/network_registry_dialog.py
"""Модальное окно «Настройка сетей и реестра» (`NetworkRegistryDialog`).

Модуль объединяет правку реестра офисов `offices.csv` в одном окне:

* верхняя форма (`Код офиса`, `Подсеть / IP`, `Город`, `Адрес`, `Телефон`)
  добавляет новую локацию либо обновляет уже существующую запись;
* кнопка «Подставить локальную сеть» определяет текущую подсеть ПК
  (UDP-«подключением» к `8.8.8.8:80`) и подставляет её в формате
  `192.168.1.0/24`, поэтому реестр заполняется без ручного ввода;
* кнопка «? Справка» открывает окно-подсказку о CIDR, префиксе маски и
  порядке быстрого старта (`RegistryHelpDialog`);
* таблица `ttk.Treeview` показывает все записи реестра: щелчок по строке
  заполняет форму, кнопка «Удалить выбранный» убирает локацию;
* панель инструментов импортирует реестр из Excel, выгружает его обратно
  (с действиями «Открыть файл» / «Открыть папку») и скачивает пустой
  шаблон с листом инструкции.

Все изменения сразу сохраняются в `offices.csv` через
`connectors.registry.save_offices_csv`, после чего вызывается колбэк
`on_registry_changed`: окно «Настройки» перечитывает реестр и обновляет
`ScannerView`. Окно модальное (`grab_set`), `print()` и `input()` не
используются.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tkinter import StringVar, filedialog, messagebox, ttk
from typing import Any

import customtkinter as ctk

from config.user_settings import load_user_settings
from connectors.registry import (
    OfficeLocation,
    create_template_xlsx,
    export_offices_xlsx,
    load_offices_table,
    save_offices_csv,
)
from gui import theme
from gui.views.export_dialog import ExportSuccessDialog

# Прочерк для пустых значений таблицы реестра.
NO_VALUE: str = "—"

# Размеры окна реестра и окна справки.
_WINDOW_SIZE: str = "1040x780"
_MIN_SIZE: tuple[int, int] = (900, 620)
_HELP_SIZE: str = "760x620"

# Задержка захвата фокуса после создания окна, мс.
_MODAL_DELAY_MS: int = 50

# Высота полей ввода и ширина подписи формы.
_ENTRY_HEIGHT: int = 32
_LABEL_WIDTH: int = 110

# Длина маски по умолчанию для автоопределения локальной сети.
_DEFAULT_PREFIX: int = 24

# Колонки таблицы реестра: ключ, заголовок и ширина.
_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "Код офиса", 150),
    ("subnet", "Подсеть / IP", 170),
    ("city", "Город", 150),
    ("address", "Адрес", 300),
    ("phone", "Телефон", 150),
)

# Расширения файлов импорта и экспорта реестра офисов.
_IMPORT_FILETYPES: tuple[tuple[str, str], ...] = (
    ("Excel", "*.xlsx *.xlsm"),
    ("Таблица CSV", "*.csv"),
    ("Все файлы", "*.*"),
)
_EXPORT_FILETYPES: tuple[tuple[str, str], ...] = (("Excel", "*.xlsx"),)


# Строки окна справки: CIDR, префикс маски и быстрый старт.
_HELP_LINES: tuple[str, ...] = (
    "CIDR — запись «адрес сети / префикс маски»: 192.168.1.0/24.",
    "• /24 = 255.255.255.0 — 256 адресов, для опроса берутся .1–.254.",
    "• /25 = 255.255.255.128, /16 = 255.255.0.0 — 65 536 адресов.",
    "• /30 = 255.255.255.252 — 4 адреса: точечные сети и VPN.",
    "• /32 — один адрес с маской 255.255.255.255.",
    ("Префикс — число после «/», то есть количество единиц в маске: "
    "/24 кодирует 24 единицы и 8 нулей."),
    "",
    "Что принимает поле «Подсеть / IP»:",
    "• 192.168.1.0/24 — стандартная запись CIDR;",
    "• 192.168.1.10/24 — адрес хоста приводится к сети 192.168.1.0;",
    "• 192.168.1.0 или 192.168.1. — трактуется как сеть /24;",
    "• 192.168 — трактуется как сеть /16 (192.168.0.0);",
    "• 192,168,10,0 — запятые автоматически заменяются точками.",
    ("Опрос офиса всегда идёт по подсети /24 от адреса сети, поэтому для "
    "сетей крупнее /24 укажите нужный блок вручную."),
    "",
    "Быстрый старт:",
    "1. Нажмите «Подставить локальную сеть» — подсеть этого ПК.",
    "2. Заполните «Код офиса» (пустой код станет NET-01, NET-02 …).",
    "3. Нажмите «Сохранить / Добавить» — запись попадёт в offices.csv.",
    "4. Щелчок по строке таблицы переносит её в форму для правки.",
    "5. «Экспорт в Excel» и «Скачать шаблон Excel» — обмен через Excel.",
    "6. «Импорт из Excel» добавляет новые подсети, не удаляя текущие.",
    "",
    ("После правок окно «Настройки» перечитывает реестр, а «Сканер и "
    "Стенд» сразу показывает новые офисы в мультивыборе."),
)
_HELP_TEXT: str = "\n".join(_HELP_LINES)


def local_subnet_cidr(prefix: int = _DEFAULT_PREFIX) -> str:
    """Определить локальную подсеть компьютера в формате CIDR.

    Адрес интерфейса получается UDP-«подключением» к `8.8.8.8:80`: пакеты
    не отправляются, но операционная система выбирает маршрут по
    умолчанию. Возвращает адрес сети с длиной маски (`192.168.1.0/24`);
    при отсутствии сети сокет выбрасывает `OSError`, при некорректном
    адресе интерфейса — `ValueError`. Адрес APIPA (`169.254.x.x`) тоже
    приводится к сети `/24`: локальный стенд работает и без DHCP.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("8.8.8.8", 80))
        address = probe.getsockname()[0]

    network = ipaddress.IPv4Network(f"{address}/{prefix}", strict=False)
    return f"{network.network_address}/{network.prefixlen}"


class RegistryHelpDialog(ctk.CTkToplevel):
    """Окно-справка о CIDR, префиксе маски и быстром старте реестра."""

    def __init__(self, master: ctk.CTkToplevel) -> None:
        """Создать модальное окно справки с прокручиваемым текстом."""
        super().__init__(master)
        self.title("Справка: сети и реестр")
        self.geometry(_HELP_SIZE)
        self.minsize(600, 420)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 6))
        ctk.CTkLabel(
            header,
            text="Справка: сети и реестр",
            anchor="w",
            font=("Segoe UI", 15, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(side="left")

        self._box = ctk.CTkTextbox(
            self,
            fg_color=theme.SURFACE,
            border_color=theme.BORDER,
            border_width=1,
            wrap="word",
            font=("Segoe UI", 11),
            text_color=theme.TEXT_PRIMARY,
        )
        self._box.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        self._box.insert("1.0", _HELP_TEXT)
        self._box.configure(state="disabled")

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkButton(
            footer,
            text="Понятно",
            width=140,
            height=_ENTRY_HEIGHT,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self.destroy,
        ).pack(side="right")

        self.after(_MODAL_DELAY_MS, self._make_modal)

    def _make_modal(self) -> None:
        """Захватить фокус окна (модальный режим) и поднять его наверх."""
        self.grab_set()
        self.lift()
        self.focus_force()


class NetworkRegistryDialog(ctk.CTkToplevel):
    """Модальное окно «Настройка сетей и реестра» для `offices.csv`."""

    def __init__(
        self,
        master: Any,
        on_registry_changed: Callable[[], None] | None = None,
    ) -> None:
        """Создать окно, загрузить реестр и заполнить таблицу записей.

        `on_registry_changed` вызывается после сохранения реестра и при
        закрытии окна с несохранёнными изменениями: окно «Настройки»
        перечитывает `offices.csv` и обновляет `ScannerView`.
        """
        super().__init__(master)
        self._on_registry_changed = on_registry_changed
        self._settings = load_user_settings()
        self._registry_path = Path(self._settings.offices_file)
        self._offices: list[OfficeLocation] = []
        self._registry_changed: bool = False
        self._help_dialog: RegistryHelpDialog | None = None

        self.title("Настройка сетей и реестра")
        self.geometry(_WINDOW_SIZE)
        self.minsize(*_MIN_SIZE)
        self.configure(fg_color=theme.BACKGROUND)
        self.transient(master)

        self._code_var = StringVar(master=self, value="")
        self._subnet_var = StringVar(master=self, value="")
        self._city_var = StringVar(master=self, value="")
        self._address_var = StringVar(master=self, value="")
        self._phone_var = StringVar(master=self, value="")

        self._build()
        self._reload_offices()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(_MODAL_DELAY_MS, self._make_modal)

    def _make_modal(self) -> None:
        """Захватить фокус окна (модальный режим) и поднять его наверх."""
        self.grab_set()
        self.lift()
        self.focus_force()

    def _build(self) -> None:
        """Собрать шапку, форму ввода, таблицу реестра и нижнюю панель."""
        self._build_header()
        self._build_form()
        self._build_registry()
        self._build_footer()

    def _build_header(self) -> None:
        """Создать заголовок окна и подпись с путём к файлу реестра."""
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 8))
        ctk.CTkLabel(
            header,
            text="Настройка сетей и реестра",
            anchor="w",
            font=("Segoe UI", 16, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text=f"Офисы и подсети для опроса · файл {self._registry_path}",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
            wraplength=980,
        ).pack(anchor="w", pady=(2, 0))

    def _build_form(self) -> None:
        """Создать карточку формы ввода локации и ряд её кнопок."""
        card = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        card.pack(fill="x", padx=16, pady=(0, 10))
        card.grid_columnconfigure(1, weight=1)
        card.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            card,
            text="Локация из формы",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).grid(
            row=0,
            column=0,
            columnspan=4,
            sticky="w",
            padx=14,
            pady=(10, 6),
        )

        fields = (
            ("Код офиса:", self._code_var, 1, 0, "MSK1"),
            ("Подсеть / IP:", self._subnet_var, 1, 2, "192.168.1.0/24"),
            ("Город:", self._city_var, 2, 0, "Москва"),
            ("Адрес:", self._address_var, 2, 2, "ул. Ленина, 1"),
            ("Телефон:", self._phone_var, 3, 0, "доб. 1234"),
        )
        for title, variable, row, column, placeholder in fields:
            self._add_field(card, title, variable, placeholder, row, column)

        buttons = ctk.CTkFrame(card, fg_color="transparent")
        buttons.grid(
            row=4,
            column=0,
            columnspan=4,
            sticky="ew",
            padx=14,
            pady=(8, 12),
        )
        ctk.CTkButton(
            buttons,
            text="Сохранить / Добавить",
            width=190,
            height=_ENTRY_HEIGHT,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT,
            command=self._save_entry,
        ).pack(side="left")
        ctk.CTkButton(
            buttons,
            text="Очистить",
            width=110,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._clear_form,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="Удалить выбранный",
            width=170,
            height=_ENTRY_HEIGHT,
            fg_color=theme.DANGER,
            hover_color=theme.BORDER,
            text_color=theme.ON_ACCENT,
            command=self._delete_selected,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="Подставить локальную сеть",
            width=220,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._use_local_subnet,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="? Справка",
            width=110,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._show_help,
        ).pack(side="left", padx=(8, 0))

    def _add_field(
        self,
        card: ctk.CTkFrame,
        title: str,
        variable: StringVar,
        placeholder: str,
        row: int,
        column: int,
    ) -> None:
        """Добавить в форму подпись и поле ввода в указанную ячейку сетки."""
        ctk.CTkLabel(
            card,
            text=title,
            anchor="e",
            width=_LABEL_WIDTH,
            font=("Segoe UI", 11),
            text_color=theme.TEXT_MUTED,
        ).grid(row=row, column=column, sticky="e", padx=(14, 8), pady=3)
        ctk.CTkEntry(
            card,
            textvariable=variable,
            placeholder_text=placeholder,
            height=_ENTRY_HEIGHT,
            fg_color=theme.BACKGROUND,
            border_color=theme.BORDER,
        ).grid(row=row, column=column + 1, sticky="ew", padx=(0, 14), pady=3)

    def _build_registry(self) -> None:
        """Создать карточку таблицы реестра и панель обмена с Excel."""
        card = ctk.CTkFrame(self, fg_color=theme.SURFACE, corner_radius=10)
        card.pack(fill="both", expand=True, padx=16, pady=(0, 10))

        ctk.CTkLabel(
            card,
            text="Реестр офисов (offices.csv)",
            anchor="w",
            font=("Segoe UI", 13, "bold"),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(10, 4))

        toolbar = ctk.CTkFrame(card, fg_color="transparent")
        toolbar.pack(fill="x", padx=14, pady=(0, 8))
        for title, command, width in (
            ("Импорт из Excel", self._import_excel, 160),
            ("Экспорт в Excel", self._export_excel, 160),
            ("Скачать шаблон Excel", self._download_template, 190),
        ):
            ctk.CTkButton(
                toolbar,
                text=title,
                width=width,
                height=_ENTRY_HEIGHT,
                fg_color=theme.SURFACE_ALT,
                hover_color=theme.BORDER,
                text_color=theme.TEXT_PRIMARY,
                command=command,
            ).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(
            toolbar,
            text="щелчок по строке переносит запись в форму",
            anchor="e",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        ).pack(side="right")

        table_frame = ctk.CTkFrame(card, fg_color="transparent")
        table_frame.pack(fill="both", expand=True, padx=14, pady=(0, 12))

        self._tree = ttk.Treeview(
            table_frame,
            columns=tuple(key for key, _title, _width in _COLUMNS),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in _COLUMNS:
            self._tree.heading(key, text=title, anchor="w")
            self._tree.column(
                key,
                width=width,
                minwidth=90,
                anchor="w",
                stretch=key == "address",
            )
        self._apply_tree_colors()
        self._tree.pack(side="left", fill="both", expand=True)
        self._tree.bind("<<TreeviewSelect>>", self._on_row_selected)

        scrollbar = ctk.CTkScrollbar(table_frame, command=self._tree.yview)
        scrollbar.pack(side="right", fill="y", padx=(4, 0))
        self._tree.configure(yscrollcommand=scrollbar.set)

    def _build_footer(self) -> None:
        """Создать нижнюю панель со строкой состояния и кнопкой «Закрыть»."""
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(fill="x", padx=16, pady=(0, 14))
        self._status_label = ctk.CTkLabel(
            footer,
            text="",
            anchor="w",
            justify="left",
            font=("Segoe UI", 10),
            text_color=theme.TEXT_MUTED,
        )
        self._status_label.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            footer,
            text="Закрыть",
            width=120,
            height=_ENTRY_HEIGHT,
            fg_color=theme.SURFACE_ALT,
            hover_color=theme.BORDER,
            text_color=theme.TEXT_PRIMARY,
            command=self._on_close,
        ).pack(side="right")

    def _apply_tree_colors(self) -> None:
        """Перекрасить чередование строк таблицы под текущую тему."""
        colors = theme.row_colors()
        self._tree.tag_configure("even", background=colors["alternate"])

    @property
    def _start_dir(self) -> str:
        """Вернуть существующий каталог реестра для окон выбора файла."""
        directory = self._registry_path.parent
        return str(directory if directory.is_dir() else Path.cwd())

    def _reload_offices(self) -> None:
        """Перечитать реестр офисов с диска и перерисовать таблицу."""
        try:
            offices = load_offices_table(self._registry_path)
        except (OSError, ValueError) as exc:
            self._offices = []
            self._render_table()
            self._set_status(f"Реестр офисов: {exc}", error=True)
            return
        self._offices = offices
        self._render_table()

    def _render_table(self) -> None:
        """Показать все записи реестра в таблице окна."""
        children = self._tree.get_children()
        if children:
            self._tree.delete(*children)

        for index, office in enumerate(self._offices):
            tags: tuple[str, ...] = ("even",) if index % 2 else ()
            self._tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    office.code or NO_VALUE,
                    office.subnet or NO_VALUE,
                    office.city or NO_VALUE,
                    office.address or NO_VALUE,
                    office.phone or NO_VALUE,
                ),
                tags=tags,
            )
        self._set_status(
            f"Записей в реестре: {len(self._offices)} · {self._registry_path}"
        )
    def _save_entry(self) -> None:
        """Добавить локацию из формы либо обновить существующую запись.

        Запись ищется по коду офиса, затем по адресу сети: повторное
        сохранение той же подсети обновляет контактные данные, а не
        создаёт дубликат строки в `offices.csv`.
        """
        try:
            office = OfficeLocation(
                code=self._code_var.get(),
                subnet=self._subnet_var.get(),
                phone=self._phone_var.get(),
                city=self._city_var.get(),
                address=self._address_var.get(),
            )
        except ValueError as exc:
            messagebox.showerror("Настройка сетей", str(exc), parent=self)
            return

        index = self._index_of(office)
        updated = list(self._offices)
        if index is None:
            updated.append(office)
            action = "добавлена"
            selected = len(updated) - 1
        else:
            updated[index] = office
            action = "обновлена"
            selected = index

        if not self._store(updated):
            return
        self._set_status(
            f"Локация {office.code} {action} · записей: "
            f"{len(self._offices)} · {self._registry_path}"
        )
        self._select_index(selected)

    def _index_of(self, office: OfficeLocation) -> int | None:
        """Найти индекс записи реестра по коду офиса, затем по сети."""
        for index, item in enumerate(self._offices):
            if item.code.upper() == office.code.upper():
                return index
        for index, item in enumerate(self._offices):
            if item.subnet == office.subnet:
                return index
        return None

    def _select_index(self, index: int) -> None:
        """Выделить строку таблицы по индексу записи реестра."""
        iid = str(index)
        if not self._tree.exists(iid):
            return
        self._tree.selection_set(iid)
        self._tree.focus(iid)
        self._tree.see(iid)

    def _selected_index(self) -> int | None:
        """Вернуть индекс выбранной строки таблицы реестра."""
        selection = self._tree.selection()
        if not selection:
            return None
        try:
            index = int(selection[0])
        except ValueError:
            return None
        if 0 <= index < len(self._offices):
            return index
        return None

    def _selected_office(self) -> OfficeLocation | None:
        """Вернуть локацию, выбранную в таблице реестра."""
        index = self._selected_index()
        if index is None:
            return None
        return self._offices[index]

    def _on_row_selected(self, _event: Any = None) -> None:
        """Заполнить форму данными выбранной строки реестра."""
        office = self._selected_office()
        if office is None:
            return
        self._code_var.set(office.code)
        self._subnet_var.set(office.subnet)
        self._city_var.set(office.city)
        self._address_var.set(office.address)
        self._phone_var.set(office.phone)
        self._set_status(
            f"Выбрана локация {office.code} · {office.subnet}"
        )

    def _clear_form(self) -> None:
        """Очистить поля формы и снять выделение таблицы."""
        for variable in (
            self._code_var,
            self._subnet_var,
            self._city_var,
            self._address_var,
            self._phone_var,
        ):
            variable.set("")
        selection = self._tree.selection()
        if selection:
            self._tree.selection_remove(*selection)
        self._set_status("Форма очищена — введите данные новой локации")

    def _use_local_subnet(self) -> None:
        """Подставить в форму текущую локальную подсеть компьютера."""
        try:
            subnet = local_subnet_cidr()
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                "Настройка сетей",
                f"Не удалось определить локальную сеть: {exc}",
                parent=self,
            )
            return
        self._subnet_var.set(subnet)
        self._set_status(f"Подставлена локальная сеть: {subnet}")

    def _delete_selected(self) -> None:
        """Удалить выбранную строку реестра после подтверждения."""
        index = self._selected_index()
        if index is None:
            self._set_status("Выберите строку реестра для удаления", True)
            return

        office = self._offices[index]
        if not messagebox.askyesno(
            "Настройка сетей",
            f"Удалить локацию {office.code} ({office.subnet})?",
            parent=self,
        ):
            return

        updated = list(self._offices)
        updated.pop(index)
        if not self._store(updated):
            return
        self._clear_form()
        self._set_status(
            f"Локация {office.code} удалена · записей: {len(self._offices)}"
        )

    def _import_excel(self) -> None:
        """Добавить в реестр локации из выбранного Excel-файла.

        Текущие записи не удаляются: добавляются только подсети, которых
        ещё нет в реестре, поэтому импорт безопасен для накопленных
        контактов. Итог показывает, сколько строк добавлено и пропущено.
        """
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Импорт реестра офисов из Excel",
            initialdir=self._start_dir,
            filetypes=_IMPORT_FILETYPES,
        )
        if not chosen:
            return

        try:
            imported = load_offices_table(Path(chosen))
        except (OSError, ValueError) as exc:
            self._set_status(f"Импорт не выполнен: {exc}", error=True)
            return
        if not imported:
            self._set_status(
                "В выбранном файле нет корректных записей", error=True
            )
            return

        updated = list(self._offices)
        known = {office.subnet for office in updated}
        added = 0
        for office in imported:
            if office.subnet in known:
                continue
            known.add(office.subnet)
            updated.append(office)
            added += 1

        if not self._store(updated):
            return
        self._set_status(
            f"Импорт: добавлено {added}, пропущено {len(imported) - added} "
            f"· записей: {len(self._offices)}"
        )

    def _export_excel(self) -> None:
        """Выгрузить реестр офисов в XLSX и показать окно действий."""
        if not self._offices:
            self._set_status("Реестр пуст — нечего выгружать", error=True)
            return

        default_name = f"offices_{datetime.now():%Y-%m-%d_%H-%M}.xlsx"
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="Экспорт реестра офисов в Excel",
            initialdir=self._start_dir,
            initialfile=default_name,
            defaultextension=".xlsx",
            filetypes=_EXPORT_FILETYPES,
        )
        if not chosen:
            return

        path = Path(chosen)
        try:
            export_offices_xlsx(path, self._offices)
        except OSError as exc:
            self._set_status(f"Экспорт не выполнен: {exc}", error=True)
            return
        self._set_status(f"Реестр выгружен: {path}")
        ExportSuccessDialog(self, path)

    def _download_template(self) -> None:
        """Сохранить XLSX-шаблон реестра и предложить открыть файл."""
        default_path = self._registry_path.parent / "offices_template.xlsx"
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="Скачать шаблон реестра офисов",
            initialdir=self._start_dir,
            initialfile=default_path.name,
            defaultextension=".xlsx",
            filetypes=_EXPORT_FILETYPES,
        )
        if not chosen:
            return

        path = Path(chosen)
        try:
            create_template_xlsx(path)
        except OSError as exc:
            self._set_status(f"Шаблон не сохранён: {exc}", error=True)
            return
        self._set_status(f"Шаблон сохранён: {path}")
        ExportSuccessDialog(self, path)

    def _show_help(self) -> None:
        """Открыть окно справки о CIDR и быстром старте."""
        dialog = self._help_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_force()
            return
        self._help_dialog = RegistryHelpDialog(self)

    def _store(self, offices: list[OfficeLocation]) -> bool:
        """Сохранить реестр в `offices.csv` и обновить таблицу окна.

        При ошибке записи (`OSError`) список записей окна остаётся
        прежним: пользователь видит сообщение и может повторить действие.
        После успешной записи зависимые представления перечитывают файл.
        """
        try:
            save_offices_csv(offices, self._registry_path)
        except OSError as exc:
            self._set_status(
                f"Не удалось сохранить реестр: {exc}", error=True
            )
            return False

        self._offices = offices
        self._render_table()
        self._registry_changed = True
        self._notify_changed()
        return True

    def _notify_changed(self) -> None:
        """Сообщить окну «Настройки», что реестр офисов изменился.

        Колбэк вызывается один раз на пачку изменений: флаг сбрасывается,
        поэтому закрытие окна без новых правок не повторяет перезагрузку.
        """
        if not self._registry_changed:
            return
        self._registry_changed = False
        if callable(self._on_registry_changed):
            self._on_registry_changed()

    def _on_close(self) -> None:
        """Закрыть окно, передав в «Настройки» последние изменения."""
        self._notify_changed()
        self.destroy()

    def _set_status(self, text: str, error: bool = False) -> None:
        """Показать результат операции в нижней строке окна."""
        color = (
            theme.status_colors("OFFLINE")["text"]
            if error
            else theme.TEXT_MUTED
        )
        self._status_label.configure(text=text, text_color=color)

    def apply_theme(self) -> None:
        """Обновить цвета чередования строк после смены темы."""
        self._apply_tree_colors()
