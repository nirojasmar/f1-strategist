"""Pruebas de V6: STT, VAD, vocabulario y doble de pruebas."""

from __future__ import annotations

import importlib.util
import math
import os
from array import array
from types import SimpleNamespace

import pytest

from f1_strategist.pilot.entities import DriverDirectory
from f1_strategist.pilot.types import DriverCandidate
from f1_strategist.voice import stt
from f1_strategist.voice.stt import (
    RACE_TERMS,
    AudioChunk,
    FakeRecognizer,
    VoiceActivityDetector,
    WhisperCpuRecognizer,
    build_vocabulary,
    vocabulary_prompt,
)
from f1_strategist.voice.types import VoiceError

SAMPLE_RATE = 16_000


def _pcm(duration_s: float, *, amplitude: float = 0.0, frequency_hz: int = 440) -> bytes:
    count = round(SAMPLE_RATE * duration_s)
    samples = array(
        "h",
        (
            round(
                32767
                * amplitude
                * (0.2 + 0.8 * (0.5 + 0.5 * math.sin(2 * math.pi * 8 * i / SAMPLE_RATE)))
                * math.sin(2 * math.pi * frequency_hz * i / SAMPLE_RATE)
            )
            for i in range(count)
        ),
    )
    return samples.tobytes()


def _noise(duration_s: float, *, amplitude: float = 0.03) -> bytes:
    count = round(SAMPLE_RATE * duration_s)
    peak = round(32767 * amplitude)
    samples = array("h", (peak if index % 2 == 0 else -peak for index in range(count)))
    return samples.tobytes()


def _chunk(pcm: bytes, *, channels: int = 1) -> AudioChunk:
    return AudioChunk(
        pcm_s16le=pcm,
        sample_rate_hz=SAMPLE_RATE,
        duration_s=len(pcm) / (2 * channels * SAMPLE_RATE),
        channels=channels,
    )


def _silence(duration_s: float = 0.5) -> AudioChunk:
    return _chunk(_pcm(duration_s))


def _tone(duration_s: float = 0.5, *, amplitude: float = 0.3) -> AudioChunk:
    return _chunk(_pcm(duration_s, amplitude=amplitude))


def _speech_window() -> AudioChunk:
    """Silencio + tono + silencio, como una frase con pausas."""
    return _chunk(_pcm(0.2) + _pcm(0.4, amplitude=0.4) + _pcm(0.2))


class TestAudioChunk:
    def test_defaults_and_frame_count(self) -> None:
        chunk = AudioChunk(_pcm(0.25), SAMPLE_RATE, 0.25)
        assert chunk.channels == 1
        assert chunk.frame_count == SAMPLE_RATE // 4

    def test_empty_chunk_is_valid(self) -> None:
        chunk = AudioChunk(b"", SAMPLE_RATE, 0.0)
        assert chunk.frame_count == 0

    def test_stereo_frame_count(self) -> None:
        pcm = b"\x00\x00\x00\x00" * 100
        chunk = AudioChunk(pcm, SAMPLE_RATE, 100 / SAMPLE_RATE, channels=2)
        assert chunk.frame_count == 100

    @pytest.mark.parametrize(
        ("pcm", "rate", "duration", "channels"),
        [
            (b"\x00", SAMPLE_RATE, 0.0, 1),
            (b"", 0, 0.0, 1),
            (b"", SAMPLE_RATE, -0.1, 1),
            (b"", SAMPLE_RATE, math.nan, 1),
            (b"", SAMPLE_RATE, 0.0, 0),
            (array("h", [1, 2]).tobytes()[:3], SAMPLE_RATE, 0.0, 1),
        ],
    )
    def test_rejects_invalid_audio(
        self, pcm: bytes, rate: int, duration: float, channels: int
    ) -> None:
        with pytest.raises(ValueError):
            AudioChunk(pcm, rate, duration, channels=channels)


class TestVoiceActivityDetector:
    def test_empty_recording_has_no_speech(self) -> None:
        assert VoiceActivityDetector().trim(AudioChunk(b"", SAMPLE_RATE, 0.0)) is None

    def test_silence_has_no_speech(self) -> None:
        assert VoiceActivityDetector().trim(_silence()) is None

    def test_stationary_noise_has_no_speech(self) -> None:
        noise = _chunk(_noise(0.6))
        assert VoiceActivityDetector().trim(noise) is None

    def test_loud_stationary_noise_has_no_speech(self) -> None:
        noise = _chunk(_noise(0.6, amplitude=0.12))
        assert VoiceActivityDetector().trim(noise) is None

    def test_short_pauses_do_not_split_the_phrase(self) -> None:
        word = _pcm(0.1, amplitude=0.4)
        gap = _pcm(0.04)
        audio = _chunk(word + gap + word + gap + word)

        trimmed = VoiceActivityDetector().trim(audio)

        assert trimmed is not None
        assert trimmed.duration_s > 0.3

    def test_short_blip_is_not_speech(self) -> None:
        blip = _chunk(_pcm(0.05, amplitude=0.8))
        assert VoiceActivityDetector().trim(blip) is None

    def test_tone_is_speech_and_is_trimmed(self) -> None:
        audio = _speech_window()
        trimmed = VoiceActivityDetector().trim(audio)
        assert trimmed is not None
        assert 0.45 <= trimmed.duration_s < audio.duration_s
        assert audio.pcm_s16le.find(trimmed.pcm_s16le) >= 0

    def test_trim_is_deterministic(self) -> None:
        detector = VoiceActivityDetector()
        audio = _speech_window()
        first = detector.trim(audio)
        second = detector.trim(audio)
        assert first == second

    def test_stereo_audio_is_supported(self) -> None:
        mono = _pcm(0.5, amplitude=0.4)
        stereo = array("h")
        for sample in array("h", mono):
            stereo.extend((sample, sample))
        audio = _chunk(stereo.tobytes(), channels=2)
        trimmed = VoiceActivityDetector().trim(audio)
        assert trimmed is not None
        assert trimmed.channels == 2


class TestFakeRecognizer:
    def test_returns_scripted_text(self) -> None:
        recognizer = FakeRecognizer(("¿Qué neumático lleva Hamilton?", "repite"))
        first = recognizer.transcribe(_tone(), vocabulary=("Hamilton",))
        second = recognizer.transcribe(_tone())
        assert first.text == "¿Qué neumático lleva Hamilton?"
        assert second.text == "repite"
        assert first.confidence == pytest.approx(0.9)
        assert first.language == "es"
        assert recognizer.calls[0][1] == ("Hamilton",)

    def test_silence_returns_no_speech_without_consuming_script(self) -> None:
        recognizer = FakeRecognizer(("solo una frase",))
        silent = recognizer.transcribe(_silence())
        spoken = recognizer.transcribe(_tone())
        assert silent.text == ""
        assert silent.confidence == 0.0
        assert silent.duration_s == pytest.approx(0.5)
        assert spoken.text == "solo una frase"

    def test_script_exhausted_returns_no_speech(self) -> None:
        recognizer = FakeRecognizer(())
        assert recognizer.transcribe(_tone()).text == ""

    @pytest.mark.parametrize(("confidence", "expected"), [(-1.0, 0.0), (1.7, 1.0)])
    def test_confidence_is_normalized(self, confidence: float, expected: float) -> None:
        recognizer = FakeRecognizer(("hola",), confidence=confidence)
        assert recognizer.transcribe(_tone()).confidence == expected

    def test_errors_propagate(self) -> None:
        error = VoiceError("motor caído")
        recognizer = FakeRecognizer(("hola",), error=error)
        with pytest.raises(VoiceError, match="motor caído"):
            recognizer.transcribe(_tone())


class TestVocabulary:
    def test_drivers_add_surnames_and_numbers(self) -> None:
        directory = DriverDirectory(
            candidates=(
                DriverCandidate(car_index=0, name="Lewis Hamilton", race_number=44),
                DriverCandidate(car_index=1, name="Max Verstappen", race_number=1),
            )
        )
        vocabulary = build_vocabulary(directory, extra=("sector",))
        assert "Hamilton" in vocabulary
        assert "Verstappen" in vocabulary
        assert "44" in vocabulary
        assert "1" in vocabulary
        assert "sector" in vocabulary
        assert "undercut" in vocabulary

    def test_sequence_of_names(self) -> None:
        vocabulary = build_vocabulary(["Lando Norris"])
        assert "Norris" in vocabulary
        assert "Lando Norris" in vocabulary

    def test_terms_are_unique(self) -> None:
        vocabulary = build_vocabulary(["Norris"], extra=("pit",))
        assert vocabulary.count("pit") == 1

    def test_prompt_joins_non_empty_terms(self) -> None:
        assert vocabulary_prompt(("Hamilton", "", "44")) == "Hamilton, 44"

    def test_race_terms_are_not_empty(self) -> None:
        assert RACE_TERMS
        assert all(term.strip() for term in RACE_TERMS)


class TestWhisperAdapter:
    def test_local_engine_is_lazy(self) -> None:
        recognizer = WhisperCpuRecognizer()
        assert recognizer.loaded is False
        silence = recognizer.transcribe(_silence())
        assert silence.text == ""
        assert silence.confidence == 0.0
        assert recognizer.loaded is False

    def test_missing_engine_raises_clear_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _missing(name: str) -> None:
            raise ModuleNotFoundError(name)

        monkeypatch.setattr(stt.importlib, "import_module", _missing)
        recognizer = WhisperCpuRecognizer()
        with pytest.raises(VoiceError, match="instala"):
            recognizer.transcribe(_tone())
        assert recognizer.loaded is False

    def test_rejects_audio_over_the_duration_cap(self) -> None:
        recognizer = WhisperCpuRecognizer(max_audio_s=0.2)
        with pytest.raises(VoiceError, match="demasiado largo"):
            recognizer.transcribe(_tone(0.5))

    def test_unload_releases_the_model(self) -> None:
        recognizer = WhisperCpuRecognizer()
        recognizer._model = object()  # tipo opcional del adaptador
        assert recognizer.loaded is True
        recognizer.unload()
        assert recognizer.loaded is False

    def test_no_speech_threshold_and_16khz_are_applied(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, object] = {}

        class _FakeWhisper:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def transcribe(self, samples: object, **options: object) -> tuple[list, None]:
                captured["samples"] = samples
                captured["options"] = options
                return [], None

        def fake_pcm(audio: AudioChunk, *, target_rate_hz: int | None = None) -> object:
            captured["target_rate_hz"] = target_rate_hz
            return [0.0]

        monkeypatch.setattr(
            stt.importlib,
            "import_module",
            lambda name: SimpleNamespace(WhisperModel=_FakeWhisper),
        )
        monkeypatch.setattr(stt, "_pcm_float32", fake_pcm)
        recognizer = WhisperCpuRecognizer(no_speech_threshold=0.4)

        utterance = recognizer.transcribe(_tone(0.5))

        options = captured["options"]
        assert isinstance(options, dict)
        assert options["no_speech_threshold"] == 0.4
        assert captured["target_rate_hz"] == 16_000
        assert utterance.text == ""
        assert utterance.confidence == 0.0

    def test_no_speech_threshold_is_validated(self) -> None:
        with pytest.raises(ValueError, match="no_speech_threshold"):
            WhisperCpuRecognizer(no_speech_threshold=1.5)


@pytest.mark.skipif(importlib.util.find_spec("numpy") is None, reason="requiere numpy")
def test_pcm_float32_resamples_to_16khz() -> None:
    pcm = _pcm(0.5, amplitude=0.4)
    chunk = AudioChunk(pcm, 8_000, len(pcm) / 2 / 8_000)

    samples = stt._pcm_float32(chunk, target_rate_hz=16_000)

    frames = len(pcm) // 2
    assert len(samples) == round(frames * 16_000 / 8_000)


def _real_engine_available() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None and bool(
        os.environ.get("F1_STT_MODEL")
    )


@pytest.mark.voice_hw
@pytest.mark.skipif(
    not _real_engine_available(),
    reason="requiere faster-whisper instalado y F1_STT_MODEL con un modelo local",
)
def test_real_engine_returns_a_bounded_utterance() -> None:
    model = os.environ["F1_STT_MODEL"]
    recognizer = WhisperCpuRecognizer(model_size=model, language="es")
    utterance = recognizer.transcribe(_tone(0.6), vocabulary=("Hamilton", "pit"))
    assert 0.0 <= utterance.confidence <= 1.0
    assert utterance.duration_s > 0
    assert utterance.stt_s >= 0
