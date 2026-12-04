# TASK: Stage 2.7 — Model Specs Registry (`default_model_specs.json`), Fuser Lifecycle & Branch Traffic Light

## Objective
Add a pre-populated HP model specification registry (`config/default_model_specs.json` -> `data/model_specs.json`), virtual fuser lifecycle tracking in SQLite, load imbalance detection (`load_ratio`), and a "Светофор по филиалам" (Branch Traffic Light) view in the analytics dialog.

## Strict Rules
1. Language: All Python docstrings, comments, and UI labels MUST be in **Russian**.
2. Verification: Do NOT write temporary test scripts and do NOT launch the GUI. Verify changes ONLY via `python -m py_compile` on all modified/created files.
3. Output: Do NOT dump full file contents in chat. Output only the list of modified/created files and a brief summary.
4. Git & Changelog (`docs/RULES.md` #10): Ensure `data/model_specs.json` is listed in `.gitignore` (while `config/default_model_specs.json` IS tracked in Git). Prepend 1–2 Russian bullet lines to `CHANGELOG.md` (keep max 12 latest entries), verify `git status --short` contains no sensitive/ignored files (`data/offices.csv`, `data/user_settings.json`, `data/model_specs.json`, `data/*.db`, `reports/*`), then run `git add -A`, `git commit -m "feat(stage-2.7): model specs registry, fuser counter, branch traffic light"`, and `git push`.

## Before Coding
Read `config/settings.py`, `storage/db.py`, `connectors/registry.py`, `gui/views/history_dialog.py`, and `.gitignore` to align schema, path resolution (`APP_DIR`), and UI conventions.

## Requirements

### 1. Pre-Populated & Self-Learning Model Specs (`config/default_model_specs.json`, `config/model_specs.py`, `data/model_specs.json`)
- Create tracked seed file `config/default_model_specs.json` containing realistic HP norms (`tier`, `rec_monthly_pages`, `fuser_limit`) for common models:
  - `HP Laser 107a` / `HP Laser MFP 135w` / `HP Laser MFP 137fnw`: `{"tier": "entry", "rec_monthly_pages": 1500, "fuser_limit": 40000}`
  - `HP LaserJet Pro M1214nfh MFP` / `HP LaserJet M1536dnf MFP`: `{"tier": "mid", "rec_monthly_pages": 3000, "fuser_limit": 80000}`
  - `HP LaserJet Pro M402dn` / `M404dn` / `M426fdn` / `M428fdn` / `4003dn` / `4103fdw`: `{"tier": "mid", "rec_monthly_pages": 4500, "fuser_limit": 100000}`
  - `HP LaserJet Pro MFP M521dn` / `M501dn` / `M506dn` / `M507dn` / `M527dn` / `M528dn`: `{"tier": "enterprise", "rec_monthly_pages": 12000, "fuser_limit": 225000}`
  - `HP LaserJet Enterprise M607dn` / `M608dn` / `E52645`: `{"tier": "enterprise", "rec_monthly_pages": 20000, "fuser_limit": 225000}`
- Create `config/model_specs.py`:
  - Resolve `DEFAULT_MODEL_SPECS_PATH = APP_DIR / "config" / "default_model_specs.json"` and `MODEL_SPECS_PATH = DATA_DIR / "model_specs.json"`.
  - On first access, if `data/model_specs.json` does not exist, copy `config/default_model_specs.json` into `data/model_specs.json`.
  - Implement `get_or_register_model_spec(model_name: str) -> dict[str, Any]` (thread-safe JSON read/write):
    1. Match exact key (case-insensitive) or substring token (e.g., `521`, `137`, `1536`, `135`, `107`, `404`, `428`, `4003`) against loaded specs.
    2. If an unknown model appears, classify via HP series heuristics (`entry`: `107/135/137/M111/M141/M15/M28`, `enterprise`: `M501/M506/M507/M521/M527/M528/M607/M608/E526`, `mid`: default), append it to `data/model_specs.json`, and return the spec.
- Add `data/model_specs.json` to `.gitignore`.

### 2. Virtual Fuser Counter & Load Metrics (`storage/db.py`)
- Add safe SQLite schema migration in `init_db()` adding `fuser_reset_pages INTEGER DEFAULT 0` and `fuser_limit INTEGER DEFAULT 0` to `devices`.
- Implement `record_fuser_maintenance(device_id: int) -> bool`: sets `fuser_reset_pages` to the device's latest `total_pages` and appends a Russian timestamped note (`[ДД.ММ.ГГГГ] Выполнено ТО / замена печки`) to `devices.notes`.
- Implement helper `compute_device_health_metrics(device_row, period_pages, period_days, hardware_errors) -> dict[str, Any]`:
  - Resolves `spec = get_or_register_model_spec(model)`.
  - `effective_fuser_limit = device.fuser_limit or spec["fuser_limit"]`.
  - `fuser_used = max(0, latest_total_pages - device.fuser_reset_pages)`.
  - `fuser_remaining_pct = round(max(0.0, 100.0 * (1.0 - fuser_used / effective_fuser_limit)), 1)`.
  - `daily_pages = period_pages / max(1, period_days)`; `fuser_days_left = int((effective_fuser_limit - fuser_used) / daily_pages)` if `daily_pages >= 5` else `None`.
  - `monthly_est = daily_pages * 30.0`; `load_ratio = round(monthly_est / spec["rec_monthly_pages"], 2)` if `spec["rec_monthly_pages"] > 0` else `0.0`.
  - `rotation_hint`: `"Перегруз (рекомендуется ротация)"` if `load_ratio > 1.5`, `"Недогруз (кандидат на перенос)"` if `spec["tier"] == "enterprise" and load_ratio < 0.25 and period_days >= 14`, else `""`.

### 3. Branch Traffic Light & Analytics View (`storage/db.py`, `gui/views/history_dialog.py`)
- In `storage/db.py`, add `get_branch_traffic_light(days: int = 30) -> list[dict[str, Any]]` grouping active (non-archived) devices by `office_code`:
  - **RED (`КРИТИЧНО`):** any device with `missed_scans >= 3`, active/recent critical error (`50.`, `51.`, `52.`), or `errors_per_1k > 5.0` (with `period_pages >= 200`).
  - **YELLOW (`ВНИМАНИЕ`):** no RED triggers, but any device has `load_ratio > 1.5`, `fuser_remaining_pct < 15.0`, `toner_level < 15`, or tray jam errors (`13.01`, `13.B2`).
  - **GREEN (`НОРМА`):** all active devices online without RED/YELLOW triggers.
  - Return per-branch summary: `office_code`, `status_color` (`RED`/`YELLOW`/`GREEN`), `status_label`, `device_count`, `offline_count`, `issues_summary` (concise Russian list of reasons), and `total_pages_30d`.
- In `gui/views/history_dialog.py`:
  - Add a segmented tab/mode switch at the top: **«Дельта и Ошибки»** (existing period analytics + new `Нагрузка / Ротация` info) and **«Светофор по филиалам»**.
  - In **«Светофор по филиалам»**, display a sortable table with color-coded status indicator (`КРИТИЧНО`, `ВНИМАНИЕ`, `НОРМА`), branch code, device count, offline count, 30-day print volume, and Russian summary of detected issues.
