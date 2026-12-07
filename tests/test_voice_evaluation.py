from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from f1_strategist.cli import main
from f1_strategist.pilot.evaluation import load_pilot_dataset
from f1_strategist.voice.evaluation import (
    DEFAULT_VOICE_EVAL_DATASET,
    load_voice_manifest,
    run_voice_evaluation,
    voice_cases,
    word_error_rate,
)
from f1_strategist.voice.tts import FakeSynthesizer

_DATASET = load_pilot_dataset(Path("tests/fixtures/pilot_questions"))


def _report(**kwargs: object) -> dict[str, object]:
    return run_voice_evaluation(_DATASET, **kwargs)  # type: ignore[arg-type]


def _case(report: dict[str, object], case_id: str) -> dict[str, object]:
    cases = report["cases"]
    assert isinstance(cases, list)
    for item in cases:
        assert isinstance(item, dict)
        if item["id"] == case_id:
            return item
    raise AssertionError(f"no aparece el caso {case_id}")


def _write_manifest(directory: Path, cases: list[dict[str, object]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "manifest.json"
    path.write_text(
        json.dumps({"language": "es", "cases": cases}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def test_up1_cases_come_from_pilot_dataset() -> None:
    cases = voice_cases(_DATASET)
    ids = [case.case_id for case in cases]
    assert len(cases) == 30
    assert ids == sorted(ids)
    assert "up1-29" in ids and "oos-35" in ids
    for case in cases:
        assert "up1_sample" in case.tags


def test_word_error_rate_is_deterministic() -> None:
    assert word_error_rate("Ritmo de Hamilton", "ritmo de hamilton") == 0.0
    assert word_error_rate("ritmo de hamilton", "ritmo hamilton") == pytest.approx(1 / 3, abs=1e-4)
    assert word_error_rate("ritmo de hamilton", "") == 1.0
    assert word_error_rate("", "") == 0.0


def test_synthetic_mode_reproduces_up1_without_failures() -> None:
    report = _report()
    assert report["mode"] == "synthetic"
    assert report["counts"]["cases"] == 30  # type: ignore[index]
    assert report["metrics"]["word_error_rate"] == 0.0  # type: ignore[index]
    assert report["metrics"]["intent_accuracy"] == 1.0  # type: ignore[index]
    assert report["metrics"]["entity_accuracy"] == 1.0  # type: ignore[index]
    assert report["failures"] == []


def test_synthetic_mode_handles_noise_as_repeat_request() -> None:
    report = _report()
    noise = _case(report, "oos-35")
    assert noise["recognized_text"] == "skjfaslj"
    assert noise["actual"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert "noise" in noise["actual"]["repeat_rules"]  # type: ignore[index]
    assert noise["passed"] is True


def test_dataset_mode_covers_up1_samples_26_to_30() -> None:
    report = _report(dataset_dir=DEFAULT_VOICE_EVAL_DATASET)
    assert report["mode"] == "dataset"
    assert _case(report, "oos-33")["actual"]["outcome"] == "unknown"  # type: ignore[index]
    assert _case(report, "oos-34")["actual"]["outcome"] == "unknown"  # type: ignore[index]
    assert _case(report, "oos-33")["actual"]["car_indices"] == []  # type: ignore[index]
    assert _case(report, "oos-34")["actual"]["car_indices"] == []  # type: ignore[index]
    assert _case(report, "oos-35")["actual"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert _case(report, "up1-29")["actual"]["car_indices"] == [1]  # type: ignore[index]
    assert _case(report, "up1-29")["actual"]["outcome"] == "compare_driver"  # type: ignore[index]
    assert _case(report, "up1-30")["actual"]["car_indices"] == [1]  # type: ignore[index]
    assert _case(report, "up1-30")["actual"]["outcome"] == "compare_driver"  # type: ignore[index]


def test_dataset_mode_counts_partial_audio_and_confirmations() -> None:
    report = _report(dataset_dir=DEFAULT_VOICE_EVAL_DATASET)
    partial = _case(report, "up1-06")
    assert partial["expected"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert partial["actual"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert partial["actual"]["repeat_rules"] == ["low_confidence"]  # type: ignore[index]
    confirmed = _case(report, "up1-14")
    assert confirmed["confidence"] == 0.65
    assert confirmed["passed"] is True
    assert report["counts"]["confirmations"] >= 1  # type: ignore[index]
    assert report["metrics"]["confirmation_rate"] > 0  # type: ignore[index]
    assert report["failures"] == []


def test_partial_audio_with_complete_transcript_still_fails(tmp_path: Path) -> None:
    _write_manifest(
        tmp_path,
        [
            {
                "id": "up1-02",
                "transcription": "ritmo de hamilton",
                "confidence": 0.98,
                "partial": True,
            }
        ],
    )

    report = _report(dataset_dir=tmp_path)

    case = _case(report, "up1-02")
    assert case["actual"]["outcome"] != "repeat_request"  # type: ignore[index]
    assert case["passed"] is False
    assert "missing_repeat_request" in case["reason"]  # type: ignore[operator]


def test_low_confidence_requests_repeat(tmp_path: Path) -> None:
    directory = tmp_path / "dataset"
    _write_manifest(directory, [{"id": "up1-02", "confidence": 0.2}])
    report = _report(dataset_dir=directory)
    case = _case(report, "up1-02")
    assert case["actual"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert "low_confidence" in case["actual"]["repeat_rules"]  # type: ignore[index]


def test_bad_transcription_reports_expected_recognized_and_reason(tmp_path: Path) -> None:
    directory = tmp_path / "bad"
    _write_manifest(
        directory,
        [
            {"id": "up1-04", "transcription": "gracias"},
            {"id": "up1-02", "transcription": "skjfaslj"},
        ],
    )
    report = _report(dataset_dir=directory)
    failure = _case(report, "up1-04")
    assert failure["passed"] is False
    assert failure["expected_text"] == "A cuánto tengo a Hamilton?"
    assert failure["recognized_text"] == "gracias"
    assert "intent_mismatch" in failure["reason"]  # type: ignore[operator]
    noise = _case(report, "up1-02")
    assert noise["actual"]["outcome"] == "repeat_request"  # type: ignore[index]
    assert "unexpected_repeat_request" in noise["reason"]  # type: ignore[operator]
    assert report["failures"]


def test_manifest_uses_relative_audio_paths(tmp_path: Path) -> None:
    directory = tmp_path / "audio"
    directory.mkdir()
    clip = FakeSynthesizer().synthesize("Paro?")
    with wave.open(str(directory / "up1-10.wav"), "wb") as handle:
        handle.setnchannels(clip.channels)
        handle.setsampwidth(2)
        handle.setframerate(clip.sample_rate_hz)
        handle.writeframes(clip.pcm_s16le)
    _write_manifest(
        directory,
        [{"id": "up1-10", "audio": "up1-10.wav", "transcription": "paro?"}],
    )
    manifest = load_voice_manifest(directory)
    assert manifest.samples["up1-10"].audio == directory / "up1-10.wav"
    report = _report(dataset_dir=directory)
    case = _case(report, "up1-10")
    assert case["recognized_text"] == "paro?"
    assert case["passed"] is True


def test_read_wav_rejects_invalid_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from f1_strategist.voice import evaluation

    path = tmp_path / "broken.wav"
    path.write_bytes(b"")

    class _Header:
        def __init__(self, channels: int, rate: int) -> None:
            self.channels = channels
            self.rate = rate

        def __enter__(self) -> _Header:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def getsampwidth(self) -> int:
            return 2

        def getnchannels(self) -> int:
            return self.channels

        def getframerate(self) -> int:
            return self.rate

        def getnframes(self) -> int:
            return 0

        def readframes(self, count: int) -> bytes:
            return b""

    monkeypatch.setattr(evaluation.wave, "open", lambda *args, **kwargs: _Header(0, 16000))
    with pytest.raises(ValueError, match="canales"):
        evaluation._read_wav(path)
    monkeypatch.setattr(evaluation.wave, "open", lambda *args, **kwargs: _Header(1, 0))
    with pytest.raises(ValueError, match="frecuencia"):
        evaluation._read_wav(path)


def test_manifest_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No existe el directorio"):
        load_voice_manifest(tmp_path / "missing")

    duplicate = tmp_path / "duplicate"
    _write_manifest(duplicate, [{"id": "up1-02"}, {"id": "up1-02"}])
    with pytest.raises(ValueError, match="duplicado"):
        load_voice_manifest(duplicate)

    unknown = tmp_path / "unknown"
    _write_manifest(unknown, [{"id": "up1-99"}])
    with pytest.raises(ValueError, match="desconocidos"):
        run_voice_evaluation(_DATASET, dataset_dir=unknown)


def test_cli_writes_json_report(tmp_path: Path) -> None:
    out_path = tmp_path / "report.json"
    assert main(["voice", "eval", "--fake", "--json", str(out_path)]) == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "synthetic"
    assert payload["counts"]["cases"] == 30


def test_cli_rejects_report_inside_dataset(tmp_path: Path) -> None:
    dataset_dir = tmp_path / "dataset"
    _write_manifest(dataset_dir, [{"id": "up1-02"}])
    assert (
        main(
            [
                "voice",
                "eval",
                "--dataset",
                str(dataset_dir),
                "--json",
                str(dataset_dir / "report.json"),
            ]
        )
        == 2
    )


def test_cli_rejects_missing_dataset(tmp_path: Path) -> None:
    assert main(["voice", "eval", "--dataset", str(tmp_path / "missing")]) == 2
