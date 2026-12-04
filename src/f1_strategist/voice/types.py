"""Tipos inmutables del contrato de voz (Fase 8).

El resto de módulos de voz comparte estas estructuras. Las peticiones, los
resultados y las instantáneas se serializan a JSON canónico para guardarlos,
compararlos y enviarlos por la API.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any


class VoiceError(Exception):
    """Error base del subsistema de voz (síntesis, dispositivos, micrófono, STT)."""


class SpeechPriority(StrEnum):
    """Prioridad de un mensaje en la cola de habla."""

    CRITICAL = "critical"
    ANSWER = "answer"
    FOLLOWUP = "followup"
    STRATEGIC = "strategic"
    INFORMATIONAL = "informational"


class SpeechOutcome(StrEnum):
    """Resultado final de una petición de habla."""

    SPOKEN = "spoken"
    INTERRUPTED = "interrupted"
    DISCARDED_STALE = "discarded_stale"
    DISCARDED_DUPLICATE = "discarded_duplicate"
    MUTED = "muted"
    FAILED = "failed"


class VoiceState(StrEnum):
    """Estado observable del motor de voz."""

    DISABLED = "disabled"
    IDLE = "idle"
    LISTENING = "listening"
    TRANSCRIBING = "transcribing"
    SPEAKING = "speaking"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SpeechRequest:
    """Texto que debe pronunciarse, ya normalizado para el oído."""

    speech_id: str
    text: str
    spoken_text: str
    priority: SpeechPriority
    lap: int
    created_at: float
    source_id: str | None = None

    def __post_init__(self) -> None:
        _check_text("speech_id", self.speech_id)
        _check_text("text", self.text)
        _check_text("spoken_text", self.spoken_text)
        if not isinstance(self.priority, SpeechPriority):
            raise ValueError("priority debe ser una SpeechPriority")
        _check_int("lap", self.lap, minimum=0)
        _check_finite("created_at", self.created_at)
        _check_opt_text("source_id", self.source_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "speech_id": self.speech_id,
            "text": self.text,
            "spoken_text": self.spoken_text,
            "priority": self.priority.value,
            "lap": self.lap,
            "created_at": self.created_at,
            "source_id": self.source_id,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpeechRequest:
        return cls(
            speech_id=_str(data, "speech_id"),
            text=_str(data, "text"),
            spoken_text=_str(data, "spoken_text"),
            priority=SpeechPriority(_str(data, "priority")),
            lap=_int(data, "lap", 0),
            created_at=_float(data, "created_at", 0.0),
            source_id=_opt_str(data, "source_id"),
        )

    @classmethod
    def from_json(cls, text: str) -> SpeechRequest:
        return cls.from_dict(_loads(text))


@dataclass(frozen=True, slots=True)
class Utterance:
    """Pregunta reconocida del micrófono."""

    utterance_id: str
    text: str
    confidence: float
    duration_s: float
    stt_s: float
    language: str

    def __post_init__(self) -> None:
        _check_text("utterance_id", self.utterance_id)
        # text vacío representa «sin voz» (V6); no es un error de protocolo.
        if not isinstance(self.text, str):
            raise ValueError("text debe ser texto")
        _check_finite("confidence", self.confidence)
        _check_range("confidence", self.confidence, 0.0, 1.0)
        _check_finite("duration_s", self.duration_s)
        _check_range("duration_s", self.duration_s, 0.0, None)
        _check_finite("stt_s", self.stt_s)
        _check_range("stt_s", self.stt_s, 0.0, None)
        _check_text("language", self.language)

    def to_dict(self) -> dict[str, Any]:
        return {
            "utterance_id": self.utterance_id,
            "text": self.text,
            "confidence": self.confidence,
            "duration_s": self.duration_s,
            "stt_s": self.stt_s,
            "language": self.language,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Utterance:
        return cls(
            utterance_id=_str(data, "utterance_id"),
            text=_str(data, "text"),
            confidence=_float(data, "confidence", 0.0),
            duration_s=_float(data, "duration_s", 0.0),
            stt_s=_float(data, "stt_s", 0.0),
            language=_str(data, "language"),
        )

    @classmethod
    def from_json(cls, text: str) -> Utterance:
        return cls.from_dict(_loads(text))


@dataclass(frozen=True, slots=True)
class SpeechEvent:
    """Resultado de una petición de habla, para el registro y la API."""

    speech_id: str
    outcome: SpeechOutcome
    first_audio_s: float | None = None
    total_s: float | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        _check_text("speech_id", self.speech_id)
        if not isinstance(self.outcome, SpeechOutcome):
            raise ValueError("outcome debe ser un SpeechOutcome")
        _check_opt_finite("first_audio_s", self.first_audio_s)
        _check_opt_finite("total_s", self.total_s)
        _check_opt_text("error", self.error)

    def to_dict(self) -> dict[str, Any]:
        return {
            "speech_id": self.speech_id,
            "outcome": self.outcome.value,
            "first_audio_s": self.first_audio_s,
            "total_s": self.total_s,
            "error": self.error,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpeechEvent:
        return cls(
            speech_id=_str(data, "speech_id"),
            outcome=SpeechOutcome(_str(data, "outcome")),
            first_audio_s=_opt_float(data, "first_audio_s"),
            total_s=_opt_float(data, "total_s"),
            error=_opt_str(data, "error"),
        )

    @classmethod
    def from_json(cls, text: str) -> SpeechEvent:
        return cls.from_dict(_loads(text))


@dataclass(frozen=True, slots=True)
class VoiceSnapshot:
    """Estado publicable del motor de voz."""

    state: VoiceState = VoiceState.DISABLED
    muted: bool = False
    volume: float = 1.0
    rate: float = 1.0
    queue_len: int = 0
    last_utterance: Utterance | None = None
    last_spoken: str | None = None
    counters: Mapping[str, int] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, VoiceState):
            raise ValueError("state debe ser un VoiceState")
        if not isinstance(self.muted, bool):
            raise ValueError("muted debe ser booleano")
        _check_finite("volume", self.volume)
        _check_range("volume", self.volume, 0.0, 1.0)
        _check_finite("rate", self.rate)
        _check_range("rate", self.rate, 0.5, 2.0)
        _check_int("queue_len", self.queue_len, minimum=0)
        if self.last_utterance is not None and not isinstance(self.last_utterance, Utterance):
            raise ValueError("last_utterance debe ser una Utterance o None")
        _check_opt_text("last_spoken", self.last_spoken)
        _check_opt_text("error", self.error)
        counters: dict[str, int] = {}
        for key, value in self.counters.items():
            _check_text("counters", key)
            _check_int(f"counters.{key}", value, minimum=0)
            counters[key] = value
        object.__setattr__(self, "counters", MappingProxyType(counters))

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "muted": self.muted,
            "volume": self.volume,
            "rate": self.rate,
            "queue_len": self.queue_len,
            "last_utterance": (
                None if self.last_utterance is None else self.last_utterance.to_dict()
            ),
            "last_spoken": self.last_spoken,
            "counters": dict(self.counters),
            "error": self.error,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VoiceSnapshot:
        utterance = data.get("last_utterance")
        return cls(
            state=VoiceState(_str(data, "state")),
            muted=_bool(data, "muted", False),
            volume=_float(data, "volume", 1.0),
            rate=_float(data, "rate", 1.0),
            queue_len=_int(data, "queue_len", 0),
            last_utterance=(
                None
                if utterance is None
                else Utterance.from_dict(_json_mapping(utterance, "last_utterance"))
            ),
            last_spoken=_opt_str(data, "last_spoken"),
            counters=_int_mapping(data.get("counters", {}), "counters"),
            error=_opt_str(data, "error"),
        )

    @classmethod
    def from_json(cls, text: str) -> VoiceSnapshot:
        return cls.from_dict(_loads(text))


def _dumps(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _loads(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON inválido: {exc}") from exc
    return _json_mapping(data, "payload")


def _json_mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} debe ser un objeto JSON")
    return dict(value)


def _int_mapping(value: object, name: str) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} debe ser un objeto JSON")
    result: dict[str, int] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{name} debe tener claves de texto")
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"{name}.{key} debe ser entero")
        result[key] = item
    return result


def _check_text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} debe ser texto no vacío")


def _check_opt_text(name: str, value: object) -> None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} debe ser texto o None")


def _check_int(name: str, value: object, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} debe ser entero")
    if value < minimum:
        raise ValueError(f"{name} debe ser mayor o igual que {minimum}")


def _check_finite(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} debe ser un número finito")


def _check_opt_finite(name: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} debe ser un número finito")
    if value < 0:
        raise ValueError(f"{name} debe ser mayor o igual que 0")


def _check_range(name: str, value: float, low: float, high: float | None) -> None:
    if value < low or (high is not None and value > high):
        if high is None:
            raise ValueError(f"{name} debe ser mayor o igual que {low}")
        raise ValueError(f"{name} debe estar entre {low} y {high}")


def _str(data: Mapping[str, Any], name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str):
        raise ValueError(f"{name} debe ser texto")
    return value


def _opt_str(data: Mapping[str, Any], name: str) -> str | None:
    value = data.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} debe ser texto o null")
    return value


def _int(data: Mapping[str, Any], name: str, default: int) -> int:
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} debe ser entero")
    return value


def _float(data: Mapping[str, Any], name: str, default: float) -> float:
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} debe ser numérico")
    return float(value)


def _opt_float(data: Mapping[str, Any], name: str) -> float | None:
    value = data.get(name)
    if value is None:
        return None
    return _float(data, name, 0.0)


def _bool(data: Mapping[str, Any], name: str, default: bool) -> bool:
    value = data.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} debe ser booleano")
    return value


__all__ = [
    "SpeechEvent",
    "SpeechOutcome",
    "SpeechPriority",
    "SpeechRequest",
    "Utterance",
    "VoiceError",
    "VoiceSnapshot",
    "VoiceState",
]
