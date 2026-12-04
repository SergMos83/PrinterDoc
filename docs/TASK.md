# TASK: Stage 2.5 — UX Fixes, Device `notes`, Auto-Archive (10+ Missed Scans) & Vendor-Extensible Non-Printer Filter

## 1. General Requirements
- Language: Python 3.12, strict type hints (`X | None`, `list[...]`, `dict[...]`).
- First line of every created/modified file must be a relative path comment.
- All new and updated functions must have docstrings in Russian.
- Follow `docs/RULES.md` rule #10 at completion (update compact `CHANGELOG.md` with 12-entry limit, verify `git status --short`, commit and push).
- Do NOT write or run temporary mock unit-tests or smoke-tests; verify syntax ONLY with `python -m py_compile`.
- Do NOT dump full file contents in chat—output only the list of modified files and a brief summary.

## 2. Vendor-Extensible Non-Printer Web Filter (`connectors/ews_hp.py` & `connectors/ews_legacy.py`)
- Prevent IP cameras, DVRs, routers, and network gear (such as `"NETSurveillance WEB"` on port 80) from being saved as printers when XML/SSI endpoints return nothing, **without locking out other printer vendors we may add later**:
  - Define two centralized keyword tuples (in `config/settings.py` or `connectors/ews_legacy.py` and shared with `connectors/ews_hp.py`):
    - `NON_PRINTER_KEYWORDS`: `("netsurveillance", "camera", "ipcam", "dvr", "nvr", "hikvision", "dahua", "router", "mikrotik", "switch", "ubiquiti", "unifi", "keenetic", "tp-link", "proxmox", "esxi", "idrac")`
    - `PRINTER_KEYWORDS`: `("hp", "hewlett", "laserjet", "deskjet", "officejet", "pagewide", "designjet", "mfp", "printer", "scanner", "copier", "принтер", "мфу", "kyocera", "ecosys", "taskalfa", "pantum", "canon", "i-sensys", "brother", "xerox", "ricoh", "samsung", "lexmark", "konica", "epson")`
  - Accept an HTML `<title>` as a valid printer model ONLY if it contains NO `NON_PRINTER_KEYWORDS` AND contains at least one `PRINTER_KEYWORDS` match (case-insensitive).
  - If an IP responds on port 80 with non-printer HTML and zero printer telemetry, return `{"error": "offline"}` so it is ignored during scans.

## 3. Database: `notes` Field & Auto-Archive After 10 Missed Scans (`storage/db.py`)
- Add two columns to `devices` table (with safe `ALTER TABLE` migrations in `init_db`):
  1. `notes TEXT NOT NULL DEFAULT ''`
  2. `is_archived INTEGER NOT NULL DEFAULT 0`
- Add `ARCHIVE_MISSED_THRESHOLD: int = 10` in `config/settings.py` (or `archive_after_misses: int = 10` in `UserSettings` / `config/user_settings.py`).
- In `save_scan_results`:
  - Preserve existing `notes` during `ONLINE` upserts.
  - When an `ONLINE` scan succeeds, always reset `missed_scans = 0` and `is_archived = 0` (automatically unarchiving if a device comes back online).
  - When incrementing `missed_scans` for an `OFFLINE` known device, if `missed_scans >= ARCHIVE_MISSED_THRESHOLD`, automatically set `is_archived = 1`.
- Update `list_devices(include_archived: bool = False, db_path: Path | None = None)`: excludes `is_archived = 1` rows unless `include_archived=True`.
- Add `def update_device_notes(device_key: str, notes: str, db_path: Path | None = None) -> None`.

## 4. Reusable Excel Export Dialog (`gui/views/export_dialog.py`)
- Create a clean modal `ExportSuccessDialog(CTkToplevel)` showing the saved `.xlsx` path and three buttons:
  1. **"Открыть файл"**: calls `os.startfile(str(filepath))` and closes the dialog.
  2. **"Открыть папку"**: runs `subprocess.Popen(["explorer", "/select,", str(filepath)])` on Windows (with `os.startfile(str(filepath.parent))` fallback) and closes the dialog.
  3. **"Закрыть"**: closes the dialog.
- Replace plain `messagebox.showinfo` after Excel exports in `gui/app.py` and `gui/views/history_dialog.py` with `ExportSuccessDialog`.

## 5. Fix Window Focus, Sync Deletion & Add Notes/Archive Controls (`gui/views/devices_dialog.py`, `gui/app.py`, `connectors/collector.py`)
- **Fix Focus Loss on Double-Click:**
  - Double-clicking a row in `DeviceDatabaseDialog` triggers ONLY `on_open_device(device_key)` (never open browser on double-click; keep browser launch strictly on **"Веб-морда (EWS)"**).
  - In `gui/app.py`, when `on_open_device` loads a saved report, lower/close `DeviceDatabaseDialog` and call `self.lift()` + `self.focus_force()` via `self.after(150, ...)` so PrintDoctor stays on top of other Windows apps.
- **Sync Main Table on Delete:**
  - Pass an optional `on_delete_device(ip: str)` callback from `gui/app.py` to `DeviceDatabaseDialog` so deleting a test/non-printer device from the database also removes its row from the main window's current table if present.
- **Notes & Archive UI in `DeviceDatabaseDialog` & Excel Export:**
  - Add column **`Комментарий`** to `ttk.Treeview`, include `notes` in live search, and add a **"Комментарий"** button (opens a compact modal dialog pre-filled with current `notes` to edit and save via `update_device_notes`).
  - Add a **"Показать архив"** checkbox next to `"Только неподдерживаемые"` to toggle `list_devices(include_archived=...)`.
  - Include `Комментарий` column in `export_fleet_to_excel` (`connectors/collector.py`).
