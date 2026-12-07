"""Sesión de captura: receptor -> cola acotada -> consumidor (registro + estadísticas)."""

from __future__ import annotations

import logging
import platform
import queue
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .agent.communicator import AgentCommunicator, AlertSources, build_communicator
from .agent.types import AgentSnapshot
from .capture import CapturedPacket, CaptureWriter
from .config import AppConfig
from .events.engine import EventEngine
from .events.types import EventsSnapshot
from .fingerprint import build_run_info, file_sha256
from .messages import DiagnosticMessage, message
from .metrics.engine import MetricsEngine, MetricsSnapshot
from .packets import PacketHeader, parse_header
from .parser import PacketParseError, is_ignored_by_design, parse_packet
from .pilot.engine import PilotEngine, PilotInputs
from .pilot.types import PilotAnswer, PilotExchange, PilotQuery, PilotSnapshot, RoutedQuery
from .race_state import RaceState, RaceStateSnapshot
from .receiver import Stats, StatsSnapshot, UdpReceiver
from .recorder import _RACE_SESSION_TYPES, SessionRecorder, serialize_config
from .store import SessionInfo, SessionStore, SpeechEventRecord, VoiceUtteranceRecord
from .strategy.engine import StrategyEngine
from .strategy.types import StrategySnapshot
from .voice.audio_in import MicCapture
from .voice.audio_out import SystemAudioOutput
from .voice.engine import VoiceEngine
from .voice.ptt import PushToTalk
from .voice.speech_manager import SpeechManager
from .voice.stt import FakeRecognizer, SpeechRecognizer, Utterance, WhisperCpuRecognizer
from .voice.tts import create_synthesizer
from .voice.types import SpeechEvent, SpeechPriority, VoiceSnapshot, VoiceState
from .weekend_profile import WeekendProfile
from .weekend_provider import resolve_weekend_profile

_LOGGER = logging.getLogger(__name__)
_PROFILE_WRITER_BARRIER_TIMEOUT_S = 5.0


class _CompletionRecordingPilot(PilotEngine):
    """Conserva el intercambio al completarse, antes de que un reset lo borre."""

    completed: PilotExchange | None = None

    def _remember(
        self, query: PilotQuery, answer: PilotAnswer, routed: RoutedQuery, now: float
    ) -> None:
        super()._remember(query, answer, routed, now)
        self.completed = self._recent[-1]


class _SessionPilotControl:
    """Adapta el control del agente al núcleo sin acoplar el piloto a la sesión."""

    def __init__(self, session: CaptureSession) -> None:
        self._session = session

    def set_muted(self, muted: bool) -> None:
        self._session._event_engine.set_muted(muted)
        self._session.set_voice(mute=muted)

    def repeat_last(self) -> bool:
        voice = getattr(self._session, "_voice", None)
        if voice is not None:
            return voice.repeat_last()
        return False

    def last_message(self) -> str | None:
        messages = self._session.agent_snapshot().messages
        if messages:
            return messages[-1].text
        voice = getattr(self._session, "_voice", None)
        if voice is not None:
            try:
                return voice.voice_snapshot().last_spoken
            except Exception:  # noqa: BLE001 - el último hablado es opcional
                return None
        return None


class CaptureSession:
    def __init__(
        self,
        config: AppConfig,
        queue_size: int = 20000,
        *,
        metrics_engine: MetricsEngine | None = None,
        strategy_engine: StrategyEngine | None = None,
        agent_communicator: AgentCommunicator | None = None,
    ) -> None:
        self.config = config
        self.stats = Stats()
        self._race_state = RaceState()
        self._metrics_engine = metrics_engine or MetricsEngine(config.metrics)
        self._strategy_engine = strategy_engine or StrategyEngine(config.strategy, config.metrics)
        self._event_engine = EventEngine(config)
        self._agent = agent_communicator or build_communicator(
            config.agent, config.llm, pilot=config.pilot
        )
        self._pilot_control = _SessionPilotControl(self)
        self._pilot = self._build_pilot()
        self._voice_error: str | None = None
        self._voice = self._build_voice()
        self._queue: queue.Queue[CapturedPacket] = queue.Queue(maxsize=queue_size)
        self._receiver = UdpReceiver(config.telemetry, self._queue, self.stats)
        self._writer: CaptureWriter | None = None
        self._consumer: threading.Thread | None = None
        self._stop_consumer = threading.Event()
        self.capture_path: Path | None = None
        self._store: SessionStore | None = None
        self._recorder: SessionRecorder | None = None
        self._reported_recorder_error: Exception | None = None
        self._reported_dropped_batches = 0
        self._strategy_error_session_uid: int | None = None
        self._strategy_error_active = False
        self._events_error_session_uid: int | None = None
        self._events_error_active = False
        self._last_observed_at: float | None = None
        self._last_header: PacketHeader | None = None
        self._profiled_uids: set[int] = set()
        self._profile_inventory_pending_uids: set[int] = set()
        self._weekend_profile: WeekendProfile | None = None

    @property
    def weekend_profile(self) -> WeekendProfile | None:
        """Perfil del fin de semana con el que arrancó la carrera, si lo hay."""
        return self._weekend_profile

    @property
    def bound_port(self) -> int:
        return self._receiver.bound_port

    @property
    def receiver_error(self) -> str | None:
        return self._receiver.error

    def start(self) -> None:
        # El socket se abre primero: si falla no se crea ningún archivo de captura.
        self._receiver.start()
        if self.config.strategy.enabled and not self.config.recording.enabled:
            # Decisión D3: la estrategia puede calcularse sin grabación, pero la
            # evaluación no quedará registrada. Se avisa al arrancar.
            self.stats.record_consumer_error(message("strategy_recording_disabled"))
        if self.config.capture.enabled:
            name = datetime.now().strftime("session-%Y%m%d-%H%M%S.f1cap")
            self.capture_path = self.config.capture.directory / name
            tele = self.config.telemetry
            self._writer = CaptureWriter(
                self.capture_path,
                metadata={
                    "tool": "f1-strategist",
                    "tool_version": __version__,
                    "platform": platform.platform(),
                    "listen_address": tele.listen_address,
                    "listen_port": self._receiver.bound_port,
                    "allowed_sources": tele.allowed_sources,
                },
            )
        if self.config.recording.enabled:
            self._start_recorder()
        self._consumer = threading.Thread(
            target=self._consume, name="capture-consumer", daemon=True
        )
        self._agent.start()
        voice = self._voice
        if voice is not None:
            try:
                voice.start()
            except Exception as exc:
                _LOGGER.exception("Unable to start the voice engine")
                self.stats.record_consumer_error(message("voice_error", error=str(exc)))
        self._consumer.start()

    def stop(self) -> None:
        self._receiver.stop()
        self._stop_consumer.set()
        if self._consumer is not None:
            self._consumer.join()
        voice = self._voice
        if voice is not None:
            try:
                voice.close()
            except Exception as exc:
                _LOGGER.exception("Unable to close the voice engine")
                self.stats.record_consumer_error(message("voice_error", error=str(exc)))
        self._agent.stop()
        recorder = self._recorder
        if recorder is not None:
            calls, messages = self._agent.drain_records()
            if calls or messages:
                recorder.record_agent(calls, messages, self._last_observed_at or 0.0)
        capture_sha256: str | None = None
        writer = self._writer
        if writer is not None:
            try:
                writer.close()
                self._writer = None
                if self.capture_path is not None and self.capture_path.exists():
                    capture_sha256 = file_sha256(self.capture_path)
            except Exception as exc:
                _LOGGER.exception("Unable to close or hash the capture")
                self.stats.set_capture_error(message("capture_flush_error", error=str(exc)))
                self._writer = None
        recorder = self._recorder
        if recorder is not None:
            try:
                recorder.stop(
                    final_metrics=self._metrics_engine.snapshot(),
                    capture_sha256=capture_sha256,
                )
            except Exception as exc:
                _LOGGER.exception("Unable to stop the session recorder")
                self.stats.record_consumer_error(message("recorder_error", error=str(exc)))
            finally:
                self._check_recorder_state()
                self._recorder = None
        store = self._store
        if store is not None:
            try:
                store.close()
            except Exception as exc:
                _LOGGER.exception("Unable to close the session store")
                self.stats.record_consumer_error(message("recorder_error", error=str(exc)))
            finally:
                self._store = None
        if writer is not None:
            try:
                writer.close()
            except Exception as exc:
                _LOGGER.exception("Unable to close capture")
                self.stats.set_capture_error(message("capture_close_error", error=str(exc)))

    def snapshot(self) -> StatsSnapshot:
        return self.stats.snapshot()

    def _start_recorder(self) -> None:
        """Abre el almacén y arranca el grabador; un fallo no detiene la captura."""
        try:
            store = SessionStore.open(self.config.recording.database)
            try:
                recorder = SessionRecorder(
                    store,
                    self.config.recording,
                    run_info=build_run_info(self.config),
                    capture_path=self.capture_path,
                    config_json=serialize_config(self.config),
                    metrics_config=self.config.metrics,
                    strategy_config=self.config.strategy,
                    pilot_record_text=self.config.pilot.record_text,
                    voice_deterministic=(
                        not self.config.voice.enabled
                        or (
                            self.config.voice.tts_engine == "fake"
                            and self.config.voice.stt_engine == "fake"
                        )
                    ),
                )
            except BaseException:
                store.close()
                raise
        except Exception as exc:
            _LOGGER.exception("Unable to start the session recorder")
            self.stats.record_consumer_error(message("recorder_error", error=str(exc)))
            return
        self._store = store
        self._recorder = recorder

    def _record_error(self, issue: DiagnosticMessage) -> None:
        """Registra un error en las estadísticas y, si existe, en el grabador."""
        self.stats.record_consumer_error(issue)
        recorder = self._recorder
        if recorder is not None:
            try:
                recorder.record_error(issue)
            except Exception:
                _LOGGER.exception("Unable to record a consumer error")

    def _check_recorder_state(self) -> None:
        """Propaga una sola vez los fallos y las pérdidas del grabador."""
        recorder = self._recorder
        if recorder is None:
            return
        error = recorder.error
        if error is not None and error is not self._reported_recorder_error:
            self._reported_recorder_error = error
            self.stats.record_consumer_error(message("recorder_error", error=str(error)))
        dropped = recorder.dropped_batches
        if dropped > self._reported_dropped_batches:
            self._reported_dropped_batches = dropped
            self.stats.record_consumer_error(message("recorder_dropped", count=dropped))

    def _prepare_weekend_profile(self, state: RaceStateSnapshot) -> None:
        """Resuelve una sola vez el perfil del fin de semana al empezar una carrera.

        Sin fin de semana enlazado no hay perfil y la captura continúa. Un fallo
        de lectura se registra como diagnóstico, nunca detiene el consumidor.
        """
        session = state.session
        uid = session.uid
        if uid is None:
            return
        if session.session_type is None or session.session_type.lower() not in _RACE_SESSION_TYPES:
            return
        inventory_received = state.tyre_inventory_updated_at_monotonic is not None
        if uid in self._profiled_uids:
            if not inventory_received or uid not in self._profile_inventory_pending_uids:
                return
            self._profile_inventory_pending_uids.discard(uid)
        else:
            self._profiled_uids.add(uid)
            if not inventory_received:
                self._profile_inventory_pending_uids.add(uid)
        store = self._store
        recorder = self._recorder
        if store is None or recorder is None:
            return
        if not recorder.flush(_PROFILE_WRITER_BARRIER_TIMEOUT_S):
            self._profile_inventory_pending_uids.discard(uid)
            self._record_error(
                message(
                    "weekend_profile_error",
                    error="No se pudieron confirmar las sesiones previas antes de crear el perfil",
                )
            )
            return
        try:
            info = SessionInfo(
                session_uid=uid,
                source="live",
                started_at_utc=datetime.now(UTC).isoformat(),
                track=session.track,
                session_type=session.session_type,
                season_link_id=session.season_link_id,
                weekend_link_id=session.weekend_link_id,
                session_link_id=session.session_link_id,
            )
            inventory = (
                SessionRecorder.inventory_for_state(state, "race_start")
                if inventory_received
                else ()
            )
            result = resolve_weekend_profile(
                store,
                info,
                self.config.metrics,
                exclude_session_uid=uid,
                inventory_override=inventory,
            )
        except Exception as exc:
            _LOGGER.exception("Unable to prepare the weekend profile")
            self._record_error(message("weekend_profile_error", error=str(exc)))
            return
        if result.error is not None:
            self._profile_inventory_pending_uids.discard(uid)
            self._record_error(message("weekend_profile_error", error=result.error))
        profile = result.profile
        if profile is None:
            self._profile_inventory_pending_uids.discard(uid)
            return
        self._weekend_profile = profile
        try:
            self._metrics_engine.set_profile(profile)
        except Exception as exc:
            _LOGGER.exception("Unable to hand the weekend profile to the metrics engine")
            self._record_error(message("weekend_profile_error", error=str(exc)))
        try:
            self._strategy_engine.set_profile(profile)
        except Exception as exc:
            _LOGGER.exception("Unable to hand the weekend profile to the strategy engine")
            self._record_error(message("weekend_profile_error", error=str(exc)))
        try:
            recorder.set_weekend_profile(uid, profile.to_json(), profile.hash)
        except Exception as exc:
            _LOGGER.exception("Unable to register the weekend profile")
            self._record_error(message("weekend_profile_error", error=str(exc)))

    def race_snapshot(self) -> RaceStateSnapshot:
        return self._race_state.snapshot()

    def metrics_snapshot(self) -> MetricsSnapshot:
        return self._metrics_engine.snapshot()

    def strategy_snapshot(self) -> StrategySnapshot:
        """Última evaluación publicada por el motor de estrategia."""
        return self._strategy_engine.snapshot()

    def events_snapshot(self) -> EventsSnapshot:
        """Último estado publicado por el motor de eventos."""
        return self._event_engine.snapshot()

    def agent_snapshot(self) -> AgentSnapshot:
        """Último estado publicado por el comunicador del agente."""
        return self._agent.snapshot()

    def ask_pilot(self, text: str, *, source: str = "console") -> PilotAnswer:
        """Responde con la última telemetría sin esperar al LLM."""
        # Se conserva el motor de este intercambio: un cambio de sesión puede
        # reemplazarlo mientras la respuesta está en vuelo.
        pilot = self._pilot
        answer = pilot.ask(text, now=time.monotonic(), source=source)
        voice = self._voice
        # La voz habla su propia pregunta al recibir la respuesta; el texto no.
        if voice is not None and source != "voice":
            try:
                voice.on_answer(answer)
            except Exception:
                _LOGGER.exception("Unable to speak the pilot answer")
        recorder = self._recorder
        observed_at = self._last_observed_at
        if recorder is not None and observed_at is not None:
            exchange = (
                pilot.completed
                if isinstance(pilot, _CompletionRecordingPilot)
                else next(
                    (
                        item
                        for item in reversed(pilot.snapshot().recent)
                        if item.answer.query_id == answer.query_id
                    ),
                    None,
                )
            )
            if exchange is not None and exchange.answer.query_id == answer.query_id:
                recorder.record_pilot((exchange,), observed_at)
        return answer

    def pilot_snapshot(self) -> PilotSnapshot:
        """Intercambios recientes y aclaración pendiente."""
        return self._pilot.snapshot()

    def voice_snapshot(self) -> VoiceSnapshot:
        """Estado de la voz; deshabilitada salvo configuración explícita."""
        voice = getattr(self, "_voice", None)
        if voice is None:
            if getattr(self, "_voice_error", None) is not None:
                return VoiceSnapshot(
                    state=VoiceState.ERROR, error=getattr(self, "_voice_error", None)
                )
            return VoiceSnapshot()
        return voice.voice_snapshot()

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None:
        """Ajusta la voz en caliente; sin voz activa no hace nada."""
        if mute is not None:
            # El silencio de voz también silencia los avisos del agente (V17).
            event_engine = getattr(self, "_event_engine", None)
            if event_engine is not None:
                event_engine.set_muted(mute)
        voice = getattr(self, "_voice", None)
        if voice is not None:
            voice.set_voice(mute=mute, volume=volume, rate=rate)

    def _pilot_inputs(self) -> PilotInputs:
        return PilotInputs(
            state=self.race_snapshot(),
            metrics=self.metrics_snapshot(),
            strategy=self.strategy_snapshot(),
            history=self._metrics_engine.history.snapshot(),
            events=self.events_snapshot(),
            profile=self._weekend_profile,
        )

    def _build_pilot(self) -> _CompletionRecordingPilot:
        return _CompletionRecordingPilot(
            self.config.pilot,
            snapshots=self._pilot_inputs,
            followup=getattr(self._agent, "submit_followup", None),
            note_interaction=self._note_pilot_interaction,
            control=self._pilot_control,
            metrics_config=self.config.metrics,
            strategy_config=self.config.strategy,
        )

    def _build_voice(self) -> VoiceEngine | None:
        cfg = self.config.voice
        if not cfg.enabled:
            return None
        try:
            synth = create_synthesizer(cfg.tts_engine, voice=cfg.tts_voice, language=cfg.language)
            output = SystemAudioOutput(cfg.output_device)
            speech = SpeechManager(
                cfg,
                synth,
                output,
                mute_keeps_critical=self.config.agent.mute_keeps_critical,
                followup_timeout_s=self.config.pilot.followup_timeout_s,
                on_event=self._on_speech_event,
            )
            recognizer: SpeechRecognizer
            if cfg.stt_engine == "fake":
                recognizer = FakeRecognizer(language=cfg.language)
            else:
                recognizer = WhisperCpuRecognizer(
                    model_size=cfg.stt_model or "small",
                    language=cfg.language,
                    max_audio_s=cfg.max_utterance_s,
                    no_speech_threshold=cfg.no_speech_threshold,
                )
            return VoiceEngine(
                cfg,
                self._pilot,
                speech,
                recognizer,
                PushToTalk(cfg),
                mic=MicCapture(cfg),
                race_state=self.race_snapshot,
                output=output,
                ask_pilot=lambda text: self.ask_pilot(text, source="voice"),
                on_utterance=self._on_voice_utterance,
                on_error=self._on_voice_error,
            )
        except Exception as exc:
            _LOGGER.exception("Unable to build the voice engine")
            self._voice_error = str(exc)
            self.stats.record_consumer_error(message("voice_error", error=str(exc)))
            return None

    def _on_voice_utterance(self, utterance: Utterance, action: str, query_id: str | None) -> None:
        """Guarda en SQLite la pregunta reconocida y la acción tomada."""
        recorder = self._recorder
        observed_at = self._last_observed_at
        if recorder is None or observed_at is None:
            return
        record = VoiceUtteranceRecord(
            utterance_id=utterance.utterance_id,
            confidence=utterance.confidence,
            duration_s=utterance.duration_s,
            stt_s=utterance.stt_s,
            language=utterance.language,
            text=utterance.text,
            action=action,
            query_id=query_id,
        )
        recorder.record_voice((record,), (), observed_at)

    def _on_speech_event(self, event: SpeechEvent) -> None:
        """Guarda el resultado de cada locución con su prioridad y origen."""
        recorder = self._recorder
        observed_at = self._last_observed_at
        voice = getattr(self, "_voice", None)
        if recorder is None or observed_at is None or voice is None:
            return
        priority, alert_id, query_id = voice.speech_meta(event.speech_id) or (
            SpeechPriority.ANSWER,
            None,
            None,
        )
        record = SpeechEventRecord(
            speech_id=event.speech_id,
            priority=priority.value,
            outcome=event.outcome.value,
            first_audio_s=event.first_audio_s,
            total_s=event.total_s,
            alert_id=alert_id,
            query_id=query_id,
            error=event.error,
        )
        recorder.record_voice((), (record,), observed_at)

    def _on_voice_error(self, error: str) -> None:
        """Un fallo de micrófono o STT deja diagnóstico sin parar la captura."""
        self._record_error(message("voice_error", error=error))

    def _note_pilot_interaction(self, now: float) -> None:
        self._event_engine.note_pilot_interaction(
            now,
            session_uid=self.race_snapshot().session.uid,
        )

    def _consume(self) -> None:
        while not (self._stop_consumer.is_set() and self._queue.empty()):
            try:
                packet = self._queue.get(timeout=0.25)
            except queue.Empty:
                voice = self._voice
                if voice is not None:
                    try:
                        voice.tick(time.monotonic())
                    except Exception:
                        _LOGGER.exception("Unexpected error while ticking push-to-talk")
                continue

            self._check_recorder_state()
            try:
                header = parse_header(packet.payload)
                self.stats.record_header(header)
            except Exception as exc:
                _LOGGER.exception("Unexpected error while recording packet header")
                self._record_error(message("consumer_header_error", error=str(exc)))
                header = None

            self._write_packet(packet)

            if header is not None and is_ignored_by_design(header):
                self.stats.record_ignored_packet(header.packet_id)
                continue
            try:
                parsed_packet = parse_packet(packet.payload)
            except PacketParseError as exc:
                self.stats.record_parser_rejection(exc.issue)
            except Exception as exc:
                _LOGGER.exception("Unexpected error while parsing UDP packet")
                self._record_error(message("consumer_parse_error", error=str(exc)))
            else:
                try:
                    observed_at = packet.recv_monotonic
                    if observed_at is None:
                        observed_at = time.monotonic()
                    voice = self._voice
                    if voice is not None:
                        try:
                            voice.on_packet(parsed_packet, now_s=observed_at)
                            voice.tick(observed_at)
                        except Exception:
                            _LOGGER.exception("Unexpected error while handling push-to-talk")
                    previous_state = self._race_state.snapshot()
                    self._race_state.apply(parsed_packet, observed_at)
                    state_snapshot = self._race_state.snapshot()
                except Exception as exc:
                    _LOGGER.exception("Unexpected error while updating race state")
                    self._record_error(message("race_state_update_error", error=str(exc)))
                else:
                    try:
                        if (
                            previous_state.session.uid is not None
                            and state_snapshot.session.uid != previous_state.session.uid
                            and self._last_observed_at is not None
                        ):
                            self._metrics_engine.finalize(previous_state, self._last_observed_at)
                            recorder = self._recorder
                            if recorder is not None and self._last_header is not None:
                                recorder.end_session(
                                    self._last_header.session_time,
                                    self._last_observed_at,
                                    previous_state,
                                    self._metrics_engine.snapshot(),
                                    self._metrics_engine.history,
                                    header=self._last_header,
                                )
                        if state_snapshot.session.uid != previous_state.session.uid:
                            recorder = self._recorder
                            if recorder is not None:
                                calls, messages = self._agent.drain_records()
                                if calls or messages:
                                    recorder.record_agent(
                                        calls,
                                        messages,
                                        self._last_observed_at
                                        if self._last_observed_at is not None
                                        else observed_at,
                                    )
                            # La sesión anterior termina aquí: no debe publicar más allá.
                            self._agent.reset()
                            self._pilot = self._build_pilot()
                            voice = self._voice
                            if voice is not None:
                                voice.set_pilot(self._pilot)
                                voice.reset_session()
                            self._weekend_profile = None
                            self._metrics_engine.set_profile(None)
                            self._strategy_engine.set_profile(None)
                        recorder = self._recorder
                        if recorder is not None:
                            self._prepare_weekend_profile(state_snapshot)
                        self._metrics_engine.apply(parsed_packet, observed_at, state_snapshot)
                    except Exception as exc:
                        _LOGGER.exception("Unexpected error while updating metrics")
                        self._record_error(message("metrics_update_error", error=str(exc)))
                    else:
                        recorder = self._recorder
                        if recorder is not None:
                            try:
                                recorder.observe(
                                    parsed_packet.header.session_time,
                                    observed_at,
                                    state_snapshot,
                                    self._metrics_engine.snapshot(),
                                    self._metrics_engine.history,
                                    header=parsed_packet.header,
                                )
                            except Exception as exc:
                                _LOGGER.exception("Unexpected error while recording the session")
                                self._record_error(message("recorder_error", error=str(exc)))
                        strategy_snapshot = self._strategy_engine.snapshot()
                        try:
                            self._strategy_engine.apply(
                                state_snapshot,
                                self._metrics_engine.snapshot(),
                                self._metrics_engine.history.snapshot(),
                                self._weekend_profile,
                                observed_at,
                            )
                            strategy_snapshot = self._strategy_engine.snapshot()
                            session_uid = state_snapshot.session.uid
                            if session_uid != self._strategy_error_session_uid:
                                self._strategy_error_session_uid = session_uid
                                self._strategy_error_active = False
                            if strategy_snapshot.error is not None:
                                if not self._strategy_error_active:
                                    self._record_error(
                                        message(
                                            "strategy_engine_error",
                                            error=strategy_snapshot.error,
                                        )
                                    )
                                self._strategy_error_active = True
                            else:
                                self._strategy_error_active = False
                            if recorder is not None:
                                recorder.record_strategy(strategy_snapshot)
                        except Exception as exc:
                            _LOGGER.exception("Unexpected error while updating strategy")
                            self._record_error(message("strategy_engine_error", error=str(exc)))
                        try:
                            self._event_engine.apply(
                                state_snapshot,
                                self._metrics_engine.snapshot(),
                                strategy_snapshot,
                                observed_at,
                            )
                            evaluation = self._event_engine.last_evaluation
                            if recorder is not None and evaluation is not None:
                                recorder.record_events(
                                    evaluation.signals,
                                    evaluation.decisions,
                                    observed_at,
                                )
                            events_snapshot = self._event_engine.snapshot()
                            session_uid = state_snapshot.session.uid
                            if session_uid != self._events_error_session_uid:
                                self._events_error_session_uid = session_uid
                                self._events_error_active = False
                            if events_snapshot.error is not None:
                                if not self._events_error_active:
                                    self._record_error(
                                        message(
                                            "events_engine_error",
                                            error=events_snapshot.error,
                                        )
                                    )
                                self._events_error_active = True
                            else:
                                self._events_error_active = False
                        except Exception as exc:
                            _LOGGER.exception("Unexpected error while updating events")
                            if not self._events_error_active:
                                self._record_error(message("events_engine_error", error=str(exc)))
                            self._events_error_active = True
                        try:
                            events_snapshot = self._event_engine.snapshot()
                            self._agent.observe(
                                events_snapshot,
                                AlertSources(
                                    state=state_snapshot,
                                    metrics=self._metrics_engine.snapshot(),
                                    strategy=self._strategy_engine.snapshot(),
                                    events=events_snapshot,
                                    observed_at=observed_at,
                                ),
                            )
                            calls, messages = self._agent.drain_records()
                            voice = self._voice
                            if voice is not None:
                                for item in messages:
                                    try:
                                        voice.on_agent_message(item)
                                    except Exception:
                                        _LOGGER.exception("Unable to speak an agent message")
                            recorder = self._recorder
                            if recorder is not None and (calls or messages):
                                recorder.record_agent(calls, messages, observed_at)
                        except Exception as exc:
                            _LOGGER.exception("Unexpected error while dispatching agent alerts")
                            self._record_error(message("agent_communicator_error", error=str(exc)))
                        self._last_observed_at = observed_at
                        self._last_header = parsed_packet.header
        writer = self._writer
        if writer is not None:
            try:
                writer.flush()
            except Exception as exc:
                _LOGGER.exception("Unable to flush capture")
                self.stats.set_capture_error(message("capture_flush_error", error=str(exc)))

    def _write_packet(self, packet: CapturedPacket) -> None:
        writer = self._writer
        if writer is None:
            return
        try:
            writer.write(packet)
        except Exception as exc:
            _LOGGER.exception("Unable to write packet to capture")
            self.stats.set_capture_error(message("capture_write_error", error=str(exc)))
            self._writer = None
            try:
                writer.close()
            except Exception as close_exc:
                _LOGGER.exception("Unable to close failed capture")
                self.stats.set_capture_error(message("capture_close_error", error=str(close_exc)))
            return
        self.stats.set_capture(writer.packets_written, writer.bytes_written)
