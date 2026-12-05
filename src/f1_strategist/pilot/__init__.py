"""Preguntas del piloto (Fase 7): contrato común y registro de herramientas."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from .tools_compare import compare_driver, gap_status
from .tools_control import control_tool
from .tools_diagnosis import diagnose_pace
from .tools_drying import track_drying
from .tools_lastpit import last_pit_status
from .tools_projection import projected_position
from .tools_resources import TOOLS as RESOURCE_TOOLS
from .tools_strategy import ask_strategy_or_simulate
from .tools_target import target_lap_time
from .tools_undercut import pit_undercut
from .types import Intent, Tool

# Las herramientas se registran en las tareas Q5 a Q9.
TOOLS: Mapping[Intent, Tool] = MappingProxyType(
    {
        **RESOURCE_TOOLS,
        Intent.AGENT_CONTROL: control_tool,
        Intent.ASK_STRATEGY: ask_strategy_or_simulate,
        Intent.COMPARE_DRIVER: compare_driver,
        Intent.GAP_STATUS: gap_status,
        Intent.PACE_DIAGNOSIS: diagnose_pace,
        Intent.PIT_UNDERCUT: pit_undercut,
        Intent.LAST_PIT_STATUS: last_pit_status,
        Intent.PROJECTED_POSITION: projected_position,
        Intent.TRACK_DRYING: track_drying,
        Intent.TARGET_LAP_TIME: target_lap_time,
    }
)

__all__ = ["TOOLS"]
