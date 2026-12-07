"""Salida de audio (Fase 8, V4).

``AudioOutput`` reproduce un ``AudioClip`` ya sintetizado, con volumen y corte
inmediato. La cola de habla y la prioridad son responsabilidad de V5: aquí solo
se reproduce, se cancela y se listan dispositivos.

Los adaptadores ``NullOutput`` y ``FileOutput`` son deterministas y no tocan
hardware. ``SystemAudioOutput`` carga ``sounddevice`` de forma perezosa; si no
está instalado o el dispositivo no existe, informa con ``VoiceError`` para que
el resto de la aplicación siga funcionando.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import sys
import threading
import time
import wave
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from f1_strategist.voice.tts import AudioClip
from f1_strategist.voice.types import VoiceError

_POLL_S = 0.005


@dataclass(frozen=True, slots=True)
class PlayResult:
    """Resultado de una reproducción; ``interrupted`` indica corte por stop/cancel."""

    played_s: float
    interrupted: bool
    error: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.played_s, bool)
            or not isinstance(self.played_s, (int, float))
            or not math.isfinite(self.played_s)
            or self.played_s < 0
        ):
            raise ValueError("played_s debe ser un número finito mayor o igual que 0")
        if not isinstance(self.interrupted, bool):
            raise ValueError("interrupted debe ser booleano")
        if self.error is not None and not isinstance(self.error, str):
            raise ValueError("error debe ser texto o None")


@dataclass(frozen=True, slots=True)
class AudioDeviceInfo:
    """Dispositivo de salida con su formato por defecto."""

    id: str
    name: str
    sample_rate_hz: int
    is_default: bool

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id debe ser texto no vacío")
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("name debe ser texto no vacío")
        if isinstance(self.sample_rate_hz, bool) or not isinstance(self.sample_rate_hz, int):
            raise ValueError("sample_rate_hz debe ser entero")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz debe ser positivo")
        if not isinstance(self.is_default, bool):
            raise ValueError("is_default debe ser booleano")


@runtime_checkable
class AudioOutput(Protocol):
    """Contrato de reproducción; la cola de V5 decide qué y cuándo suena."""

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult: ...

    def stop(self) -> None: ...

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]: ...


def _check_volume(volume: float) -> None:
    if (
        isinstance(volume, bool)
        or not isinstance(volume, (int, float))
        or not math.isfinite(volume)
        or not 0.0 <= volume <= 1.0
    ):
        raise ValueError("volume debe ser un número finito entre 0 y 1")


def _scaled_pcm(clip: AudioClip, volume: float) -> bytes:
    if volume == 1.0:
        return clip.pcm_s16le
    samples = array("h")
    samples.frombytes(clip.pcm_s16le)
    if sys.byteorder == "big":
        samples.byteswap()
    scaled = array("h", (max(-32768, min(32767, round(s * volume))) for s in samples))
    if sys.byteorder == "big":
        scaled.byteswap()
    return scaled.tobytes()


def _write_wav(path: Path, clip: AudioClip, volume: float) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(clip.channels)
        out.setsampwidth(2)
        out.setframerate(clip.sample_rate_hz)
        out.writeframes(_scaled_pcm(clip, volume))


def _resolve_output_device(devices: Sequence[AudioDeviceInfo], requested: str | None) -> int | None:
    if requested is None:
        return None
    for device in devices:
        if requested in (device.id, device.name):
            return int(device.id)
    raise VoiceError(f"audio: no existe el dispositivo de salida {requested!r}")


def _default_output_index(default: object) -> int | None:
    """``sounddevice`` devuelve ``_InputOutputPair``, no una tupla normal."""
    try:
        value = default[1]  # type: ignore[index]
    except (TypeError, IndexError, KeyError):
        return None
    return value if isinstance(value, int) else None


def _simulate(
    clip: AudioClip,
    cancel: threading.Event | None,
    stop_event: threading.Event,
    clock: Callable[[], float],
    wait: Callable[[float], None],
    poll_s: float,
) -> PlayResult:
    start = clock()
    deadline = start + clip.duration_s
    interrupted = False
    while True:
        if cancel is not None and cancel.is_set():
            interrupted = True
            break
        if stop_event.is_set():
            interrupted = True
            break
        now = clock()
        if now >= deadline:
            break
        wait(min(poll_s, deadline - now))
    played_s = min(clip.duration_s, max(0.0, clock() - start))
    return PlayResult(played_s=played_s, interrupted=interrupted)


class NullOutput:
    """Reproducción simulada para pruebas: no escribe ni suena."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], None] = time.sleep,
        poll_s: float = _POLL_S,
    ) -> None:
        self._clock = clock
        self._wait = wait
        self._poll_s = poll_s
        self._stop = threading.Event()

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        _check_volume(volume)
        self._stop.clear()
        if cancel is not None and cancel.is_set():
            return PlayResult(played_s=0.0, interrupted=True)
        return _simulate(clip, cancel, self._stop, self._clock, self._wait, self._poll_s)

    def stop(self) -> None:
        self._stop.set()

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        return ()


class FileOutput:
    """Escribe el WAV escalado por volumen y simula su reproducción."""

    def __init__(
        self,
        path: Path | str,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], None] = time.sleep,
        poll_s: float = _POLL_S,
    ) -> None:
        self._path = Path(path)
        self._clock = clock
        self._wait = wait
        self._poll_s = poll_s
        self._stop = threading.Event()

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        _check_volume(volume)
        self._stop.clear()
        if cancel is not None and cancel.is_set():
            return PlayResult(played_s=0.0, interrupted=True)
        _write_wav(self._path, clip, volume)
        return _simulate(clip, cancel, self._stop, self._clock, self._wait, self._poll_s)

    def stop(self) -> None:
        self._stop.set()

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        return ()


class SystemAudioOutput:
    """Reproduce con ``sounddevice``; el backend se carga al primer uso."""

    def __init__(self, output_device: str | None = None) -> None:
        self._output_device = output_device
        self._stop = threading.Event()

    @staticmethod
    def is_available() -> bool:
        return importlib.util.find_spec("sounddevice") is not None

    @staticmethod
    def _load() -> tuple[Any, Any]:
        if not SystemAudioOutput.is_available():
            raise VoiceError("audio: sounddevice no está instalado; instala el extra de voz")
        try:
            sounddevice = importlib.import_module("sounddevice")
            numpy = importlib.import_module("numpy")
        except Exception as exc:  # noqa: BLE001 - el backend puede fallar de mil formas
            raise VoiceError(f"audio: no se pudo cargar el backend: {exc}") from exc
        return sounddevice, numpy

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        sounddevice, _ = self._load()
        try:
            raw_devices = sounddevice.query_devices()
            default = sounddevice.default.device
        except Exception as exc:  # noqa: BLE001 - backend ajeno
            raise VoiceError(f"audio: no se pudieron listar los dispositivos: {exc}") from exc
        default_out = _default_output_index(default)
        devices: list[AudioDeviceInfo] = []
        for index, device in enumerate(raw_devices):
            if int(device["max_output_channels"]) <= 0:
                continue
            sample_rate_hz = int(device["default_samplerate"])
            if sample_rate_hz <= 0:
                continue
            devices.append(
                AudioDeviceInfo(
                    id=str(index),
                    name=str(device["name"]),
                    sample_rate_hz=sample_rate_hz,
                    is_default=index == default_out,
                )
            )
        return tuple(devices)

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        _check_volume(volume)
        if cancel is not None and cancel.is_set():
            return PlayResult(played_s=0.0, interrupted=True)
        sounddevice, numpy = self._load()
        devices = self.list_output_devices()
        if not devices:
            raise VoiceError("audio: no hay dispositivos de salida")
        device = _resolve_output_device(devices, self._output_device)
        samples = numpy.frombuffer(_scaled_pcm(clip, volume), dtype=numpy.int16)
        if clip.channels > 1:
            samples = samples.reshape(-1, clip.channels)

        self._stop.clear()
        start = time.monotonic()
        interrupted = False
        error: str | None = None
        try:
            sounddevice.play(samples, clip.sample_rate_hz, device=device, blocking=False)
            while True:
                if (cancel is not None and cancel.is_set()) or self._stop.is_set():
                    sounddevice.stop()
                    interrupted = True
                    break
                stream = sounddevice.get_stream()
                if stream is None or not stream.active:
                    break
                time.sleep(_POLL_S)
        except Exception as exc:  # noqa: BLE001 - el backend es ajeno
            error = f"audio: fallo al reproducir: {exc}"
        played_s = min(clip.duration_s, max(0.0, time.monotonic() - start))
        return PlayResult(played_s=played_s, interrupted=interrupted, error=error)

    def stop(self) -> None:
        self._stop.set()
