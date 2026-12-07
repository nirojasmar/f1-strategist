"""Push-to-talk por botón de volante (``BUTN``) y por teclado (Fase 8, V7).

La máquina de estados es pura y determinista: recibe ``now_s`` y no usa reloj.
El inicio se emite al instante para no perder la primera sílaba; el fin se
antirrebota y, si el paquete de soltado se pierde, ``tick`` corta la captura al
llegar a ``max_utterance_s``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from ..config import VoiceConfig
from ..parser import EventDetail, EventPacket, ParsedPacket

# En BUTN, «UDP Action 1 a 12» son los bits 20 a 31 del uint32 de detalle.
_BITMASK_FIRST_UDP_ACTION = 0x00100000
_UDP_ACTIONS = range(1, 13)

_SOURCE_UDP = "udp"
_SOURCE_KEY = "key"
_SOURCE_TIMEOUT = "timeout"
_SOURCE_SESSION = "session"


class PttEventKind(StrEnum):
    """Transición de push-to-talk."""

    START = "start"
    END = "end"


@dataclass(frozen=True, slots=True)
class PttEvent:
    """Inicio o fin de una pregunta hablada."""

    kind: PttEventKind
    now_s: float
    source: str = _SOURCE_UDP

    def __post_init__(self) -> None:
        if not isinstance(self.kind, PttEventKind):
            raise ValueError("kind debe ser un PttEventKind")
        if (
            isinstance(self.now_s, bool)
            or not isinstance(self.now_s, (int, float))
            or not math.isfinite(self.now_s)
        ):
            raise ValueError("now_s debe ser un número finito")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source debe ser texto no vacío")


def ptt_button_mask(udp_action: int) -> int:
    """Bit del botón UDP Action (1 a 12) dentro del detalle de ``BUTN``."""
    if isinstance(udp_action, bool) or not isinstance(udp_action, int):
        raise ValueError("udp_action debe ser entero")
    if udp_action not in _UDP_ACTIONS:
        raise ValueError("udp_action debe estar entre 1 y 12")
    return _BITMASK_FIRST_UDP_ACTION << (udp_action - 1)


class PushToTalk:
    """Combina el botón del volante y una tecla de la consola en eventos PTT."""

    def __init__(self, cfg: VoiceConfig, *, debounce_s: float = 0.02) -> None:
        if (
            isinstance(debounce_s, bool)
            or not isinstance(debounce_s, (int, float))
            or not math.isfinite(debounce_s)
            or debounce_s < 0
        ):
            raise ValueError("debounce_s debe ser un número finito no negativo")
        self._debounce_s = float(debounce_s)
        self._max_utterance_s = cfg.max_utterance_s
        self._mask = ptt_button_mask(cfg.ptt_udp_action)
        self._udp_down = False
        self._key_down = False
        self._pressed = False
        self._started_at_s = 0.0
        self._release_pending = False
        self._release_since_s = 0.0
        self._release_source = _SOURCE_UDP
        self._ignore_until_release = False
        self._session_uid: int | None = None
        self._last_now_s = 0.0

    @property
    def pressed(self) -> bool:
        """``True`` mientras la captura debe estar abierta."""
        return self._pressed

    def on_packet(self, packet: ParsedPacket, *, now_s: float) -> PttEvent | None:
        """Procesa un paquete; solo reacciona a ``BUTN`` del botón configurado."""
        self._last_now_s = now_s
        uid = packet.header.session_uid
        if self._session_uid is None:
            self._session_uid = uid
        elif uid != self._session_uid:
            event = self.reset_session()
            self._session_uid = uid
            if event is not None:
                return event
        if not isinstance(packet, EventPacket):
            return None
        if packet.event_code.name != "buttons":
            return None
        detail = packet.detail
        if not isinstance(detail, EventDetail) or not detail.values:
            return None
        value = detail.values[0]
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        self._udp_down = bool(value & self._mask)
        return self._advance(now_s, _SOURCE_UDP)

    def on_key(self, pressed: bool, *, now_s: float) -> PttEvent | None:
        """Respaldo por tecla de la consola."""
        self._last_now_s = now_s
        self._key_down = bool(pressed)
        return self._advance(now_s, _SOURCE_KEY)

    def tick(self, now_s: float) -> PttEvent | None:
        """Resuelve el antirrebote pendiente o el corte por ``max_utterance_s``."""
        self._last_now_s = now_s
        if self._pressed and now_s - self._started_at_s >= self._max_utterance_s:
            raw = self._udp_down or self._key_down
            return self._finish(now_s, _SOURCE_TIMEOUT, ignore_while_down=raw)
        if self._release_pending and now_s - self._release_since_s >= self._debounce_s:
            return self._finish(now_s, self._release_source)
        return None

    def reset_session(self) -> PttEvent | None:
        """Cierra la captura en un reinicio de sesión, aunque el botón siga pulsado."""
        event = None
        if self._pressed:
            event = PttEvent(PttEventKind.END, self._last_now_s, _SOURCE_SESSION)
        self._udp_down = False
        self._key_down = False
        self._pressed = False
        self._started_at_s = 0.0
        self._release_pending = False
        self._ignore_until_release = False
        self._session_uid = None
        return event

    def _advance(self, now_s: float, source: str) -> PttEvent | None:
        raw = self._udp_down or self._key_down
        if self._pressed and now_s - self._started_at_s >= self._max_utterance_s:
            return self._finish(now_s, _SOURCE_TIMEOUT, ignore_while_down=raw)
        if self._ignore_until_release:
            if raw:
                return None
            self._ignore_until_release = False
        if not self._pressed:
            self._release_pending = False
            if not raw:
                return None
            self._pressed = True
            self._started_at_s = now_s
            return PttEvent(PttEventKind.START, now_s, source)
        if raw:
            self._release_pending = False
            return None
        if self._release_pending:
            if now_s - self._release_since_s >= self._debounce_s:
                return self._finish(now_s, self._release_source)
            return None
        if self._debounce_s <= 0:
            return self._finish(now_s, source)
        self._release_pending = True
        self._release_since_s = now_s
        self._release_source = source
        return None

    def _finish(self, now_s: float, source: str, *, ignore_while_down: bool = False) -> PttEvent:
        self._pressed = False
        self._started_at_s = 0.0
        self._release_pending = False
        self._ignore_until_release = ignore_while_down
        return PttEvent(PttEventKind.END, now_s, source)


__all__ = ["PttEvent", "PttEventKind", "PushToTalk", "ptt_button_mask"]
