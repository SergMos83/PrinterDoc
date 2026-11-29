# PrinterDoc — SUMMARY.md

## 1. Назначение
Локальный ассистент сервисного инженера для диагностики принтеров/МФУ HP
по LAN: сбор снимка состояния и журнала событий через EWS/LEDM, поиск
принтеров в локальных сетях, формирование сервисного отчёта, сохранение
отчёта в файл и прямая печать по TCP 9100 без драйверов.
Всё работает локально на Windows 11, корпоративная сеть и внешние сервисы
не используются. Android-клиент — перспектива (Этап 4).

## 2. Текущее состояние (зафиксировано 27.11.2026)
Реализовано и протестировано на реальных принтерах HP
(**M521dn**, **M1536dnf** и др.):

- **Этап 1 — сбор данных по IP** (`connectors/ews_hp.py`, `scripts/check_printer.py`)
  - базовый снимок через `aiohpprinter` + разбор LEDM XML:
    `ProductConfigDyn.xml`, `ProductUsageDyn.xml`, `NetAppsDyn.xml`;
  - серийный номер, SKU, MAC (в т.ч. извлечение из UUID), Hostname
    (в т.ч. из mDNS-домена), прошивка, пробег с дуплексом;
  - счётчики сканера: стекло и АПД отдельно, с автоопределением
    `is_mfp` / `has_adf`; копии; замятия по зонам;
  - журнал событий `ProductLogsDyn.xml`.
- **Этап 1.5 — поиск принтеров в сети** (`connectors/net_scan.py`,
  `scripts/scan_network.py`)
  - `tcp_probe` (80/443/9100), `identify_printer` (SNMPv2c `sysDescr` +
    HP EWS fallback + JetDirect 9100), `scan_subnet`, `scan_ips`;
  - `discover_local_subnets` — автопоиск локальных сетей по `ipconfig`;
  - `scan_auto` — безопасное SNMP/SLP-пробуждение строго для
    `169.254.0.0/16` в режиме `active`, тихий режим `--passive`
    и список IP из файла `--file`.
- **Базовый модуль отчётов и печати**
  (`reporting/builder.py` + `connectors/raw_print.py`)
  - `build_printer_report` — подробный сервисный отчёт,
    `build_summary_report` — компактная сводка по всем принтерам;
  - `lang="ru"` — консоль и сохранение в `reports/`, `lang="en"` —
    ASCII-версия для прямой печати;
  - `save_report_to_file` — файл `reports/{модель}_{serial}_{ip}.txt`;
  - `send_raw_print` — прямая печать (PJL + PCL, PC-866) на TCP 9100.
- **Справочник кодов ошибок** (`config/error_codes.py`)
  - `KNOWN_CODES` (90 кодов) и `KNOWN_CODES_EN` (92),
    `PREFIX_CODES` / `PREFIX_CODES_EN` (17 семейств),
    `resolve_error_code(code, lang)`.

## 3. Что работает сейчас
- `python -m scripts.check_printer <ip>` — отчёт в консоль,
  `--save` / `-s` — сохранение в `reports/`, `--print` / `-p` — печать на 9100.
- `python -m scripts.scan_network` — автопоиск локальных сетей.
- `python -m scripts.scan_network <cidr>`, `--passive`, `--file ips.txt`.
- Интерактивное меню: `[0 / Enter]` — сводка по всем, `[1..N]` — отчёт
  по принтеру, `[p]` / `[pa]` — печать на 9100, `[s]` / `[sa]` — сохранение
  в `reports/`, `[q]` — выход.
- Пример реального отчёта: `reports/M521dn_CNB7G4NKV2_169.254.24.52.txt`
  (серийник, SKU, MAC, Hostname, прошивка, счётчики, сканер, замятия,
  журнал с расшифровкой кодов).

## 4. Ещё не реализовано
- **Этап 2** — локальный RAG по PDF сервис-мануалов (`knowledge/` пуст).
- **Этап 2.5** — ARP-сниффинг, настройка роутера, отдельный `connectors/snmp.py`.
- **Этап 3** — анализ фото дефектов (VLM, `vision/` пуст).
- **Этап 4** — FastAPI + Streamlit/Android (`app/` пуст).
- Автотесты в `tests/` пока отсутствуют.

## 5. Следующий шаг — Этап 2 (локальный RAG по PDF сервис-мануалам)
1. Наполнить `data/manuals/` PDF-файлами сервис-мануалов.
2. `knowledge/ingest.py` (pymupdf4llm-c) → `knowledge/embedder.py`
   (multilingual-e5-base) → `knowledge/store.py` (ChromaDB).
3. `knowledge/retriever.py` — поиск чанков с `page`/`manual_id`.
4. Встроить найденные страницы в `reporting/builder.py` рядом с кодами ошибок.
5. Критерий готовности: запрос по коду ошибки возвращает страницу мануала,
   где этот код описан.

## 6. Правила работы
- Один файл — одна ответственность, один шаг — один файл (`docs/RULES.md`).
- Не менять сигнатуры публичных функций и не добавлять зависимости сверх
  установленных в `.venv` (aiohttp, aiohpprinter, pysnmp, pydantic).
- `reports/`, `.venv/`, `__pycache__/` в git не попадают (`.gitignore`).
