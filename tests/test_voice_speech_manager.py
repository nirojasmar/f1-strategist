"""Pruebas de la cola de habla y la interrupción (Fase 8, V5)."""

from __future__ import annotations

import itertools
import threading
import time

import pytest

from f1_strategist.config import VoiceConfig
from f1_strategist.voice.audio_out import AudioDeviceInfo, NullOutput, PlayResult
from f1_strategist.voice.speech_manager import (
    DroppedSpeech,
    SpeechDecision,
    SpeechManager,
    SpeechPolicy,
    SpokenRecord,
    decide_speech,
)
from f1_strategist.voice.tts import AudioClip, FakeSynthesizer
from f1_strategist.voice.types import (
    SpeechEvent,
    SpeechOutcome,
    SpeechPriority,
    SpeechRequest,
)

_IDS = itertools.count(1)
_RATE = 16_000


def _req(
    text: str = "hola",
    priority: SpeechPriority = SpeechPriority.ANSWER,
    *,
    lap: int = 1,
    created_at: float = 0.0,
    source_id: str | None = None,
) -> SpeechRequest:
    return SpeechRequest(
        speech_id=f"s{next(_IDS)}",
        text=text,
        spoken_text=text,
        priority=priority,
        lap=lap,
        created_at=created_at,
        source_id=source_id,
    )


def _policy(**overrides: object) -> SpeechPolicy:
    values: dict[str, object] = {"speak_informational": True}
    values.update(overrides)
    return SpeechPolicy(**values)  # type: ignore[arg-type]


def _decision(
    pending: tuple[SpeechRequest, ...] = (),
    request: SpeechRequest | None = None,
    **kwargs: object,
) -> SpeechDecision:
    values: dict[str, object] = {
        "now_s": 0.0,
        "current_lap": 1,
        "policy": _policy(),
    }
    values.update(kwargs)
    return decide_speech(
        pending,
        request if request is not None else _req(),
        **values,  # type: ignore[arg-type]
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _clip(text: str = "hola") -> AudioClip:
    frames = max(1, int(_RATE * 0.001))
    return AudioClip(
        pcm_s16le=b"\x00\x00" * frames,
        sample_rate_hz=_RATE,
        channels=1,
        duration_s=frames / _RATE,
        first_audio_s=0.0,
    )


class _GatedOutput:
    """Bloquea la reproducción hasta que la prueba la libera o la cancelan."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._plays: list[AudioClip] = []
        self._release = threading.Event()
        self._stop = threading.Event()

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        with self._cond:
            self._plays.append(clip)
            self._cond.notify_all()
        while not self._release.is_set():
            if cancel is not None and cancel.is_set():
                return PlayResult(played_s=0.0, interrupted=True)
            if self._stop.wait(0.001):
                self._stop.clear()
                return PlayResult(played_s=0.0, interrupted=True)
        return PlayResult(played_s=clip.duration_s, interrupted=False)

    def stop(self) -> None:
        self._stop.set()

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        return ()

    def wait_plays(self, count: int, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: len(self._plays) >= count, timeout)

    def release(self) -> None:
        self._release.set()

    @property
    def plays(self) -> list[AudioClip]:
        with self._cond:
            return list(self._plays)


class _RecordingOutput:
    def __init__(self) -> None:
        self.clips: list[AudioClip] = []
        self.volumes: list[float] = []

    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        self.clips.append(clip)
        self.volumes.append(volume)
        return PlayResult(played_s=clip.duration_s, interrupted=False)

    def stop(self) -> None:
        pass

    def list_output_devices(self) -> tuple[AudioDeviceInfo, ...]:
        return ()


class _FailingOutput(_RecordingOutput):
    def play(
        self,
        clip: AudioClip,
        *,
        volume: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> PlayResult:
        raise OSError("dispositivo desconectado")


class _FailingSynth(FakeSynthesizer):
    def __init__(self) -> None:
        super().__init__(seconds_per_char=0.001, min_chunk_s=0.001)
        self.rates: list[float] = []

    def synthesize(
        self,
        text: str,
        *,
        rate: float = 1.0,
        cancel: threading.Event | None = None,
    ) -> AudioClip:
        self.rates.append(rate)
        if text == "boom":
            raise RuntimeError("motor roto")
        return super().synthesize(text, rate=rate, cancel=cancel)


def _manager(
    *,
    synth: FakeSynthesizer | None = None,
    output: object | None = None,
    events: list[SpeechEvent] | None = None,
    cfg: VoiceConfig | None = None,
    **kwargs: object,
) -> tuple[SpeechManager, _Clock]:
    clock = _Clock()
    manager = SpeechManager(
        cfg or VoiceConfig(),
        synth or FakeSynthesizer(seconds_per_char=0.001, min_chunk_s=0.001),
        output or NullOutput(clock=clock, wait=clock.advance),  # type: ignore[arg-type]
        clock=clock,
        on_event=(events if events is not None else []).append,
        **kwargs,  # type: ignore[arg-type]
    )
    return manager, clock


# -- política pura ------------------------------------------------------


def test_critical_interrupts_and_goes_first() -> None:
    pending = _req("respuesta", SpeechPriority.ANSWER)
    decision = _decision((pending,), _req("crítica", SpeechPriority.CRITICAL))

    assert decision.interrupt is True
    assert decision.pending[0].priority is SpeechPriority.CRITICAL
    assert decision.pending[1] is pending
    assert decision.dropped == ()


def test_answer_overtakes_a_pending_strategic_message() -> None:
    strategic = _req("estratégica", SpeechPriority.STRATEGIC, source_id="evt")
    answer = _req("respuesta", SpeechPriority.ANSWER)

    decision = _decision((strategic,), answer)

    assert [request.priority for request in decision.pending] == [
        SpeechPriority.ANSWER,
        SpeechPriority.STRATEGIC,
    ]


def test_expired_followup_is_discarded() -> None:
    request = _req("seguimiento", SpeechPriority.FOLLOWUP, created_at=0.0)

    decision = _decision(request=request, now_s=12.5, policy=_policy(followup_timeout_s=12.0))

    assert decision.pending == ()
    assert decision.dropped[0].outcome is SpeechOutcome.DISCARDED_STALE
    assert decision.dropped[0].reason == "max_age_s"


def test_followup_inside_the_window_is_spoken() -> None:
    request = _req("seguimiento", SpeechPriority.FOLLOWUP, created_at=0.0)

    decision = _decision(request=request, now_s=11.5, policy=_policy(followup_timeout_s=12.0))

    assert decision.pending == (request,)


def test_lap_change_discards_and_keeps_the_pending_queue() -> None:
    pending = _req("pendiente", SpeechPriority.ANSWER)
    request = _req("vieja", SpeechPriority.ANSWER, lap=1)

    decision = _decision((pending,), request, current_lap=2)

    assert decision.pending == (pending,)
    assert decision.dropped[0].outcome is SpeechOutcome.DISCARDED_STALE
    assert decision.dropped[0].reason == "lap_changed"


def test_recent_exact_repetition_is_omitted() -> None:
    request = _req("mismo texto", SpeechPriority.STRATEGIC)
    recent = (SpokenRecord("mismo texto", spoken_at_s=3.0),)

    decision = _decision(request=request, now_s=5.0, recent=recent)

    assert decision.pending == ()
    assert decision.dropped[0].outcome is SpeechOutcome.DISCARDED_DUPLICATE
    assert decision.dropped[0].reason == "duplicate"


def test_old_repetition_is_spoken_again() -> None:
    request = _req("mismo texto", SpeechPriority.STRATEGIC)
    recent = (SpokenRecord("mismo texto", spoken_at_s=0.0),)

    decision = _decision(request=request, now_s=6.0, recent=recent)

    assert decision.pending == (request,)


def test_informational_message_needs_an_empty_queue() -> None:
    pending = _req("pendiente", SpeechPriority.ANSWER)
    request = _req("informativa", SpeechPriority.INFORMATIONAL)

    busy = _decision((pending,), request)
    idle = _decision((), request)

    assert busy.pending == (pending,)
    assert busy.dropped[0].outcome is SpeechOutcome.DISCARDED_STALE
    assert busy.dropped[0].reason == "queue_busy"
    assert idle.pending == (request,)


def test_disabled_priority_is_not_spoken() -> None:
    request = _req("informativa", SpeechPriority.INFORMATIONAL)

    decision = _decision(request=request, policy=_policy(speak_informational=False))

    assert decision.pending == ()
    assert decision.dropped[0].outcome is SpeechOutcome.MUTED
    assert decision.dropped[0].reason == "priority_disabled"


def test_muted_keeps_critical_and_answers_but_silences_the_rest() -> None:
    critical = _req("crítica", SpeechPriority.CRITICAL)
    answer = _req("respuesta", SpeechPriority.ANSWER)
    followup = _req("seguimiento", SpeechPriority.FOLLOWUP)

    kept_critical = _decision(request=critical, muted=True)
    kept_answer = _decision(request=answer, muted=True)
    silenced = _decision(request=followup, muted=True)

    assert kept_critical.pending == (critical,)
    assert kept_answer.pending == (answer,)
    assert silenced.pending == ()
    assert silenced.dropped[0].outcome is SpeechOutcome.MUTED


def test_mute_can_silence_critical_if_configured() -> None:
    request = _req("crítica", SpeechPriority.CRITICAL)

    decision = _decision(
        request=request,
        muted=True,
        policy=_policy(mute_keeps_critical=False),
    )

    assert decision.pending == ()
    assert decision.dropped[0].outcome is SpeechOutcome.MUTED


def test_strategic_message_replaces_the_same_event() -> None:
    old = _req("vieja", SpeechPriority.STRATEGIC, source_id="evt")
    other = _req("otra", SpeechPriority.STRATEGIC, source_id="otra")
    new = _req("nueva", SpeechPriority.STRATEGIC, source_id="evt")

    decision = _decision((old, other), new)

    assert decision.pending == (other, new)
    assert decision.dropped == (DroppedSpeech(old, SpeechOutcome.DISCARDED_STALE, "superseded"),)


def test_queue_limit_evicts_the_least_priority_oldest_message() -> None:
    answer = _req("respuesta", SpeechPriority.ANSWER, created_at=0.0)
    strategic = _req("estratégica", SpeechPriority.STRATEGIC, created_at=1.0)
    critical = _req("crítica", SpeechPriority.CRITICAL, created_at=2.0)

    decision = _decision(
        (answer, strategic),
        critical,
        policy=_policy(max_queue=2),
    )

    assert decision.pending == (critical, answer)
    assert decision.dropped[0].request is strategic
    assert decision.dropped[0].reason == "queue_full"


def test_queue_limit_prefers_the_oldest_among_equal_priorities() -> None:
    old = _req("vieja", SpeechPriority.ANSWER, created_at=0.0)
    recent = _req("reciente", SpeechPriority.ANSWER, created_at=5.0)
    newest = _req("nueva", SpeechPriority.ANSWER, created_at=6.0)

    decision = _decision(
        (old, recent),
        newest,
        policy=_policy(max_queue=2),
    )

    assert decision.pending == (recent, newest)
    assert decision.dropped[0].request is old


def test_dropped_request_does_not_clear_the_pending_queue() -> None:
    pending = _req("pendiente", SpeechPriority.ANSWER)
    stale = _req("caducada", SpeechPriority.ANSWER, created_at=0.0)

    decision = _decision((pending,), stale, now_s=20.0)

    assert decision.pending == (pending,)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_queue": 0}, "max_queue"),
        ({"max_age_s": 0.0}, "max_age_s"),
        ({"followup_timeout_s": -1.0}, "followup_timeout_s"),
    ],
)
def test_policy_rejects_invalid_limits(kwargs: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        SpeechPolicy(**kwargs)  # type: ignore[arg-type]


# -- gestor con hilo ----------------------------------------------------


def test_submit_speaks_and_emits_one_event() -> None:
    events: list[SpeechEvent] = []
    manager, _ = _manager(events=events)
    try:
        manager.submit(_req("hola"), current_lap=1, now_s=0.0)

        assert manager.wait_idle(2.0)
        assert len(events) == 1
        assert events[0].outcome is SpeechOutcome.SPOKEN
        assert events[0].first_audio_s is not None
        assert events[0].total_s is not None
        snapshot = manager.snapshot()
        assert snapshot.queue_len == 0
        assert snapshot.last_spoken == "hola"
        assert snapshot.counters["spoken"] == 1
    finally:
        manager.close()


def test_stale_request_is_never_spoken() -> None:
    output = _RecordingOutput()
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=output, events=events)
    try:
        manager.submit(_req("caducada"), current_lap=1, now_s=11.0)

        assert output.clips == []
        assert events[0].outcome is SpeechOutcome.DISCARDED_STALE
        assert manager.snapshot().counters["discarded_stale"] == 1
    finally:
        manager.close()


def test_critical_interrupts_an_answer_in_less_than_interrupt_ms() -> None:
    output = _GatedOutput()
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=output, events=events)
    try:
        manager.submit(_req("respuesta", SpeechPriority.ANSWER), current_lap=1, now_s=0.0)
        assert output.wait_plays(1)

        started = time.monotonic()
        manager.submit(_req("crítica", SpeechPriority.CRITICAL), current_lap=1, now_s=0.0)
        assert output.wait_plays(2)
        elapsed = time.monotonic() - started
        assert elapsed < VoiceConfig().interrupt_ms / 1000.0

        output.release()
        assert manager.wait_idle(2.0)
        assert [event.outcome for event in events] == [
            SpeechOutcome.INTERRUPTED,
            SpeechOutcome.SPOKEN,
        ]
    finally:
        manager.close()


def test_stop_current_cuts_playback() -> None:
    output = _GatedOutput()
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=output, events=events)
    try:
        manager.submit(_req("respuesta"), current_lap=1, now_s=0.0)
        assert output.wait_plays(1)

        started = time.monotonic()
        manager.stop_current()
        elapsed = time.monotonic() - started
        assert elapsed < VoiceConfig().interrupt_ms / 1000.0

        assert manager.wait_idle(2.0)
        assert events[0].outcome is SpeechOutcome.INTERRUPTED
        assert manager.snapshot().counters["interrupted"] == 1
    finally:
        manager.close()


def test_repeat_last_speaks_the_last_message_again() -> None:
    events: list[SpeechEvent] = []
    manager, _ = _manager(events=events)
    try:
        assert manager.repeat_last() is False
        manager.submit(_req("repite esto"), current_lap=1, now_s=0.0)
        assert manager.wait_idle(2.0)

        assert manager.repeat_last() is True
        assert manager.wait_idle(2.0)
        assert [event.outcome for event in events] == [
            SpeechOutcome.SPOKEN,
            SpeechOutcome.SPOKEN,
        ]
        assert manager.snapshot().last_spoken == "repite esto"
    finally:
        manager.close()


def test_mute_is_hot_and_respects_critical() -> None:
    events: list[SpeechEvent] = []
    manager, _ = _manager(events=events)
    try:
        manager.set_muted(True)
        manager.submit(_req("seguimiento", SpeechPriority.FOLLOWUP), current_lap=1, now_s=0.0)

        assert events[0].outcome is SpeechOutcome.MUTED
        assert manager.snapshot().muted is True
        assert manager.snapshot().counters["muted"] == 1

        manager.submit(_req("crítica", SpeechPriority.CRITICAL), current_lap=1, now_s=0.0)
        assert manager.wait_idle(2.0)
        assert events[1].outcome is SpeechOutcome.SPOKEN
    finally:
        manager.close()


def test_synthesizer_failure_is_isolated_and_the_queue_continues() -> None:
    synth = _FailingSynth()
    events: list[SpeechEvent] = []
    manager, _ = _manager(synth=synth, events=events)
    try:
        manager.submit(_req("boom"), current_lap=1, now_s=0.0)
        manager.submit(_req("siguiente"), current_lap=1, now_s=0.0)

        assert manager.wait_idle(2.0)
        assert [event.outcome for event in events] == [
            SpeechOutcome.FAILED,
            SpeechOutcome.SPOKEN,
        ]
        assert events[0].error is not None and "RuntimeError" in events[0].error
        assert manager.snapshot().error is not None
        assert manager.snapshot().counters["failed"] == 1
    finally:
        manager.close()


def test_output_failure_is_isolated() -> None:
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=_FailingOutput(), events=events)
    try:
        manager.submit(_req("falla"), current_lap=1, now_s=0.0)

        assert manager.wait_idle(2.0)
        assert events[0].outcome is SpeechOutcome.FAILED
        assert events[0].error is not None and "OSError" in events[0].error
        assert manager.snapshot().state.value == "idle"
    finally:
        manager.close()


def test_volume_and_rate_apply_to_the_next_message() -> None:
    output = _RecordingOutput()
    synth = _FailingSynth()
    manager, _ = _manager(synth=synth, output=output)
    try:
        manager.set_volume(0.3)
        manager.set_rate(1.5)
        manager.submit(_req("hola"), current_lap=1, now_s=0.0)

        assert manager.wait_idle(2.0)
        assert output.volumes == [0.3]
        assert synth.rates == [1.5]
        snapshot = manager.snapshot()
        assert snapshot.volume == 0.3
        assert snapshot.rate == 1.5
    finally:
        manager.close()


@pytest.mark.parametrize("volume", [-0.1, 1.1, float("nan")])
def test_set_volume_rejects_out_of_range(volume: float) -> None:
    manager, _ = _manager()
    try:
        with pytest.raises(ValueError, match="volume"):
            manager.set_volume(volume)
    finally:
        manager.close()


@pytest.mark.parametrize("rate", [0.4, 2.1, float("inf")])
def test_set_rate_rejects_out_of_range(rate: float) -> None:
    manager, _ = _manager()
    try:
        with pytest.raises(ValueError, match="rate"):
            manager.set_rate(rate)
    finally:
        manager.close()


def test_queue_limit_is_enforced_by_the_manager() -> None:
    output = _GatedOutput()
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=output, events=events, max_queue=1)
    try:
        manager.submit(_req("primera"), current_lap=1, now_s=0.0)
        assert output.wait_plays(1)
        manager.submit(
            _req("vieja", SpeechPriority.STRATEGIC, source_id="a"), current_lap=1, now_s=0.0
        )
        manager.submit(
            _req("nueva", SpeechPriority.STRATEGIC, source_id="b"), current_lap=1, now_s=0.0
        )

        stale = [event for event in events if event.outcome is SpeechOutcome.DISCARDED_STALE]
        assert [event.error for event in stale] == ["queue_full"]

        output.release()
        assert manager.wait_idle(2.0)
    finally:
        manager.close()


def test_close_stops_the_worker_and_reports_disabled() -> None:
    output = _GatedOutput()
    events: list[SpeechEvent] = []
    manager, _ = _manager(output=output, events=events)
    manager.submit(_req("larga"), current_lap=1, now_s=0.0)
    assert output.wait_plays(1)

    manager.close()

    assert manager.snapshot().state.value == "disabled"
    assert events[0].outcome is SpeechOutcome.INTERRUPTED
    manager.close()
