# config/error_codes.py
"""Справочник кодов ошибок принтеров HP LaserJet.

Содержит точные расшифровки известных кодов журнала событий, обобщённые
описания по семействам (двузначный префикс до точки) и функцию поиска
описания по коду. Сетевые запросы и RAG не используются: все данные
хранятся локально в этом модуле.
"""

# Точные коды ошибок HP LaserJet и их расшифровка на русском языке.
KNOWN_CODES: dict[str, str] = {
    # --- 10.xxxx: расходные материалы и чипы ---
    "10.0000": "Ошибка памяти расходного материала",
    "10.1000": "Ошибка памяти картриджа",
    "10.1001": "Ошибка памяти картриджа: картридж не определяется",
    "10.1002": "Ошибка памяти картриджа: картридж повреждён",
    "10.1003": "Ошибка памяти картриджа: картридж установлен неверно",
    "10.3000": "Установлен неподдерживаемый картридж",
    "10.3100": "Установлен неподдерживаемый или заблокированный картридж / ошибка чипа",
    "10.3200": "Установлен картридж, заблокированный для данного региона",
    "10.4000": "Установлен неоригинальный расходный материал",
    "10.9000": "Расходный материал изношен / требуется замена",
    # --- 13.xxxx: замятие бумаги ---
    "13.0000": "Замятие бумаги",
    "13.0001": "Замятие бумаги в лотке 1",
    "13.0002": "Замятие бумаги в лотке 2",
    "13.0100": "Замятие в лотке подачи",
    "13.0200": "Замятие в зоне регистрации",
    "13.0300": "Замятие бумаги в области дуплекса",
    "13.0500": "Замятие в узле термозакрепления / печке",
    "13.0600": "Замятие на выходе из печки",
    "13.0900": "Замятие бумаги в выходном лотке",
    "13.1000": "Замятие в дуплексе",
    "13.2000": "Замятие при открытой крышке / остаток бумаги в тракте",
    # --- 20.xxxx / 21.xxxx: память и задание ---
    "20.0000": "Недостаточно памяти",
    "21.0000": "Переполнение буфера страницы",
    # --- 30.xxxx: блок сканера и АПД ---
    "30.0000": "Ошибка сканера",
    "30.0001": "Ошибка блока сканера",
    "30.0006": "Ошибка калибровки сканера",
    "30.0012": "Сбой калибровки или лампы сканера",
    "30.0013": "Сбой калибровки сканера / неудачная калибровка",
    "30.0017": "Ошибка позиционирования или шлейфа сканера",
    "30.0101": "Ошибка автоподатчика документов АПД",
    # --- 41.xxxx: тракт подачи бумаги и датчики ---
    "41.0000": "Временная ошибка печати / сбой датчика бумаги",
    "41.0003": "Временная ошибка печати (проверьте бумагу в лотке)",
    "41.0100": "Ошибка датчика бумаги",
    "41.0200": "Ошибка луча лазера / синхронизации",
    "41.0300": "Несоответствие формата бумаги в лотке",
    "41.0310": "Несоответствие формата бумаги в лотке 1",
    "41.0320": "Несоответствие формата бумаги в лотке 2",
    "41.0400": "Несоответствие формата бумаги при двусторонней печати",
    # --- 49.xxxx: микропрограмма и задания печати ---
    "49.0000": "Критическая ошибка микропрограммы / сбой задания печати",
    "49.0001": "Критическая ошибка микропрограммы (перезагрузите устройство)",
    "49.0002": "Критическая ошибка микропрограммы (обновите прошивку)",
    "49.4C02": "Ошибка микропрограммы / сбой задания печати",
    "49.4C05": "Ошибка микропрограммы / сбой задания печати",
    "49.4C06": "Ошибка микропрограммы / сбой задания печати",
    "49.4E00": "Ошибка микропрограммы (перезагрузите устройство)",
    # --- 50.xxxx: узел термозакрепления (печка) ---
    "50.0000": "Ошибка узла термозакрепления (печки)",
    "50.1000": "Низкая температура печки",
    "50.2000": "Ошибка разогрева печки",
    "50.3000": "Перегрев печки",
    "50.4000": "Сбой электропитания печки",
    "50.5000": "Ошибка датчика температуры печки",
    "50.6000": "Ошибка напряжения печки",
    "50.7000": "Сбой механизма давления печки",
    "50.9000": "Ошибка узла термозакрепления (износ)",
    "50.1F00": "Низкая температура печки (проверьте подключение)",
    "50.2F00": "Ошибка разогрева печки (замените узел термозакрепления)",
    "50.3F00": "Перегрев печки (проверьте вентиляцию)",
    "50.4F00": "Сбой электропитания печки (проверьте цепь питания)",
    "50.7F00": "Сбой механизма давления печки (обратитесь в сервис)",
    "50.F000": "Критическая ошибка узла термозакрепления",
    # --- 51.xxxx: блок лазера ---
    "51.0000": "Ошибка блока лазера / полигон-мотора",
    "51.0001": "Ошибка блока лазера",
    "51.1000": "Потеря луча лазера",
    "51.2000": "Ошибка двигателя полигона лазера",
    # --- 52.xxxx: скорость сканера лазера ---
    "52.0000": "Неверная скорость вращения полигона лазера",
    "52.0100": "Ошибка скорости сканирования лазера",
    "52.0200": "Ошибка синхронизации сканера лазера",
    # --- 54.xxxx: внутренние датчики ---
    "54.0000": "Ошибка датчиков внутри принтера",
    "54.0100": "Ошибка датчика температуры",
    "54.0200": "Ошибка датчика бумаги",
    "54.0300": "Ошибка датчика положения двери",
    # --- 55.xxxx: связь форматера и двигателя ---
    "55.0000": "Ошибка связи контроллера форматера и двигателя",
    "55.0100": "Ошибка связи форматера и двигателя",
    "55.0200": "Ошибка связи форматера с платой управления",
    # --- 57.xxxx: вентиляторы ---
    "57.0000": "Ошибка вентилятора",
    "57.0001": "Ошибка вентилятора (проверьте разъём и питание)",
    "57.0100": "Ошибка вентилятора блока питания",
    # --- 58.xxxx: датчик среды и блок питания ---
    "58.0000": "Ошибка датчика среды / блока питания",
    "58.0001": "Ошибка датчика температуры окружающей среды",
    "58.0100": "Ошибка блока питания",
    # --- 59.xxxx: двигатели привода ---
    "59.0000": "Ошибка главного двигателя привода",
    "59.0010": "Ошибка двигателя привода (перегрузка)",
    "59.0020": "Ошибка двигателя привода (нет вращения)",
    "59.0030": "Сбой двигателя фьюзера / привода",
    # --- 60.xxxx: лотки ---
    "60.0001": "Ошибка подъёмника лотка 1",
    "60.0002": "Ошибка подъёмника лотка 2",
    "60.0003": "Ошибка подъёмника лотка 3",
    # --- 79.xxxx: системные сбои ---
    "79.0000": "Системная ошибка микропрограммы / перезагрузите устройство",
    "79.0001": "Системная ошибка микропрограммы (перезагрузите устройство)",
    "79.0002": "Системная ошибка микропрограммы (обновите прошивку)",
}

# Точные коды ошибок HP LaserJet и их расшифровка на английском языке.
# Используется при прямой печати отчёта на принтер (lang="en"), чтобы
# не зависеть от наличия кириллических шрифтов в прошивке аппарата.
KNOWN_CODES_EN: dict[str, str] = {
    # --- 10.xxxx: supplies and chips ---
    "10.0000": "Supply memory error",
    "10.1000": "Cartridge memory error",
    "10.1001": "Cartridge memory error: cartridge not detected",
    "10.1002": "Cartridge memory error: cartridge damaged",
    "10.1003": "Cartridge memory error: cartridge installed incorrectly",
    "10.3000": "Unsupported cartridge installed",
    "10.3100": "Unsupported or blocked cartridge / chip error",
    "10.3200": "Region-restricted cartridge installed",
    "10.3300": "Supply chip error / protected cartridge blocked",
    "10.4000": "Non-original supply installed",
    "10.9000": "Supply exhausted / replacement required",
    # --- 13.xxxx: paper jams ---
    "13.0000": "Paper jam",
    "13.0001": "Paper jam in tray 1",
    "13.0002": "Paper jam in tray 2",
    "13.0100": "Jam in the pickup tray",
    "13.0200": "Jam in the registration area",
    "13.0300": "Paper jam in the duplex area",
    "13.0500": "Jam in the fuser area",
    "13.0600": "Jam at the fuser exit",
    "13.0900": "Paper jam in the output tray",
    "13.1000": "Duplex jam",
    "13.2000": "Jam with cover open / media left in the paper path",
    # --- 20.xxxx / 21.xxxx: memory and jobs ---
    "20.0000": "Insufficient memory",
    "21.0000": "Page buffer overflow",
    # --- 30.xxxx: scanner and ADF ---
    "30.0000": "Scanner error",
    "30.0001": "Scanner assembly error",
    "30.0006": "Scanner calibration error",
    "30.0012": "Scanner calibration or lamp failure",
    "30.0013": "Scanner calibration failure",
    "30.0017": "Scanner positioning or flat-ribbon cable error",
    "30.0101": "Automatic document feeder (ADF) error",
    "30.3100": "Scanner assembly failure",
    # --- 41.xxxx: paper feed path and sensors ---
    "41.0000": "Temporary print error / media sensor failure",
    "41.0003": "Temporary print error (check paper in the tray)",
    "41.0100": "Media sensor error",
    "41.0200": "Laser beam / beam synchronization error",
    "41.0300": "Paper size mismatch in the tray",
    "41.0310": "Paper size mismatch in tray 1",
    "41.0320": "Paper size mismatch in tray 2",
    "41.0400": "Paper size mismatch in duplex printing",
    # --- 49.xxxx: firmware and print jobs ---
    "49.0000": "Critical firmware error / print job failure",
    "49.0001": "Critical firmware error (restart the device)",
    "49.0002": "Critical firmware error (update the firmware)",
    "49.4C02": "Firmware error / print job failure",
    "49.4C05": "Firmware error / print job failure",
    "49.4C06": "Firmware error / print job failure",
    "49.4E00": "Firmware error (restart the device)",
    # --- 50.xxxx: fuser ---
    "50.0000": "Fuser error",
    "50.1000": "Fuser low temperature",
    "50.2000": "Fuser warm-up error",
    "50.3000": "Fuser overheat",
    "50.4000": "Fuser power supply failure",
    "50.5000": "Fuser temperature sensor error",
    "50.6000": "Fuser voltage error",
    "50.7000": "Fuser pressure mechanism failure",
    "50.9000": "Fuser unit error (wear)",
    "50.1F00": "Fuser low temperature (check the connection)",
    "50.2F00": "Fuser warm-up error (replace the fuser)",
    "50.3F00": "Fuser overheat (check ventilation)",
    "50.4F00": "Fuser power supply failure (check the power circuit)",
    "50.7F00": "Fuser pressure mechanism failure (contact service)",
    "50.F000": "Critical fuser error",
    # --- 51.xxxx: laser unit ---
    "51.0000": "Laser unit / polygon motor error",
    "51.0001": "Laser unit error",
    "51.1000": "Laser beam loss",
    "51.2000": "Laser polygon motor error",
    # --- 52.xxxx: laser scanner speed ---
    "52.0000": "Incorrect laser polygon rotation speed",
    "52.0100": "Laser scan speed error",
    "52.0200": "Laser scanner synchronization error",
    # --- 54.xxxx: internal sensors ---
    "54.0000": "Internal printer sensor error",
    "54.0100": "Temperature sensor error",
    "54.0200": "Media sensor error",
    "54.0300": "Door position sensor error",
    # --- 55.xxxx: formatter and engine communication ---
    "55.0000": "Formatter to engine controller communication error",
    "55.0100": "Formatter to engine communication error",
    "55.0200": "Formatter to control board communication error",
    # --- 57.xxxx: fans ---
    "57.0000": "Fan error",
    "57.0001": "Fan error (check the connector and power)",
    "57.0100": "Power supply fan error",
    # --- 58.xxxx: media sensor and power supply ---
    "58.0000": "Media sensor / power supply error",
    "58.0001": "Ambient temperature sensor error",
    "58.0100": "Power supply error",
    # --- 59.xxxx: drive motors ---
    "59.0000": "Main drive motor error",
    "59.0010": "Drive motor error (overload)",
    "59.0020": "Drive motor error (no rotation)",
    "59.0030": "Fuser / drive motor failure",
    # --- 60.xxxx: trays ---
    "60.0001": "Tray 1 lift motor error",
    "60.0002": "Tray 2 lift motor error",
    "60.0003": "Tray 3 lift motor error",
    # --- 79.xxxx: system failures ---
    "79.0000": "System firmware error / restart the device",
    "79.0001": "System firmware error (restart the device)",
    "79.0002": "System firmware error (update the firmware)",
}

# Обобщённые описания по семействам: ключ — двузначный префикс до первой точки.
PREFIX_CODES: dict[str, str] = {
    "10": "Ошибка расходного материала / чипа картриджа",
    "13": "Замятие бумаги",
    "20": "Недостаточно памяти",
    "21": "Переполнение буфера страницы",
    "30": "Ошибка блока сканера",
    "41": "Ошибка тракта подачи бумаги",
    "49": "Сбой прошивки / задания печати",
    "50": "Ошибка узла термозакрепления (печки)",
    "51": "Ошибка блока лазера",
    "52": "Ошибка скорости сканера лазера",
    "54": "Ошибка внутреннего датчика",
    "55": "Ошибка связи форматера и двигателя",
    "57": "Ошибка вентилятора",
    "58": "Ошибка блока питания или датчика среды",
    "59": "Ошибка двигателя привода",
    "60": "Ошибка механизма лотка",
    "79": "Критическая системная ошибка",
}


# Обобщённые описания по семействам на английском языке: ключ — двузначный
# префикс до первой точки. Используется при lang="en".
PREFIX_CODES_EN: dict[str, str] = {
    "10": "Supply / Cartridge Chip Error",
    "13": "Paper Jam",
    "20": "Insufficient Memory",
    "21": "Page Buffer Overflow",
    "30": "Scanner Error",
    "41": "Media Feed Path Error",
    "49": "Firmware / Print Job Failure",
    "50": "Fuser Error",
    "51": "Laser Unit Error",
    "52": "Laser Scanner Speed Error",
    "54": "Internal Sensor Error",
    "55": "Formatter / Engine Communication Error",
    "57": "Fan Error",
    "58": "Power Supply or Media Sensor Error",
    "59": "Drive Motor Error",
    "60": "Tray Mechanism Error",
    "79": "Critical System Error",
}


def resolve_error_code(code: str, lang: str = "ru") -> str:
    """
    Вернуть расшифровку кода ошибки HP на выбранном языке.

    Параметры:
      - code: код из журнала событий, например '13.0001';
      - lang: язык расшифровки: `ru` (по умолчанию) или `en`.

    Порядок поиска для `lang="ru"`:
    1. Точное совпадение в KNOWN_CODES.
    2. Поиск по префиксу до первой точки (например, '13' из '13.0012') в PREFIX_CODES.
    3. Если ничего не найдено — вернуть 'Неизвестный код'.

    Порядок поиска для `lang="en"`:
    1. Точное совпадение в KNOWN_CODES_EN.
    2. Поиск по префиксу до первой точки в PREFIX_CODES_EN.
    3. Если ничего не найдено — вернуть 'Unknown Error'.
    """
    normalized = code.strip()

    if str(lang).strip().lower() == "en":
        exact_en: str | None = KNOWN_CODES_EN.get(normalized)
        if exact_en is not None:
            return exact_en

        prefix_en: str = normalized.split(".", 1)[0]
        generic_en: str | None = PREFIX_CODES_EN.get(prefix_en)
        if generic_en is not None:
            return generic_en

        return "Unknown Error"

    exact: str | None = KNOWN_CODES.get(normalized)
    if exact is not None:
        return exact

    prefix: str = normalized.split(".", 1)[0]
    generic: str | None = PREFIX_CODES.get(prefix)
    if generic is not None:
        return generic

    return "Неизвестный код"


