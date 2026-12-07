"""Captura de micrófono para push-to-talk (Fase 8, V7).

Solo se graba entre el inicio y el fin de PTT, más ``ptt_tail_ms`` de colchón,
con ``max_utterance_s`` como tope duro. El adaptador real usa ``sounddevice``
(extra opcional); sin él, ``VoiceError`` lo informa sin detener la aplicación.
``FakeMic`` genera PCM sintético determinista para las pruebas.
"""

from __future__ import annotations

import array
import importlib
import math
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..config import VoiceConfig
from .stt import AudioChunk
from .types import VoiceError

_DEFAULT_SAMPLE_RATE_HZ = 16_000
_DEFAULT_BLOCK_MS = 20
_FAKE_AMPLITUDE = 8_000
_FAKE_TONE_HZ = 440.0


@dataclass(frozen=True, slots=True)
class InputDevice:
    """Micrófono de entrada disponible."""

    index: int
    name: str
    channels: int
    default: bool = False


def _load_sounddevice() -> Any:
    try:
        return importlib.import_module("sounddevice")
    except (ModuleNotFoundError, OSError) as exc:
        raise VoiceError(
            "Micrófono no disponible: instala el extra de voz (sounddevice/PortAudio) "
            "para capturar el micrófono"
        ) from exc


def _default_input_index(default: Any) -> int | None:
    """``sounddevice`` devuelve ``_InputOutputPair``, no una tupla normal."""
    try:
        value = default[0]
    except (TypeError, IndexError, KeyError):
        return None
    return value if isinstance(value, int) else None


def _resolve_input_device(requested: str | None, devices: tuple[InputDevice, ...]) -> int | None:
    """Acepta el índice numérico o el nombre exacto del micrófono."""
    if requested is None:
        return None
    try:
        index = int(requested)
    except ValueError:
        index = None
    if index is not None and any(device.index == index for device in devices):
        return index
    for device in devices:
        if requested == device.name:
            return device.index
    raise VoiceError(f"Micrófono no encontrado: {requested!r}")


def list_input_devices() -> tuple[InputDevice, ...]:
    """Enumera los dispositivos con canales de entrada."""
    sounddevice = _load_sounddevice()
    try:
        devices = sounddevice.query_devices()
        default_index = _default_input_index(sounddevice.default.device)
    except Exception as exc:
        raise VoiceError(f"No se pudieron enumerar los micrófonos: {exc}") from exc
    found: list[InputDevice] = []
    for index, device in enumerate(devices):
        channels = int(device["max_input_channels"])
        if channels <= 0:
            continue
        found.append(
            InputDevice(
                index=index,
                name=str(device["name"]),
                channels=channels,
                default=index == default_index,
            )
        )
    return tuple(found)


class MicCapture:
    """Graba PCM16 mono desde el micrófono hasta que ``stop`` se active."""

    def __init__(
        self,
        cfg: VoiceConfig,
        *,
        sample_rate_hz: int = _DEFAULT_SAMPLE_RATE_HZ,
        block_ms: int = _DEFAULT_BLOCK_MS,
    ) -> None:
        self._cfg = cfg
        self._sample_rate_hz = _check_positive_int("sample_rate_hz", sample_rate_hz)
        self._block_ms = _check_positive_int("block_ms", block_ms)
        self._frames_per_block = max(1, round(self._sample_rate_hz * self._block_ms / 1000))

    @property
    def sample_rate_hz(self) -> int:
        return self._sample_rate_hz

    def record_until(self, stop: threading.Event) -> AudioChunk:
        """Graba desde ahora hasta ``stop`` más el colchón y el tope duro."""
        sounddevice = _load_sounddevice()
        device = _resolve_input_device(
            self._cfg.input_device,
            list_input_devices() if self._cfg.input_device is not None else (),
        )
        try:
            with sounddevice.RawInputStream(
                samplerate=self._sample_rate_hz,
                blocksize=self._frames_per_block,
                device=device,
                channels=1,
                dtype="int16",
            ) as stream:

                def read_block() -> bytes:
                    data, _overflowed = stream.read(self._frames_per_block)
                    return bytes(data)

                return _record(
                    self._cfg,
                    stop,
                    clock=time.monotonic,
                    read_block=read_block,
                    sample_rate_hz=self._sample_rate_hz,
                )
        except VoiceError:
            raise
        except Exception as exc:
            raise VoiceError(f"No se pudo capturar el micrófono: {exc}") from exc


class FakeMic:
    """Doble determinista: PCM sintético y reloj controlable."""

    def __init__(
        self,
        cfg: VoiceConfig,
        *,
        sample_rate_hz: int = _DEFAULT_SAMPLE_RATE_HZ,
        block_ms: int = _DEFAULT_BLOCK_MS,
        amplitude: int = _FAKE_AMPLITUDE,
        tone_hz: float = _FAKE_TONE_HZ,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cfg = cfg
        self._sample_rate_hz = _check_positive_int("sample_rate_hz", sample_rate_hz)
        self._block_ms = _check_positive_int("block_ms", block_ms)
        self._frames_per_block = max(1, round(self._sample_rate_hz * self._block_ms / 1000))
        self._amplitude = max(0, min(32_767, int(amplitude)))
        self._tone_hz = float(tone_hz)
        self._block_s = self._frames_per_block / self._sample_rate_hz
        self._now_s = 0.0
        self._clock = clock if clock is not None else self._next_time
        self._phase = 0.0
        self._sample_index = 0

    def record_until(self, stop: threading.Event) -> AudioChunk:
        return _record(
            self._cfg,
            stop,
            clock=self._clock,
            read_block=self._read_block,
            sample_rate_hz=self._sample_rate_hz,
        )

    def _next_time(self) -> float:
        now = self._now_s
        self._now_s += self._block_s
        return now

    def _read_block(self) -> bytes:
        samples: array.array[int] = array.array("h")
        step = 2 * math.pi * self._tone_hz / self._sample_rate_hz
        for index in range(self._frames_per_block):
            position = self._sample_index + index
            envelope = 0.2 + 0.8 * (
                0.5 + 0.5 * math.sin(2 * math.pi * 8 * position / self._sample_rate_hz)
            )
            samples.append(int(self._amplitude * envelope * math.sin(self._phase + step * index)))
        self._sample_index += self._frames_per_block
        self._phase = (self._phase + step * self._frames_per_block) % (2 * math.pi)
        if sys.byteorder != "little":
            samples.byteswap()
        return samples.tobytes()


def _record(
    cfg: VoiceConfig,
    stop: threading.Event,
    *,
    clock: Callable[[], float],
    read_block: Callable[[], bytes],
    sample_rate_hz: int,
) -> AudioChunk:
    started_s = clock()
    tail_s = cfg.ptt_tail_ms / 1000.0
    max_s = cfg.max_utterance_s
    tail_deadline_s: float | None = None
    blocks: list[bytes] = []
    while True:
        now_s = clock()
        if now_s - started_s >= max_s:
            break
        if stop.is_set():
            if tail_deadline_s is None:
                tail_deadline_s = now_s + tail_s
            if now_s >= tail_deadline_s:
                break
        blocks.append(read_block())
    pcm = b"".join(blocks)[: int(max_s * sample_rate_hz) * 2]
    duration_s = len(pcm) / (2 * sample_rate_hz)
    return AudioChunk(
        pcm_s16le=pcm,
        sample_rate_hz=sample_rate_hz,
        duration_s=duration_s,
        channels=1,
    )


def _check_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} debe ser un entero mayor que 0")
    return value


__all__ = ["FakeMic", "InputDevice", "MicCapture", "list_input_devices"]
