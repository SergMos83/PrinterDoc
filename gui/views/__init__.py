# gui/views/__init__.py
"""Компоненты интерфейса PrintDoctor.

Пакет содержит панель управления (`ControlBar`), панель парка принтеров
(`FleetPanel`), KPI-карточки (`KpiRow`), инспектор выбранного устройства
(`InspectorPanel`) и окно справочника офисов (`OfficesDialog`).
"""

from gui.views.control_bar import ControlBar
from gui.views.fleet_panel import FleetPanel
from gui.views.inspector_panel import InspectorPanel
from gui.views.kpi_cards import KpiRow
from gui.views.offices_dialog import OfficesDialog

__all__ = [
    "ControlBar",
    "FleetPanel",
    "InspectorPanel",
    "KpiRow",
    "OfficesDialog",
]
