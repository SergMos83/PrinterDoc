# TASK: Stage 2.3 — Persistent User Settings (`data/user_settings.json`), Network Paths & Unsupported Model Flagging

## 1. General Requirements
- Language: Python 3.12, strict type hints (`X | None`, `list[...]`, `dict[...]`).
- First line of every created/modified file must be a relative path comment.
- All modules, classes, and functions must have docstrings in Russian.
- Add `data/user_settings.json` to `.gitignore`.
- Do NOT write or run temporary mock unit-tests or smoke-tests; verify syntax ONLY with `python -m py_compile`.
- Do NOT dump full file contents in chat—output only the list of created/modified files and a brief summary.

## 2. Persistent User Settings (`config/user_settings.py` & `config/settings.py`)
- Create `config/user_settings.py` managing `APP_DIR / "data" / "user_settings.json"` (compatible with PyInstaller `--onedir` standalone builds):
  - `@dataclass(slots=True) class UserSettings`:
    - `db_path: str` (default: `str(APP_DIR / "data" / "printdoctor.db")`)
    - `reports_dir: str` (default: `str(APP_DIR / "reports")`)
    - `offices_file: str` (default: `str(APP_DIR / "data" / "offices.csv")`)
    - `start_octet: int = 50`
    - `scan_count: int = 4`
    - `gentle_delay_min: float = 2.0`
    - `gentle_delay_max: float = 3.5`
  - Functions `load_user_settings() -> UserSettings` and `save_user_settings(settings: UserSettings) -> None`.
- Update `storage/db.py`, `reporting/builder.py`, and `connectors/collector.py` to resolve active `db_path` and `reports_dir` from `load_user_settings()` when explicit paths are not passed.
- **SMB / Network Share Safety in `storage/db.py`:**
  - Detect if `db_path` is a network/UNC path (`str(db_path).startswith(("\\\\", "//"))` or on a network drive): automatically use `PRAGMA journal_mode=DELETE;` and `busy_timeout=15000` instead of `WAL` so SQLite stays safe on shared network folders.

## 3. Unsupported / Incomplete Model Detection (`storage/db.py` & `connectors/collector.py`)
- Add helper `def evaluate_model_support(model: str | None, snapshot: dict[str, Any] | None) -> bool`:
  - Returns `False` if `model` is empty/unknown (`"Неизвестная модель"`), OR if `snapshot` is missing critical telemetry (`page_count` is `None`/0 AND `serial_number` is empty AND `toner` is empty), OR if `model` matches known partial/legacy models lacking counters (e.g., `"137fnw"`, `"135w"`, `"135a"`, `"107a"` when `page_count` is missing).
  - Otherwise returns `True`.
- In `storage/db.py`:
  - Add column `is_supported INTEGER NOT NULL DEFAULT 1` to `devices` (with safe `ALTER TABLE devices ADD COLUMN is_supported INTEGER NOT NULL DEFAULT 1` migration in `init_db`).
  - Update `save_scan_results` to compute and store `is_supported = 1 if evaluate_model_support(...) else 0`.
  - Include `is_supported` in `list_devices()`.
- In `connectors/collector.py` (`export_fleet_to_excel`):
  - Add column **`Поддержка`** (`"ОК"` if supported, `"Требует доработки"` if unsupported) so unsupported models can be filtered in Excel immediately after a fleet scan.

## 4. GUI Integration (`gui/views/settings_dialog.py`, `gui/views/devices_dialog.py`, `gui/app.py`)
- Create `gui/views/settings_dialog.py` (`SettingsDialog(CTkToplevel)`):
  - Allows editing `db_path` (with file/folder browse helper), `reports_dir`, `offices_file`, `start_octet`, `scan_count`, and `gentle_delay_min`/`max`, plus **"Сохранить"** and **"Сбросить по умолчанию"** buttons.
- Add a **"Настройки"** button to the top toolbar in `gui/app.py`.
- In `gui/views/devices_dialog.py`:
  - Add column **`Поддержка`** (`"ОК"` / `"Доработать"`) and a checkbox **"Только неподдерживаемые"** next to the search bar to filter models needing parser improvements.
