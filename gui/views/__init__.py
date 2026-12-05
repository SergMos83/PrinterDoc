# gui/views/__init__.py
"""Компоненты интерфейса PrintDoctor (единое окно Этапа 2.8).

Пакет содержит четыре представления единого окна — реестр принтеров
(`RegistryView`), сканер и стенд (`ScannerView`), аналитику и отчёты
(`AnalyticsView`) и настройки (`SettingsView`) — а также универсальную
карточку принтера (`PrinterCardDialog`), окно результата выгрузки Excel
(`ExportSuccessDialog`) и модальное окно «Настройка сетей и реестра»
(`NetworkRegistryDialog`).
"""

from gui.views.analytics_view import AnalyticsView
from gui.views.export_dialog import ExportSuccessDialog
from gui.views.network_registry_dialog import NetworkRegistryDialog
from gui.views.printer_card_dialog import PrinterCardDialog
from gui.views.registry_view import RegistryView
from gui.views.scanner_view import ScannerView
from gui.views.settings_view import SettingsView

__all__ = [
    "AnalyticsView",
    "ExportSuccessDialog",
    "NetworkRegistryDialog",
    "PrinterCardDialog",
    "RegistryView",
    "ScannerView",
    "SettingsView",
]
