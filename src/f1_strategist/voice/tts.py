"""Síntesis de voz (TTS) en CPU con adaptadores intercambiables (Fase 8, V3).

El contrato ``SpeechSynthesizer`` produce un ``AudioClip`` PCM 16 bits listo para
que V4 lo reproduzca. Ningún adaptador reproduce audio: solo genera muestras.
La carga de modelos es perezosa y cualquier fallo del motor se informa con
``VoiceError`` para que el resto de la voz se desactive sin tumbar la captura.

Motor local y respaldo del sistema son provisionales hasta que UV-1 elija el
definitivo con ``voice bench``.
"""

from __future__ import annotations

import importlib
import io
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from f1_strategist.voice.types import VoiceError

_FAKE_SAMPLE_RATE_HZ = 16_000
_SYSTEM_SAMPLE_RATE_HZ = 22_050
_WORDS_PER_CHUNK = 8
_CACHE_MAX_ENTRIES = 64
_CACHE_MAX_CHARS = 60


class SpeechCancelled(VoiceError):
    """La síntesis se canceló entre fragmentos; no hay audio que reproducir."""


@dataclass(frozen=True, slots=True)
class AudioClip:
    """Audio PCM 16 bits little-endian, mono o estéreo, listo para reproducir."""

    pcm_s16le: bytes
    sample_rate_hz: int
    channels: int
    duration_s: float
    first_audio_s: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.pcm_s16le, bytes):
            raise ValueError("pcm_s16le debe ser bytes")
        if isinstance(self.sample_rate_hz, bool) or not isinstance(self.sample_rate_hz, int):
            raise ValueError("sample_rate_hz debe ser entero")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz debe ser positivo")
        if self.channels not in (1, 2):
            raise ValueError("channels debe ser 1 o 2")
        frame_bytes = self.channels * 2
        if len(self.pcm_s16le) % frame_bytes != 0:
            raise ValueError("pcm_s16le no está alineado a tramas")
        if isinstance(self.duration_s, bool) or not math.isfinite(self.duration_s):
            raise ValueError("duration_s debe ser un número finito")
        if self.duration_s < 0:
            raise ValueError("duration_s debe ser mayor o igual que 0")
        expected = self.n_frames / self.sample_rate_hz
        if abs(expected - self.duration_s) > max(1.0 / self.sample_rate_hz, 1e-6):
            raise ValueError("duration_s no coincide con el PCM")
        if self.first_audio_s is not None:
            if isinstance(self.first_audio_s, bool) or not math.isfinite(self.first_audio_s):
                raise ValueError("first_audio_s debe ser un número finito o None")
            if self.first_audio_s < 0:
                raise ValueError("first_audio_s debe ser mayor o igual que 0")

    @property
    def n_frames(self) -> int:
        return len(self.pcm_s16le) // (self.channels * 2)


@runtime_checkable
class SpeechSynthesizer(Protocol):
    """Contrato de síntesis: voz, frecuencia y audio para un texto."""

    @property
    def sample_rate_hz(self) -> int: ...

    def available_voices(self) -> tuple[str, ...]: ...

    def synthesize(
        self,
        text: str,
        *,
        rate: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> AudioClip: ...


class FakeSynthesizer:
    """Doble determinista: audio sintético con duración proporcional al texto."""

    def __init__(
        self,
        *,
        sample_rate_hz: int = _FAKE_SAMPLE_RATE_HZ,
        voice: str = "fake",
        seconds_per_char: float = 0.045,
        min_chunk_s: float = 0.05,
        max_duration_s: float = 30.0,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._sample_rate_hz = sample_rate_hz
        self._voice = voice
        self._seconds_per_char = seconds_per_char
        self._min_chunk_s = min_chunk_s
        self._max_duration_s = max_duration_s
        self._clock = clock
        self._cache = _ClipCache()
        self.cache_hits = 0

    @property
    def sample_rate_hz(self) -> int:
        return self._sample_rate_hz

    def available_voices(self) -> tuple[str, ...]:
        return (self._voice,)

    def synthesize(
        self,
        text: str,
        *,
        rate: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> AudioClip:
        normalized = _normalize_text(text)
        speed = _validate_rate(rate)
        _raise_if_cancelled(cancel)
        start = self._clock()
        key = (normalized, speed)
        cached = _cache_get(self._cache, key, self._clock, start)
        if cached is not None:
            self.cache_hits += 1
            return cached
        chunks = _split_chunks(normalized)
        pcm, sample_rate_hz, channels, first_audio_s = _assemble(
            chunks, lambda chunk: self._render(chunk, speed), self._clock, start, cancel
        )
        max_samples = int(self._max_duration_s * sample_rate_hz)
        pcm = pcm[: max_samples * channels * 2]
        clip = _clip_from_pcm(pcm, sample_rate_hz, channels, first_audio_s)
        _cache_put(self._cache, key, normalized, clip)
        return clip

    def _render(self, chunk: str, rate: float) -> tuple[bytes, int, int]:
        seconds = max(self._min_chunk_s, len(chunk) * self._seconds_per_char) / rate
        samples = max(1, int(seconds * self._sample_rate_hz))
        frequency = 220.0 + (sum(map(ord, chunk)) % 6) * 40.0
        data = array(
            "h",
            (
                int(
                    12_000
                    * (
                        0.2
                        + 0.8
                        * (0.5 + 0.5 * math.sin(2 * math.pi * 8 * index / self._sample_rate_hz))
                    )
                    * math.sin(2 * math.pi * frequency * index / self._sample_rate_hz)
                )
                for index in range(samples)
            ),
        )
        if sys.byteorder != "little":
            data.byteswap()
        return data.tobytes(), self._sample_rate_hz, 1


class PiperSynthesizer:
    """Adaptador local en CPU con ``piper-tts``; carga perezosa y provisional."""

    engine_name = "piper"

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        voice: str | None = None,
        language: str = "es",
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._model_path = _resolve_model_path(model_path if model_path is not None else voice)
        self._voice = voice or (
            self._model_path.stem if self._model_path is not None else "piper:default"
        )
        self._language = language
        self._clock = clock
        self._engine: Any = None
        self._sample_rate_hz = _SYSTEM_SAMPLE_RATE_HZ
        self._cache = _ClipCache()
        self.cache_hits = 0

    @property
    def sample_rate_hz(self) -> int:
        return self._sample_rate_hz

    def available_voices(self) -> tuple[str, ...]:
        return (self._voice,)

    def synthesize(
        self,
        text: str,
        *,
        rate: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> AudioClip:
        normalized = _normalize_text(text)
        speed = _validate_rate(rate)
        _raise_if_cancelled(cancel)
        start = self._clock()
        key = (normalized, speed)
        cached = _cache_get(self._cache, key, self._clock, start)
        if cached is not None:
            self.cache_hits += 1
            return cached
        self._load_engine()
        chunks = _split_chunks(normalized)
        pcm, sample_rate_hz, channels, first_audio_s = _assemble(
            chunks, lambda chunk: self._render(chunk, speed), self._clock, start, cancel
        )
        clip = _clip_from_pcm(pcm, sample_rate_hz, channels, first_audio_s)
        _cache_put(self._cache, key, normalized, clip)
        return clip

    def _load_engine(self) -> None:
        if self._engine is not None:
            return
        if self._model_path is None:
            raise VoiceError(
                "piper: falta el modelo de voz; define voice.tts_voice o F1_PIPER_MODEL"
            )
        if not self._model_path.is_file():
            raise VoiceError(f"piper: no existe el modelo {self._model_path}")
        try:
            module = importlib.import_module("piper.voice")
        except ImportError as exc:
            raise VoiceError("piper no está instalado; instala el extra de voz") from exc
        try:
            self._engine = module.PiperVoice.load(str(self._model_path))
        except (OSError, ValueError, RuntimeError) as exc:
            raise VoiceError(f"piper: no se pudo cargar el modelo: {exc}") from exc
        sample_rate = getattr(getattr(self._engine, "config", None), "sample_rate", None)
        if isinstance(sample_rate, int) and sample_rate > 0:
            self._sample_rate_hz = sample_rate

    def _render(self, chunk: str, rate: float) -> tuple[bytes, int, int]:
        assert self._engine is not None
        synthesize = self._engine.synthesize_wav
        buffer = io.BytesIO()
        try:
            with wave.open(buffer, "wb") as wav_file:
                synthesize(chunk, wav_file, length_scale=1.0 / rate)
        except (OSError, ValueError, RuntimeError) as exc:
            raise VoiceError(f"piper: fallo al sintetizar: {exc}") from exc
        return _decode_wav(buffer.getvalue(), "piper")


class SystemSynthesizer:
    """Respaldo del sistema: SAPI por PowerShell en Windows, espeak-ng en Linux."""

    engine_name = "system"

    def __init__(
        self,
        *,
        voice: str | None = None,
        language: str = "es",
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._voice = voice
        self._language = language
        self._clock = clock
        self._cache = _ClipCache()
        self.cache_hits = 0

    @staticmethod
    def is_available() -> bool:
        if sys.platform == "win32":
            return shutil.which("powershell") is not None or shutil.which("pwsh") is not None
        return shutil.which("espeak-ng") is not None

    @property
    def sample_rate_hz(self) -> int:
        return _SYSTEM_SAMPLE_RATE_HZ

    def available_voices(self) -> tuple[str, ...]:
        if self._voice is not None:
            return (self._voice,)
        if sys.platform == "win32":
            return ("sapi:default",)
        return (f"espeak-ng:{self._language}",)

    def synthesize(
        self,
        text: str,
        *,
        rate: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> AudioClip:
        normalized = _normalize_text(text)
        speed = _validate_rate(rate)
        _raise_if_cancelled(cancel)
        start = self._clock()
        key = (normalized, speed)
        cached = _cache_get(self._cache, key, self._clock, start)
        if cached is not None:
            self.cache_hits += 1
            return cached
        chunks = _split_chunks(normalized)
        pcm, sample_rate_hz, channels, first_audio_s = _assemble(
            chunks, lambda chunk: self._render(chunk, speed), self._clock, start, cancel
        )
        clip = _clip_from_pcm(pcm, sample_rate_hz, channels, first_audio_s)
        _cache_put(self._cache, key, normalized, clip)
        return clip

    def _render(self, chunk: str, rate: float) -> tuple[bytes, int, int]:
        if sys.platform == "win32":
            wav_bytes = self._render_sapi(chunk, rate)
        else:
            wav_bytes = self._render_espeak(chunk, rate)
        return _decode_wav(wav_bytes, "system")

    def _render_sapi(self, chunk: str, rate: float) -> bytes:
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if powershell is None:
            raise VoiceError("system: PowerShell no está disponible para SAPI")
        with tempfile.TemporaryDirectory(prefix="f1-tts-") as directory:
            wav_path = Path(directory) / "speech.wav"
            env = dict(os.environ)
            env["F1_TTS_TEXT"] = chunk
            env["F1_TTS_WAV"] = str(wav_path)
            env["F1_TTS_RATE"] = str(_sapi_rate(rate))
            if self._voice is not None:
                env["F1_TTS_VOICE"] = self._voice
            try:
                completed = subprocess.run(
                    [powershell, "-NoProfile", "-NonInteractive", "-Command", _SAPI_SCRIPT],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise VoiceError(f"system: fallo al invocar SAPI: {exc}") from exc
            if completed.returncode != 0 or not wav_path.is_file():
                detail = (completed.stderr or "").strip().splitlines()
                reason = detail[-1] if detail else "sin detalle"
                raise VoiceError(f"system: SAPI falló: {reason}")
            return wav_path.read_bytes()

    def _render_espeak(self, chunk: str, rate: float) -> bytes:
        binary = shutil.which("espeak-ng")
        if binary is None:
            raise VoiceError("system: espeak-ng no está instalado")
        words_per_minute = max(80, min(450, round(175 * rate)))
        try:
            completed = subprocess.run(
                [
                    binary,
                    "-v",
                    self._voice or self._language,
                    "-s",
                    str(words_per_minute),
                    "--stdout",
                    "--",
                    chunk,
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise VoiceError(f"system: fallo al invocar espeak-ng: {exc}") from exc
        if completed.returncode != 0 or not completed.stdout:
            raise VoiceError("system: espeak-ng no produjo audio")
        return completed.stdout


def create_synthesizer(
    engine: str | None,
    *,
    voice: str | None = None,
    language: str = "es",
    model_path: str | Path | None = None,
) -> SpeechSynthesizer:
    """Elige el adaptador por nombre de motor; ``None`` usa el respaldo del sistema."""
    name = (engine or "system").strip().lower()
    if name == "fake":
        return FakeSynthesizer()
    if name == "piper":
        return PiperSynthesizer(model_path=model_path, voice=voice, language=language)
    if name == "system":
        return SystemSynthesizer(voice=voice, language=language)
    raise VoiceError(f"tts: motor desconocido {name!r}")


class _ClipCache:
    """Caché acotada de frases cortas; guarda el clip sin la latencia de la llamada."""

    def __init__(self, *, max_entries: int = _CACHE_MAX_ENTRIES) -> None:
        self.max_entries = max_entries
        self._items: dict[tuple[str, float], AudioClip] = {}

    def get(self, key: tuple[str, float]) -> AudioClip | None:
        return self._items.get(key)

    def put(self, key: tuple[str, float], clip: AudioClip) -> None:
        if key not in self._items and len(self._items) >= self.max_entries:
            self._items.pop(next(iter(self._items)))
        self._items[key] = replace(clip, first_audio_s=None)


def _cache_get(
    cache: _ClipCache,
    key: tuple[str, float],
    clock: Callable[[], float],
    start: float,
) -> AudioClip | None:
    clip = cache.get(key)
    if clip is None:
        return None
    return replace(clip, first_audio_s=max(0.0, clock() - start))


def _cache_put(
    cache: _ClipCache,
    key: tuple[str, float],
    text: str,
    clip: AudioClip,
) -> None:
    if len(text) <= _CACHE_MAX_CHARS:
        cache.put(key, clip)


def _assemble(
    chunks: Sequence[str],
    render: Callable[[str], tuple[bytes, int, int]],
    clock: Callable[[], float],
    start: float,
    cancel: threading.Event | None,
) -> tuple[bytes, int, int, float | None]:
    pcm = bytearray()
    sample_rate_hz: int | None = None
    channels: int | None = None
    first_audio_s: float | None = None
    for chunk in chunks:
        _raise_if_cancelled(cancel)
        data, chunk_rate, chunk_channels = render(chunk)
        if sample_rate_hz is None:
            sample_rate_hz = chunk_rate
            channels = chunk_channels
            first_audio_s = max(0.0, clock() - start)
        elif (chunk_rate, chunk_channels) != (sample_rate_hz, channels):
            raise VoiceError("tts: el motor cambió el formato entre fragmentos")
        pcm.extend(data)
    if sample_rate_hz is None or channels is None:
        raise VoiceError("tts: el motor no produjo audio")
    return bytes(pcm), sample_rate_hz, channels, first_audio_s


def _clip_from_pcm(
    pcm: bytes,
    sample_rate_hz: int,
    channels: int,
    first_audio_s: float | None,
) -> AudioClip:
    if not pcm:
        raise VoiceError("tts: el motor no produjo audio")
    n_frames = len(pcm) // (channels * 2)
    return AudioClip(
        pcm_s16le=pcm,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        duration_s=n_frames / sample_rate_hz,
        first_audio_s=first_audio_s,
    )


def _decode_wav(data: bytes, source: str) -> tuple[bytes, int, int]:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_rate_hz = wav_file.getframerate()
            sample_width = wav_file.getsampwidth()
            frames = wav_file.readframes(wav_file.getnframes())
    except (wave.Error, EOFError) as exc:
        raise VoiceError(f"{source}: audio WAV inválido: {exc}") from exc
    if sample_width != 2:
        raise VoiceError(f"{source}: solo se admite PCM de 16 bits")
    if channels not in (1, 2):
        raise VoiceError(f"{source}: canales no soportados: {channels}")
    if not frames:
        raise VoiceError(f"{source}: el motor no produjo audio")
    return frames, sample_rate_hz, channels


def _normalize_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise VoiceError("tts: el texto está vacío")
    return " ".join(text.split())


def _validate_rate(rate: float) -> float:
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate):
        raise VoiceError("tts: rate debe ser un número finito")
    if not 0.5 <= rate <= 2.0:
        raise VoiceError("tts: rate debe estar entre 0.5 y 2.0")
    return float(rate)


def _split_chunks(text: str) -> tuple[str, ...]:
    words = text.split()
    return tuple(
        " ".join(words[index : index + _WORDS_PER_CHUNK])
        for index in range(0, len(words), _WORDS_PER_CHUNK)
    )


def _raise_if_cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise SpeechCancelled("tts: síntesis cancelada")


def _resolve_model_path(model_path: str | Path | None) -> Path | None:
    if model_path is not None:
        return Path(model_path)
    from_env = (os.environ.get("F1_PIPER_MODEL") or "").strip()
    return Path(from_env) if from_env else None


def _sapi_rate(rate: float) -> int:
    return max(-10, min(10, round((rate - 1.0) * 10)))


_SAPI_SCRIPT = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  if ($env:F1_TTS_VOICE) { $synth.SelectVoice($env:F1_TTS_VOICE) }
  $synth.Rate = [int]$env:F1_TTS_RATE
  $synth.SetOutputToWaveFile($env:F1_TTS_WAV)
  $synth.Speak($env:F1_TTS_TEXT)
} finally {
  $synth.Dispose()
}
"""


__all__ = [
    "AudioClip",
    "FakeSynthesizer",
    "PiperSynthesizer",
    "SpeechCancelled",
    "SpeechSynthesizer",
    "SystemSynthesizer",
    "create_synthesizer",
]
