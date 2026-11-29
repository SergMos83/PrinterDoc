# data/manuals/ — PDF сервис-мануалов

## Назначение
Здесь лежат PDF сервис-мануалов, по которым строится RAG-индекс Этапа 2.
PDF в git не коммитятся (см. `.gitignore`), коммитится только этот README
и структура папки.

## Правила именования
- Имя файла = `manual_id` (без `.pdf`). Используется как стабильный ключ
  в ChromaDB, поэтому переименование после индексации требует `--reset`.
- Формат: lowercase, snake_case, `{vendor}_{series}_{models}_service_manual.pdf`.
- Пример: `hp_laserjet_pro_mfp_m521_service_manual.pdf` → `manual_id` =
  `hp_laserjet_pro_mfp_m521_service_manual`.

## Текущий состав (Этап 2, только HP)
| # | Файл | manual_id |
|---|------|-----------|
| 1 | hp_color_laserjet_enterprise_cp4020_cp4025_cp4520_cp4525_service_manual.pdf | hp_color_laserjet_enterprise_cp4020_cp4025_cp4520_cp4525_service_manual |
| 2 | hp_laserjet_professional_m1130_m1210_mfp_service_manual.pdf | hp_laserjet_professional_m1130_m1210_mfp_service_manual |
| 3 | hp_laserjet_4200_4250_4300_4350_service_manual.pdf | hp_laserjet_4200_4250_4300_4350_service_manual |
| 4 | hp_laserjet_m1530_series_service_manual.pdf | hp_laserjet_m1530_series_service_manual |
| 5 | hp_laserjet_pro_mfp_m521_service_manual.pdf | hp_laserjet_pro_mfp_m521_service_manual |
| 6 | hp_laserjet_pro_400_m401_service_manual.pdf | hp_laserjet_pro_400_m401_service_manual |

## Добавление нового мануала
1. Переименовать по правилам выше.
2. Положить в эту папку.
3. Добавить строку в таблицу состава.
4. Переиндексировать: `python -m scripts.ingest_manuals --reset`
   (появится на под-этапе 2.5).

## Ограничения
- Только HP на Этапе 2. Другие вендоры — после рабочего прототипа
  (Этап 2.5+, потребуется `config/vendor_patterns.py`).
- PDF со сканами (без текстового слоя) на Этапе 2 не поддерживаются:
  `ingest.py` вернёт пустой список и запишет предупреждение в лог.
  OCR — отдельный под-этап после прототипа.