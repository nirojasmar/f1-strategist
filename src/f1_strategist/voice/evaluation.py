"""Evaluación del reconocimiento de voz con las muestras UP-1 (Fase 8, V14).

Las frases esperadas y sus etiquetas salen de los casos ``up1_sample`` del
conjunto de evaluación del piloto (Fase 7); este módulo no las duplica. El
informe es determinista: el audio sintético y los dobles de TTS/STT no leen el
reloj. El modo sin ``--dataset`` sintetiza cada frase y la reconoce sobre la
marcha; el modo con directorio carga un ``manifest.json`` con transcripciones
deliberadamente buenas o malas y, si existen, audios WAV de referencia.
"""

from __future__ import annotations

import json
import math
import wave
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import PilotConfig, VoiceConfig
from ..pilot.entities import DriverDirectory
from ..pilot.evaluation import (
    GridCarSpec,
    PilotEvalDataset,
    build_race_state_from_grid,
)
from ..pilot.noise import looks_like_noise
from ..pilot.router import normalize, route
from ..pilot.types import Intent
from .stt import AudioChunk, FakeRecognizer, SpeechRecognizer, build_vocabulary
from .tts import FakeSynthesizer, SpeechSynthesizer

VOICE_EVAL_SCHEMA_VERSION = 1
DEFAULT_VOICE_EVAL_DATASET = Path("tests/fixtures/voice_eval")
_REPEAT_TAG = "repeat_requested"
_UP1_TAG = "up1_sample"
_INTERMEDIATE_DEFAULT_CONFIDENCE = 0.9


@dataclass(frozen=True, slots=True)
class VoiceEvalSample:
    """Transcripción esperada y metadatos de una muestra del conjunto."""

    case_id: str
    transcription: str | None = None
    confidence: float = _INTERMEDIATE_DEFAULT_CONFIDENCE
    stt_s: float = 0.0
    partial: bool = False
    audio: Path | None = None

    def __post_init__(self) -> None:
        if not self.case_id.strip():
            raise ValueError("case_id no puede estar vacío")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"{self.case_id}: confidence fuera de [0, 1]")
        if not math.isfinite(self.stt_s) or self.stt_s < 0.0:
            raise ValueError(f"{self.case_id}: stt_s debe ser finito y no negativo")


@dataclass(frozen=True, slots=True)
class VoiceEvalManifest:
    """Conjunto de transcripciones/audios indexado por identificador UP-1."""

    directory: Path
    language: str | None
    samples: Mapping[str, VoiceEvalSample]


@dataclass(frozen=True, slots=True)
class VoiceCase:
    """Muestra UP-1 con su resultado esperado antes del reconocimiento."""

    case_id: str
    split: str
    text: str
    expected_intent: Intent
    expected_car_index: int | None
    expect_no_entity: bool
    grid: tuple[GridCarSpec, ...] | None
    tags: tuple[str, ...]
    expected_repeat: bool


@dataclass(frozen=True, slots=True)
class _CaseOutcome:
    case: VoiceCase
    sample: VoiceEvalSample | None
    recognized_text: str
    confidence: float
    stt_s: float
    audio_s: float
    expected_repeat: bool
    actual_repeat: bool
    repeat_rules: tuple[str, ...]
    intent_match: bool
    entity_match: bool
    entity_evaluable: bool
    driver_present: bool
    routed_intent: str
    car_indices: tuple[int, ...]
    clarification: bool
    wer: float
    reasons: tuple[str, ...]


def load_voice_manifest(directory: Path) -> VoiceEvalManifest:
    """Carga ``manifest.json`` desde ``directory`` y valida sus campos."""
    if not directory.is_dir():
        raise ValueError(f"No existe el directorio del conjunto de voz: {directory}")
    path = directory / "manifest.json"
    if not path.is_file():
        raise ValueError(f"No existe el manifiesto del conjunto de voz: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"manifest.json no es JSON válido: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("manifest.json debe ser un objeto JSON")
    language_value = payload.get("language")
    if language_value is not None and not isinstance(language_value, str):
        raise ValueError("manifest.json: language debe ser texto")

    raw_cases = payload.get("cases", [])
    if not isinstance(raw_cases, list):
        raise ValueError("manifest.json: cases debe ser una lista")
    samples: dict[str, VoiceEvalSample] = {}
    for index, item in enumerate(raw_cases):
        if not isinstance(item, Mapping):
            raise ValueError(f"manifest.json: cases[{index}] debe ser un objeto")
        case_id = item.get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"manifest.json: cases[{index}].id debe ser texto")
        if case_id in samples:
            raise ValueError(f"manifest.json: id duplicado '{case_id}'")
        transcription = item.get("transcription")
        if transcription is not None and not isinstance(transcription, str):
            raise ValueError(f"manifest.json: {case_id}.transcription debe ser texto")
        confidence = item.get("confidence", _INTERMEDIATE_DEFAULT_CONFIDENCE)
        stt_s = item.get("stt_s", 0.0)
        partial = item.get("partial", False)
        audio = item.get("audio")
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            raise ValueError(f"manifest.json: {case_id}.confidence debe ser numérico")
        if not isinstance(stt_s, (int, float)) or isinstance(stt_s, bool):
            raise ValueError(f"manifest.json: {case_id}.stt_s debe ser numérico")
        if not isinstance(partial, bool):
            raise ValueError(f"manifest.json: {case_id}.partial debe ser booleano")
        if audio is not None and not isinstance(audio, str):
            raise ValueError(f"manifest.json: {case_id}.audio debe ser texto")
        audio_path = Path(audio) if audio is not None else None
        if audio_path is not None and not audio_path.is_absolute():
            audio_path = directory / audio_path
        samples[case_id] = VoiceEvalSample(
            case_id=case_id,
            transcription=transcription,
            confidence=float(confidence),
            stt_s=float(stt_s),
            partial=partial,
            audio=audio_path,
        )
    return VoiceEvalManifest(directory=directory, language=language_value, samples=samples)


def voice_cases(dataset: PilotEvalDataset) -> tuple[VoiceCase, ...]:
    """Extrae y ordena los casos ``up1_sample`` del conjunto del piloto."""
    cases: list[VoiceCase] = []
    for case in dataset.in_scope:
        if _UP1_TAG in case.tags:
            cases.append(
                VoiceCase(
                    case_id=case.case_id,
                    split="in_scope",
                    text=case.text,
                    expected_intent=case.expected_intent,
                    expected_car_index=case.expected_car_index,
                    expect_no_entity=case.expect_no_entity,
                    grid=case.grid,
                    tags=case.tags,
                    expected_repeat=_REPEAT_TAG in case.tags,
                )
            )
    for case in dataset.out_of_scope:
        if _UP1_TAG in case.tags:
            cases.append(
                VoiceCase(
                    case_id=case.case_id,
                    split="out_of_scope",
                    text=case.text,
                    expected_intent=Intent.UNKNOWN,
                    expected_car_index=None,
                    expect_no_entity=False,
                    grid=case.grid,
                    tags=case.tags,
                    expected_repeat=_REPEAT_TAG in case.tags,
                )
            )
    return tuple(sorted(cases, key=lambda item: item.case_id))


def word_error_rate(reference: str, hypothesis: str) -> float:
    """WER de una frase: distancia de edición de palabras / palabras de referencia."""
    return _corpus_wer([reference], [hypothesis])


def run_voice_evaluation(
    dataset: PilotEvalDataset,
    *,
    dataset_dir: Path | None = None,
    config: VoiceConfig | None = None,
    synthesizer: SpeechSynthesizer | None = None,
    recognizer: SpeechRecognizer | None = None,
) -> dict[str, Any]:
    """Reconoce las muestras UP-1 y devuelve métricas y fallos detallados."""
    voice_cfg = config if config is not None else VoiceConfig()
    pilot_cfg = PilotConfig(language=dataset.language)
    manifest = load_voice_manifest(dataset_dir) if dataset_dir is not None else None
    if (
        manifest is not None
        and manifest.language is not None
        and manifest.language != dataset.language
    ):
        raise ValueError(
            "manifest.json: language no coincide con el conjunto del piloto "
            f"({manifest.language!r} != {dataset.language!r})"
        )
    cases = voice_cases(dataset)
    known_ids = {case.case_id for case in cases}
    if manifest is not None:
        unknown = sorted(set(manifest.samples) - known_ids)
        if unknown:
            raise ValueError(f"manifest.json: casos desconocidos: {', '.join(unknown)}")

    synth = synthesizer if synthesizer is not None else FakeSynthesizer()
    directory_cache: dict[tuple[Any, ...], DriverDirectory] = {}
    outcomes: list[_CaseOutcome] = []
    for case in cases:
        sample = manifest.samples.get(case.case_id) if manifest is not None else None
        audio = _audio_for(case, sample, synth)
        drivers = _drivers_for(case, dataset, directory_cache)
        utterance = _recognize(
            case,
            sample,
            audio,
            drivers,
            recognizer,
            dataset.language,
        )
        outcomes.append(
            _evaluate_case(case, sample, utterance, audio, drivers, pilot_cfg, voice_cfg)
        )

    failures = [_case_record(item) for item in outcomes if item.reasons]
    metrics = _metrics(outcomes, voice_cfg)
    return {
        "schema_version": VOICE_EVAL_SCHEMA_VERSION,
        "language": dataset.language,
        "mode": "dataset" if manifest is not None else "synthetic",
        "dataset": str(dataset_dir) if dataset_dir is not None else None,
        "counts": {
            "cases": len(outcomes),
            "expected_repeat": sum(1 for item in outcomes if item.expected_repeat),
            "actual_repeat": sum(1 for item in outcomes if item.actual_repeat),
            "confirmations": sum(1 for item in outcomes if _is_confirmation(item, voice_cfg)),
            "intent_evaluable": sum(1 for item in outcomes if not item.expected_repeat),
            "entity_evaluable": sum(1 for item in outcomes if item.entity_evaluable),
            "failures": len(failures),
        },
        "metrics": metrics,
        "cases": [_case_record(item) for item in outcomes],
        "failures": failures,
    }


def voice_evaluation_json(report: Mapping[str, Any]) -> str:
    """Serializa el informe de evaluación a JSON determinista."""
    return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _recognize(
    case: VoiceCase,
    sample: VoiceEvalSample | None,
    audio: AudioChunk,
    drivers: DriverDirectory,
    recognizer: SpeechRecognizer | None,
    language: str,
) -> Any:
    vocabulary = build_vocabulary(drivers)
    if recognizer is not None:
        return recognizer.transcribe(audio, vocabulary=vocabulary)
    text = (
        sample.transcription
        if sample is not None and sample.transcription is not None
        else case.text
    )
    confidence = sample.confidence if sample is not None else _INTERMEDIATE_DEFAULT_CONFIDENCE
    stt_s = sample.stt_s if sample is not None else 0.0
    fake = FakeRecognizer(
        [text],
        confidence=confidence,
        language=language,
        stt_s=stt_s,
    )
    return fake.transcribe(audio, vocabulary=vocabulary)


def _evaluate_case(
    case: VoiceCase,
    sample: VoiceEvalSample | None,
    utterance: Any,
    audio: AudioChunk,
    drivers: DriverDirectory,
    pilot_cfg: PilotConfig,
    voice_cfg: VoiceConfig,
) -> _CaseOutcome:
    recognized = utterance.text.strip()
    repeat_rules: list[str] = []
    if not recognized:
        repeat_rules.append("empty_text")
    if looks_like_noise(recognized):
        repeat_rules.append("noise")
    if utterance.confidence < voice_cfg.min_stt_confidence:
        repeat_rules.append("low_confidence")

    expected_repeat = case.expected_repeat or (sample is not None and sample.partial)
    actual_repeat = bool(repeat_rules)
    routed_intent = "repeat_request" if actual_repeat else Intent.UNKNOWN.value
    car_indices: tuple[int, ...] = ()
    clarification = False
    intent_match = False
    entity_match = False
    entity_evaluable = case.expected_car_index is not None or case.expect_no_entity
    driver_present = False
    reasons: list[str] = []

    if actual_repeat:
        if not expected_repeat:
            reasons.append(f"unexpected_repeat_request: {', '.join(repeat_rules)}")
    else:
        routed = route(
            recognized,
            language=pilot_cfg.language,
            drivers=drivers,
            dialogue=None,
            cfg=pilot_cfg,
        )
        routed_intent = routed.intent.value
        car_indices = tuple(
            entity.car_index for entity in routed.entities if entity.car_index is not None
        )
        clarification = routed.clarification is not None
        driver_present = bool(car_indices)
        intent_match = routed.intent is case.expected_intent
        entity_match = _entity_matches(case, car_indices, clarification)
        if expected_repeat:
            reasons.append("missing_repeat_request")
        if not intent_match and not expected_repeat:
            reasons.append(
                f"intent_mismatch: esperado '{case.expected_intent.value}', "
                f"obtenido '{routed_intent}'"
            )
        if entity_evaluable and not entity_match:
            reasons.append(_entity_reason(case, car_indices))
        if case.split == "out_of_scope" and (car_indices or clarification):
            reasons.append(f"unexpected_entity: {list(car_indices)}")

    return _CaseOutcome(
        case=case,
        sample=sample,
        recognized_text=recognized,
        confidence=utterance.confidence,
        stt_s=utterance.stt_s,
        audio_s=audio.duration_s,
        expected_repeat=expected_repeat,
        actual_repeat=actual_repeat,
        repeat_rules=tuple(repeat_rules),
        intent_match=intent_match,
        entity_match=entity_match,
        entity_evaluable=entity_evaluable and not expected_repeat,
        driver_present=driver_present,
        routed_intent=routed_intent,
        car_indices=car_indices,
        clarification=clarification,
        wer=word_error_rate(case.text, recognized),
        reasons=tuple(reasons),
    )


def _entity_matches(case: VoiceCase, car_indices: tuple[int, ...], clarification: bool) -> bool:
    if case.expected_car_index is not None:
        return not clarification and case.expected_car_index in car_indices
    if case.expect_no_entity or case.split == "out_of_scope":
        return not car_indices and not clarification
    return True


def _entity_reason(case: VoiceCase, car_indices: tuple[int, ...]) -> str:
    if case.expected_car_index is not None:
        return (
            f"entity_mismatch: esperado coche {case.expected_car_index}, "
            f"obtenido {list(car_indices) or 'ninguno'}"
        )
    return f"unexpected_entity: no se esperaba coche y obtuvo {list(car_indices)}"


def _is_confirmation(item: _CaseOutcome, cfg: VoiceConfig) -> bool:
    return (
        not item.actual_repeat
        and item.driver_present
        and cfg.min_stt_confidence <= item.confidence < cfg.confirm_below
    )


def _metrics(outcomes: list[_CaseOutcome], cfg: VoiceConfig) -> dict[str, Any]:
    if not outcomes:
        return {
            "word_error_rate": None,
            "intent_accuracy": None,
            "entity_accuracy": None,
            "confirmation_rate": None,
            "repeat_request_rate": None,
            "stt_latency_s": None,
            "total_latency_s": None,
        }
    intent_evaluable = [item for item in outcomes if not item.expected_repeat]
    entity_evaluable = [item for item in outcomes if item.entity_evaluable]
    confirmations = [item for item in outcomes if _is_confirmation(item, cfg)]
    return {
        "word_error_rate": _corpus_wer(
            [item.case.text for item in outcomes],
            [item.recognized_text for item in outcomes],
        ),
        "intent_accuracy": _rate(
            sum(1 for item in intent_evaluable if item.intent_match),
            len(intent_evaluable),
        ),
        "entity_accuracy": _rate(
            sum(1 for item in entity_evaluable if item.entity_match),
            len(entity_evaluable),
        ),
        "confirmation_rate": _rate(len(confirmations), len(outcomes)),
        "repeat_request_rate": _rate(
            sum(1 for item in outcomes if item.actual_repeat),
            len(outcomes),
        ),
        "stt_latency_s": round(sum(item.stt_s for item in outcomes) / len(outcomes), 6),
        "total_latency_s": round(
            sum(item.stt_s + item.audio_s for item in outcomes) / len(outcomes), 6
        ),
    }


def _case_record(item: _CaseOutcome) -> dict[str, Any]:
    return {
        "id": item.case.case_id,
        "split": item.case.split,
        "expected_text": item.case.text,
        "recognized_text": item.recognized_text,
        "confidence": round(item.confidence, 4),
        "tags": list(item.case.tags),
        "word_error_rate": item.wer,
        "expected": {
            "outcome": (
                "repeat_request" if item.expected_repeat else item.case.expected_intent.value
            ),
            "intent": item.case.expected_intent.value,
            "car_index": item.case.expected_car_index,
        },
        "actual": {
            "outcome": item.routed_intent,
            "confidence": round(item.confidence, 4),
            "car_indices": list(item.car_indices),
            "clarification": item.clarification,
            "repeat_rules": list(item.repeat_rules),
        },
        "passed": not item.reasons,
        "reason": "; ".join(item.reasons) if item.reasons else None,
    }


def _audio_for(
    case: VoiceCase,
    sample: VoiceEvalSample | None,
    synthesizer: SpeechSynthesizer,
) -> AudioChunk:
    if sample is not None and sample.audio is not None:
        return _read_wav(sample.audio)
    clip = synthesizer.synthesize(case.text)
    return AudioChunk(
        pcm_s16le=clip.pcm_s16le,
        sample_rate_hz=clip.sample_rate_hz,
        duration_s=clip.duration_s,
        channels=clip.channels,
    )


def _read_wav(path: Path) -> AudioChunk:
    try:
        with wave.open(str(path), "rb") as handle:
            if handle.getsampwidth() != 2:
                raise ValueError(f"El audio debe ser PCM16: {path}")
            channels = handle.getnchannels()
            sample_rate = handle.getframerate()
            if channels <= 0:
                raise ValueError(f"El audio WAV no tiene canales: {path}")
            if sample_rate <= 0:
                raise ValueError(f"El audio WAV no tiene frecuencia de muestreo: {path}")
            frames = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"No se pudo leer el audio WAV {path}: {exc}") from exc
    duration = len(frames) / (2 * channels * sample_rate)
    return AudioChunk(
        pcm_s16le=frames,
        sample_rate_hz=sample_rate,
        duration_s=duration,
        channels=channels,
    )


def _drivers_for(
    case: VoiceCase,
    dataset: PilotEvalDataset,
    cache: dict[tuple[Any, ...], DriverDirectory],
) -> DriverDirectory:
    grid = case.grid if case.grid is not None else dataset.default_grid
    key: tuple[Any, ...] = tuple(
        (car.car_index, car.name, car.team, car.position, car.race_number, car.result_status)
        for car in grid
    )
    cached = cache.get(key)
    if cached is not None:
        return cached
    directory = DriverDirectory.from_state(build_race_state_from_grid(grid))
    cache[key] = directory
    return directory


def _corpus_wer(references: list[str], hypotheses: list[str]) -> float:
    total_ref = 0
    total_distance = 0
    for reference, hypothesis in zip(references, hypotheses, strict=True):
        ref_tokens = normalize(reference).split()
        hyp_tokens = normalize(hypothesis).split()
        total_ref += len(ref_tokens)
        total_distance += _edit_distance(ref_tokens, hyp_tokens)
    return 0.0 if total_ref == 0 else round(total_distance / total_ref, 4)


def _edit_distance(reference: list[str], hypothesis: list[str]) -> int:
    previous = list(range(len(hypothesis) + 1))
    for ref_index, ref_token in enumerate(reference, start=1):
        current = [ref_index]
        for hyp_index, hyp_token in enumerate(hypothesis, start=1):
            substitution = previous[hyp_index - 1] + (ref_token != hyp_token)
            current.append(
                min(
                    previous[hyp_index] + 1,
                    current[hyp_index - 1] + 1,
                    substitution,
                )
            )
        previous = current
    return previous[-1]


def _rate(passed: int, total: int) -> float | None:
    return None if total == 0 else round(passed / total, 4)


__all__ = [
    "DEFAULT_VOICE_EVAL_DATASET",
    "VOICE_EVAL_SCHEMA_VERSION",
    "VoiceCase",
    "VoiceEvalManifest",
    "VoiceEvalSample",
    "load_voice_manifest",
    "run_voice_evaluation",
    "voice_cases",
    "voice_evaluation_json",
    "word_error_rate",
]
