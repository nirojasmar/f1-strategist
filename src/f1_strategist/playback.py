"""Reproductor interno controlable de capturas.

Reproduce una captura a través del mismo pipeline que la sesión en vivo
(``RaceState`` + ``MetricsEngine``) en un hilo propio, sin red. La velocidad
solo escala el tiempo real de espera: ``observed_at`` es siempre el tiempo
original de la captura, para que el resultado sea determinista.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .agent.communicator import AgentCommunicator, AlertSources, build_communicator
from .agent.types import AgentSnapshot
from .capture import CaptureReader
from .config import (
    AgentConfig,
    EventsConfig,
    GateConfig,
    LLMConfig,
    MetricsConfig,
    PilotConfig,
    StrategyConfig,
    VoiceConfig,
)
from .events.engine import EventEngine
from .events.types import EventsSnapshot
from .metrics.engine import MetricsEngine, MetricsSnapshot
from .metrics.history import LapHistorySnapshot
from .packets import parse_header
from .parser import PacketParseError, is_ignored_by_design, parse_packet
from .pilot.engine import PilotEngine, PilotInputs
from .pilot.types import PilotAnswer, PilotSnapshot
from .race_state import RaceState, RaceStateSnapshot
from .receiver import Stats, StatsSnapshot
from .strategy.engine import StrategyEngine
from .strategy.types import StrategySnapshot
from .voice.audio_in import MicCapture
from .voice.audio_out import SystemAudioOutput
from .voice.engine import VoiceEngine
from .voice.ptt import PushToTalk
from .voice.speech_manager import SpeechManager
from .voice.stt import FakeRecognizer, WhisperCpuRecognizer
from .voice.tts import create_synthesizer
from .voice.types import VoiceSnapshot
from .weekend_profile import WeekendProfile

_LOGGER = logging.getLogger(__name__)

_STOP = "stop"
_RESTART = "restart"
_EOF = "eof"
_POLL_INTERVAL_S = 0.1


@dataclass(frozen=True, slots=True)
class _PilotBundle:
    """Entradas del piloto y su instante, publicadas juntas tras cada paquete."""

    observed_at: float
    inputs: PilotInputs


class _PlaybackPilotControl:
    """Control del piloto para la reproducción: mudo, repetición y último mensaje."""

    def __init__(self, session: PlaybackSession) -> None:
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


class PlaybackSession:
    """Reproduce una captura con pausa, velocidad, bucle y salto a una vuelta."""

    def __init__(
        self,
        path: Path,
        config: MetricsConfig | None = None,
        *,
        loop: bool = False,
        speed: float = 1.0,
        start_lap: int | None = None,
        profiles_by_uid: Mapping[int, WeekendProfile] | None = None,
        strategy_config: StrategyConfig | None = None,
        events_config: EventsConfig | None = None,
        gate_config: GateConfig | None = None,
        agent_config: AgentConfig | None = None,
        llm_config: LLMConfig | None = None,
        pilot_config: PilotConfig | None = None,
        voice_config: VoiceConfig | None = None,
        agent_communicator: AgentCommunicator | None = None,
        clock: Callable[[], float] = time.monotonic,
        wait_timeout: Callable[[float | None], bool] | None = None,
    ) -> None:
        if start_lap is not None and start_lap < 1:
            raise ValueError("start_lap debe ser positivo")
        self.path = Path(path)
        self._config = config
        self._strategy_config = strategy_config or StrategyConfig()
        self._events_config = events_config or EventsConfig()
        self._gate_config = gate_config or GateConfig()
        agent_config = agent_config or AgentConfig()
        self._agent_config = agent_config
        self._pilot_config = pilot_config or PilotConfig()
        self._voice_config = voice_config
        self._agent = agent_communicator or build_communicator(
            agent_config,
            llm_config or LLMConfig(),
            mode=agent_config.offline_mode,
            pilot=self._pilot_config,
        )
        self._loop = loop
        self._speed = _validate_speed(speed)
        self._seek_lap = start_lap
        self._profiles_by_uid = dict(profiles_by_uid or {})
        self._pending_seek: int | None = None
        self._condition = threading.Condition()
        self._clock = clock
        self._wait_timeout = wait_timeout
        self._paused = False
        self._stop = False
        self._finished = False
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self._runs_completed = 0
        self._observed_at = 0.0
        self._weekend_profile: WeekendProfile | None = None
        self._packets_parsed = 0
        self._race_state = RaceState()
        self._metrics_engine = MetricsEngine(config)
        self._strategy_engine = StrategyEngine(self._strategy_config, config)
        self._event_engine = EventEngine(
            self._events_config,
            gate=self._gate_config,
            evaluation_min_interval_s=self._strategy_config.evaluation_min_interval_s,
        )
        self._pilot_local = threading.local()
        self._pilot_control = _PlaybackPilotControl(self)
        self._pilot = self._build_pilot()
        self._pilot_bundle = self._build_pilot_bundle(self._observed_at)
        self._voice = self._build_voice()
        self._voice_started = False
        self._stats = Stats()
        # Valida cabecera y metadatos ahora para que los errores sean inmediatos.
        CaptureReader(self.path)

    # ------------------------------------------------------------------
    # Controles
    # ------------------------------------------------------------------

    def play(self) -> None:
        """Arranca la reproducción; si estaba en pausa, la reanuda."""
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                self._paused = False
                self._condition.notify_all()
                return
            self._stop = False
            self._paused = False
            self._finished = False
            self._error = None
            self._pending_seek = self._seek_lap
            self._thread = threading.Thread(target=self._run, name="playback", daemon=True)
            thread = self._thread
        self._agent.start()
        voice = self._voice
        if voice is not None and not self._voice_started:
            voice.start()
            self._voice_started = True
        thread.start()

    def pause(self) -> None:
        with self._condition:
            self._paused = True
            self._condition.notify_all()

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    def set_speed(self, speed: float) -> None:
        with self._condition:
            self._speed = _validate_speed(speed)
            self._condition.notify_all()

    def seek_to_lap(self, lap_number: int) -> None:
        """Reinicia y avanza sin esperas hasta el inicio de la vuelta indicada."""
        if lap_number < 1:
            raise ValueError("lap_number debe ser positivo")
        with self._condition:
            self._seek_lap = lap_number
            self._pending_seek = lap_number
            self._condition.notify_all()

    def stop(self) -> None:
        """Detiene la reproducción y espera a que el hilo termine."""
        with self._condition:
            self._stop = True
            self._paused = False
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._agent.stop()

    def wait(self, timeout: float | None = None) -> bool:
        """Espera a que termine la reproducción; devuelve si el hilo acabó."""
        with self._condition:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def close(self) -> None:
        self.stop()
        voice = self._voice
        if voice is not None and self._voice_started:
            voice.close()
            self._voice_started = False

    def __enter__(self) -> PlaybackSession:
        self.play()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Estado y puerto de sesión
    # ------------------------------------------------------------------

    @property
    def speed(self) -> float:
        with self._condition:
            return self._speed

    @property
    def observed_at(self) -> float:
        """Instante de captura del último paquete procesado (reloj de reproducción)."""
        with self._condition:
            return self._observed_at

    @property
    def playing(self) -> bool:
        with self._condition:
            return (
                self._thread is not None
                and self._thread.is_alive()
                and not self._paused
                and not self._finished
                and not self._stop
            )

    @property
    def paused(self) -> bool:
        with self._condition:
            return self._paused

    @property
    def finished(self) -> bool:
        with self._condition:
            return self._finished

    @property
    def error(self) -> str | None:
        with self._condition:
            return self._error

    @property
    def runs_completed(self) -> int:
        with self._condition:
            return self._runs_completed

    @property
    def bound_port(self) -> int:
        return 0

    @property
    def receiver_error(self) -> str | None:
        return None

    @property
    def capture_path(self) -> Path | None:
        return None

    def snapshot(self) -> StatsSnapshot:
        return self._stats.snapshot()

    def race_snapshot(self) -> RaceStateSnapshot:
        return self._race_state.snapshot()

    def metrics_snapshot(self) -> MetricsSnapshot:
        return self._metrics_engine.snapshot()

    def history_snapshot(self) -> LapHistorySnapshot:
        """Histórico de vueltas procesado hasta el momento."""
        return self._metrics_engine.history.snapshot()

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
        """Responde con la última telemetría reproducida."""
        with self._condition:
            pilot = self._pilot
            bundle = self._pilot_bundle
        self._pilot_local.bundle = bundle
        try:
            answer = pilot.ask(text, now=bundle.observed_at)
        finally:
            self._pilot_local.bundle = None
        voice = getattr(self, "_voice", None)
        if voice is not None and source != "voice":
            try:
                voice.on_answer(answer)
            except Exception:  # noqa: BLE001 - la voz no rompe la respuesta escrita
                _LOGGER.exception("Unable to speak the playback pilot answer")
        return answer

    def pilot_snapshot(self) -> PilotSnapshot:
        """Intercambios recientes y aclaración pendiente."""
        return self._pilot.snapshot()

    def voice_snapshot(self) -> VoiceSnapshot:
        """Voz deshabilitada en reproducción salvo activación explícita."""
        voice = getattr(self, "_voice", None)
        if voice is None:
            return VoiceSnapshot()
        return voice.voice_snapshot()

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None:
        if mute is not None:
            event_engine = getattr(self, "_event_engine", None)
            if event_engine is not None:
                event_engine.set_muted(mute)
        voice = getattr(self, "_voice", None)
        if voice is not None:
            voice.set_voice(mute=mute, volume=volume, rate=rate)

    def _build_pilot(self) -> PilotEngine:
        return PilotEngine(
            self._pilot_config,
            snapshots=self._pilot_inputs,
            followup=getattr(self._agent, "submit_followup", None),
            note_interaction=self._note_pilot_interaction,
            control=self._pilot_control,
            metrics_config=self._config or MetricsConfig(),
            strategy_config=self._strategy_config,
        )

    def _build_voice(self) -> VoiceEngine | None:
        cfg = self._voice_config
        if cfg is None or not cfg.enabled:
            return None
        try:
            synth = create_synthesizer(cfg.tts_engine, voice=cfg.tts_voice, language=cfg.language)
            output = SystemAudioOutput(cfg.output_device)
            speech = SpeechManager(
                cfg,
                synth,
                output,
                mute_keeps_critical=self._agent_config.mute_keeps_critical,
                followup_timeout_s=self._pilot_config.followup_timeout_s,
            )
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
            )
        except Exception:  # noqa: BLE001 - la voz es opcional en reproducción
            _LOGGER.exception("Unable to build the playback voice engine")
            return None

    def _build_pilot_bundle(self, observed_at: float) -> _PilotBundle:
        return _PilotBundle(observed_at, self._build_pilot_inputs())

    def _pilot_inputs(self) -> PilotInputs:
        bundle = getattr(self._pilot_local, "bundle", None)
        if bundle is not None:
            return bundle.inputs
        return self._build_pilot_inputs()

    def _build_pilot_inputs(self) -> PilotInputs:
        return PilotInputs(
            state=self.race_snapshot(),
            metrics=self.metrics_snapshot(),
            strategy=self.strategy_snapshot(),
            history=self.history_snapshot(),
            events=self.events_snapshot(),
            profile=self._weekend_profile,
        )

    def _note_pilot_interaction(self, now: float) -> None:
        self._event_engine.note_pilot_interaction(
            now,
            session_uid=self.race_snapshot().session.uid,
        )

    # ------------------------------------------------------------------
    # Hilo de reproducción
    # ------------------------------------------------------------------

    def _run(self) -> None:
        try:
            while True:
                with self._condition:
                    if self._pending_seek is not None:
                        self._seek_lap = self._pending_seek
                    self._pending_seek = None
                    seek_lap = self._seek_lap
                self._reset_pipeline()
                outcome = self._play_once(seek_lap)
                if outcome == _STOP:
                    return
                if outcome == _RESTART:
                    continue
                with self._condition:
                    self._runs_completed += 1
                    if not self._loop:
                        self._paused = False
                        self._finished = True
                        self._condition.notify_all()
                        return
        except BaseException as exc:  # pragma: no cover - se prueba por API
            with self._condition:
                self._error = f"{type(exc).__name__}: {exc}"
                self._paused = False
                self._finished = True
                self._condition.notify_all()

    def _reset_pipeline(self) -> None:
        self._race_state = RaceState()
        self._metrics_engine = MetricsEngine(self._config)
        self._strategy_engine = StrategyEngine(self._strategy_config, self._config)
        self._event_engine = EventEngine(
            self._events_config,
            gate=self._gate_config,
            evaluation_min_interval_s=self._strategy_config.evaluation_min_interval_s,
        )
        self._agent.reset()
        self._stats = Stats()
        self._weekend_profile = None
        # Se reemplaza el motor: una petición en vuelo conserva el antiguo y no
        # puede escribir en la sesión nueva al terminar.
        pilot = self._build_pilot()
        bundle = self._build_pilot_bundle(0.0)
        with self._condition:
            self._pilot = pilot
            self._pilot_bundle = bundle
            self._observed_at = 0.0
            self._packets_parsed = 0
        voice = getattr(self, "_voice", None)
        if voice is not None:
            voice.set_pilot(pilot)
            voice.reset_session()

    def _play_once(self, seek_lap: int | None) -> str:
        reader = CaptureReader(self.path)
        first_ns: int | None = None
        last_observed = 0.0
        seeking = seek_lap is not None
        deadline: float | None = None
        last_state: RaceStateSnapshot | None = None
        last_observed_at: float | None = None

        for captured in reader:
            if first_ns is None:
                first_ns = captured.recv_time_ns
            elapsed = (captured.recv_time_ns - first_ns) / 1_000_000_000
            observed_at = max(last_observed, elapsed)
            gap = observed_at - last_observed

            if seeking:
                control = self._check_control()
            else:
                control, deadline = self._wait_gap(gap, deadline)
            if control is not None:
                return control
            last_observed = observed_at
            with self._condition:
                self._observed_at = observed_at

            self._stats.record_received(captured.source_ip, len(captured.payload))
            header = parse_header(captured.payload)
            self._stats.record_header(header)
            if header is not None and is_ignored_by_design(header):
                self._stats.record_ignored_packet(header.packet_id)
                continue
            try:
                packet = parse_packet(captured.payload)
            except PacketParseError as exc:
                self._stats.record_parser_rejection(exc.issue)
                continue

            self._packets_parsed += 1
            self._race_state.apply(packet, observed_at)
            state = self._race_state.snapshot()
            session = state.session
            profile = (
                self._profiles_by_uid.get(session.uid)
                if session.uid is not None
                and session.session_type is not None
                and session.session_type.lower() in {"race", "race_2", "race_3"}
                else None
            )
            self._weekend_profile = profile
            self._metrics_engine.set_profile(profile)
            self._metrics_engine.apply(packet, observed_at, state)
            self._strategy_engine.apply(
                state,
                self._metrics_engine.snapshot(),
                self._metrics_engine.history.snapshot(),
                profile,
                observed_at,
            )
            self._event_engine.apply(
                state,
                self._metrics_engine.snapshot(),
                self._strategy_engine.snapshot(),
                observed_at,
            )
            events_snapshot = self._event_engine.snapshot()
            self._agent.observe(
                events_snapshot,
                AlertSources(
                    state=state,
                    metrics=self._metrics_engine.snapshot(),
                    strategy=self._strategy_engine.snapshot(),
                    events=events_snapshot,
                    observed_at=observed_at,
                ),
            )
            _, messages = self._agent.drain_records()
            voice = self._voice
            if voice is not None:
                for item in messages:
                    try:
                        voice.on_agent_message(item)
                    except Exception:  # noqa: BLE001 - la voz no detiene la reproducción
                        _LOGGER.exception("Unable to speak a playback agent message")
            bundle = _PilotBundle(observed_at, self._build_pilot_inputs())
            with self._condition:
                self._observed_at = observed_at
                self._pilot_bundle = bundle
            last_state = state
            last_observed_at = observed_at
            if seeking and state.current_lap is not None and state.current_lap >= (seek_lap or 1):
                seeking = False
                deadline = None

        if seeking:
            raise RuntimeError(
                f"No se encontró la vuelta solicitada {seek_lap} antes del final de la captura."
            )
        if reader.truncated:
            raise RuntimeError("La captura termina con un registro incompleto.")
        rejected = sum(self._stats.snapshot().parser_rejections.values())
        if rejected:
            raise RuntimeError(
                f"La captura contiene {rejected} paquete(s) rechazado(s) por parser."
            )
        if self._packets_parsed == 0:
            raise RuntimeError("La captura no contiene paquetes válidos.")
        if last_state is not None and last_observed_at is not None:
            self._metrics_engine.finalize(last_state, last_observed_at)
        return _EOF

    def _check_control(self) -> str | None:
        with self._condition:
            while True:
                if self._stop:
                    return _STOP
                if self._pending_seek is not None:
                    return _RESTART
                if not self._paused:
                    return None
                self._condition.wait()

    def _wait_gap(self, gap_s: float, deadline: float | None) -> tuple[str | None, float]:
        with self._condition:
            now = self._clock()
            if deadline is None:
                deadline = now
            speed = self._speed
            if speed > 0:
                deadline += gap_s / speed
            scheduled_speed = speed
            while True:
                if self._stop:
                    return _STOP, deadline
                if self._pending_seek is not None:
                    return _RESTART, deadline
                if self._paused:
                    paused_at = self._clock()
                    while self._paused and not self._stop and self._pending_seek is None:
                        self._condition.wait()
                    deadline += self._clock() - paused_at
                    continue
                now = self._clock()
                speed = self._speed
                if speed == 0:
                    return None, now
                if speed != scheduled_speed:
                    remaining = deadline - now
                    if remaining > 0:
                        deadline = now + remaining * scheduled_speed / speed
                    scheduled_speed = speed
                remaining = deadline - now
                if remaining <= 0:
                    return None, deadline
                timeout = min(remaining, _POLL_INTERVAL_S)
                if self._wait_timeout is not None:
                    self._wait_timeout(timeout)
                else:
                    self._condition.wait(timeout=timeout)


def _validate_speed(speed: float) -> float:
    if not math.isfinite(speed) or speed < 0:
        raise ValueError("speed debe ser un número finito no negativo")
    return speed
