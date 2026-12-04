# TASK: Stage 2.4 — Single-Office Deep Scan (1–254) & Auto-Include Known DB IPs

## 1. General Requirements
- Language: Python 3.12, strict type hints (`X | None`, `list[...]`, `dict[...]`).
- First line of every created/modified file must be a relative path comment.
- All new and updated functions must have docstrings in Russian.
- Follow `docs/RULES.md` rule #10 at completion (update compact `CHANGELOG.md`, verify `git status --short`, commit and push).
- Do NOT write or run temporary mock unit-tests or smoke-tests; verify syntax ONLY with `python -m py_compile`.
- Do NOT dump full file contents in chat—output only the list of modified files and a brief summary.

## 2. Database Helper for Known Office IPs (`storage/db.py`)
- Add `def get_known_ips_for_office(office_code: str, db_path: Path | None = None) -> list[str]`:
  - Returns distinct non-empty `last_ip` values from `devices` where `UPPER(last_office_code) = UPPER(office_code)` (so non-standard DHCP printers like `.80`, `.81`, `.151` previously discovered in that office are always re-checked during standard scans).

## 3. Target Expansion & Deep Scan in `connectors/registry.py`
- Update `expand_office_targets(...)`:
  - Add optional parameters `deep_scan: bool = False` and `extra_ips: Sequence[str] | None = None`.
  - When `deep_scan=True`, generate all host octets `1..254` for `office.subnet` (ignoring `start_octet`/`count`).
  - When `deep_scan=False`, generate the configured range (`start_octet`..`start_octet + count - 1`) AND append any valid `extra_ips` belonging to `office.subnet` (deduplicated, preserving order).
- Add a safe, low-noise constant `DEEP_SCAN_CONCURRENCY: int = 5` for 1–254 scans so single-office deep scans complete in ~12–15s without network bursts.

## 4. CLI & GUI Integration (`scripts/check_printer.py` & `gui/`)
- In `scripts/check_printer.py`:
  - Add `--deep` flag (`action="store_true"`): when used with `--office` (require only 1 office code when `--deep` is set to prevent accidental multi-subnet sweeps), expands `1..254` with `concurrency=DEEP_SCAN_CONCURRENCY`.
  - For normal `--office` scans without `--deep`, pass `extra_ips=get_known_ips_for_office(office.code)` so previously found DHCP printers are polled automatically.
- In `gui/` (`gui/app.py` and toolbar widget):
  - Add a compact checkbox **"Полная подсеть (1–254)"** next to the office scan controls.
  - When checked on click of **"Проверить"**:
    - Allow only a single office code (show warning if multiple offices are entered with deep scan checked).
    - Run `expand_office_targets(office, deep_scan=True)` with `concurrency=DEEP_SCAN_CONCURRENCY`, saving all discovered printers to SQLite.
    - Automatically uncheck **"Полная подсеть (1–254)"** after the scan finishes so subsequent clicks return to fast mode.
  - When unchecked, pass `extra_ips=get_known_ips_for_office(office.code)` so `.80`, `.81`, etc. are always polled alongside `.50–.51`.
