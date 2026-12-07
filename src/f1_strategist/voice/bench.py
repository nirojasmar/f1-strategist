"""Diagnóstico y medición de la voz (Fase 8, V10).

``voice check`` inspecciona dispositivos y motores sin fallar si faltan;
``voice bench`` mide latencias con dobles o con los motores reales. Las
funciones devuelven informes serializables y nunca lanzan ``VoiceError``.
"""

from __future__ import annotations

import importlib.util
import math
import os
import platform
import threading
import time
from collections.abc import Callable
from statistics import median

from ..config import VoiceConfig
from .audio_in import FakeMic, InputDevice, MicCapture, list_input_devices
from .audio_out import AudioDeviceInfo, AudioOutput, NullOutput, SystemAudioOutput
from .stt import AudioChunk, FakeRecognizer, SpeechRecognizer, WhisperCpuRecognizer
from .tts import FakeSynthesizer, SpeechSynthesizer, create_synthesizer
from .types import VoiceError

TEST_PHRASE = "Prueba de voz: parada en la vuelta veinte, neumático medio."
ECHO_PHRASE = "Prueba de micrófono."
_REAL_ECHO_S = 2.0


def run_check(config: VoiceConfig, *, fake: bool = False) -> dict[str, object]:
    """Comprueba dispositivos, motores, una frase y un eco de micrófono."""
    errors: list[str] = []
    synthesizer: SpeechSynthesizer | None = None
    if fake:
        synthesizer = FakeSynthesizer()
    else:
        try:
            synthesizer = create_synthesizer(
                config.tts_engine, voice=config.tts_voice, language=config.language
            )
        except Exception as exc:
            errors.append(str(exc))

    output: AudioOutput | None
    output_error: str | None = None
    if fake:
        now = [0.0]
        output = NullOutput(
            clock=lambda: now[0],
            wait=lambda step: now.__setitem__(0, now[0] + step),
        )
    else:
        try:
            output = SystemAudioOutput(config.output_device)
        except Exception as exc:
            output = None
            output_error = str(exc)
            errors.append(output_error)

    input_devices: tuple[InputDevice, ...] = ()
    input_error: str | None = None
    output_devices: tuple[AudioDeviceInfo, ...] = ()
    if not fake:
        try:
            input_devices = list_input_devices()
        except Exception as exc:
            input_error = str(exc)
            errors.append(input_error)
        try:
            if output is not None:
                output_devices = output.list_output_devices()
        except Exception as exc:
            output_error = str(exc)
            errors.append(output_error)

    fake_stt = fake or config.stt_engine == "fake"
    stt_available = fake_stt or importlib.util.find_spec("faster_whisper") is not None
    stt_name = "fake" if fake_stt else (config.stt_engine or "whisper-cpu")
    if not stt_available:
        errors.append("STT no disponible: instala el extra de voz (faster-whisper)")

    phrase: dict[str, object] = {
        "text": TEST_PHRASE,
        "first_audio_s": None,
        "audio_duration_s": None,
        "played_s": None,
        "error": None,
    }
    if synthesizer is None:
        phrase["error"] = errors[0] if errors else "TTS no disponible"
    elif output is None:
        phrase["error"] = output_error or "Salida de audio no disponible"
    else:
        try:
            clip = synthesizer.synthesize(TEST_PHRASE, rate=config.rate)
            played = output.play(clip, volume=config.volume)
            if played.error is not None:
                phrase["error"] = played.error
                errors.append(played.error)
            else:
                phrase.update(
                    first_audio_s=clip.first_audio_s,
                    audio_duration_s=round(clip.duration_s, 4),
                    played_s=round(played.played_s, 4),
                )
        except Exception as exc:
            phrase["error"] = str(exc)
            errors.append(str(exc))

    echo: dict[str, object] = {
        "recorded_s": None,
        "text": None,
        "confidence": None,
        "stt_s": None,
        "error": None,
    }
    stop = threading.Event()
    timer: threading.Timer | None = None
    try:
        mic: FakeMic | MicCapture = FakeMic(config) if fake else MicCapture(config)
        recognizer: SpeechRecognizer = (
            FakeRecognizer((ECHO_PHRASE,), language=config.language)
            if fake_stt
            else WhisperCpuRecognizer(
                model_size=config.stt_model or "small",
                language=config.language,
                max_audio_s=config.max_utterance_s,
                no_speech_threshold=config.no_speech_threshold,
            )
        )
        # El eco empieza a contar cuando el micrófono y el STT ya están listos.
        if fake:
            stop.set()
        else:
            timer = threading.Timer(_REAL_ECHO_S, stop.set)
            timer.start()
        chunk = mic.record_until(stop)
        started = time.perf_counter()
        utterance = recognizer.transcribe(chunk)
        echo.update(
            recorded_s=round(chunk.duration_s, 4),
            text=utterance.text,
            confidence=round(utterance.confidence, 4),
            stt_s=round(time.perf_counter() - started, 4),
        )
    except Exception as exc:
        echo["error"] = str(exc)
        errors.append(str(exc))
    finally:
        if timer is not None:
            timer.cancel()

    return {
        "schema_version": 1,
        "fake": fake,
        "ok": not errors,
        "environment": _environment(),
        "engines": {
            "tts": {
                "engine": "fake" if fake else (config.tts_engine or "system"),
                "available": synthesizer is not None,
                "voices": _voices(synthesizer),
            },
            "stt": {"engine": stt_name, "available": stt_available},
        },
        "devices": {
            "input": {
                "count": len(input_devices),
                "devices": [
                    {
                        "index": device.index,
                        "name": device.name,
                        "channels": device.channels,
                        "default": device.default,
                    }
                    for device in input_devices
                ],
                "error": input_error,
            },
            "output": {
                "count": len(output_devices),
                "devices": [
                    {
                        "id": device.id,
                        "name": device.name,
                        "sample_rate_hz": device.sample_rate_hz,
                        "default": device.is_default,
                    }
                    for device in output_devices
                ],
                "error": output_error,
            },
        },
        "phrase": phrase,
        "echo": echo,
    }


def run_benchmark(
    config: VoiceConfig,
    *,
    runs: int,
    note: str | None = None,
    fake: bool = False,
    clock: Callable[[], float] = time.perf_counter,
    cpu_clock: Callable[[], float] = time.process_time,
) -> dict[str, object]:
    """Mide TTS y STT y devuelve un informe JSON serializable."""
    if runs <= 0:
        raise ValueError("runs debe ser mayor que 0")
    synthesizer: SpeechSynthesizer = (
        FakeSynthesizer(clock=clock)
        if fake
        else create_synthesizer(config.tts_engine, voice=config.tts_voice, language=config.language)
    )
    fake_stt = fake or config.stt_engine == "fake"
    recognizer: SpeechRecognizer = (
        FakeRecognizer(language=config.language)
        if fake_stt
        else WhisperCpuRecognizer(
            model_size=config.stt_model or "small",
            language=config.language,
            max_audio_s=config.max_utterance_s,
            no_speech_threshold=config.no_speech_threshold,
        )
    )

    first_audio: list[float] = []
    synthesis_ratios: list[float] = []
    stt_ratios: list[float] = []
    cpu_percentages: list[float] = []
    for _ in range(runs):
        wall_started = clock()
        cpu_started = cpu_clock()
        clip = synthesizer.synthesize(TEST_PHRASE, rate=config.rate)
        synthesis_s = clock() - wall_started
        cpu_s = cpu_clock() - cpu_started
        if clip.first_audio_s is not None:
            first_audio.append(clip.first_audio_s)
        synthesis_ratio = _ratio(synthesis_s, clip.duration_s)
        if synthesis_ratio is not None:
            synthesis_ratios.append(synthesis_ratio)

        chunk = AudioChunk(
            pcm_s16le=clip.pcm_s16le,
            sample_rate_hz=clip.sample_rate_hz,
            duration_s=clip.duration_s,
            channels=clip.channels,
        )
        stt_started = clock()
        stt_cpu_started = cpu_clock()
        recognizer.transcribe(chunk)
        stt_s = clock() - stt_started
        cpu_s += cpu_clock() - stt_cpu_started
        stt_ratio = _ratio(stt_s, clip.duration_s)
        if stt_ratio is not None:
            stt_ratios.append(stt_ratio)
        cpu_percentage = _ratio(cpu_s * 100.0, clock() - wall_started)
        if cpu_percentage is not None:
            cpu_percentages.append(cpu_percentage)

    return {
        "schema_version": 1,
        "runs": runs,
        "note": note,
        "fake": fake,
        "phrase": TEST_PHRASE,
        "engines": {
            "tts": {
                "engine": "fake" if fake else (config.tts_engine or "system"),
                "voice": config.tts_voice,
            },
            "stt": {
                "engine": "fake" if fake_stt else (config.stt_engine or "whisper-cpu"),
                "model": config.stt_model or "small",
            },
        },
        "environment": _environment(),
        "metrics": {
            "first_audio_s": _percentiles(first_audio),
            "synthesis_ratio": _percentiles(synthesis_ratios),
            "stt_ratio": _percentiles(stt_ratios),
            "cpu_pct": _percentiles(cpu_percentages),
        },
    }


def _environment() -> dict[str, object]:
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }


def _voices(synthesizer: SpeechSynthesizer | None) -> list[str]:
    if synthesizer is None:
        return []
    try:
        return list(synthesizer.available_voices())
    except VoiceError:
        return []


def _ratio(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def _percentiles(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None}
    ordered = sorted(values)
    return {
        "p50": round(median(ordered), 4),
        "p95": round(_percentile(ordered, 0.95), 4),
    }


def _percentile(ordered: list[float], percentile: float) -> float:
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


__all__ = ["ECHO_PHRASE", "TEST_PHRASE", "run_benchmark", "run_check"]
