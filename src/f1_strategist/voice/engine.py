"""Motor de voz: PTT -> STT -> comandos/confirmación -> piloto -> habla (V8).

El motor conecta las piezas de la Fase 8 sin meter al LLM en el camino de la
voz. La captura y la transcripción corren en un hilo propio: el consumidor de
telemetría nunca espera al micrófono ni al reconocedor. Los fallos de audio se
aíslan y dejan el estado en ``ERROR`` sin afectar a la captura ni a las
respuestas escritas.
"""

from __future__ import annotations

import logging
import math
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import count
from typing import Protocol

from ..agent.types import AgentMessage
from ..config import VoiceConfig
from ..console_messages import (
    PILOT_REPEAT_REQUEST_TEXT,
    VOICE_CONFIRM_DRIVER_TEXT,
    render_pilot_answer,
)
from ..events.types import EventPriority
from ..parser import ParsedPacket
from ..pilot.engine import PilotEngine
from ..pilot.entities import DriverDirectory
from ..pilot.noise import looks_like_noise
from ..pilot.router import normalize
from ..pilot.types import AnswerKind, PilotAnswer
from ..race_state import RaceStateSnapshot
from .audio_in import FakeMic, MicCapture
from .audio_out import AudioOutput
from .commands import AudioCommand, detect_audio_command, match_confirmation
from .ptt import PttEvent, PttEventKind, PushToTalk
from .speech_manager import SpeechManager
from .speech_text import to_spoken
from .stt import SpeechRecognizer, Utterance, build_vocabulary
from .tts import AudioClip
from .types import SpeechPriority, SpeechRequest, VoiceSnapshot, VoiceState

_LOGGER = logging.getLogger(__name__)

_RATE_STEP = 0.1
_VOLUME_STEP = 0.1
_ACK_TONE_HZ = 880.0
_ACK_TONE_DURATION_S = 0.08
_ACK_SAMPLE_RATE_HZ = 16000
_ACK_AMPLITUDE = 6000

_EVENT_PRIORITIES = {
    EventPriority.CRITICAL: SpeechPriority.CRITICAL,
    EventPriority.STRATEGIC: SpeechPriority.STRATEGIC,
    EventPriority.INFORMATIONAL: SpeechPriority.INFORMATIONAL,
}
_FOLLOWUP_KINDS = frozenset(
    {AnswerKind.FOLLOWUP, AnswerKind.REPEAT_REQUEST, AnswerKind.CLARIFICATION}
)


class VoicePilot(Protocol):
    """Parte del piloto que usa la voz; el motor real la cumple."""

    def ask(self, text: str, *, now: float, source: str = "console") -> PilotAnswer: ...


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _ack_tone_clip() -> AudioClip:
    frames = int(_ACK_SAMPLE_RATE_HZ * _ACK_TONE_DURATION_S)
    pcm = b"".join(
        struct.pack(
            "<h",
            int(
                _ACK_AMPLITUDE
                * math.sin(2.0 * math.pi * _ACK_TONE_HZ * index / _ACK_SAMPLE_RATE_HZ)
            ),
        )
        for index in range(frames)
    )
    return AudioClip(
        pcm_s16le=pcm,
        sample_rate_hz=_ACK_SAMPLE_RATE_HZ,
        channels=1,
        duration_s=_ACK_TONE_DURATION_S,
    )


class VoiceEngine:
    """Orquesta la entrada y la salida de voz de una sesión."""

    def __init__(
        self,
        cfg: VoiceConfig,
        pilot: VoicePilot | PilotEngine,
        speech: SpeechManager,
        recognizer: SpeechRecognizer,
        ptt: PushToTalk,
        *,
        mic: MicCapture | FakeMic | None = None,
        race_state: Callable[[], RaceStateSnapshot] | None = None,
        output: AudioOutput | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._pilot = pilot
        self._speech = speech
        self._recognizer = recognizer
        self._ptt = ptt
        self._mic = mic if mic is not None else MicCapture(cfg)
        self._race_state = race_state
        self._output = output
        self._clock = clock
        self._lock = threading.Lock()
        self._stop_capture = threading.Event()
        self._worker: threading.Thread | None = None
        self._state = VoiceState.DISABLED if not cfg.enabled else VoiceState.IDLE
        self._error: str | None = None
        self._last_utterance: Utterance | None = None
        self._pending: tuple[str, str] | None = None
        self._session_uid: int | None = None
        self._ids = count(1)
        self._ack_clip: AudioClip | None = None

    # -- ciclo de vida ---------------------------------------------------

    def start(self) -> None:
        if not self._cfg.enabled:
            return
        self._speech.start()

    def close(self) -> None:
        self._stop_capture.set()
        with self._lock:
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)
        self._speech.close()

    def set_pilot(self, pilot: VoicePilot | PilotEngine) -> None:
        """Rebind del piloto tras un reinicio de sesión."""
        self._pilot = pilot

    # -- entrada ---------------------------------------------------------

    def on_packet(self, packet: ParsedPacket, *, now_s: float) -> None:
        self.handle_ptt(self._ptt.on_packet(packet, now_s=now_s))

    def on_key(self, pressed: bool, *, now_s: float) -> None:
        self.handle_ptt(self._ptt.on_key(pressed, now_s=now_s))

    def tick(self, now_s: float) -> None:
        self.handle_ptt(self._ptt.tick(now_s))

    def handle_ptt(self, event: PttEvent | None) -> None:
        """Procesa una transición de push-to-talk."""
        if event is None or not self._cfg.enabled:
            return
        if event.kind is PttEventKind.START:
            self._begin_listening()
        else:
            self._end_listening()

    def _begin_listening(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            # El micrófono nunca graba mientras suena el altavoz (eco).
            self._speech.stop_current("ptt")
            stop = threading.Event()
            self._stop_capture = stop
            self._state = VoiceState.LISTENING
            self._error = None
            worker = threading.Thread(
                target=self._listen, args=(stop,), name="voice-utterance", daemon=True
            )
            self._worker = worker
        worker.start()

    def _end_listening(self) -> None:
        with self._lock:
            if self._state is not VoiceState.LISTENING:
                return
            self._state = VoiceState.TRANSCRIBING
        self._stop_capture.set()

    def _listen(self, stop: threading.Event) -> None:
        try:
            audio = self._mic.record_until(stop)
        except Exception as exc:  # noqa: BLE001 - la voz nunca tumba la captura
            self._fail("mic", exc)
            return
        try:
            utterance = self._recognizer.transcribe(audio, vocabulary=self._vocabulary())
        except Exception as exc:  # noqa: BLE001 - ídem
            self._fail("stt", exc)
            return
        try:
            self._process(utterance)
        except Exception as exc:  # noqa: BLE001 - ídem
            self._fail("process", exc)
        finally:
            with self._lock:
                if self._state is not VoiceState.ERROR:
                    self._state = VoiceState.IDLE

    def _fail(self, stage: str, exc: Exception) -> None:
        _LOGGER.exception("Voice %s failed", stage)
        with self._lock:
            self._state = VoiceState.ERROR
            self._error = f"{stage}: {exc}"

    def _vocabulary(self) -> tuple[str, ...]:
        if self._race_state is None:
            return ()
        try:
            state = self._race_state()
            directory = DriverDirectory.from_state(state)
            return build_vocabulary(directory)
        except Exception:  # noqa: BLE001 - el vocabulario es una ayuda opcional
            _LOGGER.debug("Unable to build the voice vocabulary", exc_info=True)
            return ()

    # -- interpretación --------------------------------------------------

    def _process(self, utterance: Utterance) -> None:
        with self._lock:
            self._last_utterance = utterance
        text = utterance.text.strip()
        if not text or looks_like_noise(text):
            self._speak(PILOT_REPEAT_REQUEST_TEXT, SpeechPriority.FOLLOWUP)
            return
        if utterance.confidence < self._cfg.min_stt_confidence:
            self._speak(PILOT_REPEAT_REQUEST_TEXT, SpeechPriority.FOLLOWUP)
            return

        self._reset_on_session_change()
        command = detect_audio_command(text, language=self._cfg.language)
        if command is not None:
            self._apply_audio_command(command)
            return

        normalized = normalize(text)
        verdict: bool | None = None
        pending_text: str | None = None
        had_pending = False
        with self._lock:
            if self._pending is not None:
                had_pending = True
                verdict = match_confirmation(normalized, language=self._cfg.language)
                if verdict is not None:
                    pending_text = self._pending[0]
                    self._pending = None
        if verdict is not None:
            # Una negativa descarta la pregunta; el resto sigue como entrada nueva.
            if verdict and pending_text is not None:
                self._ask_pilot(pending_text)
            return
        if had_pending:
            # Otra pregunta descarta la confirmación pendiente.
            with self._lock:
                self._pending = None

        if utterance.confidence < self._cfg.confirm_below:
            driver = self._detect_driver(normalized)
            if driver is not None:
                with self._lock:
                    self._pending = (text, driver)
                self._speak(
                    VOICE_CONFIRM_DRIVER_TEXT.format(driver=driver), SpeechPriority.FOLLOWUP
                )
                return
        self._ask_pilot(text)

    def _reset_on_session_change(self) -> None:
        if self._race_state is None:
            return
        try:
            uid = self._race_state().session.uid
        except Exception:  # noqa: BLE001 - solo es una limpieza
            return
        with self._lock:
            if uid != self._session_uid:
                self._session_uid = uid
                self._pending = None

    def _detect_driver(self, normalized_text: str) -> str | None:
        if self._race_state is None:
            return None
        try:
            directory = DriverDirectory.from_state(self._race_state())
        except Exception:  # noqa: BLE001 - sin directorio no hay confirmación
            return None
        tokens = set(normalized_text.split())
        for candidate in directory.candidates:
            surname = candidate.name.split()[-1]
            if normalize(surname) in tokens:
                return surname
        return None

    def _apply_audio_command(self, command: AudioCommand) -> None:
        snapshot = self._speech.snapshot()
        if command is AudioCommand.SLOWER:
            self._speech.set_rate(_clamp(snapshot.rate - _RATE_STEP, 0.5, 2.0))
        elif command is AudioCommand.FASTER:
            self._speech.set_rate(_clamp(snapshot.rate + _RATE_STEP, 0.5, 2.0))
        elif command is AudioCommand.VOLUME_UP:
            self._speech.set_volume(_clamp(snapshot.volume + _VOLUME_STEP, 0.0, 1.0))
        else:
            self._speech.set_volume(_clamp(snapshot.volume - _VOLUME_STEP, 0.0, 1.0))

    def _ask_pilot(self, text: str) -> None:
        self._play_ack_tone()
        answer = self._pilot.ask(text, now=self._clock(), source="voice")
        self.on_answer(answer)

    # -- salida ----------------------------------------------------------

    def on_answer(self, answer: PilotAnswer) -> None:
        """Pronuncia la respuesta del piloto (ACK vacío no se habla)."""
        if not self._cfg.enabled:
            return
        text = answer.text or render_pilot_answer(answer)
        if not text:
            return
        priority = (
            SpeechPriority.FOLLOWUP if answer.kind in _FOLLOWUP_KINDS else SpeechPriority.ANSWER
        )
        self._speak(text, priority)

    def on_agent_message(self, msg: AgentMessage) -> None:
        """Encola un aviso del agente según su prioridad."""
        if not self._cfg.enabled:
            return
        priority = _EVENT_PRIORITIES.get(msg.priority, SpeechPriority.INFORMATIONAL)
        self._speak(msg.text, priority, lap=msg.lap)

    def _speak(self, text: str, priority: SpeechPriority, *, lap: int | None = None) -> None:
        spoken = to_spoken(text, language=self._cfg.language)
        if not spoken:
            return
        current_lap = self._current_lap()
        if lap is not None:
            current_lap = lap
        request = SpeechRequest(
            speech_id=f"voice-{next(self._ids)}",
            text=text,
            spoken_text=spoken,
            priority=priority,
            lap=current_lap,
            created_at=self._clock(),
        )
        self._speech.submit(request, current_lap=current_lap, now_s=self._clock())

    def _current_lap(self) -> int:
        if self._race_state is None:
            return 0
        try:
            lap = self._race_state().current_lap
        except Exception:  # noqa: BLE001 - la vuelta es solo metadato
            return 0
        return lap if isinstance(lap, int) and lap >= 0 else 0

    def _play_ack_tone(self) -> None:
        if not self._cfg.ack_tone or self._output is None:
            return
        try:
            if self._ack_clip is None:
                self._ack_clip = _ack_tone_clip()
            self._output.play(self._ack_clip, volume=0.5)
        except Exception:  # noqa: BLE001 - el tono es opcional
            _LOGGER.debug("Unable to play the voice ack tone", exc_info=True)

    # -- estado ----------------------------------------------------------

    def voice_snapshot(self) -> VoiceSnapshot:
        if not self._cfg.enabled:
            return VoiceSnapshot()
        base = self._speech.snapshot()
        with self._lock:
            state = self._state
            error = self._error
            utterance = self._last_utterance
        if state in (VoiceState.LISTENING, VoiceState.TRANSCRIBING, VoiceState.ERROR):
            base = replace(base, state=state)
        return replace(base, last_utterance=utterance, error=error or base.error)

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None:
        if not self._cfg.enabled:
            return
        if mute is not None:
            self._speech.set_muted(mute)
            if mute:
                self._speech.stop_current("mute")
        if volume is not None:
            self._speech.set_volume(_clamp(float(volume), 0.0, 1.0))
        if rate is not None:
            self._speech.set_rate(_clamp(float(rate), 0.5, 2.0))

    def repeat_last(self) -> bool:
        return self._speech.repeat_last()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Espera a que termine la locución en curso (uso en pruebas)."""
        with self._lock:
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout)
        return self._speech.wait_idle(timeout)


__all__ = ["VoiceEngine", "VoicePilot"]
