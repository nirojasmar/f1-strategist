"""Contrato de voz: serialización estable, inmutabilidad y validación."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from f1_strategist.voice.types import (
    SpeechEvent,
    SpeechOutcome,
    SpeechPriority,
    SpeechRequest,
    Utterance,
    VoiceError,
    VoiceSnapshot,
    VoiceState,
)


def _request() -> SpeechRequest:
    return SpeechRequest(
        speech_id="speech-1",
        text="Gap 1.8 s",
        spoken_text="uno coma ocho segundos",
        priority=SpeechPriority.ANSWER,
        lap=12,
        created_at=100.5,
        source_id="answer-1",
    )


def _utterance() -> Utterance:
    return Utterance(
        utterance_id="utterance-1",
        text="¿Cuánto combustible queda?",
        confidence=0.92,
        duration_s=2.4,
        stt_s=0.35,
        language="es",
    )


def _event() -> SpeechEvent:
    return SpeechEvent(
        speech_id="speech-1",
        outcome=SpeechOutcome.SPOKEN,
        first_audio_s=0.12,
        total_s=1.8,
    )


def _snapshot() -> VoiceSnapshot:
    return VoiceSnapshot(
        state=VoiceState.IDLE,
        muted=False,
        volume=0.8,
        rate=1.2,
        queue_len=2,
        last_utterance=_utterance(),
        last_spoken="uno coma ocho segundos",
        counters={"spoken": 3, "failed": 0},
    )


@pytest.mark.parametrize(
    "value",
    [_request(), _utterance(), _event(), _snapshot()],
    ids=["request", "utterance", "event", "snapshot"],
)
def test_json_round_trip(
    value: SpeechRequest | Utterance | SpeechEvent | VoiceSnapshot,
) -> None:
    assert value.from_json(value.to_json()) == value


def test_json_is_canonical_and_keeps_spanish_text() -> None:
    expected = (
        '{"created_at":100.5,"lap":12,"priority":"answer","source_id":"answer-1",'
        '"speech_id":"speech-1","spoken_text":"uno coma ocho segundos","text":"Gap 1.8 s"}'
    )
    assert _request().to_json() == expected


def test_types_are_immutable() -> None:
    request = _request()
    with pytest.raises(FrozenInstanceError):
        request.text = "otra"  # type: ignore[misc]

    snapshot = _snapshot()
    with pytest.raises(TypeError):
        snapshot.counters["spoken"] = 4  # type: ignore[index]


def test_snapshot_defaults_to_disabled() -> None:
    snapshot = VoiceSnapshot()
    assert snapshot.state is VoiceState.DISABLED
    assert snapshot.muted is False
    assert snapshot.counters == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"speech_id": " "},
        {"text": ""},
        {"spoken_text": ""},
        {"lap": -1},
        {"created_at": float("nan")},
    ],
)
def test_request_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    values = _request().to_dict()
    values.update(kwargs)
    with pytest.raises(ValueError):
        SpeechRequest.from_dict(values)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"confidence": -0.1},
        {"confidence": 1.1},
        {"duration_s": -0.1},
        {"stt_s": float("inf")},
        {"language": ""},
    ],
)
def test_utterance_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    values = _utterance().to_dict()
    values.update(kwargs)
    with pytest.raises(ValueError):
        Utterance.from_dict(values)


def test_utterance_allows_empty_text_as_silence() -> None:
    utterance = Utterance(
        utterance_id="utterance-silence",
        text="",
        confidence=0.0,
        duration_s=0.0,
        stt_s=0.1,
        language="es",
    )
    assert Utterance.from_json(utterance.to_json()) == utterance


def test_voice_error_is_a_base_exception() -> None:
    assert issubclass(VoiceError, Exception)
    with pytest.raises(VoiceError):
        raise VoiceError("falló la síntesis")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"first_audio_s": -0.1},
        {"total_s": float("nan")},
        {"error": 1},
    ],
)
def test_event_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    values = _event().to_dict()
    values.update(kwargs)
    with pytest.raises(ValueError):
        SpeechEvent.from_dict(values)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"volume": -0.1},
        {"volume": 1.1},
        {"rate": 0.4},
        {"rate": 2.1},
        {"queue_len": -1},
        {"counters": {"spoken": -1}},
        {"counters": {"spoken": True}},
    ],
)
def test_snapshot_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    values = _snapshot().to_dict()
    values.update(kwargs)
    with pytest.raises(ValueError):
        VoiceSnapshot.from_dict(values)


def test_enum_values_are_stable() -> None:
    assert [item.value for item in SpeechPriority] == [
        "critical",
        "answer",
        "followup",
        "strategic",
        "informational",
    ]
    assert [item.value for item in SpeechOutcome] == [
        "spoken",
        "interrupted",
        "discarded_stale",
        "discarded_duplicate",
        "muted",
        "failed",
    ]
    assert [item.value for item in VoiceState] == [
        "disabled",
        "idle",
        "listening",
        "transcribing",
        "speaking",
        "error",
    ]
