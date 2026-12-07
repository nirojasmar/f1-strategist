"""Pruebas de captura de micrófono y del doble determinista (V7)."""

from __future__ import annotations

import threading

import pytest

from f1_strategist.config import VoiceConfig
from f1_strategist.voice import audio_in
from f1_strategist.voice.audio_in import FakeMic, InputDevice, MicCapture, list_input_devices
from f1_strategist.voice.types import VoiceError


class _Clock:
    """Reloj de prueba que avanza un bloque por llamada."""

    def __init__(self, step_s: float, stop: threading.Event | None = None, stop_at_s: float = 0.0):
        self._now_s = 0.0
        self._step_s = step_s
        self._stop = stop
        self._stop_at_s = stop_at_s

    def __call__(self) -> float:
        now_s = self._now_s
        self._now_s += self._step_s
        if self._stop is not None and self._now_s >= self._stop_at_s:
            self._stop.set()
        return now_s


def test_fake_mic_applies_tail_after_stop() -> None:
    stop = threading.Event()
    stop.set()
    mic = FakeMic(VoiceConfig(ptt_tail_ms=300), block_ms=20)
    chunk = mic.record_until(stop)
    assert 0.25 <= chunk.duration_s <= 0.35
    assert chunk.sample_rate_hz == 16_000
    assert len(chunk.pcm_s16le) == round(chunk.duration_s * 16_000) * 2
    assert any(chunk.pcm_s16le)


def test_fake_mic_stops_after_the_ptt_window() -> None:
    stop = threading.Event()
    clock = _Clock(0.02, stop=stop, stop_at_s=0.5)
    mic = FakeMic(VoiceConfig(ptt_tail_ms=300), block_ms=20, clock=clock)
    chunk = mic.record_until(stop)
    assert 0.5 <= chunk.duration_s <= 0.5 + 0.3 + 0.02


def test_fake_mic_caps_a_lost_release_at_max_utterance() -> None:
    mic = FakeMic(VoiceConfig(max_utterance_s=0.1, ptt_tail_ms=300), block_ms=20)
    chunk = mic.record_until(threading.Event())
    assert 0.0 < chunk.duration_s <= 0.1


def test_fake_mic_records_only_between_calls() -> None:
    first_stop = threading.Event()
    first = FakeMic(
        VoiceConfig(ptt_tail_ms=100),
        block_ms=20,
        clock=_Clock(0.02, stop=first_stop, stop_at_s=0.3),
    )
    first_chunk = first.record_until(first_stop)

    second_stop = threading.Event()
    second = FakeMic(
        VoiceConfig(ptt_tail_ms=100),
        block_ms=20,
        clock=_Clock(0.02, stop=second_stop, stop_at_s=0.2),
    )
    second_chunk = second.record_until(second_stop)

    assert first_chunk.duration_s > second_chunk.duration_s
    assert second_chunk.duration_s <= 0.2 + 0.1 + 0.02


def test_mic_capture_reports_missing_optional_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> object:
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(audio_in.importlib, "import_module", missing)
    with pytest.raises(VoiceError, match="Micrófono no disponible"):
        list_input_devices()
    with pytest.raises(VoiceError, match="Micrófono no disponible"):
        MicCapture(VoiceConfig()).record_until(threading.Event())


def test_list_input_devices_filters_outputs_and_marks_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Default:
        device = (1, -1)

    class _SoundDevice:
        default = _Default()

        @staticmethod
        def query_devices() -> list[dict[str, object]]:
            return [
                {"name": "Altavoces", "max_input_channels": 0},
                {"name": "Micrófono", "max_input_channels": 2},
            ]

    monkeypatch.setattr(audio_in, "_load_sounddevice", lambda: _SoundDevice())
    assert list_input_devices() == (InputDevice(1, "Micrófono", 2, True),)


def test_list_input_devices_reports_query_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken:
        class default:
            device = (-1, -1)

        @staticmethod
        def query_devices() -> list[dict[str, object]]:
            raise RuntimeError("PortAudio roto")

    monkeypatch.setattr(audio_in, "_load_sounddevice", lambda: _Broken())
    with pytest.raises(VoiceError, match="No se pudieron enumerar"):
        list_input_devices()


def test_numeric_input_device_is_resolved_by_index() -> None:
    devices = (
        InputDevice(0, "Altavoces", 0),
        InputDevice(1, "Auriculares", 1, default=True),
    )
    assert audio_in._resolve_input_device(None, devices) is None
    assert audio_in._resolve_input_device("1", devices) == 1
    assert audio_in._resolve_input_device("Auriculares", devices) == 1
    with pytest.raises(VoiceError, match="Micrófono no encontrado"):
        audio_in._resolve_input_device("9", devices)


def test_default_input_index_supports_sounddevice_pair() -> None:
    class _Pair:
        def __getitem__(self, index: int) -> int:
            return (1, 3)[index]

    assert audio_in._default_input_index(_Pair()) == 1
    assert audio_in._default_input_index(None) is None
