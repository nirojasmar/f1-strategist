"""Reconocimiento de voz (STT), VAD y vocabulario (Fase 8, V6).

El reconocedor devuelve siempre una :class:`Utterance`; cuando el VAD no
encuentra voz, el texto queda vacío, la confianza es 0.0 y no se inventa nada.
El adaptador real es opcional: sin el motor instalado el error es una
:class:`VoiceError` clara. Las pruebas usan audio sintético y ``FakeRecognizer``.
"""

from __future__ import annotations

import array
import importlib
import math
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..pilot.entities import DriverDirectory
from .types import Utterance, VoiceError

_INT16_SCALE = 32768.0
_WHISPER_SAMPLE_RATE_HZ = 16_000

# Términos que el motor debe reconocer bien en una conversación de carrera.
RACE_TERMS: tuple[str, ...] = (
    "pit",
    "box",
    "undercut",
    "overcut",
    "safety car",
    "virtual safety car",
    "bandera",
    "vuelta",
    "parada",
    "compuesto",
    "neumático",
    "blando",
    "medio",
    "duro",
    "intermedio",
    "lluvia",
    "goma",
    "desgaste",
    "combustible",
    "litros",
    "kilos",
    "segundos",
    "posición",
    "gap",
    "drs",
    "ers",
    "frenos",
    "motor",
    "alerón",
    "temperatura",
    "clasificación",
    "carrera",
    "sprint",
)

_NUMBERS: tuple[str, ...] = tuple(str(number) for number in range(21))


@dataclass(frozen=True, slots=True)
class AudioChunk:
    """Fragmento de audio PCM16 little-endian, mono por defecto."""

    pcm_s16le: bytes
    sample_rate_hz: int
    duration_s: float
    channels: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.pcm_s16le, bytes):
            raise ValueError("pcm_s16le debe ser bytes")
        if isinstance(self.sample_rate_hz, bool) or not isinstance(self.sample_rate_hz, int):
            raise ValueError("sample_rate_hz debe ser entero")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz debe ser mayor que 0")
        if isinstance(self.channels, bool) or not isinstance(self.channels, int):
            raise ValueError("channels debe ser entero")
        if self.channels <= 0:
            raise ValueError("channels debe ser mayor que 0")
        frame_bytes = 2 * self.channels
        if len(self.pcm_s16le) % frame_bytes:
            raise ValueError("pcm_s16le debe contener tramas completas de PCM16")
        if (
            isinstance(self.duration_s, bool)
            or not isinstance(self.duration_s, (int, float))
            or not math.isfinite(self.duration_s)
        ):
            raise ValueError("duration_s debe ser un número finito")
        if self.duration_s < 0:
            raise ValueError("duration_s debe ser mayor o igual que 0")

    @property
    def frame_count(self) -> int:
        return len(self.pcm_s16le) // (2 * self.channels)


@dataclass(frozen=True, slots=True)
class VoiceActivityDetector:
    """VAD por energía: recorta silencio y rechaza ruido estacionario.

    Compara la energía de cada trama con el ruido de fondo estimado (la trama
    más silenciosa) y con un umbral mínimo absoluto. Es puro y determinista.
    """

    frame_ms: int = 20
    min_speech_s: float = 0.15
    padding_s: float = 0.10
    max_gap_s: float = 0.20
    min_rms: float = 0.01
    noise_ratio: float = 3.0
    noise_ceiling: float = 0.03

    def __post_init__(self) -> None:
        if isinstance(self.frame_ms, bool) or not isinstance(self.frame_ms, int):
            raise ValueError("frame_ms debe ser entero")
        if self.frame_ms <= 0:
            raise ValueError("frame_ms debe ser mayor que 0")
        for name, value in (
            ("min_speech_s", self.min_speech_s),
            ("padding_s", self.padding_s),
            ("max_gap_s", self.max_gap_s),
            ("min_rms", self.min_rms),
            ("noise_ratio", self.noise_ratio),
            ("noise_ceiling", self.noise_ceiling),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} debe ser numérico")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} debe ser un número finito no negativo")

    def trim(self, audio: AudioChunk) -> AudioChunk | None:
        """Devuelve el audio con voz recortado, o ``None`` si no hay voz."""
        samples = _pcm_samples(audio.pcm_s16le)
        samples_per_frame = max(1, round(audio.sample_rate_hz * self.frame_ms / 1000))
        frame_len = samples_per_frame * audio.channels
        if not samples:
            return None

        rms_values = [
            _rms(samples[start : start + frame_len]) for start in range(0, len(samples), frame_len)
        ]
        frame_s = frame_len / (audio.channels * audio.sample_rate_hz)
        # Ruido estacionario: ninguna trama destaca sobre el fondo real.
        # shortcut: una voz continua y muy uniforme sin pausas también cae aquí;
        # si aparece ese caso, cambiar a un VAD espectral.
        noise_floor = _percentile(rms_values, 0.10)
        if max(rms_values) <= noise_floor * self.noise_ratio:
            return None
        threshold = max(self.min_rms, min(noise_floor, self.noise_ceiling) * self.noise_ratio)
        voiced = [value > threshold for value in rms_values]
        runs = _voiced_runs(voiced)
        if not runs:
            return None

        gap_frames = round(self.max_gap_s / frame_s)
        merged: list[tuple[int, int, int]] = []
        for start, end in runs:
            if merged and start - merged[-1][1] <= gap_frames:
                previous_start, _, count = merged[-1]
                merged[-1] = (previous_start, end, count + end - start)
            else:
                merged.append((start, end, end - start))
        first, last, voiced_frames = max(merged, key=lambda item: item[2])
        if voiced_frames * frame_s < self.min_speech_s:
            return None

        padding_frames = round(self.padding_s * 1000 / self.frame_ms)
        first_byte = max(0, (first - padding_frames) * frame_len * 2)
        last_byte = min(len(samples), (last + padding_frames) * frame_len) * 2
        pcm = audio.pcm_s16le[first_byte:last_byte]
        duration_s = len(pcm) / (2 * audio.channels * audio.sample_rate_hz)
        return AudioChunk(
            pcm_s16le=pcm,
            sample_rate_hz=audio.sample_rate_hz,
            duration_s=duration_s,
            channels=audio.channels,
        )


class SpeechRecognizer(Protocol):
    """Contrato de reconocimiento de voz."""

    def transcribe(self, audio: AudioChunk, *, vocabulary: Sequence[str] = ()) -> Utterance: ...


class FakeRecognizer:
    """Doble determinista: devuelve los textos programados, uno por frase."""

    def __init__(
        self,
        texts: Sequence[str] = (),
        *,
        confidence: float = 0.9,
        language: str = "es",
        stt_s: float = 0.0,
        vad: VoiceActivityDetector | None = None,
        error: VoiceError | None = None,
    ) -> None:
        self._pending = list(texts)
        self._confidence = min(1.0, max(0.0, float(confidence)))
        self._language = language
        self._stt_s = max(0.0, float(stt_s))
        self._vad = vad or VoiceActivityDetector()
        self._error = error
        self._counter = 0
        self.calls: list[tuple[AudioChunk, tuple[str, ...]]] = []

    def transcribe(self, audio: AudioChunk, *, vocabulary: Sequence[str] = ()) -> Utterance:
        self.calls.append((audio, tuple(vocabulary)))
        if self._error is not None:
            raise self._error
        speech = self._vad.trim(audio)
        self._counter += 1
        if speech is None:
            return self._utterance("", 0.0, audio.duration_s)
        text = self._pending.pop(0) if self._pending else ""
        if not text.strip():
            return self._utterance("", 0.0, speech.duration_s)
        return self._utterance(text.strip(), self._confidence, speech.duration_s)

    def _utterance(self, text: str, confidence: float, duration_s: float) -> Utterance:
        return Utterance(
            utterance_id=f"fake-{self._counter}",
            text=text,
            confidence=confidence,
            duration_s=duration_s,
            stt_s=self._stt_s,
            language=self._language,
        )


class WhisperCpuRecognizer:
    """Adaptador local en CPU sobre ``faster-whisper`` (extra opcional ``voice``).

    El modelo se carga en la primera frase real (nunca al arrancar), así que
    una grabación sin voz no descarga ni carga nada. ``unload`` libera memoria.
    """

    def __init__(
        self,
        *,
        model_size: str = "small",
        language: str = "es",
        beam_size: int = 1,
        max_audio_s: float = 8.0,
        compute_type: str = "int8",
        no_speech_threshold: float | None = None,
        vad: VoiceActivityDetector | None = None,
    ) -> None:
        self._model_size = model_size
        self._language = language
        self._beam_size = beam_size
        self._max_audio_s = max_audio_s
        self._compute_type = compute_type
        if no_speech_threshold is not None and (
            isinstance(no_speech_threshold, bool)
            or not isinstance(no_speech_threshold, (int, float))
            or not 0.0 <= no_speech_threshold <= 1.0
        ):
            raise ValueError("no_speech_threshold debe estar entre 0 y 1")
        self._no_speech_threshold = no_speech_threshold
        self._vad = vad or VoiceActivityDetector()
        self._model: Any | None = None
        self._counter = 0

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def unload(self) -> None:
        """Libera el modelo; la siguiente frase lo vuelve a cargar."""
        self._model = None

    def transcribe(self, audio: AudioChunk, *, vocabulary: Sequence[str] = ()) -> Utterance:
        started = time.perf_counter()
        speech = self._vad.trim(audio)
        self._counter += 1
        if speech is None:
            return self._utterance("", 0.0, audio.duration_s, started)
        if speech.duration_s > self._max_audio_s:
            raise VoiceError(
                f"audio demasiado largo para STT: {speech.duration_s:.2f} s "
                f"> {self._max_audio_s:.2f} s"
            )

        model = self._ensure_model()
        try:
            samples = _pcm_float32(speech, target_rate_hz=_WHISPER_SAMPLE_RATE_HZ)
            options: dict[str, Any] = {
                "language": self._language,
                "initial_prompt": vocabulary_prompt(vocabulary) or None,
                "beam_size": self._beam_size,
                "vad_filter": False,
                "condition_on_previous_text": False,
            }
            if self._no_speech_threshold is not None:
                options["no_speech_threshold"] = self._no_speech_threshold
            segments, _ = model.transcribe(samples, **options)
            pieces: list[str] = []
            logprobs: list[float] = []
            for segment in segments:
                piece = str(segment.text).strip()
                if piece:
                    pieces.append(piece)
                    logprobs.append(float(segment.avg_logprob))
        except VoiceError:
            raise
        except Exception as exc:
            raise VoiceError(f"Fallo del motor STT: {exc}") from exc

        text = " ".join(pieces).strip()
        if not text:
            return self._utterance("", 0.0, speech.duration_s, started)
        confidence = math.exp(sum(logprobs) / len(logprobs)) if logprobs else 0.0
        return self._utterance(text, min(1.0, max(0.0, confidence)), speech.duration_s, started)

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            module = importlib.import_module("faster_whisper")
        except ModuleNotFoundError as exc:
            raise VoiceError(
                "STT no disponible: instala el extra de voz "
                "(faster-whisper) para reconocer el micrófono"
            ) from exc
        try:
            self._model = module.WhisperModel(
                self._model_size, device="cpu", compute_type=self._compute_type
            )
        except Exception as exc:
            raise VoiceError(
                f"No se pudo cargar el modelo STT '{self._model_size}': {exc}"
            ) from exc
        return self._model

    def _utterance(
        self, text: str, confidence: float, duration_s: float, started: float
    ) -> Utterance:
        return Utterance(
            utterance_id=f"stt-{self._counter}",
            text=text,
            confidence=confidence,
            duration_s=duration_s,
            stt_s=max(0.0, time.perf_counter() - started),
            language=self._language,
        )


def build_vocabulary(
    source: DriverDirectory | Iterable[str] | None = None,
    *,
    extra: Iterable[str] = (),
) -> tuple[str, ...]:
    """Sesgo de vocabulario: apellidos, números y términos de carrera."""
    terms: list[str] = []
    if source is not None:
        for name in _names(source):
            cleaned = " ".join(name.split())
            if not cleaned:
                continue
            surname = cleaned.split()[-1]
            terms.append(surname)
            if surname != cleaned:
                terms.append(cleaned)
        if isinstance(source, DriverDirectory):
            terms.extend(
                str(candidate.race_number)
                for candidate in source.candidates
                if candidate.race_number is not None
            )
    terms.extend(_NUMBERS)
    terms.extend(RACE_TERMS)
    terms.extend(term for term in extra if term.strip())
    return tuple(_unique(terms))


def vocabulary_prompt(vocabulary: Sequence[str]) -> str:
    """Convierte el vocabulario en el ``initial_prompt`` del motor STT."""
    return ", ".join(term.strip() for term in vocabulary if term.strip())


def _names(source: DriverDirectory | Iterable[str]) -> list[str]:
    if isinstance(source, DriverDirectory):
        return [candidate.name for candidate in source.candidates]
    if isinstance(source, str):
        return [source]
    return list(source)


def _unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _pcm_samples(pcm: bytes) -> array.array[int]:
    samples: array.array[int] = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _rms(samples: Sequence[int]) -> float:
    if not samples:
        return 0.0
    total = sum(value * value for value in samples)
    return math.sqrt(total / len(samples)) / _INT16_SCALE


def _voiced_runs(flags: Sequence[bool]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, flag in enumerate(flags):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            runs.append((start, index))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def _percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * len(ordered)) - 1))
    return ordered[index]


def _pcm_float32(audio: AudioChunk, *, target_rate_hz: int | None = None) -> Any:
    try:
        numpy = importlib.import_module("numpy")
    except ModuleNotFoundError as exc:  # pragma: no cover - faster-whisper la instala
        raise VoiceError("STT no disponible: falta numpy para procesar el audio") from exc
    samples = numpy.frombuffer(audio.pcm_s16le, dtype=numpy.int16).astype(numpy.float32)
    samples /= _INT16_SCALE
    if audio.channels > 1:
        samples = samples.reshape(-1, audio.channels).mean(axis=1)
    if target_rate_hz is not None and audio.sample_rate_hz != target_rate_hz:
        target_frames = round(len(samples) * target_rate_hz / audio.sample_rate_hz)
        positions = numpy.linspace(0, max(0, len(samples) - 1), target_frames)
        samples = numpy.interp(positions, numpy.arange(len(samples)), samples).astype(numpy.float32)
    return samples


__all__ = [
    "AudioChunk",
    "FakeRecognizer",
    "RACE_TERMS",
    "SpeechRecognizer",
    "VoiceActivityDetector",
    "WhisperCpuRecognizer",
    "build_vocabulary",
    "vocabulary_prompt",
]
