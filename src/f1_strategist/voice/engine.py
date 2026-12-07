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
from difflib import SequenceMatcher
from itertools import count
from typing import Protocol

from ..agent.types import AgentMessage, MessageKind
from ..config import VoiceConfig
from ..console_messages import (
    PILOT_REPEAT_REQUEST_TEXT,
    VOICE_CONFIRM_DRIVER_TEXT,
    render_pilot_answer,
)
from ..events.types import EventPriority
from ..parser import ParsedPacket
from ..pilot.engine import PilotEngine
from ..pilot.entities import DriverDirectory, normalize_text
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
_SPEECH_META_LIMIT = 128
_REPEAT_MESSAGE_KEY = "pilot.answer.agent_control.repeat"

_FUZZY_MIN_LENGTH = 5
_FUZZY_RATIO = 0.85
_FUZZY_MAX_LEN_DIFF = 2

_EVENT_PRIORITIES = {
    EventPriority.CRITICAL: SpeechPriority.CRITICAL,
    EventPriority.STRATEGIC: SpeechPriority.STRATEGIC,
    EventPriority.INFORMATIONAL: SpeechPriority.INFORMATIONAL,
}
# Solo los seguimientos conversacionales esperan; las preguntas interactivas
# (repite, aclaración, confirmación) deben sonar incluso con el audio en mudo.
_FOLLOWUP_KINDS = frozenset({AnswerKind.FOLLOWUP})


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
        ask_pilot: Callable[[str], PilotAnswer] | None = None,
        on_utterance: Callable[[Utterance, str, str | None], None] | None = None,
        on_error: Callable[[str], None] | None = None,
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
        self._ask_pilot_callback = ask_pilot
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._lock = threading.Lock()
        self._ack_lock = threading.Lock()
        self._stop_capture = threading.Event()
        self._worker: threading.Thread | None = None
        self._state = VoiceState.DISABLED if not cfg.enabled else VoiceState.IDLE
        self._error: str | None = None
        self._last_utterance: Utterance | None = None
        self._pending: tuple[str, str] | None = None
        self._session_uid: int | None = None
        self._ids = count(1)
        self._ack_clip: AudioClip | None = None
        self._speech_meta: dict[str, tuple[SpeechPriority, str | None, str | None]] = {}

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

    def reset_session(self) -> None:
        """Cierra un PTT abierto y descarta confirmaciones al cambiar de sesión."""
        if not self._cfg.enabled:
            return
        self.handle_ptt(self._ptt.reset_session())
        with self._lock:
            self._pending = None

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
            self._speech.set_listening(True)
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
            self._speech.set_listening(False)
            return
        try:
            utterance = self._recognizer.transcribe(audio, vocabulary=self._vocabulary())
        except Exception as exc:  # noqa: BLE001 - ídem
            self._fail("stt", exc)
            self._speech.set_listening(False)
            return
        try:
            action, query_id = self._process(utterance)
        except Exception as exc:  # noqa: BLE001 - ídem
            self._fail("process", exc)
        else:
            self._notify_utterance(utterance, action, query_id)
        finally:
            # Sin avisos en cola mientras el micrófono sigue grabando.
            self._speech.set_listening(False)
            with self._lock:
                if self._state is not VoiceState.ERROR:
                    self._state = VoiceState.IDLE

    def _fail(self, stage: str, exc: Exception) -> None:
        _LOGGER.exception("Voice %s failed", stage)
        message = f"{stage}: {exc}"
        with self._lock:
            self._state = VoiceState.ERROR
            self._error = message
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:  # noqa: BLE001 - el diagnóstico es opcional
                _LOGGER.debug("Voice error callback failed", exc_info=True)

    def _notify_utterance(self, utterance: Utterance, action: str, query_id: str | None) -> None:
        if self._on_utterance is None:
            return
        try:
            self._on_utterance(utterance, action, query_id)
        except Exception:  # noqa: BLE001 - el registro no rompe la voz
            _LOGGER.debug("Voice utterance callback failed", exc_info=True)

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

    def _process(self, utterance: Utterance) -> tuple[str, str | None]:
        with self._lock:
            self._last_utterance = utterance
        text = utterance.text.strip()
        if not text or looks_like_noise(text):
            self._speak(PILOT_REPEAT_REQUEST_TEXT, SpeechPriority.ANSWER)
            return "repeat_request", None
        if utterance.confidence < self._cfg.min_stt_confidence:
            self._speak(PILOT_REPEAT_REQUEST_TEXT, SpeechPriority.ANSWER)
            return "repeat_request", None

        self._reset_on_session_change()
        command = detect_audio_command(text, language=self._cfg.language)
        if command is not None:
            self._apply_audio_command(command)
            return "audio_command", None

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
                return "asked", self._ask_pilot(pending_text)
            return "confirmation_declined", None
        if had_pending:
            # Otra pregunta descarta la confirmación pendiente.
            with self._lock:
                self._pending = None

        if utterance.confidence < self._cfg.confirm_below:
            driver = self._detect_driver(normalized)
            if driver is not None:
                with self._lock:
                    self._pending = (text, driver)
                self._speak(VOICE_CONFIRM_DRIVER_TEXT.format(driver=driver), SpeechPriority.ANSWER)
                return "confirmation_request", None
        return "asked", self._ask_pilot(text)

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
        """Reconoce un piloto nombrado, con alias, prefijos y errores fonéticos."""
        if self._race_state is None:
            return None
        try:
            directory = DriverDirectory.from_state(self._race_state())
        except Exception:  # noqa: BLE001 - sin directorio no hay confirmación
            return None
        tokens = [token for token in normalized_text.split() if token]
        if not tokens:
            return None
        for candidate in directory.candidates:
            name = candidate.name.strip()
            if not name:
                continue
            parts = [normalize_text(part) for part in name.split()]
            aliases = [part for part in parts if part]
            if not aliases:
                continue
            if " ".join(aliases) in " ".join(tokens):
                return name.split()[-1]
            if any(alias in tokens for alias in aliases if len(alias) >= 3):
                return name.split()[-1]
            if self._fuzzy_driver(aliases, tokens):
                return name.split()[-1]
        return None

    @staticmethod
    def _fuzzy_driver(aliases: list[str], tokens: list[str]) -> bool:
        long_aliases = [alias for alias in aliases if len(alias) >= _FUZZY_MIN_LENGTH]
        for token in tokens:
            if len(token) < _FUZZY_MIN_LENGTH:
                continue
            for alias in long_aliases:
                if (
                    abs(len(token) - len(alias)) <= _FUZZY_MAX_LEN_DIFF
                    and SequenceMatcher(None, token, alias).ratio() >= _FUZZY_RATIO
                ):
                    return True
        # "ver estapen" -> "ver" + "estapen" se compara contra "verstappen".
        joined_tokens = [tokens[index] + tokens[index + 1] for index in range(len(tokens) - 1)]
        for value in (*aliases, " ".join(aliases).replace(" ", "")):
            for joined in joined_tokens:
                if (
                    abs(len(joined) - len(value)) <= _FUZZY_MAX_LEN_DIFF
                    and SequenceMatcher(None, joined, value).ratio() >= _FUZZY_RATIO
                ):
                    return True
        return False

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

    def _ask_pilot(self, text: str) -> str | None:
        if self._ask_pilot_callback is not None:
            answer = self._ask_pilot_callback(text)
        else:
            answer = self._pilot.ask(text, now=self._clock(), source="voice")
        self.on_answer(answer)
        return answer.query_id

    # -- salida ----------------------------------------------------------

    def on_answer(self, answer: PilotAnswer) -> None:
        """Pronuncia la respuesta del piloto (ACK vacío no se habla)."""
        if not self._cfg.enabled:
            return
        if answer.kind is AnswerKind.ACK:
            # El acuse del piloto es un tono breve, no una frase.
            self._play_ack_tone()
            return
        if answer.message_key == _REPEAT_MESSAGE_KEY:
            # El control ya encoló el mensaje repetido: no lo pronuncies dos veces.
            return
        text = answer.text or render_pilot_answer(answer)
        if not text:
            return
        priority = (
            SpeechPriority.FOLLOWUP if answer.kind in _FOLLOWUP_KINDS else SpeechPriority.ANSWER
        )
        self._speak(text, priority, query_id=answer.query_id)

    def on_agent_message(self, msg: AgentMessage) -> None:
        """Encola un aviso del agente según su prioridad."""
        if not self._cfg.enabled:
            return
        if msg.kind == MessageKind.FOLLOWUP.value:
            priority = SpeechPriority.FOLLOWUP
        else:
            priority = _EVENT_PRIORITIES.get(msg.priority, SpeechPriority.INFORMATIONAL)
        # El mismo evento reemplaza su aviso anterior (V5, STRATEGIC).
        self._speak(
            msg.text,
            priority,
            lap=msg.lap,
            alert_id=msg.event_id or msg.alert_id,
            query_id=msg.query_id,
        )

    def _speak(
        self,
        text: str,
        priority: SpeechPriority,
        *,
        lap: int | None = None,
        alert_id: str | None = None,
        query_id: str | None = None,
    ) -> None:
        spoken = to_spoken(text, language=self._cfg.language)
        if not spoken:
            return
        observed_lap = self._current_lap()
        # La vuelta observada (puede ser None) decide si un aviso quedó obsoleto.
        if observed_lap is not None:
            self._speech.set_lap(observed_lap)
        request_lap = lap if lap is not None else (observed_lap or 0)
        speech_id = f"voice-{next(self._ids)}"
        request = SpeechRequest(
            speech_id=speech_id,
            text=text,
            spoken_text=spoken,
            priority=priority,
            lap=request_lap,
            created_at=self._clock(),
            source_id=alert_id or query_id,
        )
        with self._lock:
            self._speech_meta[speech_id] = (priority, alert_id, query_id)
            while len(self._speech_meta) > _SPEECH_META_LIMIT:
                self._speech_meta.pop(next(iter(self._speech_meta)))
        self._speech.submit(request, current_lap=observed_lap, now_s=self._clock())

    def speech_meta(self, speech_id: str) -> tuple[SpeechPriority, str | None, str | None] | None:
        """Prioridad y origen de un aviso ya enviado (para el registro SQLite)."""
        with self._lock:
            return self._speech_meta.get(speech_id)

    def _current_lap(self) -> int | None:
        if self._race_state is None:
            return None
        try:
            lap = self._race_state().current_lap
        except Exception:  # noqa: BLE001 - la vuelta es solo metadato
            return None
        return lap if isinstance(lap, int) and lap >= 0 else None

    def _play_ack_tone(self) -> None:
        if not self._cfg.ack_tone or self._output is None:
            return
        with self._ack_lock:
            try:
                snapshot = self._speech.snapshot()
                if snapshot.muted:
                    return
                if self._ack_clip is None:
                    self._ack_clip = _ack_tone_clip()
                self._output.play(self._ack_clip, volume=_clamp(snapshot.volume, 0.0, 1.0))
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
