# TASK: Stage 2.6 — HP 137/135/107 SWS JSON Connector, Network Resilience & Error Density Analytics

## Objective
Add full counter/serial support for Samsung-based HP printers (`HP Laser MFP 137fnw`, `135w`, `107a`), harden network probing against HTTPS/401/Deep Sleep, purge non-printer devices (e.g., `NETSurveillance WEB`) from DB/UI, and add the "Hardware Errors per 1,000 Pages" metric with smart HP error filtering.

## Strict Rules
1. Language: All Python docstrings, comments, and UI labels MUST be in **Russian**.
2. Verification: Do NOT write temporary test scripts and do NOT launch the GUI. Verify changes ONLY via `python -m py_compile` on all modified/created files.
3. Output: Do NOT dump full file contents in chat. Output only the list of modified/created files and a brief summary.
4. Git & Changelog (`docs/RULES.md` #10): Prepend 1–2 Russian bullet lines to `CHANGELOG.md` (keep max 12 latest entries), verify `git status --short` contains no sensitive/ignored files (`data/offices.csv`, `data/user_settings.json`, `data/*.db`, `reports/*`), then run `git add -A`, `git commit -m "feat(stage-2.6): SWS 137/135/107 parser, HTTPS/sleep resilience, error density"`, and `git push`.

## Before Coding
Read `config/settings.py`, `connectors/ews_hp.py`, `connectors/ews_legacy.py`, `connectors/registry.py`, `storage/db.py`, and `gui/views/history_dialog.py` to align exact function signatures and schema conventions.

## Requirements

### 1. New Connector `connectors/ews_sws.py` (Samsung SWS JSON)
- Implement `async def get_sws_snapshot(session: aiohttp.ClientSession, ip: str) -> dict[str, Any] | None`.
- Probe `/sws/app/information/home/home.json` and `/sws/app/information/counters/counters.json` over HTTP (80) with fallback to HTTPS (443, `ssl=False`).
- Handle non-strict JS/JSON syntax returned by Samsung SWS firmware (e.g., single quotes, unquoted object keys, trailing commas) safely without `eval()` (normalize via regex before `json.loads`).
- Extract:
  - `model` (e.g., `HP Laser MFP 137fnw`, `HP Laser MFP 135w`, `HP Laser 107a`),
  - `serial_number`, `mac_address`, `firmware`, `hostname`,
  - `toner` (`{"black": {"level": int | None, "state": str | None}}`),
  - `page_count` and `usage` (`total_pages`, `copy_pages`, `scan_total`, `scan_flatbed`, `scan_adf`).
- Return a dictionary matching the exact `get_hp_snapshot` schema so `S/N -> MAC -> IP` smart-merge in `storage/db.py` deduplicates these models automatically.

### 2. Network Resilience & Non-Printer Filtering (`connectors/ews_hp.py`, `connectors/registry.py`, `config/settings.py`)
- **HTTPS (443) Fallback:** Create `aiohttp.TCPConnector(ssl=False)` for EWS requests. If HTTP (80) fails with connection error/redirect or returns empty, retry key endpoints over `https://{ip}`.
- **HTTP 401 / 403 Handling:** If EWS returns `401` or `403`, still attempt reading unauthenticated `/DevMgmt/ProductConfigDyn.xml` and `/DevMgmt/ProductUsageDyn.xml`. If those also return `401/403` (but server headers/body identify a printer), return a minimal `ONLINE` snapshot (`status="EWS Locked (401/403)"`, `is_supported=False`) instead of `OFFLINE` so live locked printers do not accumulate `missed_scans`.
- **Deep Sleep Protection:** If HTTP/HTTPS probing times out, perform a fast async TCP connect check on port `9100` (`timeout=1.5s`). If port `9100` is open, treat the device as `ONLINE` with `status="Deep Sleep (TCP 9100)"` (preserving existing DB model/serial without incrementing `missed_scans`).
- **Non-Printer Purge:** Ensure `NON_PRINTER_KEYWORDS` in `config/settings.py` includes `netsurveillance`, `dvr`, `nvr`, `ipcamera`, `hikvision`, `dahua`, `routeros`, `mikrotik`. Reject matching devices in all connectors. Add a cleanup helper in `storage/db.py` (`purge_non_printer_devices()`) called on DB init/load to delete existing non-printer rows (like `NETSurveillance WEB`).

### 3. Hardware Error Density & Smart Code Filtering (`config/settings.py`, `storage/db.py`, `gui/views/history_dialog.py`)
- Define `IGNORED_ERROR_PREFIXES = ("10.", "41.03")` (consumables/chips and paper size mismatch) and a Russian error group dictionary `HP_ERROR_CATEGORIES` covering:
  - `13.01`, `13.B2`: `Замятие в лотке / ролики подачи`
  - `13.05`, `13.B9`: `Замятие в узле термозакрепления (печка)`
  - `13.20`: `Замятие в дуплексе`
  - `50.`: `Ошибка печки (фьюзера)`
  - `51.`, `52.`: `Ошибка блока лазера / сканера луча`
  - `30.01`: `Ошибка сканера (ADF / планшет)`
- In `storage/db.py` (`get_period_analytics`):
  - Filter out `IGNORED_ERROR_PREFIXES` when counting hardware errors per device and globally.
  - Calculate `errors_per_1k`: `round((hardware_errors / pages_printed) * 1000, 2)` when `pages_printed >= 200`, otherwise `None`.
  - Attach human-readable category labels from `HP_ERROR_CATEGORIES` to error entries.
- In `gui/views/history_dialog.py`:
  - Display the **"Ошибок / 1 000 стр."** column/metric (`"—"` if `pages_printed < 200`) and show the Russian error category alongside raw error codes in Top-5 hardware errors.
