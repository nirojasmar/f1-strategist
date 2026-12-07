"""Motor de voz de extremo a extremo con dobles deterministas (V8)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from f1_strategist.agent.types import AgentMessage, MessageSource
from f1_strategist.capture import CapturedPacket
from f1_strategist.config import (
    AppConfig,
    CaptureConfig,
    PilotConfig,
    RecordingConfig,
    TelemetryConfig,
    VoiceConfig,
)
from f1_strategist.events.types import EventPriority, EventsSnapshot
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.history import LapHistorySnapshot
from f1_strategist.pilot.engine import PilotEngine, PilotInputs
from f1_strategist.pilot.router import normalize
from f1_strategist.pilot.types import AnswerKind, Intent, PilotAnswer
from f1_strategist.race_state import CarSnapshot, RaceSessionSnapshot, RaceStateSnapshot
from f1_strategist.session import CaptureSession, _SessionPilotControl
from f1_strategist.store import SessionStore
from f1_strategist.strategy.types import StrategySnapshot
from f1_strategist.voice.audio_in import FakeMic
from f1_strategist.voice.audio_out import AudioClip, AudioDeviceInfo, PlayResult
from f1_strategist.voice.engine import VoiceEngine
from f1_strategist.voice.ptt import PttEvent, PttEventKind, PushToTalk
from f1_strategist.voice.speech_manager import SpeechManager
from f1_strategist.voice.stt import FakeRecognizer
from f1_strategist.voice.tts import FakeSynthesizer
from f1_strategist.voice.types import SpeechOutcome, VoiceError, VoiceSnapshot, VoiceState


class _FakeOutput:
    def __init__(self) -> None:
        self.clips: list[AudioClip] = []

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        self.clips.append(clip)
        return PlayResult(played_s=clip.duration_s, interrupted=False)

    def stop(self) -> None:
        pass

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        return ()


class _BlockingOutput(_FakeOutput):
    """Se queda reproduciendo hasta que la cola lo interrumpe."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self._stop = threading.Event()
        self.interrupted = 0

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        self.clips.append(clip)
        self.started.set()
        while not self._stop.wait(0.005):
            if cancel is not None and cancel.is_set():
                break
        if self._stop.is_set() or (cancel is not None and cancel.is_set()):
            self.interrupted += 1
            return PlayResult(played_s=0.0, interrupted=True)
        return PlayResult(played_s=clip.duration_s, interrupted=False)

    def stop(self) -> None:
        self._stop.set()


class _FakePilot:
    def __init__(self, text: str = "El gap es de un segundo.") -> None:
        self.text = text
        self.asks: list[tuple[str, str]] = []

    def ask(self, text: str, *, now: float, source: str = "console") -> PilotAnswer:
        self.asks.append((text, source))
        return PilotAnswer(
            query_id=f"q{len(self.asks)}",
            intent=Intent.UNKNOWN,
            kind=AnswerKind.ANSWER,
            text=self.text,
            message_key="pilot.answer",
        )


def _answer(text: str = "Datos listos.") -> PilotAnswer:
    return PilotAnswer(
        query_id="q",
        intent=Intent.UNKNOWN,
        kind=AnswerKind.ANSWER,
        text=text,
        message_key="pilot.answer",
    )


def _race_state(names: tuple[str, ...] = ("Lewis Hamilton", "Max Verstappen")) -> RaceStateSnapshot:
    return RaceStateSnapshot(
        session=RaceSessionSnapshot(
            uid=1,
            session_type="race",
            track="monza",
            total_laps=10,
            started=True,
            ended=False,
        ),
        current_lap=3,
        player_car_index=0,
        cars=tuple(
            CarSnapshot(car_index=index, name=name, position=index + 1)
            for index, name in enumerate(names)
        ),
        freshness=(),
        events=(),
    )


@dataclass
class _Harness:
    cfg: VoiceConfig
    engine: VoiceEngine
    speech: SpeechManager
    pilot: _FakePilot
    output: _FakeOutput
    recognizer: FakeRecognizer

    def say(self) -> None:
        self.engine.handle_ptt(PttEvent(PttEventKind.START, now_s=0.0))
        self.engine.handle_ptt(PttEvent(PttEventKind.END, now_s=0.1))
        assert self.engine.wait_idle(2.0)

    def close(self) -> None:
        self.engine.close()


def _build(
    *,
    texts: tuple[str, ...] = (),
    confidence: float = 0.9,
    pilot_text: str = "El gap es de un segundo.",
    race_state: RaceStateSnapshot | None = None,
    enabled: bool = True,
    ack_tone: bool = False,
    recognizer_error: VoiceError | None = None,
    output: _FakeOutput | None = None,
) -> _Harness:
    cfg = VoiceConfig(enabled=enabled, ack_tone=ack_tone)
    fake_output = output if output is not None else _FakeOutput()
    speech = SpeechManager(cfg, FakeSynthesizer(seconds_per_char=0.001), fake_output)
    recognizer = FakeRecognizer(
        texts, confidence=confidence, language=cfg.language, error=recognizer_error
    )
    pilot = _FakePilot(pilot_text)
    engine = VoiceEngine(
        cfg,
        pilot,
        speech,
        recognizer,
        PushToTalk(cfg),
        mic=FakeMic(cfg),
        race_state=(lambda: race_state) if race_state is not None else None,
        output=fake_output,
    )
    engine.start()
    return _Harness(cfg, engine, speech, pilot, fake_output, recognizer)


@pytest.fixture
def created() -> Iterator[list[_Harness]]:
    harnesses: list[_Harness] = []
    yield harnesses
    for harness in harnesses:
        harness.close()


def test_disabled_engine_is_a_no_op(created: list[_Harness]) -> None:
    harness = _build(enabled=False)
    created.append(harness)

    harness.say()
    harness.engine.on_answer(_answer())

    assert harness.engine.voice_snapshot().state is VoiceState.DISABLED
    assert harness.pilot.asks == []
    assert harness.output.clips == []
    assert harness.recognizer.calls == []


def test_ptt_question_reaches_pilot_and_is_spoken(created: list[_Harness]) -> None:
    harness = _build(texts=("¿Cuál es el gap?",), race_state=_race_state())
    created.append(harness)

    harness.say()

    assert harness.pilot.asks == [("¿Cuál es el gap?", "voice")]
    snapshot = harness.engine.voice_snapshot()
    assert snapshot.last_spoken is not None
    assert "gap" in snapshot.last_spoken
    assert snapshot.last_utterance is not None
    assert snapshot.last_utterance.text == "¿Cuál es el gap?"
    assert snapshot.state is VoiceState.IDLE
    assert harness.recognizer.calls[0][1]  # recibe el vocabulario de pilotos


def test_low_confidence_asks_to_repeat_without_pilot(created: list[_Harness]) -> None:
    harness = _build(texts=("¿Cuál es el gap?",), confidence=0.2)
    created.append(harness)

    harness.say()

    assert harness.pilot.asks == []
    assert harness.engine.voice_snapshot().last_spoken == "Repite por favor"


def test_noise_asks_to_repeat_without_pilot(created: list[_Harness]) -> None:
    harness = _build(texts=("brrrrrr",), confidence=0.95)
    created.append(harness)

    harness.say()

    assert harness.pilot.asks == []
    assert harness.engine.voice_snapshot().last_spoken == "Repite por favor"


def test_audio_command_is_applied_before_router(created: list[_Harness]) -> None:
    harness = _build(texts=("más despacio", "volumen abajo"))
    created.append(harness)

    harness.say()
    assert harness.engine.voice_snapshot().rate == pytest.approx(0.9)
    assert harness.engine.voice_snapshot().volume == pytest.approx(1.0)

    harness.say()
    assert harness.engine.voice_snapshot().rate == pytest.approx(0.9)
    assert harness.engine.voice_snapshot().volume == pytest.approx(0.9)
    assert harness.pilot.asks == []


def test_doubtful_driver_requires_confirmation(created: list[_Harness]) -> None:
    harness = _build(
        texts=("¿Cuál es el gap de Hamilton?", "sí"),
        confidence=0.6,
        race_state=_race_state(),
    )
    created.append(harness)

    harness.say()
    assert harness.pilot.asks == []
    assert "amilton" in normalize(harness.engine.voice_snapshot().last_spoken or "")

    harness.say()
    assert [text for text, _ in harness.pilot.asks] == ["¿Cuál es el gap de Hamilton?"]


def test_doubtful_driver_denied_is_discarded(created: list[_Harness]) -> None:
    harness = _build(
        texts=("¿Cuál es el gap de Hamilton?", "no"),
        confidence=0.6,
        race_state=_race_state(),
    )
    created.append(harness)

    harness.say()
    harness.say()

    assert harness.pilot.asks == []


def test_ack_tone_plays_as_short_tone_not_speech(created: list[_Harness]) -> None:
    harness = _build(ack_tone=True)
    created.append(harness)

    harness.engine.on_answer(
        PilotAnswer(
            query_id="q",
            intent=Intent.UNKNOWN,
            kind=AnswerKind.ACK,
            text="",
            message_key="pilot.answer.ack",
        )
    )

    durations = [clip.duration_s for clip in harness.output.clips]
    assert durations == [pytest.approx(0.08)]
    assert harness.engine.voice_snapshot().last_spoken is None


def test_stt_failure_is_isolated_and_text_answers_still_speak(created: list[_Harness]) -> None:
    harness = _build(recognizer_error=VoiceError("boom"))
    created.append(harness)

    harness.say()

    snapshot = harness.engine.voice_snapshot()
    assert snapshot.state is VoiceState.ERROR
    assert snapshot.error is not None and "stt" in snapshot.error

    harness.engine.on_answer(_answer("Respuesta escrita"))
    assert harness.engine.wait_idle(2.0)
    assert harness.engine.voice_snapshot().last_spoken is not None
    assert "respuesta escrita" in (harness.engine.voice_snapshot().last_spoken or "").casefold()


def test_ptt_cuts_current_speech(created: list[_Harness]) -> None:
    output = _BlockingOutput()
    harness = _build(texts=(), output=output)
    created.append(harness)

    harness.engine.on_answer(_answer("Una respuesta bastante larga para cortar."))
    assert output.started.wait(2.0)

    harness.engine.handle_ptt(PttEvent(PttEventKind.START, now_s=1.0))
    harness.engine.handle_ptt(PttEvent(PttEventKind.END, now_s=1.1))
    assert harness.engine.wait_idle(2.0)

    assert output.interrupted >= 1


def test_critical_message_does_not_wait_for_stt(created: list[_Harness]) -> None:
    output = _BlockingOutput()
    harness = _build(texts=(), output=output)
    created.append(harness)
    harness.engine.handle_ptt(PttEvent(PttEventKind.START, now_s=0.0))

    harness.engine.on_agent_message(
        AgentMessage(
            message_id="m1",
            alert_id="a1",
            event_id="e1",
            priority=EventPriority.CRITICAL,
            language="es",
            text="¡Safety car!",
            source=MessageSource.TEMPLATE,
        )
    )

    assert output.started.wait(2.0)
    # El aviso suena sin esperar a que termine el reconocimiento del PTT.
    assert harness.engine.voice_snapshot().state is not VoiceState.ERROR

    output.stop()
    harness.engine.handle_ptt(PttEvent(PttEventKind.END, now_s=1.0))
    assert harness.engine.wait_idle(2.0)


def test_agent_message_priority_mapping(created: list[_Harness]) -> None:
    harness = _build()
    created.append(harness)

    harness.engine.on_agent_message(
        AgentMessage(
            message_id="m1",
            alert_id=None,
            event_id=None,
            priority=EventPriority.STRATEGIC,
            language="es",
            text="Entra a boxes esta vuelta.",
            source=MessageSource.TEMPLATE,
            lap=4,
        )
    )
    assert harness.engine.wait_idle(2.0)

    snapshot = harness.engine.voice_snapshot()
    assert snapshot.last_spoken is not None
    assert "boxes" in snapshot.last_spoken


def test_mute_cuts_speech_and_is_reflected(created: list[_Harness]) -> None:
    output = _BlockingOutput()
    harness = _build(output=output)
    created.append(harness)

    harness.engine.on_answer(_answer("Una respuesta bastante larga para cortar."))
    assert output.started.wait(2.0)

    harness.engine.set_voice(mute=True)
    assert harness.engine.wait_idle(2.0)

    snapshot = harness.engine.voice_snapshot()
    assert snapshot.muted is True
    assert output.interrupted >= 1


def test_repeat_last_resubmits_last_spoken(created: list[_Harness]) -> None:
    harness = _build()
    created.append(harness)

    assert harness.engine.repeat_last() is False
    harness.engine.on_answer(_answer("Primera respuesta."))
    assert harness.engine.wait_idle(2.0)

    assert harness.engine.repeat_last() is True
    assert harness.engine.wait_idle(2.0)
    assert harness.speech.snapshot().counters.get(SpeechOutcome.SPOKEN.value, 0) >= 2


def _real_pilot(cars: tuple[str, ...] = ("Oscar Piastri", "Max Verstappen")) -> PilotEngine:
    state = _race_state(cars)
    return PilotEngine(
        PilotConfig(),
        snapshots=lambda: PilotInputs(
            state=state,
            metrics=MetricsSnapshot(),
            strategy=StrategySnapshot(),
            history=LapHistorySnapshot(),
            events=EventsSnapshot(),
        ),
    )


def _real_pilot_inputs() -> PilotInputs:
    return PilotInputs(
        state=_race_state(),
        metrics=MetricsSnapshot(),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(),
        events=EventsSnapshot(),
    )


def _voice_with(
    pilot: object,
    texts: tuple[str, ...],
    *,
    ask_pilot: object = None,
    cfg: VoiceConfig | None = None,
) -> tuple[VoiceEngine, SpeechManager, _FakeOutput]:
    config = cfg or VoiceConfig(enabled=True)
    output = _FakeOutput()
    speech = SpeechManager(config, FakeSynthesizer(seconds_per_char=0.001), output)
    engine = VoiceEngine(
        config,
        pilot,  # type: ignore[arg-type]
        speech,
        FakeRecognizer(texts, language=config.language),
        PushToTalk(config),
        mic=FakeMic(config),
        output=output,
        ask_pilot=ask_pilot,  # type: ignore[arg-type]
    )
    engine.start()
    return engine, speech, output


def test_spoken_question_equals_written_answer() -> None:
    from f1_strategist.voice.speech_text import to_spoken

    pilot = _real_pilot()
    written = pilot.ask("¿Cuál es el gap?", now=1.0)
    engine, speech, _ = _voice_with(
        pilot,
        ("¿Cuál es el gap?",),
        ask_pilot=lambda text: pilot.ask(text, now=2.0, source="voice"),
    )
    try:
        engine.handle_ptt(PttEvent(PttEventKind.START, now_s=0.0))
        engine.handle_ptt(PttEvent(PttEventKind.END, now_s=0.1))
        assert engine.wait_idle(2.0)

        assert [item.query.source for item in pilot.snapshot().recent] == ["console", "voice"]
        assert speech.snapshot().last_spoken == to_spoken(written.text, language="es")
    finally:
        engine.close()


class _RepeatControl:
    def __init__(self, last: str) -> None:
        self.last = last
        self.repeats = 0
        self.muted: list[bool] = []

    def set_muted(self, muted: bool) -> None:
        self.muted.append(muted)

    def repeat_last(self) -> bool:
        self.repeats += 1
        return True

    def last_message(self) -> str | None:
        return self.last


def test_repeat_control_does_not_speak_the_answer_twice() -> None:
    control = _RepeatControl("Las ruedas están al 42 por ciento.")
    pilot = PilotEngine(PilotConfig(), snapshots=_real_pilot_inputs, control=control)
    engine, speech, _ = _voice_with(
        pilot,
        ("repite",),
        ask_pilot=lambda text: pilot.ask(text, now=2.0, source="voice"),
    )
    try:
        engine.handle_ptt(PttEvent(PttEventKind.START, now_s=0.0))
        engine.handle_ptt(PttEvent(PttEventKind.END, now_s=0.1))
        assert engine.wait_idle(2.0)

        assert control.repeats == 1
        assert "spoken" not in speech.snapshot().counters
    finally:
        engine.close()


def test_mute_control_keeps_answers_speaking() -> None:
    class _MuteControl(_RepeatControl):
        def __init__(self, speech: SpeechManager) -> None:
            super().__init__("")
            self.speech = speech

        def set_muted(self, muted: bool) -> None:
            super().set_muted(muted)
            self.speech.set_muted(muted)

    cfg = VoiceConfig(enabled=True)
    output = _FakeOutput()
    speech = SpeechManager(cfg, FakeSynthesizer(seconds_per_char=0.001), output)
    control = _MuteControl(speech)
    pilot = PilotEngine(PilotConfig(), snapshots=_real_pilot_inputs, control=control)
    engine = VoiceEngine(
        cfg,
        pilot,
        speech,
        FakeRecognizer(("Déjame manejar",), language=cfg.language),
        PushToTalk(cfg),
        mic=FakeMic(cfg),
        output=output,
        ask_pilot=lambda text: pilot.ask(text, now=2.0, source="voice"),
    )
    engine.start()
    try:
        engine.handle_ptt(PttEvent(PttEventKind.START, now_s=0.0))
        engine.handle_ptt(PttEvent(PttEventKind.END, now_s=0.1))
        assert engine.wait_idle(2.0)

        assert control.muted == [True]
        snapshot = speech.snapshot()
        assert snapshot.muted is True
        assert snapshot.last_spoken is not None
    finally:
        engine.close()


def test_session_control_falls_back_to_last_spoken() -> None:
    from types import SimpleNamespace

    stub = SimpleNamespace(
        _event_engine=SimpleNamespace(set_muted=lambda muted: None),
        agent_snapshot=lambda: SimpleNamespace(messages=()),
        _voice=SimpleNamespace(
            voice_snapshot=lambda: VoiceSnapshot(last_spoken="las ruedas al 42")
        ),
        set_voice=lambda **kwargs: None,
    )
    control = _SessionPilotControl(stub)  # type: ignore[arg-type]

    assert control.last_message() == "las ruedas al 42"


@pytest.mark.parametrize(
    ("said", "expected"),
    [("Pastri", "Piastri"), ("Ver estapen", "verstap")],
)
def test_doubtful_driver_typos_require_confirmation(
    created: list[_Harness], said: str, expected: str
) -> None:
    harness = _build(
        texts=(f"ritmo de {said}",),
        confidence=0.7,
        race_state=_race_state(("Oscar Piastri", "Max Verstappen")),
    )
    created.append(harness)

    harness.say()

    assert harness.pilot.asks == []
    assert expected in (harness.engine.voice_snapshot().last_spoken or "")


def test_agent_message_from_old_lap_is_discarded(created: list[_Harness]) -> None:
    harness = _build(race_state=_race_state())
    created.append(harness)

    harness.engine.on_agent_message(
        AgentMessage(
            message_id="m-1",
            alert_id=None,
            event_id=None,
            priority=EventPriority.CRITICAL,
            language="es",
            text="Aviso viejo",
            source=MessageSource.TEMPLATE,
            lap=2,
        )
    )

    snapshot = harness.engine.voice_snapshot()
    assert snapshot.counters.get("discarded_stale") == 1
    assert snapshot.last_spoken is None
    assert harness.output.clips == []


def _capture_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    enabled: bool,
) -> tuple[CaptureSession, Path]:
    from tests.test_recorder import _cars, _payload, build_race_timed

    packets = list(build_race_timed(_cars(), total_laps=2, samples_per_lap=1))
    parsed = iter(packet for packet, _ in packets)
    monkeypatch.setattr("f1_strategist.session.parse_packet", lambda _: next(parsed))

    output = _FakeOutput()
    monkeypatch.setattr("f1_strategist.session.SystemAudioOutput", lambda device: output)
    monkeypatch.setattr("f1_strategist.session.MicCapture", lambda cfg: FakeMic(cfg))
    monkeypatch.setattr(
        "f1_strategist.session.FakeRecognizer",
        lambda language: FakeRecognizer(("¿Cuál es el gap?",), language=language),
    )

    database = tmp_path / f"voice-{enabled}.db"
    session = CaptureSession(
        AppConfig(
            telemetry=TelemetryConfig(listen_port=0),
            capture=CaptureConfig(enabled=False),
            recording=RecordingConfig(
                enabled=True,
                database=database,
                batch_size=1,
                flush_interval_s=0.01,
            ),
            voice=VoiceConfig(enabled=enabled, tts_engine="fake", stt_engine="fake"),
        )
    )
    session._stop_consumer.set()
    for packet, observed_at in packets:
        session._queue.put(
            CapturedPacket(
                recv_time_ns=0,
                source_ip="127.0.0.1",
                source_port=4000,
                payload=_payload(packet),
                recv_monotonic=observed_at,
            )
        )
    return session, database


def test_capture_session_records_voice_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, database = _capture_session(monkeypatch, tmp_path, enabled=True)
    session._start_recorder()
    assert session._voice is not None
    session._voice.start()
    try:
        session._consume()
        session._voice.handle_ptt(PttEvent(PttEventKind.START, now_s=99.0))
        session._voice.handle_ptt(PttEvent(PttEventKind.END, now_s=99.1))
        assert session._voice.wait_idle(2.0)
    finally:
        session.stop()

    with SessionStore.open(database, readonly=True) as store:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].voice_fingerprint is not None
        session_id = sessions[0].id
        assert session_id is not None
        utterances = list(store.iter_voice_utterances(session_id))
        assert len(utterances) == 1
        assert utterances[0].action == "asked"
        queries = list(store.iter_pilot_queries(session_id))
        assert len(queries) == 1
        assert json.loads(queries[0].exchange_json or "{}")["source"] == "voice"
        assert utterances[0].query_id == queries[0].query_id
        assert list(store.iter_speech_events(session_id))


def test_capture_session_disabled_voice_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, database = _capture_session(monkeypatch, tmp_path, enabled=False)
    session._start_recorder()
    try:
        session._consume()
        assert session.voice_snapshot().state is VoiceState.DISABLED
    finally:
        session.stop()

    with SessionStore.open(database, readonly=True) as store:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        session_id = sessions[0].id
        assert session_id is not None
        assert list(store.iter_voice_utterances(session_id)) == []
        assert list(store.iter_speech_events(session_id)) == []
