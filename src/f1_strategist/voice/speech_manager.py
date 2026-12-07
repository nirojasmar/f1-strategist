"""Cola de habla, prioridades e interrupción (Fase 8, V5).

La política es una función pura: ``decide_speech`` recibe la cola, el instante
``now_s`` y la vuelta actual, y devuelve la cola resultante más los descartes.
Un único hilo daemon ejecuta síntesis y reproducción en serie; el resto del
programa solo llama a ``submit``, ``stop_current`` o los ajustes en caliente.

Los fallos del sintetizador o de la salida se registran como ``FAILED`` y el
hilo continúa con el siguiente mensaje: la voz nunca detiene la aplicación.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from f1_strategist.config import VoiceConfig
from f1_strategist.voice.audio_out import AudioOutput
from f1_strategist.voice.tts import SpeechCancelled, SpeechSynthesizer
from f1_strategist.voice.types import (
    SpeechEvent,
    SpeechOutcome,
    SpeechPriority,
    SpeechRequest,
    VoiceError,
    VoiceSnapshot,
    VoiceState,
)

_PRIORITY_RANK = {
    SpeechPriority.CRITICAL: 0,
    SpeechPriority.ANSWER: 1,
    SpeechPriority.FOLLOWUP: 2,
    SpeechPriority.STRATEGIC: 3,
    SpeechPriority.INFORMATIONAL: 4,
}


def _check_positive(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} debe ser un número")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} debe ser un número finito mayor que cero")


@dataclass(frozen=True, slots=True)
class SpeechPolicy:
    """Umbrales y conmutadores de la cola; inmutable y sin reloj."""

    max_queue: int = 8
    max_age_s: float = 10.0
    followup_timeout_s: float = 12.0
    duplicate_window_s: float = 5.0
    mute_keeps_critical: bool = True
    mute_keeps_answers: bool = True
    speak_critical: bool = True
    speak_answers: bool = True
    speak_followups: bool = True
    speak_strategic: bool = True
    speak_informational: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.max_queue, bool) or self.max_queue < 1:
            raise ValueError("max_queue debe ser un entero mayor que cero")
        _check_positive("max_age_s", self.max_age_s)
        _check_positive("followup_timeout_s", self.followup_timeout_s)
        _check_positive("duplicate_window_s", self.duplicate_window_s)


@dataclass(frozen=True, slots=True)
class SpokenRecord:
    """Mensaje hablado hace poco; sirve para omitir repeticiones exactas."""

    spoken_text: str
    spoken_at_s: float


@dataclass(frozen=True, slots=True)
class DroppedSpeech:
    """Solicitud que no se hablará y el motivo técnico del descarte."""

    request: SpeechRequest
    outcome: SpeechOutcome
    reason: str


@dataclass(frozen=True, slots=True)
class SpeechDecision:
    """Resultado puro de aplicar una solicitud a la cola pendiente."""

    pending: tuple[SpeechRequest, ...] = ()
    dropped: tuple[DroppedSpeech, ...] = ()
    interrupt: bool = False


def _rank(request: SpeechRequest) -> int:
    return _PRIORITY_RANK[request.priority]


def _reject(
    pending: Sequence[SpeechRequest],
    dropped: Sequence[DroppedSpeech],
    request: SpeechRequest,
    outcome: SpeechOutcome,
    reason: str,
) -> SpeechDecision:
    return SpeechDecision(
        pending=tuple(pending),
        dropped=(*dropped, DroppedSpeech(request, outcome, reason)),
    )


def _insert(pending: list[SpeechRequest], request: SpeechRequest) -> None:
    """Inserta manteniendo prioridad y, dentro de ella, orden de llegada."""
    index = len(pending)
    for position, current in enumerate(pending):
        if _rank(request) < _rank(current):
            index = position
            break
    pending.insert(index, request)


def _limit(pending: list[SpeechRequest], max_queue: int) -> list[DroppedSpeech]:
    """Descarta los menos prioritarios y, entre ellos, los más viejos."""
    dropped: list[DroppedSpeech] = []
    while len(pending) > max_queue:
        victim_index = max(
            range(len(pending)),
            key=lambda index: (_rank(pending[index]), -pending[index].created_at),
        )
        victim = pending.pop(victim_index)
        dropped.append(DroppedSpeech(victim, SpeechOutcome.DISCARDED_STALE, "queue_full"))
    return dropped


def _mute_keeps(request: SpeechRequest, policy: SpeechPolicy) -> bool:
    return {
        SpeechPriority.CRITICAL: policy.mute_keeps_critical,
        SpeechPriority.ANSWER: policy.mute_keeps_answers,
    }.get(request.priority, False)


def _expiry_reason(
    request: SpeechRequest,
    *,
    now_s: float,
    current_lap: int | None,
    policy: SpeechPolicy,
) -> str | None:
    limit_s = (
        policy.followup_timeout_s
        if request.priority is SpeechPriority.FOLLOWUP
        else policy.max_age_s
    )
    if now_s - request.created_at > limit_s:
        return "max_age_s"
    if current_lap is not None and request.lap != current_lap:
        return "lap_changed"
    return None


def decide_speech(
    pending: Sequence[SpeechRequest],
    request: SpeechRequest,
    *,
    now_s: float,
    current_lap: int | None,
    policy: SpeechPolicy,
    muted: bool = False,
    recent: Sequence[SpokenRecord] = (),
) -> SpeechDecision:
    """Decide qué hacer con ``request`` sin reloj, E/S ni hilos.

    ``pending`` no se muta. Una solicitud aceptada aparece exactamente una vez
    en ``pending``; si se rechaza, aparece en ``dropped`` con su motivo. Las
    solicitudes de ``pending`` que ya caducaron o que el mudo silencia también
    pasan a ``dropped``.
    """
    remaining: list[SpeechRequest] = []
    dropped: list[DroppedSpeech] = []
    for current in pending:
        if muted and not _mute_keeps(current, policy):
            dropped.append(DroppedSpeech(current, SpeechOutcome.MUTED, "muted"))
            continue
        reason = _expiry_reason(current, now_s=now_s, current_lap=current_lap, policy=policy)
        if reason is not None:
            dropped.append(DroppedSpeech(current, SpeechOutcome.DISCARDED_STALE, reason))
            continue
        remaining.append(current)

    enabled = {
        SpeechPriority.CRITICAL: policy.speak_critical,
        SpeechPriority.ANSWER: policy.speak_answers,
        SpeechPriority.FOLLOWUP: policy.speak_followups,
        SpeechPriority.STRATEGIC: policy.speak_strategic,
        SpeechPriority.INFORMATIONAL: policy.speak_informational,
    }[request.priority]
    if not enabled:
        return _reject(remaining, dropped, request, SpeechOutcome.MUTED, "priority_disabled")

    if muted and not _mute_keeps(request, policy):
        return _reject(remaining, dropped, request, SpeechOutcome.MUTED, "muted")

    reason = _expiry_reason(request, now_s=now_s, current_lap=current_lap, policy=policy)
    if reason is not None:
        return _reject(remaining, dropped, request, SpeechOutcome.DISCARDED_STALE, reason)

    if request.priority not in (SpeechPriority.CRITICAL, SpeechPriority.ANSWER):
        for record in recent:
            if (
                record.spoken_text == request.spoken_text
                and now_s - record.spoken_at_s <= policy.duplicate_window_s
            ):
                return _reject(
                    remaining,
                    dropped,
                    request,
                    SpeechOutcome.DISCARDED_DUPLICATE,
                    "duplicate",
                )

    if request.priority is SpeechPriority.INFORMATIONAL and remaining:
        return _reject(remaining, dropped, request, SpeechOutcome.DISCARDED_STALE, "queue_busy")

    if request.priority is SpeechPriority.STRATEGIC and request.source_id is not None:
        kept: list[SpeechRequest] = []
        for current in remaining:
            if (
                current.priority is SpeechPriority.STRATEGIC
                and current.source_id == request.source_id
            ):
                dropped.append(DroppedSpeech(current, SpeechOutcome.DISCARDED_STALE, "superseded"))
            else:
                kept.append(current)
        remaining = kept

    if request.priority is SpeechPriority.CRITICAL:
        remaining.insert(0, request)
    else:
        _insert(remaining, request)
    dropped.extend(_limit(remaining, policy.max_queue))

    return SpeechDecision(
        pending=tuple(remaining),
        dropped=tuple(dropped),
        interrupt=request.priority is SpeechPriority.CRITICAL,
    )


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class SpeechManager:
    """Cola de habla con un hilo daemon que sintetiza y reproduce en serie."""

    def __init__(
        self,
        cfg: VoiceConfig,
        synth: SpeechSynthesizer,
        output: AudioOutput,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_queue: int = 8,
        followup_timeout_s: float = 12.0,
        mute_keeps_critical: bool = True,
        mute_keeps_answers: bool = True,
        on_event: Callable[[SpeechEvent], None] | None = None,
    ) -> None:
        self._synth = synth
        self._output = output
        self._clock = clock
        self._on_event = on_event
        self._policy = SpeechPolicy(
            max_queue=max_queue,
            max_age_s=cfg.max_age_s,
            followup_timeout_s=followup_timeout_s,
            mute_keeps_critical=mute_keeps_critical,
            mute_keeps_answers=mute_keeps_answers,
            speak_critical=cfg.speak_critical,
            speak_answers=cfg.speak_answers,
            speak_followups=cfg.speak_followups,
            speak_strategic=cfg.speak_strategic,
            speak_informational=cfg.speak_informational,
        )

        self._cond = threading.Condition()
        self._idle = threading.Event()
        self._idle.set()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._pending: list[SpeechRequest] = []
        self._speaking: SpeechRequest | None = None
        self._cancel: threading.Event | None = None
        self._recent: list[SpokenRecord] = []
        self._last_spoken: SpeechRequest | None = None
        self._repeat_seq = 0
        self._last_lap: int | None = None
        self._listening = False
        self._interrupt_reason: str | None = None
        self._state = VoiceState.DISABLED
        self._muted = False
        self._volume = cfg.volume
        self._rate = cfg.rate
        self._counters: dict[str, int] = {}
        self._error: str | None = None

    # -- ciclo de vida ---------------------------------------------------

    def start(self) -> None:
        with self._cond:
            self._ensure_started_locked()

    def _ensure_started_locked(self) -> None:
        if self._closed:
            raise VoiceError("speech_manager: cerrado")
        if self._thread is None:
            self._state = VoiceState.IDLE
            self._thread = threading.Thread(target=self._worker, name="speech-manager", daemon=True)
            self._thread.start()

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            if self._cancel is not None:
                self._interrupt_reason = "closed"
                self._cancel.set()
            pending = self._pending
            self._pending = []
            if pending:
                self._counters["interrupted"] = self._counters.get("interrupted", 0) + len(pending)
            self._state = VoiceState.DISABLED
            self._cond.notify_all()
        try:
            self._output.stop()
        except Exception as exc:  # noqa: BLE001 - la salida no debe tumbar el cierre
            self._error = _error_text(exc)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        for request in pending:
            self._emit(SpeechEvent(speech_id=request.speech_id, outcome=SpeechOutcome.INTERRUPTED))

    def wait_idle(self, timeout: float | None = None) -> bool:
        return self._idle.wait(timeout)

    # -- API de uso ------------------------------------------------------

    def submit(
        self,
        request: SpeechRequest,
        *,
        current_lap: int | None = None,
        now_s: float | None = None,
    ) -> None:
        self._submit(request, current_lap=current_lap, now_s=now_s, allow_duplicate=False)

    def _submit(
        self,
        request: SpeechRequest,
        *,
        current_lap: int | None,
        now_s: float | None,
        allow_duplicate: bool,
    ) -> None:
        now = self._clock() if now_s is None else now_s
        with self._cond:
            self._ensure_started_locked()
            if current_lap is not None:
                self._last_lap = current_lap
            lap = current_lap if current_lap is not None else self._last_lap
            recent = () if allow_duplicate else tuple(self._recent)
            decision = decide_speech(
                self._pending,
                request,
                now_s=now,
                current_lap=lap,
                policy=self._policy,
                muted=self._muted,
                recent=recent,
            )
            self._pending = list(decision.pending)
            for dropped in decision.dropped:
                self._counters[str(dropped.outcome)] = (
                    self._counters.get(str(dropped.outcome), 0) + 1
                )
            if decision.pending:
                self._idle.clear()
            cancel = self._cancel
            if decision.interrupt and cancel is not None:
                self._interrupt_reason = "critical"
                cancel.set()
                try:
                    self._output.stop()
                except Exception as exc:  # noqa: BLE001 - el corte no debe tumbar
                    self._error = _error_text(exc)
            self._cond.notify_all()
        for dropped in decision.dropped:
            self._emit(
                SpeechEvent(
                    speech_id=dropped.request.speech_id,
                    outcome=dropped.outcome,
                    error=dropped.reason,
                )
            )

    def stop_current(self, reason: str = "ptt") -> None:
        with self._cond:
            if self._speaking is None or self._cancel is None:
                return
            self._interrupt_reason = reason
            self._cancel.set()
            try:
                self._output.stop()
            except Exception as exc:  # noqa: BLE001 - el corte no debe tumbar
                self._error = _error_text(exc)

    def set_muted(self, muted: bool) -> None:
        silenced: list[SpeechEvent] = []
        with self._cond:
            self._muted = bool(muted)
            if self._muted:
                kept: list[SpeechRequest] = []
                for request in self._pending:
                    if _mute_keeps(request, self._policy):
                        kept.append(request)
                        continue
                    self._counters[str(SpeechOutcome.MUTED)] = (
                        self._counters.get(str(SpeechOutcome.MUTED), 0) + 1
                    )
                    silenced.append(
                        SpeechEvent(
                            speech_id=request.speech_id,
                            outcome=SpeechOutcome.MUTED,
                            error="muted",
                        )
                    )
                self._pending = kept
            self._cond.notify_all()
        for event in silenced:
            self._emit(event)

    def set_lap(self, lap: int) -> None:
        if isinstance(lap, bool) or not isinstance(lap, int) or lap < 0:
            raise ValueError("lap debe ser un entero mayor o igual que 0")
        with self._cond:
            self._last_lap = lap
            self._cond.notify_all()

    def set_listening(self, listening: bool) -> None:
        """Pausa los mensajes no críticos mientras el micrófono escucha."""
        with self._cond:
            self._listening = bool(listening)
            self._cond.notify_all()

    def set_volume(self, volume: float) -> None:
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise ValueError("volume debe ser un número entre 0 y 1")
        if not math.isfinite(volume) or not 0.0 <= volume <= 1.0:
            raise ValueError("volume debe ser un número entre 0 y 1")
        with self._cond:
            self._volume = float(volume)

    def set_rate(self, rate: float) -> None:
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            raise ValueError("rate debe ser un número entre 0.5 y 2.0")
        if not math.isfinite(rate) or not 0.5 <= rate <= 2.0:
            raise ValueError("rate debe ser un número entre 0.5 y 2.0")
        with self._cond:
            self._rate = float(rate)

    def repeat_last(self) -> bool:
        with self._cond:
            last = self._last_spoken
            if last is None:
                return False
            repeated = SpeechRequest(
                speech_id=f"{last.speech_id}#repeat{self._repeat_seq}",
                text=last.text,
                spoken_text=last.spoken_text,
                priority=SpeechPriority.ANSWER,
                lap=last.lap,
                created_at=self._clock(),
                source_id=last.source_id,
            )
            self._repeat_seq += 1
        self._submit(
            repeated,
            current_lap=None,
            now_s=None,
            allow_duplicate=True,
        )
        return True

    def snapshot(self) -> VoiceSnapshot:
        with self._cond:
            return VoiceSnapshot(
                state=self._state,
                muted=self._muted,
                volume=self._volume,
                rate=self._rate,
                queue_len=len(self._pending),
                last_spoken=None if self._last_spoken is None else self._last_spoken.spoken_text,
                counters=dict(self._counters),
                error=self._error,
            )

    # -- hilo de reproducción -------------------------------------------

    def _worker(self) -> None:
        while True:
            stale: SpeechEvent | None = None
            cancel: threading.Event | None = None
            volume = self._volume
            rate = self._rate
            with self._cond:
                while not self._closed and self._waiting_for_turn_locked():
                    self._idle.set()
                    self._cond.wait()
                if self._closed:
                    self._idle.set()
                    return
                self._idle.clear()
                request = self._pending.pop(0)
                discard = self._discard_reason_locked(request, self._clock())
                if discard is not None:
                    outcome, reason = discard
                    self._counters[str(outcome)] = self._counters.get(str(outcome), 0) + 1
                    stale = SpeechEvent(speech_id=request.speech_id, outcome=outcome, error=reason)
                else:
                    self._speaking = request
                    cancel = threading.Event()
                    self._cancel = cancel
                    self._state = VoiceState.SPEAKING
                    volume = self._volume
                    rate = self._rate

            if stale is not None:
                self._emit(stale)
                continue

            assert cancel is not None
            started_at = self._clock()
            outcome, error, first_audio_s = self._synthesize_and_play(
                request, cancel=cancel, volume=volume, rate=rate
            )
            total_s = max(0.0, self._clock() - started_at)

            with self._cond:
                if outcome is SpeechOutcome.INTERRUPTED:
                    error = self._interrupt_reason
                self._interrupt_reason = None
                self._speaking = None
                self._cancel = None
                self._state = VoiceState.DISABLED if self._closed else VoiceState.IDLE
                self._counters[str(outcome)] = self._counters.get(str(outcome), 0) + 1
                if outcome is SpeechOutcome.SPOKEN:
                    self._last_spoken = request
                    self._recent.append(SpokenRecord(request.spoken_text, self._clock()))
                    self._trim_recent_locked()
                if error is not None:
                    self._error = error

            self._emit(
                SpeechEvent(
                    speech_id=request.speech_id,
                    outcome=outcome,
                    first_audio_s=first_audio_s,
                    total_s=total_s,
                    error=error,
                )
            )
            with self._cond:
                if not self._pending and not self._closed:
                    self._idle.set()

    def _waiting_for_turn_locked(self) -> bool:
        if not self._pending:
            return True
        return self._listening and self._pending[0].priority is not SpeechPriority.CRITICAL

    def _discard_reason_locked(
        self, request: SpeechRequest, now_s: float
    ) -> tuple[SpeechOutcome, str] | None:
        if self._muted and not _mute_keeps(request, self._policy):
            return SpeechOutcome.MUTED, "muted"
        reason = _expiry_reason(
            request, now_s=now_s, current_lap=self._last_lap, policy=self._policy
        )
        if reason is not None:
            return SpeechOutcome.DISCARDED_STALE, reason
        return None

    def _synthesize_and_play(
        self,
        request: SpeechRequest,
        *,
        cancel: threading.Event,
        volume: float,
        rate: float,
    ) -> tuple[SpeechOutcome, str | None, float | None]:
        try:
            clip = self._synth.synthesize(request.spoken_text, rate=rate, cancel=cancel)
        except SpeechCancelled:
            return SpeechOutcome.INTERRUPTED, None, None
        except Exception as exc:  # noqa: BLE001 - un motor roto no detiene la app
            return SpeechOutcome.FAILED, _error_text(exc), None

        first_audio_s = max(0.0, self._clock() - request.created_at)
        if cancel.is_set():
            return SpeechOutcome.INTERRUPTED, None, first_audio_s
        try:
            result = self._output.play(clip, volume=volume, cancel=cancel)
        except Exception as exc:  # noqa: BLE001 - un dispositivo roto no detiene la app
            return SpeechOutcome.FAILED, _error_text(exc), first_audio_s
        if result.error is not None:
            return SpeechOutcome.FAILED, result.error, first_audio_s
        if result.interrupted or cancel.is_set():
            return SpeechOutcome.INTERRUPTED, None, first_audio_s
        return SpeechOutcome.SPOKEN, None, first_audio_s

    def _trim_recent_locked(self) -> None:
        now = self._clock()
        self._recent = [
            record
            for record in self._recent
            if now - record.spoken_at_s <= self._policy.duplicate_window_s
        ]

    def _emit(self, event: SpeechEvent) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event)
        except Exception as exc:  # noqa: BLE001 - un consumidor roto no detiene la voz
            self._error = _error_text(exc)
