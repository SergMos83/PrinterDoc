# TASK: Stage 2.8 — Sidebar UI Redesign, Native Canvas Analytics & Unified Printer Card

## Objective
Refactor the desktop GUI from scattered modal dialogs into a modern, theme-aware (`Light`/`Dark`) single-window application with a left navigation sidebar, 4 core views (`Реестр принтеров`, `Сканер и Стенд`, `Аналитика и Отчёты`, `Настройки`), native `CTkCanvas` visualizations, auto-generated `Pillow` icons, and a unified `PrinterCardDialog`.

## Strict Rules
1. Language: All Python docstrings, comments, and UI labels MUST be in **Russian**.
2. Verification: Do NOT write temporary test scripts and do NOT launch the GUI. You MAY run `python scripts/build_icons.py` once to generate `assets/icons/*.png`. Verify all Python files ONLY via `python -m py_compile`.
3. Output: Do NOT dump full file contents in chat. Output only the list of modified/created files and a brief summary.
4. Git & Changelog (`docs/RULES.md` #10): Track `assets/icons/*.png` in Git. Prepend 1–2 Russian bullet lines to `CHANGELOG.md` (keep max 12 latest entries), verify `git status --short` contains no sensitive/ignored files (`data/offices.csv`, `data/user_settings.json`, `data/model_specs.json`, `data/*.db`, `reports/*`), then run `git add -A`, `git commit -m "feat(stage-2.8): sidebar UI redesign, canvas analytics, printer card"`, and `git push`.

## Before Coding
Read `config/settings.py`, `config/user_settings.py`, `storage/db.py`, `connectors/collector.py`, `connectors/registry.py`, `connectors/raw_print.py`, `gui/app.py`, and existing `gui/views/*.py` to preserve all backend integrations and signatures.

## Requirements

### 1. Theme System & Icon Generator (`gui/theme.py`, `scripts/build_icons.py`, `config/settings.py`)
- In `config/settings.py`, define `ASSETS_DIR = APP_DIR / "assets"` and `ICONS_DIR = ASSETS_DIR / "icons"`.
- Create `scripts/build_icons.py` using `Pillow` (`PIL.Image`, `PIL.ImageDraw`) to generate crisp `20x20` px minimalist line icons in two color variants (`*_light.png` dark stroke `#1E293B` for light theme, `*_dark.png` light stroke `#F1F5F9` for dark theme) inside `assets/icons/`:
  - `registry`, `scanner`, `analytics`, `settings`, `search`, `export`, `stop`, `refresh`, `wrench`, `archive`, `printer`, `folder`.
  - Run `python scripts/build_icons.py` to generate the PNG files.
- Create `gui/theme.py`:
  - Define color palette strictly as `(light_hex, dark_hex)` tuples (backgrounds, cards, borders, primary/accent buttons, status badges `ONLINE`/`WARNING`/`OFFLINE`/`ARCHIVE`).
  - Provide `load_icon(name: str, size: tuple[int, int] = (18, 18)) -> ctk.CTkImage | None` with safe fallback if an icon is missing.
  - Provide `apply_treeview_theme(style: ttk.Style, mode: str)` to dynamically restyle `ttk.Treeview` and headings whenever the user toggles Light/Dark mode.

### 2. Main Window & Left Sidebar Navigation (`gui/app.py`)
- Replace old button bar + big raw log text box with a ~210 px left sidebar (`PrintDoctor`, version badge, 4 navigation buttons with icons: **«Реестр принтеров»**, **«Сканер и Стенд»**, **«Аналитика и Отчёты»**, **«Настройки»**) and a main content container switching frames without opening extra top-level windows.
- Add a compact clickable bottom status bar showing current task/progress; clicking it opens a lightweight log viewer dialog (`ScanLogDialog`) with the raw output of the last scan.
- Implement global cancellation (`threading.Event` / `asyncio` cancel flag) shared across all scanning modes so any active Start button turns into **«Остановить»** during execution and safely stops scanning while saving already collected snapshots.

### 3. Four Core Views (`gui/views/registry_view.py`, `scanner_view.py`, `analytics_view.py`, `settings_view.py`)
- **`registry_view.py` (Реестр принтеров — Default Landing View):**
  - Top row of 4 KPI cards: `Всего устройств`, `Онлайн`, `Требуют ТО / Ошибки`, `Офлайн / Архив`.
  - Action & filter bar: **«Обновить базу»** button (polls only active non-archived `last_ip` records from SQLite without subnet sweeping), **«Экспорт в Excel»**, live search input, and filter pills (`Все`, `Требуют ТО`, `Офлайн`, `Архив`).
  - Sortable `ttk.Treeview` showing status indicator dot + label, `Филиал / Город`, `Модель`, `IP / S/N`, `Пробег (+дельта)`, `Ошибки / 1000 стр.`, `Ресурс печки` (text bar + `%`), and `Заметка` (`notes`). Double-click opens `PrinterCardDialog`.
- **`scanner_view.py` (Сканер и Стенд):**
  - Mode A (**«Корпоративный поиск»**): office/subnet multi-select from `offices.csv`, custom IP/range input, `Deep Scan (1–254)` checkbox, saves results to SQLite.
  - Mode B (**«Локальный стенд / Прямое подключение»**): fast probe without long jitter (auto-detects local subnet or APIPA `169.254.x.x`), checkbox **«Сохранять в общую базу»** unchecked by default; when unchecked, opens `PrinterCardDialog` directly with ephemeral scan data without polluting SQLite.
- **`analytics_view.py` (Аналитика и Отчёты — No matplotlib, pure CTkCanvas/CTkProgressBar):**
  - Top bar: period presets (`1 день`, `7 дней`, `30 дней`), custom `ДД.ММ.ГГГГ` range + **«Применить»**, and **«Экспорт в Excel»**.
  - **Tier 1 (Visual Summaries):**
    - Two side-by-side summary cards (50%/50% width): Left card **«Всего напечатано за период»** (total pages + proportional bar `Топ-5 офисов: X% • Остальные N принтеров: Y%`); Right card **«Всего критических ошибок за период»** (total hardware errors excluding `10.xxxx`/`41.03` + proportional category bar `Замятия: X% • Печка: Y% • Сканер/Лазер: Z%`).
    - **«Светофор здоровья филиалов»** summary strip + expandable/switchable branch table (`Красный` / `Жёлтый` / `Зелёный`).
    - Two horizontal bar blocks side-by-side: **«Лидеры печати (Топ-5 + Остальные)»** and **«Лидеры поломкогенерации (Топ-5 + Остальные)»** drawn via `CTkCanvas` / `CTkProgressBar`.
  - **Tier 2 (Fleet Wear & Load Table):**
    - Sortable `ttk.Treeview` for the selected period (`Филиал / Город`, `Модель`, `Пробег за период (Δ)`, `Ср. в день`, `Нагрузка (%)`, `Крит. ошибки`, `Ошибок / 1000 стр.`, `Износ печки (%)`). Double-clicking any row or Top-5 item opens `PrinterCardDialog`.
- **`settings_view.py` (Настройки):**
  - Theme selector (**Светлая / Тёмная**) persisted in `data/user_settings.json` with immediate live UI + `Treeview` restyling, SQLite path display, scan delay/timeout controls, and `offices.csv` import button.

### 4. Unified Printer Card & Post-Export UX (`gui/views/printer_card_dialog.py`)
- Create `PrinterCardDialog(ctk.CTkToplevel)` usable both for persisted DB devices (`device_key`) and ephemeral bench scan snapshots (`snapshot_dict`):
  - Displays passport (`Модель`, `S/N`, `MAC`, `IP`, `Филиал`, `Адрес`, `Телефон`), consumable `CTkProgressBar` levels, wear analytics (daily pages, load ratio, fuser remaining `%` and days left), and decoded recent hardware errors.
  - Editable `notes` textbox with **«Сохранить заметку»** button.
  - **«Выполнено ТО / Замена печки»** button calling `record_fuser_maintenance(device_key)` and refreshing displayed fuser stats and notes immediately.
  - Action buttons: **«Открыть EWS в браузере»**, **«Печать сервисного листа (RAW 9100)»**, and **«Сохранить паспорт (HTML)»** (generates clean standalone HTML passport in `reports/` and offers **«Открыть файл»** / **«Открыть папку»**).
- Ensure every Excel or HTML export across the app displays a post-export dialog/banner with **«Открыть файл»** (`os.startfile`) and **«Открыть папку»** (`subprocess.Popen(["explorer", "/select,", path])`).
