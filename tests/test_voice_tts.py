"""Síntesis de voz: contrato, doble determinista y adaptadores (V3)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from f1_strategist.voice import tts
from f1_strategist.voice.tts import (
    AudioClip,
    FakeSynthesizer,
    PiperSynthesizer,
    SpeechCancelled,
    SpeechSynthesizer,
    SystemSynthesizer,
    create_synthesizer,
)
from f1_strategist.voice.types import VoiceError


def _clip() -> AudioClip:
    pcm = b"\x00\x00" * 160
    return AudioClip(
        pcm_s16le=pcm,
        sample_rate_hz=16_000,
        channels=1,
        duration_s=160 / 16_000,
        first_audio_s=0.2,
    )


def _clock(values: list[float]) -> Callable[[], float]:
    calls = 0

    def now() -> float:
        nonlocal calls
        value = values[min(calls, len(values) - 1)]
        calls += 1
        return value

    return now


def test_audio_clip_is_valid_and_immutable() -> None:
    clip = _clip()
    assert clip.n_frames == 160
    assert clip.duration_s == pytest.approx(0.01)
    with pytest.raises(FrozenInstanceError):
        clip.pcm_s16le = b""  # type: ignore[misc]


@pytest.mark.parametrize(
    ("sample_rate_hz", "channels", "duration_s", "pcm"),
    [
        (0, 1, 0.0, b""),
        (16_000, 3, 0.0, b""),
        (16_000, 1, -0.1, b""),
        (16_000, 1, 0.5, b"\x00\x00" * 160),
        (16_000, 1, 0.0, b"\x00"),
    ],
)
def test_audio_clip_rejects_invalid_values(
    sample_rate_hz: int, channels: int, duration_s: float, pcm: bytes
) -> None:
    with pytest.raises(ValueError):
        AudioClip(pcm, sample_rate_hz, channels, duration_s)


def test_fake_is_deterministic_and_duration_tracks_text() -> None:
    synth = FakeSynthesizer()
    short = synth.synthesize("uno")
    again = synth.synthesize("uno")
    long = synth.synthesize("uno dos tres cuatro cinco seis siete ocho nueve diez")

    assert short.pcm_s16le == again.pcm_s16le
    assert short.duration_s == again.duration_s
    assert long.duration_s > short.duration_s
    assert short.channels == 1
    assert short.sample_rate_hz > 0


def test_fake_rate_scales_duration() -> None:
    synth = FakeSynthesizer()
    normal = synth.synthesize("gap uno coma ocho segundos")
    fast = synth.synthesize("gap uno coma ocho segundos", rate=2.0)
    assert fast.duration_s < normal.duration_s * 0.6


def test_fake_measures_first_audio() -> None:
    synth = FakeSynthesizer(clock=_clock([10.0, 10.25]))
    clip = synth.synthesize("uno")
    assert clip.first_audio_s == pytest.approx(0.25)


def test_fake_cancels_before_starting() -> None:
    synth = FakeSynthesizer()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SpeechCancelled):
        synth.synthesize("uno dos tres", cancel=cancel)


def test_fake_cancels_between_chunks() -> None:
    cancel = threading.Event()
    calls = 0

    def clock() -> float:
        nonlocal calls
        calls += 1
        if calls == 2:
            cancel.set()
            return 0.5
        return 0.0

    synth = FakeSynthesizer(clock=clock)
    with pytest.raises(SpeechCancelled):
        synth.synthesize("uno dos tres cuatro cinco seis siete ocho nueve diez", cancel=cancel)
    assert calls == 2


def test_fake_caches_short_phrases_only() -> None:
    synth = FakeSynthesizer(clock=lambda: 0.0)
    first = synth.synthesize("hola ingeniero")
    second = synth.synthesize("hola ingeniero")
    assert synth.cache_hits == 1
    assert first.pcm_s16le == second.pcm_s16le
    assert second.first_audio_s == pytest.approx(0.0)

    long_text = "palabra " * 12
    synth.synthesize(long_text)
    synth.synthesize(long_text)
    assert synth.cache_hits == 1


def test_fake_implements_protocol_and_declares_capabilities() -> None:
    synth = FakeSynthesizer()
    assert isinstance(synth, SpeechSynthesizer)
    assert synth.sample_rate_hz > 0
    assert synth.available_voices() == ("fake",)


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_text_is_rejected(text: str) -> None:
    with pytest.raises(VoiceError):
        FakeSynthesizer().synthesize(text)


def test_invalid_rate_is_rejected() -> None:
    with pytest.raises(VoiceError):
        FakeSynthesizer().synthesize("uno", rate=3.0)


def test_piper_is_lazy_and_reports_missing_model() -> None:
    synth = PiperSynthesizer(model_path=None)
    assert synth.sample_rate_hz > 0
    assert synth.available_voices()
    assert isinstance(synth, SpeechSynthesizer)
    with pytest.raises(VoiceError, match="modelo"):
        synth.synthesize("prueba")


def test_piper_reports_missing_model_file(tmp_path) -> None:
    synth = PiperSynthesizer(model_path=tmp_path / "voz.onnx")
    with pytest.raises(VoiceError, match="no existe"):
        synth.synthesize("prueba")


def test_piper_cancels_before_loading_the_model(tmp_path) -> None:
    cancel = threading.Event()
    cancel.set()
    synth = PiperSynthesizer(model_path=tmp_path / "voz.onnx")
    with pytest.raises(SpeechCancelled):
        synth.synthesize("prueba", cancel=cancel)


def test_piper_accepts_voice_as_the_model_path(tmp_path) -> None:
    path = tmp_path / "voz.onnx"
    synth = PiperSynthesizer(voice=str(path))
    assert synth.available_voices() == (str(path),)
    with pytest.raises(VoiceError, match="no existe"):
        synth.synthesize("prueba")


def test_piper_reads_the_sample_rate_from_the_loaded_model(monkeypatch, tmp_path) -> None:
    model = tmp_path / "voz.onnx"
    model.write_bytes(b"modelo")

    class _Engine:
        config = SimpleNamespace(sample_rate=24_000)

    class _PiperVoice:
        @staticmethod
        def load(path: str) -> _Engine:
            assert path == str(model)
            return _Engine()

    monkeypatch.setattr(
        tts.importlib,
        "import_module",
        lambda name: SimpleNamespace(PiperVoice=_PiperVoice),
    )
    synth = PiperSynthesizer(model_path=model)
    assert synth.sample_rate_hz == 22_050
    synth._load_engine()
    assert synth.sample_rate_hz == 24_000


def test_espeak_uses_the_configured_voice_and_double_dash(monkeypatch) -> None:
    captured: dict[str, list[str]] = {}

    class _Completed:
        returncode = 0
        stdout = b"wav"

    def fake_run(command: list[str], **kwargs: object) -> _Completed:
        captured["command"] = list(command)
        return _Completed()

    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/espeak-ng")
    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    synth = SystemSynthesizer(voice="es_ES")
    assert synth._render_espeak("hola mundo", 1.0) == b"wav"
    command = captured["command"]
    assert command[command.index("-v") + 1] == "es_ES"
    assert "--" in command
    assert command[-1] == "hola mundo"


def test_system_declares_capabilities() -> None:
    synth = SystemSynthesizer()
    assert isinstance(SystemSynthesizer.is_available(), bool)
    assert synth.sample_rate_hz > 0
    assert synth.available_voices()


@pytest.mark.skipif(SystemSynthesizer.is_available(), reason="motor del sistema disponible")
def test_system_reports_missing_engine() -> None:
    with pytest.raises(VoiceError, match="no está"):
        SystemSynthesizer().synthesize("prueba")


def test_create_synthesizer_selects_adapters() -> None:
    assert isinstance(create_synthesizer("fake"), FakeSynthesizer)
    assert isinstance(create_synthesizer("system"), SystemSynthesizer)
    assert isinstance(create_synthesizer("piper"), PiperSynthesizer)
    with pytest.raises(VoiceError, match="desconocido"):
        create_synthesizer("nube")


@pytest.mark.voice_hw
@pytest.mark.skipif(
    not (SystemSynthesizer.is_available() and os.environ.get("F1_TTS_HW") == "1"),
    reason="requiere el motor del sistema y F1_TTS_HW=1",
)
def test_system_synthesizes_real_audio() -> None:
    clip = SystemSynthesizer().synthesize("Prueba de voz del ingeniero.", rate=1.0)
    assert clip.duration_s > 0
    assert clip.sample_rate_hz > 0
    assert clip.first_audio_s is not None
