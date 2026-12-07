"""Control del ingeniero desde el piloto: silenciar, reactivar y repetir (V17)."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from ..metrics.types import Quality
from .types import FactKind, Intent, RoutedQuery, ToolFact, ToolInputs, ToolResult


class ControlAction(StrEnum):
    """Acciones que el piloto puede pedir al ingeniero."""

    MUTE = "mute"
    UNMUTE = "unmute"
    REPEAT = "repeat"


class ControlPort(Protocol):
    """Efectos del control que inyecta la sesión (texto, voz o API)."""

    def set_muted(self, muted: bool) -> None: ...

    def repeat_last(self) -> bool | None: ...

    def last_message(self) -> str | None: ...


_UNMUTE_PHRASES = (
    ("puedes", "hablar"),
    ("ya", "puedes", "hablar"),
    ("habla",),
    ("hablame",),
    ("activa", "el", "ingeniero"),
)
_REPEAT_PHRASES = (("repite",), ("dilo", "otra", "vez"))
_MUTE_PHRASES = (
    ("dejame", "manejar"),
    ("silencio",),
    ("calla",),
    ("callate",),
)


def _contains(tokens: list[str], phrase: tuple[str, ...]) -> bool:
    width = len(phrase)
    return any(tuple(tokens[index : index + width]) == phrase for index in range(len(tokens)))


def detect_action(normalized_text: str) -> ControlAction:
    """Acción del catálogo; el enrutador ya garantizó que es una frase válida."""
    tokens = normalized_text.split()
    if any(_contains(tokens, phrase) for phrase in _UNMUTE_PHRASES):
        return ControlAction.UNMUTE
    if any(_contains(tokens, phrase) for phrase in _REPEAT_PHRASES):
        return ControlAction.REPEAT
    if any(_contains(tokens, phrase) for phrase in _MUTE_PHRASES):
        return ControlAction.MUTE
    return ControlAction.MUTE


def control_tool(routed: RoutedQuery, inputs: ToolInputs) -> ToolResult:
    """Traduce la frase a una acción sin efectos: el motor aplica el control."""
    del inputs
    action = detect_action(routed.normalized_text)
    fact = ToolFact(
        name="action",
        value=action.value,
        unit=None,
        kind=FactKind.MEASURED,
        quality=Quality.OK,
    )
    return ToolResult(
        intent=Intent.AGENT_CONTROL,
        quality=Quality.OK,
        facts=(fact,),
        notes=(f"pilot.answer.agent_control.{action.value}",),
    )
