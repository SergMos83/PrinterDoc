# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-спецификация портативного релиза PrintDoctor (`--onedir`).

Сборка повторяет разделение каталогов из `config/settings.py`: в `_internal/`
попадают только read-only ресурсы (`assets/` с иконками и
`config/default_model_specs.json`), а изменяемые данные пользователя
(`data/printdoctor.db`, `data/user_settings.json`, `data/offices.csv`,
`data/manuals.db`, `manuals/*.pdf`, `reports/*`) создаются рядом с `.exe`
при первом запуске и в дистрибутив не включаются.

Сборка: `pyinstaller --clean --noconfirm PrintDoctor.spec`.
Результат: `dist/PrintDoctor/PrintDoctor.exe` (`--onedir`, без консольного
окна) с иконкой `assets/icons/app_icon.ico`.
"""

import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# Корень проекта: от него считаются `pathex` и пути к ресурсам.
PROJECT_ROOT = Path(SPECPATH).resolve()

# --- Read-only ресурсы приложения (`RESOURCE_DIR`) -------------------------
datas: list[tuple[str, str]] = [
    (str(PROJECT_ROOT / "assets"), "assets"),
    (str(PROJECT_ROOT / "config" / "default_model_specs.json"), "config"),
]
datas += collect_data_files("customtkinter")

# Каталоги изменяемых данных пользователя, которые не входят в дистрибутив.
# Исключаются только пути первого уровня от корня проекта, поэтому
# вложенные ресурсы (`assets/...`, `config/...`) остаются в сборке.
# `manuals` — папка PDF-мануалов Этапа 3.0 рядом с `.exe`.
_USER_DATA_ROOTS: tuple[str, ...] = ("data", "reports", "manuals")

# Префиксы путей первого уровня (`data/`, `reports/`) для проверки вложенных
# файлов этих каталогов.
_USER_DATA_PREFIXES: tuple[str, ...] = tuple(
    f"{root}/" for root in _USER_DATA_ROOTS
)


def _is_user_data(source: str) -> bool:
    """Проверить, что ресурс относится к данным пользователя.

    `source` — абсолютный путь из `datas`; сравнивается путь относительно
    корня проекта, поэтому пакеты из `site-packages`
    (`collect_data_files('customtkinter')`) никогда не отбрасываются.
    Исключаются только каталоги изменяемых данных в корне проекта
    (`data`, `reports`, `manuals`) и их содержимое: вложенные каталоги
    ресурсов (`assets/...`, `config/...`) при любом совпадении имён не
    фильтруются, а папка PDF-мануалов остаётся внешней — рядом с `.exe`.
    """
    try:
        relative = Path(source).resolve().relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return False
    lowered = relative.lower().strip("/")
    if not lowered:
        return False
    return lowered in _USER_DATA_ROOTS or lowered.startswith(
        _USER_DATA_PREFIXES
    )


datas = [entry for entry in datas if not _is_user_data(entry[0])]

# --- Скрытые импорты ------------------------------------------------------
# `defusedxml` разбирает XML EWS, `openpyxl` — Excel-реестр и сводки,
# `PIL` — иконки интерфейса, `aiohttp`/`pysnmp` — сетевой опрос принтеров,
# `connectors.snmp_printer_mib` — универсальный сбор по Printer-MIB v2
# (RFC 3805: тонер, барабан, MAC, активные ошибки консоли у Kyocera,
# Brother, Canon, Pantum, Xerox и Ricoh),
# `pypdf` — постраничное чтение PDF-мануалов (`storage/manuals_db.py`).
hiddenimports: list[str] = [
    "customtkinter",
    "defusedxml",
    "defusedxml.ElementTree",
    "openpyxl",
    "PIL",
    "PIL.Image",
    "PIL.ImageTk",
    "aiohttp",
    "pysnmp",
    "pysnmp.hlapi.v3arch.asyncio",
    "connectors.snmp_printer_mib",
    "pypdf",
    "pypdf.errors",
]
hiddenimports += collect_submodules("pysnmp.hlapi")
if importlib.util.find_spec("aiohpprinter") is not None:
    hiddenimports += collect_submodules("aiohpprinter")

# --- Сборка ---------------------------------------------------------------
a = Analysis(
    [str(PROJECT_ROOT / "gui" / "app.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PrintDoctor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(PROJECT_ROOT / "assets" / "icons" / "app_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="PrintDoctor",
)
