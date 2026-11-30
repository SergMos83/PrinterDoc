# TASK: Relax Office Location Code Validation in `connectors/registry.py`

## 1. General Requirements
- Language: Python 3.12, strict type hints.
- Keep the relative file path comment on the first line (`# connectors/registry.py`) and Russian docstrings.
- Do NOT write or run temporary test scripts; verify syntax ONLY with `python -m py_compile connectors/registry.py`.

## 2. Update `connectors/registry.py`
- Relax `_OFFICE_CODE_RE` so real corporate location codes like `'DELTA'` (5+ characters) and `'SKK/SOCH'` (containing slashes, hyphens, or Cyrillic letters) are accepted.
- Replace `_OFFICE_CODE_RE: re.Pattern[str] = re.compile(r"^[A-Z0-9]{3,4}$")` with:
  `_OFFICE_CODE_RE: re.Pattern[str] = re.compile(r"^[^\s;\t\r\n]{2,32}$")`
- Update the error message in `OfficeLocation.__post_init__` accordingly (e.g., `"Код локации должен содержать от 2 до 32 символов без пробелов"`).
- Update docstrings in `connectors/registry.py` and `scripts/check_printer.py` (`--office` help text) if they still mention strictly 3–4 letters.
