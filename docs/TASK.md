# TASK: Stage 1.7.5 — Legacy HP EWS (`/SSI/*.htm`) and Event Log Parser (M1214nfh Support)

## 1. General Requirements
- Language: Python 3.12, strict type hints, no extra third-party libraries (use `aiohttp`, `re`, and standard library only).
- Keep the relative file path comment on the first line of each file (e.g., `# connectors/ews_legacy.py`).
- All modules, classes, and functions must have docstrings in Russian.

## 2. Update `connectors/ews_legacy.py`
Extend the legacy parser to support older HP models (M1214nfh, M1132, M1212, M1536) using `/SSI/*.htm` endpoints:

### Endpoints to fetch concurrently in `get_legacy_hp_data(session, ip)`
Fetch the following URLs via `asyncio.gather` (ignoring 404/network errors on individual pages):
- `http://{ip}/` and `http://{ip}/SSI/index.htm` — device model from `<title>` and device status.
- `http://{ip}/SSI/supply_status.htm` and `http://{ip}/info_deviceStatus.html` — toner level percentage (`0..100` integer near `Черный картридж` / `Black Cartridge` / `Приблизительный уровень` / `Approximate`).
- `http://{ip}/SSI/info_configuration.htm` and `http://{ip}/info_configuration.html` — configuration, page counters, and jam counters.

### Fields to extract from `info_configuration.htm` (support both RU and EN labels)
- `serial_number`: value after `Серийный номер продукта` / `Product Serial Number`.
- `firmware`: value after `Код даты микропрограммы` / `Firmware Datecode` / `Firmware Revision`.
- `hostname`: value after `Имя хоста` / `Host Name` / `Hostname`.
- `mac_address`: value after `Аппаратный адрес` / `Hardware Address` / `MAC Address` (normalize to `AA:BB:CC:DD:EE:FF`).
- `page_count`: integer value after `Черный картридж` (under the `Число страниц` / `Page Counts` section, do not confuse with `%` toner level) or `Всего отпечатков` / `Total Impressions`.
- `jams` (`dict[str, int]`):
  - Value after `Всего замятий на входе` / `Total Input Jams` → key `"В лотках подачи"`.
  - Value after `Всего замятий на выходе` / `Total Output Jams` → key `"На выходе"`.
  - Value after `Всего замятий в обл.карт.` / `Total Cartridge Area Jams` → key `"В области картриджа"`.
  - `"total"`: sum of all detected jam zones.

### New Legacy Event Log Function
Add `async def get_legacy_event_log(ip: str) -> list[dict[str, Any]]`:
- Fetch `http://{ip}/SSI/info_eventlog.htm` using `EWS_TIMEOUT`.
- Parse table rows matching `Index | Event Code | Page Count` (e.g., `10 | 10.3300 | 164184`), extracting `code` (pattern `\d+\.\w+`), `page_count` (int), and `timestamp: None`.
- Return a list of dicts: `[{"code": ..., "page_count": ..., "timestamp": None}, ...]`.

## 3. Integrate into `connectors/ews_hp.py`
- In `get_hp_snapshot`:
  - Map all new fields from `get_legacy_hp_data`: `firmware`, `hostname`, `mac_address`, `serial_number`, `page_count` (into both `page_count` and `usage["total_pages"]`), `toner`, `status`, and `jams` (if legacy `jams` is non-empty).
- In `get_event_log(ip: str)`:
  - If `http://{ip}/DevMgmt/ProductLogsDyn.xml` returns 404 or an empty list, fall back to `await get_legacy_event_log(ip)` and return events from `/SSI/info_eventlog.htm`.

## 4. Verification
- Run `py_compile` on `connectors/ews_legacy.py` and `connectors/ews_hp.py`.
- Run an internal unit test (do not print file contents in chat) using real M1214nfh sample text (`CNJ8F13DFB`, `88:51:FB:E7:1D:CA`, `164184`, jams `38/559/15`, events `10.3300` and `99.101F`).
