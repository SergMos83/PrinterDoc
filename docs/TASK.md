# TASK: Update `docs/RULES.md`, Compact `CHANGELOG.md` & Push Stage 2.3 to Git

## 1. General Requirements
- Keep `CHANGELOG.md` concise: strictly 1–2 bullet lines (in Russian) per stage, newest at the top.
- Enforce a rolling window of the **latest 12 entries** in `CHANGELOG.md` (trim older entries so the file never grows beyond ~35 lines).
- Do NOT write or run temporary test scripts.

## 2. Update `docs/RULES.md` (Permanent Workflow Rule)
- Append a concise rule section to `docs/RULES.md` instructing the agent at the end of every completed stage (after `py_compile` passes cleanly):
  1. Prepend a 1–2 line Russian summary at the top of `CHANGELOG.md` (keeping only the latest 12 entries).
  2. Verify `git status --short` contains no sensitive/ignored files (`data/offices.csv`, `data/user_settings.json`, `data/*.db`, `reports/*`), then run `git add -A`, `git commit`, and `git push`.

## 3. Update `CHANGELOG.md`
- Create `CHANGELOG.md` (if missing) or prepend a new entry at the top for `2026-12-04`:
  ```markdown
  ## [Stage 2.3] - 2026-12-04
  - Добавлены пользовательские настройки (`data/user_settings.json`), SMB-безопасный режим SQLite и пометка неподдерживаемых моделей в БД, GUI и Excel.
  ```
- Ensure no more than 12 version headers (`## [...]`) remain in `CHANGELOG.md`.

## 4. Git Safety Check, Commit & Push
- Run `git status --short` first and verify that NO sensitive/local files (`data/offices.csv`, `data/user_settings.json`, `data/*.db`, `reports/*`) are staged or untracked.
- Stage all valid project changes (`git add -A`), commit with message `"Stage 2.3: user settings, SMB-safe SQLite, unsupported model flag"`, and run `git push`.
- Report the commit hash and pushed branch in a brief summary.
