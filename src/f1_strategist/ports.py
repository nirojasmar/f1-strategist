"""Stable interfaces consumed by presentation adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from .agent.types import AgentSnapshot
from .events.types import EventsSnapshot
from .metrics.engine import MetricsSnapshot
from .pilot.types import PilotAnswer, PilotSnapshot
from .race_state import RaceStateSnapshot
from .receiver import StatsSnapshot
from .strategy.types import StrategySnapshot
from .voice.types import VoiceSnapshot


class SessionPort(Protocol):
    @property
    def bound_port(self) -> int: ...

    @property
    def receiver_error(self) -> str | None: ...

    @property
    def capture_path(self) -> Path | None: ...

    def snapshot(self) -> StatsSnapshot: ...

    def race_snapshot(self) -> RaceStateSnapshot: ...

    def metrics_snapshot(self) -> MetricsSnapshot: ...

    def strategy_snapshot(self) -> StrategySnapshot: ...

    def events_snapshot(self) -> EventsSnapshot: ...

    def agent_snapshot(self) -> AgentSnapshot: ...

    def ask_pilot(self, text: str) -> PilotAnswer: ...

    def pilot_snapshot(self) -> PilotSnapshot: ...

    def voice_snapshot(self) -> VoiceSnapshot: ...

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None: ...
