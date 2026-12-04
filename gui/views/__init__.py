# gui/views/__init__.py
"""Компоненты интерфейса PrintDoctor.

Пакет содержит панель управления (`ControlBar`), панель парка принтеров
(`FleetPanel`), KPI-карточки (`KpiRow`), инспектор выбранного устройства
(`InspectorPanel`), окно справочника офисов (`OfficesDialog`), окно базы
принтеров (`DeviceDatabaseDialog`), окно аналитики
(`HistoryAnalyticsDialog`), окно результата выгрузки Excel
(`ExportSuccessDialog`) и окно настроек приложения (`SettingsDialog`).
"""

from gui.views.control_bar import ControlBar
from gui.views.devices_dialog import DeviceDatabaseDialog
from gui.views.export_dialog import ExportSuccessDialog
from gui.views.fleet_panel import FleetPanel
from gui.views.history_dialog import HistoryAnalyticsDialog
from gui.views.inspector_panel import InspectorPanel
from gui.views.kpi_cards import KpiRow
from gui.views.offices_dialog import OfficesDialog
from gui.views.settings_dialog import SettingsDialog

__all__ = [
    "ControlBar",
    "DeviceDatabaseDialog",
    "ExportSuccessDialog",
    "FleetPanel",
    "HistoryAnalyticsDialog",
    "InspectorPanel",
    "KpiRow",
    "OfficesDialog",
    "SettingsDialog",
]
