from __future__ import annotations

import json
from pathlib import Path

import pytest

from f1_strategist.agent.bench import report_json
from f1_strategist.cli import main
from f1_strategist.config import VoiceConfig
from f1_strategist.voice import bench
from f1_strategist.voice.audio_out import PlayResult
from f1_strategist.voice.types import VoiceError


class _StepClock:
    """Reloj determinista que avanza un paso fijo en cada lectura."""

    def __init__(self, step: float = 0.01) -> None:
        self._step = step
        self._value = 0.0

    def __call__(self) -> float:
        self._value += self._step
        return self._value


def test_check_fake_reports_environment_engines_and_phrases() -> None:
    report = bench.run_check(VoiceConfig(), fake=True)

    assert report["ok"] is True
    assert report["fake"] is True
    environment = report["environment"]
    assert isinstance(environment, dict)
    assert {"system", "release", "machine", "python", "cpu_count"} <= set(environment)
    engines = report["engines"]
    assert isinstance(engines, dict)
    assert engines["tts"]["available"] is True
    assert engines["tts"]["voices"] == ["fake"]
    assert engines["stt"]["available"] is True
    devices = report["devices"]
    assert isinstance(devices, dict)
    assert devices["input"]["count"] == 0
    assert devices["output"]["count"] == 0
    phrase = report["phrase"]
    assert isinstance(phrase, dict)
    assert phrase["audio_duration_s"] > 0
    assert phrase["first_audio_s"] is not None
    assert phrase["played_s"] > 0
    assert phrase["error"] is None
    echo = report["echo"]
    assert isinstance(echo, dict)
    assert echo["text"] == bench.ECHO_PHRASE
    assert echo["recorded_s"] > 0
    assert echo["error"] is None


def test_check_degrades_without_hardware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(_engine: str | None, **_kwargs: object) -> None:
        raise VoiceError("sin motor")

    def unavailable_factory(*_args: object, **_kwargs: object) -> None:
        raise VoiceError("sin dispositivo")

    monkeypatch.setattr(bench, "create_synthesizer", unavailable)
    monkeypatch.setattr(bench, "SystemAudioOutput", unavailable_factory)
    monkeypatch.setattr(bench, "list_input_devices", unavailable_factory)
    monkeypatch.setattr(bench, "MicCapture", unavailable_factory)

    report = bench.run_check(VoiceConfig())

    assert report["ok"] is False
    engines = report["engines"]
    assert isinstance(engines, dict)
    assert engines["tts"]["available"] is False
    devices = report["devices"]
    assert isinstance(devices, dict)
    assert devices["input"]["error"] == "sin dispositivo"
    assert devices["output"]["error"] == "sin dispositivo"
    phrase = report["phrase"]
    assert isinstance(phrase, dict)
    assert phrase["error"] is not None
    echo = report["echo"]
    assert isinstance(echo, dict)
    assert echo["error"] == "sin dispositivo"


def test_benchmark_percentiles_and_stable_json() -> None:
    report = bench.run_benchmark(
        VoiceConfig(),
        runs=5,
        note="ci",
        fake=True,
        clock=_StepClock(),
        cpu_clock=_StepClock(0.02),
    )

    assert report["runs"] == 5
    assert report["note"] == "ci"
    assert report["fake"] is True
    metrics = report["metrics"]
    assert isinstance(metrics, dict)
    for name in ("first_audio_s", "synthesis_ratio", "stt_ratio", "cpu_pct"):
        assert set(metrics[name]) == {"p50", "p95"}
        assert metrics[name]["p50"] is not None
    engines = report["engines"]
    assert isinstance(engines, dict)
    assert set(engines) == {"tts", "stt"}
    assert isinstance(report["environment"], dict)
    output = report_json(report)
    assert json.loads(output) == report
    assert output == report_json(report)


def test_benchmark_rejects_zero_runs() -> None:
    with pytest.raises(ValueError):
        bench.run_benchmark(VoiceConfig(), runs=0, fake=True)


def test_cli_voice_check_prints_report(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["voice", "check", "--fake"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["fake"] is True


def test_cli_voice_bench_writes_only_requested_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "bench.json"

    code = main(
        [
            "voice",
            "bench",
            "--fake",
            "--runs",
            "3",
            "--note",
            "con el juego",
            "--json",
            str(target),
        ]
    )

    assert code == 0
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["runs"] == 3
    assert report["note"] == "con el juego"
    assert report["fake"] is True
    assert list(tmp_path.iterdir()) == [target]
    assert json.loads(capsys.readouterr().out) == report


class _BrokenOutput:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def play(
        self,
        clip: object,
        *,
        volume: float = 1.0,
        cancel: object = None,
    ) -> PlayResult:
        return PlayResult(played_s=0.0, interrupted=False, error="sin altavoz")

    def list_output_devices(self) -> tuple[object, ...]:
        return ()

    def stop(self) -> None:
        pass


def test_check_reports_playback_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench, "NullOutput", _BrokenOutput)

    report = bench.run_check(VoiceConfig(), fake=True)

    assert report["ok"] is False
    phrase = report["phrase"]
    assert isinstance(phrase, dict)
    assert phrase["error"] == "sin altavoz"


def test_benchmark_honours_fake_stt_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bench, "create_synthesizer", lambda *args, **kwargs: bench.FakeSynthesizer()
    )

    report = bench.run_benchmark(VoiceConfig(stt_engine="fake"), runs=1, clock=_StepClock())

    engines = report["engines"]
    assert isinstance(engines, dict)
    assert engines["stt"]["engine"] == "fake"


def test_cli_voice_creates_parent_directory_for_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "reports" / "bench.json"

    assert main(["voice", "bench", "--fake", "--json", str(target)]) == 0

    capsys.readouterr()
    assert target.is_file()


def test_cli_voice_reports_voice_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unavailable(*args: object, **kwargs: object) -> None:
        raise VoiceError("sin motores")

    monkeypatch.setattr("f1_strategist.cli.run_voice_check", unavailable)

    assert main(["voice", "check", "--fake"]) == 2
    assert "sin motores" in capsys.readouterr().err
