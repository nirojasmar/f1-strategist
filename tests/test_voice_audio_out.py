"""Pruebas de la salida de audio (Fase 8, V4)."""

from __future__ import annotations

import math
import os
import sys
import threading
import wave
from array import array
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from f1_strategist.voice.audio_out import (
    AudioDeviceInfo,
    AudioOutput,
    FileOutput,
    NullOutput,
    PlayResult,
    SystemAudioOutput,
    _resolve_output_device,
)
from f1_strategist.voice.tts import AudioClip
from f1_strategist.voice.types import VoiceError

_RATE = 16_000


def _clip(*, duration_s: float = 0.05, sample: int = 0) -> AudioClip:
    frames = max(1, round(duration_s * _RATE))
    pcm = array("h", [sample] * frames).tobytes()
    return AudioClip(
        pcm_s16le=pcm,
        sample_rate_hz=_RATE,
        channels=1,
        duration_s=frames / _RATE,
        first_audio_s=0.0,
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _device(device_id: str = "0", name: str = "Altavoz") -> AudioDeviceInfo:
    return AudioDeviceInfo(id=device_id, name=name, sample_rate_hz=48_000, is_default=True)


def test_play_result_is_valid_and_immutable() -> None:
    result = PlayResult(played_s=0.5, interrupted=False)
    assert result.error is None
    with pytest.raises(FrozenInstanceError):
        result.played_s = 1.0  # type: ignore[misc]


@pytest.mark.parametrize("played_s", [-0.1, math.nan, math.inf])
def test_play_result_rejects_invalid_duration(played_s: float) -> None:
    with pytest.raises(ValueError, match="played_s"):
        PlayResult(played_s=played_s, interrupted=False)


def test_play_result_rejects_non_boolean_interrupted() -> None:
    with pytest.raises(ValueError, match="interrupted"):
        PlayResult(played_s=0.0, interrupted=1)  # type: ignore[arg-type]


def test_audio_device_info_is_valid_and_immutable() -> None:
    device = _device()
    assert device.is_default is True
    with pytest.raises(FrozenInstanceError):
        device.name = "otro"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"id": ""}, "id"),
        ({"name": ""}, "name"),
        ({"sample_rate_hz": 0}, "sample_rate_hz"),
        ({"is_default": 1}, "is_default"),
    ],
)
def test_audio_device_info_rejects_invalid_values(kwargs: dict[str, object], match: str) -> None:
    values: dict[str, object] = {
        "id": "0",
        "name": "Altavoz",
        "sample_rate_hz": 48_000,
        "is_default": True,
    }
    values.update(kwargs)
    with pytest.raises(ValueError, match=match):
        AudioDeviceInfo(**values)  # type: ignore[arg-type]


def test_adapters_satisfy_the_protocol(tmp_path: Path) -> None:
    outputs: list[AudioOutput] = [NullOutput(), FileOutput(tmp_path / "debug.wav")]
    for output in outputs:
        assert output.list_output_devices() == ()


def test_null_output_plays_the_whole_clip_deterministically() -> None:
    clock = _Clock()
    output = NullOutput(clock=clock, wait=clock.advance)

    result = output.play(_clip(duration_s=1.0))

    assert result == PlayResult(played_s=1.0, interrupted=False)


def test_null_output_respects_a_preset_cancel() -> None:
    cancel = threading.Event()
    cancel.set()

    result = NullOutput().play(_clip(duration_s=5.0), cancel=cancel)

    assert result == PlayResult(played_s=0.0, interrupted=True)


def test_null_output_stop_cuts_playback_immediately() -> None:
    clock = _Clock()

    def _wait(seconds: float) -> None:
        clock.advance(seconds)
        output.stop()

    output = NullOutput(clock=clock, wait=_wait, poll_s=0.01)
    result = output.play(_clip(duration_s=5.0))

    assert result.interrupted is True
    assert result.played_s == pytest.approx(0.01)
    assert result.played_s < 5.0


def test_null_output_cancel_interrupts_mid_playback() -> None:
    clock = _Clock()
    cancel = threading.Event()

    def _wait(seconds: float) -> None:
        clock.advance(seconds)
        cancel.set()

    output = NullOutput(clock=clock, wait=_wait, poll_s=0.01)

    assert output.play(_clip(duration_s=5.0), cancel=cancel).interrupted is True


def test_null_output_rejects_invalid_volume() -> None:
    with pytest.raises(ValueError, match="volume"):
        NullOutput().play(_clip(), volume=1.5)


def test_file_output_writes_scaled_wav(tmp_path: Path) -> None:
    path = tmp_path / "clip.wav"
    frames = 8
    pcm = array("h", [10_000] * frames).tobytes()
    clip = AudioClip(
        pcm_s16le=pcm,
        sample_rate_hz=8_000,
        channels=1,
        duration_s=frames / 8_000,
    )
    clock = _Clock()

    result = FileOutput(path, clock=clock, wait=clock.advance).play(clip, volume=0.5)

    assert result == PlayResult(played_s=clip.duration_s, interrupted=False)
    with wave.open(str(path), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 8_000
        assert wav.getnframes() == frames
        samples = array("h")
        samples.frombytes(wav.readframes(frames))
    if sys.byteorder == "big":
        samples.byteswap()
    assert list(samples) == [5_000] * frames


def test_file_output_does_not_write_when_cancelled(tmp_path: Path) -> None:
    path = tmp_path / "cancelled.wav"
    cancel = threading.Event()
    cancel.set()

    result = FileOutput(path).play(_clip(), cancel=cancel)

    assert result == PlayResult(played_s=0.0, interrupted=True)
    assert not path.exists()


def test_unknown_device_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sounddevice, numpy = object(), object()
    monkeypatch.setattr(SystemAudioOutput, "_load", staticmethod(lambda: (sounddevice, numpy)))
    output = SystemAudioOutput("no-existe")
    monkeypatch.setattr(output, "list_output_devices", lambda: (_device(),))

    with pytest.raises(VoiceError, match="no existe"):
        output.play(_clip())


def test_missing_backend_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SystemAudioOutput, "is_available", staticmethod(lambda: False))

    with pytest.raises(VoiceError, match="sounddevice"):
        SystemAudioOutput().play(_clip())


def test_list_output_devices_reads_sounddevice_input_output_pair(monkeypatch) -> None:
    class _Pair:
        def __init__(self, input_index: int, output_index: int) -> None:
            self._values = (input_index, output_index)

        def __getitem__(self, index: int) -> int:
            return self._values[index]

    raw = [
        {"max_output_channels": 2, "default_samplerate": 48_000, "name": "Altavoz"},
        {"max_output_channels": 2, "default_samplerate": 48_000, "name": "Auriculares"},
    ]
    sounddevice = SimpleNamespace(
        query_devices=lambda: raw,
        default=SimpleNamespace(device=_Pair(1, 1)),
    )

    output = SystemAudioOutput()
    monkeypatch.setattr(output, "_load", lambda: (sounddevice, None))

    devices = output.list_output_devices()

    assert [(device.id, device.is_default) for device in devices] == [
        ("0", False),
        ("1", True),
    ]


def test_resolve_device_accepts_id_or_name() -> None:
    devices = (_device("3", "Altavoz"), _device("4", "Auriculares"))

    assert _resolve_output_device(devices, None) is None
    assert _resolve_output_device(devices, "3") == 3
    assert _resolve_output_device(devices, "Auriculares") == 4
    with pytest.raises(VoiceError, match="no existe"):
        _resolve_output_device(devices, "5")


@pytest.mark.voice_hw
@pytest.mark.skipif(
    not (SystemAudioOutput.is_available() and os.environ.get("F1_AUDIO_HW") == "1"),
    reason="requiere sounddevice y F1_AUDIO_HW=1",
)
def test_system_output_plays_real_audio() -> None:
    result = SystemAudioOutput().play(_clip(duration_s=0.2), volume=0.0)

    assert result.error is None
    assert result.interrupted is False
