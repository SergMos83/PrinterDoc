# PrinterDoc — ARCHITECTURE.md

## 1. Назначение
Локальный ассистент сервисного инженера для диагностики принтеров/МФУ.
Работает на ноутбуке Windows 11, без зависимости от корпоративной сети.
Целевой сценарий: инженер подключает принтер по LAN (патчкорд или роутер),
запускает приложение, получает журнал ошибок, статус, рекомендации из мануалов.
В перспективе — Android-клиент как тонкий клиент к FastAPI.

## 2. Принципы
- Тонкий роутер на входе: app/ не содержит бизнес-логики.
- Каждый модуль изолирован: connectors/, knowledge/, vision/, reporting/.
- Направление зависимостей: app/ → сервисы → connectors/. Не наоборот.
- Никаких сетевых вызовов внутри knowledge/ (только локальные файлы).
- Всё работает локально. Внешние сервисы не используются.
- Один файл — одна ответственность. Агент пишет по одному файлу за раз.

## 3. Структура репозитория
Состояние на момент фиксации: Этап 1, Этап 1.5 и базовый модуль
отчётов/печати реализованы и проверены на реальных принтерах HP
(M521dn, M1536dnf и др.). Каталоги этапов 2–4 пока пустые.

printerdoc/
├── .gitignore                 # .venv/, __pycache__/, *.py[cod], reports/, PDF мануалов
├── Modelfile                  # профиль Ollama (num_ctx, temperature) для VLM (Этап 3)
├── app/                       # (Этап 4, пусто) FastAPI: main.py + routers/
├── connectors/                # всё, что связано с железом
│   ├── ews_hp.py              # Этап 1: aiohpprinter + парсинг LEDM XML
│   ├── net_scan.py            # Этап 1.5: TCP-проба, SNMP/EWS-идентификация, автопоиск сетей
│   ├── raw_print.py           # Этап 1.6: прямая печать отчёта (PJL + PCL, TCP 9100)
│   └── snmp.py                # (Этап 2.5, не создан) отдельный SNMP-коннектор
├── reporting/
│   ├── __init__.py
│   └── builder.py             # Этап 1.6: сервисный отчёт, сводка, сохранение в reports/
├── config/
│   ├── settings.py            # EWS_TIMEOUT, SNAPSHOT_ENDPOINTS
│   └── error_codes.py         # Этап 1.6: коды ошибок (ru/en) + resolve_error_code
├── scripts/
│   ├── check_printer.py       # CLI по IP: отчёт в консоль, --save, --print
│   ├── scan_network.py        # CLI: автопоиск сетей, CIDR, --passive, --file, меню
│   ├── check_xml.py           # отладочный дамп XML-эндпоинта EWS (журнал событий)
│   └── test.py                # smoke-проверка запуска окружения
├── knowledge/                 # (Этап 2, пусто) RAG: ingest / store / embedder / retriever
├── vision/                    # (Этап 3, пусто) VLM: vlm.py, prompts.py
├── data/
│   └── manuals/               # PDF сервис-мануалов (в .gitignore, кроме README)
├── reports/                   # сохранённые отчёты *.txt (в .gitignore)
├── tests/                     # (пусто) тесты модулей
└── docs/
    ├── SUMMARY.md
    ├── ARCHITECTURE.md
    ├── RULES.md
    └── TASK.md

Примечания по фактической реализации:
- `connectors/` и `config/` подключаются как namespace-пакеты (без `__init__.py`),
  `reporting/` содержит `__init__.py`. Все импорты — абсолютные от корня проекта.
- Отдельного `requirements.txt` в репозитории нет: зависимости ставятся в `.venv`
  (aiohttp, aiohpprinter, pysnmp, pydantic). Новые зависимости не добавляются.
- `reports/` (результаты диагностики) и `.venv/` в git не попадают.

## 4. Потоки данных по этапам

### Этап 1 — CLI по IP (`scripts/check_printer.py`)
IP → connectors/ews_hp.py
   ├── get_hp_snapshot(ip): базовый снимок через aiohpprinter (модель, статус,
   │     тонер, счётчик) + параллельный разбор LEDM XML:
   │       ├── /DevMgmt/ProductConfigDyn.xml → serial, SKU, прошивка, UUID
   │       ├── /DevMgmt/ProductUsageDyn.xml  → TotalImpressions, DuplexSheets,
   │       │     ScannerEngineSubunit (стекло + АПД), CopyApplicationSubunit,
   │       │     JamEvents по зонам (лотки, печка, дуплекс, АПД)
   │       ├── /IoMgmt/Adapters/Wired1/Profiles/Active → HostName, HardwareAddress
   │       └── /DevMgmt/NetAppsDyn.xml (fallback) → HostName/mDNS-домен, MAC
   └── get_event_log(ip): /DevMgmt/ProductLogsDyn.xml →
         [{code, page_count, timestamp}]; 404 / пустой / битый XML → []
Снимок дополняется полями capabilities (is_mfp, has_adf — по наличию счётчиков
сканера/копий); MAC при отсутствии тега извлекается из UUID, hostname —
из mDNS-домена вида `NPI191AE7.local.`

### Этап 1.5 — сканирование сети (`connectors/net_scan.py`)
scan_auto(mode) / scan_subnet(cidr, mode) / scan_ips(list)
   ├── discover_local_subnets: разбор `ipconfig` (только физические адаптеры,
   │     маска /20../30, сети без шлюза пропускаются; APIPA → 169.254.0.0/16)
   ├── tcp_probe: 80 / 443 / 9100 через asyncio.open_connection
   ├── identify_printer:
   │     1) SNMPv2c sysDescr (UDP 161, community public, один SnmpEngine на скан)
   │     2) HP EWS fallback: ProductConfigDyn.xml → MakeAndModel
   │     3) JetDirect 9100 без ответа SNMP/HTTP → «Неизвестный принтер»
   ├── scan_subnet: цели из ARP-кэша (`arp -a`) в режиме "passive"
   │     и для APIPA; в "active" — полный перебор подсети (префикс ≥ /20)
   └── _wake_apipa_neighbors: широковещательные SNMP (161) и SLP (427) —
         строго для 169.254.0.0/16 и только в режиме "active"
→ scripts/scan_network.py: таблица принтеров + интерактивное меню
  (0/Enter — сводка, 1..N — отчёт, p — печать отчёта, s — сохранение отчёта,
   pa — печать сводки, sa — сохранение сводки, q — выход)

### Этап 1.6 — отчёты и прямая печать
snapshot + events → reporting/builder.py
   ├── build_printer_report(..., lang="ru")                  → консоль (шкала █/░)
   ├── build_printer_report(..., lang="en", ascii_only=True) → текст для печати
   ├── build_summary_report(items, lang)                     → сводная таблица
   ├── resolve_error_code(code, lang)                        → config/error_codes.py
   └── save_report_to_file(...) → reports/{модель}_{serial}_{ip}.txt (utf-8)
отчёт (ASCII) → connectors/raw_print.send_raw_print(ip, text)
   → PJL-заголовок + PCL setup (PC-866) + прогон страницы + @PJL EOJ
   → TCP 9100, без драйверов Windows
Справочник config/error_codes.py: KNOWN_CODES (90 кодов), KNOWN_CODES_EN (92),
PREFIX_CODES / PREFIX_CODES_EN (17 семейств по префиксу до точки).
Печать идёт в ASCII (`lang="en"`), потому что кириллические шрифты есть
не во всех прошивках; консоль и файл — на русском.

### Этап 2 — RAG
PDF → knowledge/ingest.py (pymupdf4llm-c)
   → knowledge/embedder.py (multilingual-e5-base)
   → knowledge/store.py (ChromaDB)
Запрос → knowledge/retriever.py → список чанков с page/manual_id
Отчёт обогащается ссылками на страницы мануала (reporting/builder.py).

### Этап 3 — фото + отчёт
Фото → vision/vlm.py (Ollama qwen2.5vl:7b) → текстовое описание
Описание + коды + запрос → knowledge/retriever.py
Всё → reporting/builder.py → Markdown-отчёт

### Этап 4 — FastAPI + Android
Streamlit / Android → FastAPI (/printers, /diagnose, /knowledge)
→ те же сервисы, что и в CLI
Android — тонкий клиент, вся логика на сервере.

## 5. Точки замены (важно для агента)
- PDF-парсер: pymupdf4llm-c ↔ docling (knowledge/ingest.py)
- Векторная БД: ChromaDB ↔ LanceDB / Qdrant Edge (knowledge/store.py)
- Embedding-модель: multilingual-e5-base ↔ bge-m3 (config/settings.py)
- VLM: qwen2.5vl:7b ↔ qwen3.5:4b (vision/vlm.py)
- SNMP: pysnmp (connectors/net_scan.py; отдельный connectors/snmp.py — Этап 2.5)
- Формат отчёта: текстовые шаблоны ru/en (reporting/builder.py) ↔ Markdown/PDF
- Канал печати: PJL/PCL по TCP 9100 (connectors/raw_print.py) ↔ IPP/PS

Замена любой точки не должна менять сигнатуры функций. Публичный API,
на который опираются CLI: get_hp_snapshot, get_event_log, tcp_probe,
identify_printer, scan_ips, scan_subnet, discover_local_subnets, scan_auto,
build_printer_report, build_summary_report, save_report_to_file,
send_raw_print, resolve_error_code. Размерность эмбеддингов — только через
config/settings.py, не хардкодить.

## 6. Модели для локальных агентов
- Ноутбук (RTX 5050 8 ГБ VRAM): Qwen2.5-Coder 7B или Qwen3 8B. НЕ 32B.
- Стационарный ПК (RTX 4070 Ti Super 16 ГБ VRAM, 48 ГБ ОЗУ): 14B–32B.
- Причина: 32B в Q4 ~18–20 ГБ, на ноутбуке уйдёт в swap.

## 7. Ограничения, влияющие на архитектуру
- Windows 11: USB не используем. Только LAN.
- Принтеры со статикой из чужой подсети: решается роутером (Этап 2.5),
  не изменением настроек принтера.
- DHCP на ноутбуке: только вручную, через elevated-терминал.
  Агент не обходит UAC.
- ARP-сниффинг (scapy + Npcap): только Этап 2.5, требует admin.
- Android: USB-хаб не даёт доступ к EWS. Рабочий вариант — роутер с LAN,
  принтер и телефон в одной подсети, телефон ходит к FastAPI.

## 8. Что НЕ делаем на текущем этапе
- Не пишем RAG (Этап 2), VLM (Этап 3), FastAPI/Android (Этап 4).
- Не пишем ARP-сниффинг, настройку роутера и отдельный connectors/snmp.py
  (Этап 2.5).
- Не добавляем зависимости сверх установленных в `.venv`
  (aiohttp, aiohpprinter, pysnmp, pydantic).
- Не меняем сигнатуры публичных функций коннекторов и reporting/builder.py.
- Справочник config/error_codes.py наполнен на Этапе 1.6 и расширяется
  только по фактическим кодам из журналов, без сетевых запросов.

## 9. Критерии готовности этапов
Этап 1 (готово):   python -m scripts.check_printer <ip> стабильно возвращает
                   снапшот и журнал с 1–2 реальных принтеров.
Этап 1.5 (готово): python -m scripts.scan_network [<cidr>] находит принтеры
                   (автопоиск, --passive, --file), процесс завершается сам
                   (SnmpEngine закрыт).
Этап 1.6 (готово): отчёт сохраняется в reports/ и печатается напрямую
                   по TCP 9100; проверено на HP M521dn и M1536dnf.
Этап 2:   запрос по коду ошибки возвращает страницу мануала с этим кодом.
Этап 3:   фото дефекта → VLM-описание → RAG находит релевантный раздел.
Этап 4:   Streamlit-страница работает поверх FastAPI; Android ходит к FastAPI.