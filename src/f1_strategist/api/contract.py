"""Contrato JSON de la API local (Fase 8).

El contrato es la única superficie pública entre el núcleo y las interfaces
(consola web, voz, herramientas). Proyecta instantáneas ya calculadas y no
expone telemetría cruda: solo estado agregado y listo para mostrar.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from f1_strategist.ports import SessionPort

if TYPE_CHECKING:
    from f1_strategist.pilot.types import PilotAnswer

CONTRACT_VERSION = "1.0.0"
_CONTRACT_MAJOR = 1


class ContractVersionError(ValueError):
    """La versión del contrato no es compatible con este servidor."""


def check_contract_version(version: str) -> str:
    """Valida que ``version`` sea compatible (mismo major) y la devuelve."""
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ContractVersionError(
            f"contract_version {version!r} no es válida; se espera MAJOR.MINOR.PATCH"
        )
    major = int(parts[0])
    if major != _CONTRACT_MAJOR:
        raise ContractVersionError(
            f"contract_version {version!r} es incompatible; "
            f"se espera la versión mayor {_CONTRACT_MAJOR}"
        )
    return version


def _plain_json(value: Any) -> Any:
    """Convierte mapas inmutables anidados en valores JSON planos."""
    if isinstance(value, Mapping):
        return {str(key): _plain_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain_json(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def _plain_params(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): _plain_json(item) for key, item in value.items()}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


class Versioned(_Model):
    contract_version: str = CONTRACT_VERSION

    @field_validator("contract_version")
    @classmethod
    def _validate_contract_version(cls, value: str) -> str:
        return check_contract_version(value)


class ConnectionState(_Model):
    bound_port: int = 0
    receiver_error: str | None = None
    capture_path: str | None = None
    received: int = 0
    rejected_source: int = 0
    invalid: int = 0
    dropped_queue_full: int = 0
    bytes_received: int = 0
    consumer_errors: int = 0
    sources: dict[str, int] = Field(default_factory=dict)
    rejected_sources: dict[str, int] = Field(default_factory=dict)
    capture_packets: int = 0
    capture_bytes: int = 0
    last_packet_age_s: float | None = None


class SessionState(_Model):
    uid: int | None = None
    session_type: str | None = None
    track: str | None = None
    total_laps: int | None = None
    started: bool | None = None
    ended: bool | None = None
    weather: str | None = None
    track_temperature_c: float | None = None
    air_temperature_c: float | None = None
    safety_car_status: str | None = None
    session_time_left_s: float | None = None
    track_length_m: float | None = None
    pit_speed_limit_kph: float | None = None
    pit_window_ideal_lap: int | None = None
    pit_window_latest_lap: int | None = None
    pit_rejoin_position: int | None = None
    game_paused: bool | None = None
    safety_car_periods: int | None = None
    virtual_safety_car_periods: int | None = None
    red_flag_periods: int | None = None
    weekend_structure: tuple[str, ...] = ()


class PlayerCar(_Model):
    car_index: int
    name: str | None = None
    team: str | None = None
    grid_position: int | None = None
    position: int | None = None
    current_lap: int | None = None
    pit_status: str | None = None
    pit_stops: int | None = None
    fuel_kg: float | None = None
    fuel_remaining_laps: float | None = None
    actual_tyre_compound: str | None = None
    visual_tyre_compound: str | None = None
    tyre_age_laps: int | None = None
    last_lap_time_ms: int | None = None
    current_lap_time_ms: int | None = None
    sector1_time_ms: int | None = None
    sector2_time_ms: int | None = None
    delta_to_car_in_front_ms: int | None = None
    delta_to_leader_ms: int | None = None
    penalties_s: float | None = None
    current_lap_invalid: bool | None = None
    telemetry_restricted: bool | None = None


class RivalCar(_Model):
    car_index: int
    name: str | None = None
    team: str | None = None
    position: int | None = None
    last_lap_time_ms: int | None = None
    delta_to_leader_ms: int | None = None
    tyre_compound: str | None = None
    tyre_age_laps: int | None = None
    pit_stops: int | None = None


class RaceState(_Model):
    current_lap: int | None = None
    player_car_index: int | None = None
    player: PlayerCar | None = None
    rivals: tuple[RivalCar, ...] = ()


class MetricEntry(_Model):
    key: str
    value: float | int | str | bool | list[str] | None = None
    unit: str = ""
    quality: str = "unavailable"
    window_kind: str = "instant"
    window_size: int | float | None = None
    sample_count: int = 0
    computed_at_monotonic: float = 0.0


class KeyMetrics(_Model):
    metrics: dict[str, MetricEntry] = Field(default_factory=dict)
    computed_at_monotonic: float | None = None
    session_uid: int | None = None


class StrategyEvaluationState(_Model):
    revision: int = 0
    session_uid: str = ""
    lap: int = 0
    laps_remaining: float | None = None
    baseline: str = ""
    action: str = "NO_CHANGE"
    recommendation_key: str = ""
    pit_lap: int | None = None
    compound: str | None = None
    gain_vs_baseline_s: float | None = None
    gain_interval_s: tuple[float, float] | None = None
    confidence: float | None = None
    data_quality: str = "unavailable"
    assumptions: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    pit_loss_s: float | None = None
    pit_loss_source: str | None = None
    pit_loss_quality: str | None = None
    rejoin_position_range: tuple[int, int] | None = None


class StrategyState(_Model):
    available: bool = False
    updated_at_monotonic: float = 0.0
    error: str | None = None
    evaluation: StrategyEvaluationState | None = None


class FactEntry(_Model):
    name: str
    # StrictBool evita que ``True``/``False`` se conviertan en números.
    value: StrictBool | float | int | str | None = None


class ActiveEvent(_Model):
    rule: str
    event_id: str
    phase: str
    priority: str
    category: str
    message_key: str
    facts: tuple[FactEntry, ...] = ()
    material_key: str | None = None
    lap: int = 0
    observed_at: float = 0.0


class EventsState(_Model):
    active_events: tuple[ActiveEvent, ...] = ()
    counters: dict[str, int] = Field(default_factory=dict)
    muted: bool = False
    error: str | None = None
    reset_seq: int = 0


class RadioMessage(_Model):
    message_id: str
    alert_id: str | None = None
    event_id: str | None = None
    priority: str = "informational"
    language: str = ""
    text: str = ""
    source: str = "template"
    used_facts: tuple[str, ...] = ()
    lap: int = 0
    emitted_at: float = 0.0
    interrupt: bool = False
    latency_s: float | None = None
    llm_call_id: str | None = None
    query_id: str | None = None
    kind: str | None = None


class LlmState(_Model):
    status: str = "disabled"
    model: str | None = None
    latency_s: float | None = None
    checked_at: float | None = None
    error: str | None = None


class RadioState(_Model):
    messages: tuple[RadioMessage, ...] = ()
    counters: dict[str, int] = Field(default_factory=dict)
    last_latency_s: float | None = None
    error: str | None = None


class QueryState(_Model):
    query_id: str = ""
    text: str = ""
    language: str = ""
    received_at: float = 0.0
    source: str = "console"


class AnswerState(_Model):
    query_id: str = ""
    intent: str = "unknown"
    kind: str = "unknown"
    text: str = ""
    message_key: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    quality: str | None = None
    facts: tuple[FactEntry, ...] = ()
    missing: tuple[str, ...] = ()
    stale: bool = False
    latency_s: float | None = None
    followup_pending: bool = False

    @field_validator("params", mode="before")
    @classmethod
    def _params_to_plain_json(cls, value: Any) -> dict[str, Any]:
        return _plain_params(value)


class DriverOption(_Model):
    car_index: int
    name: str = ""
    race_number: int | None = None
    position: int | None = None
    team: str | None = None


class ClarificationState(_Model):
    message_key: str = ""
    options: tuple[DriverOption, ...] = ()
    expires_at: float = 0.0


class QuestionExchange(_Model):
    query: QueryState = Field(default_factory=QueryState)
    answer: AnswerState = Field(default_factory=AnswerState)


class QuestionsState(_Model):
    recent: tuple[QuestionExchange, ...] = ()
    pending_clarification: ClarificationState | None = None
    counters: dict[str, int] = Field(default_factory=dict)


class UtteranceState(_Model):
    utterance_id: str = ""
    text: str = ""
    confidence: float = 0.0
    duration_s: float = 0.0
    stt_s: float = 0.0
    language: str = ""


class VoiceState(_Model):
    state: str = "disabled"
    muted: bool = False
    volume: float = 1.0
    rate: float = 1.0
    queue_len: int = 0
    last_utterance: UtteranceState | None = None
    last_spoken: str | None = None
    counters: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


class Snapshot(Versioned):
    connection: ConnectionState = Field(default_factory=ConnectionState)
    session: SessionState = Field(default_factory=SessionState)
    race: RaceState = Field(default_factory=RaceState)
    metrics: KeyMetrics = Field(default_factory=KeyMetrics)
    strategy: StrategyState = Field(default_factory=StrategyState)
    events: EventsState = Field(default_factory=EventsState)
    radio: RadioState = Field(default_factory=RadioState)
    llm: LlmState = Field(default_factory=LlmState)
    questions: QuestionsState = Field(default_factory=QuestionsState)
    voice: VoiceState = Field(default_factory=VoiceState)


class ErrorDetail(_Model):
    code: str
    message_key: str | None = None
    detail: str | None = None
    retryable: bool = False


class AgentMessageEnvelope(Versioned):
    type: Literal["agent_message"] = "agent_message"
    message: RadioMessage


class PilotAnswerEnvelope(Versioned):
    type: Literal["pilot_answer"] = "pilot_answer"
    answer: AnswerState


class EventEnvelope(Versioned):
    type: Literal["event"] = "event"
    event: ActiveEvent


class ErrorEnvelope(Versioned):
    type: Literal["error"] = "error"
    error: ErrorDetail


StreamMessage = Annotated[
    AgentMessageEnvelope | PilotAnswerEnvelope | EventEnvelope | ErrorEnvelope,
    Field(discriminator="type"),
]


class Delta(Versioned):
    seq: int = Field(default=0, ge=0)
    snapshot: Snapshot | None = None
    agent_message: RadioMessage | None = None
    pilot_answer: AnswerState | None = None
    event: ActiveEvent | None = None
    error: ErrorDetail | None = None


class AskCommand(Versioned):
    type: Literal["ask"] = "ask"
    text: str = Field(min_length=1)


class MuteCommand(Versioned):
    type: Literal["mute"] = "mute"


class UnmuteCommand(Versioned):
    type: Literal["unmute"] = "unmute"


class SpeakAckCommand(Versioned):
    type: Literal["speak_ack"] = "speak_ack"


class SetVoiceCommand(Versioned):
    type: Literal["set_voice"] = "set_voice"
    mute: bool | None = None
    volume: float | None = Field(default=None, ge=0.0, le=1.0)
    rate: float | None = Field(default=None, ge=0.5, le=2.0)


Command = Annotated[
    AskCommand | MuteCommand | UnmuteCommand | SpeakAckCommand | SetVoiceCommand,
    Field(discriminator="type"),
]

_ENVELOPE_TYPES = (
    AgentMessageEnvelope,
    PilotAnswerEnvelope,
    EventEnvelope,
    ErrorEnvelope,
)
_COMMAND_TYPES = (AskCommand, MuteCommand, UnmuteCommand, SpeakAckCommand, SetVoiceCommand)
_MODEL_TYPES = (
    Snapshot,
    Delta,
    ConnectionState,
    SessionState,
    PlayerCar,
    RivalCar,
    RaceState,
    MetricEntry,
    KeyMetrics,
    StrategyEvaluationState,
    StrategyState,
    FactEntry,
    ActiveEvent,
    EventsState,
    RadioMessage,
    LlmState,
    RadioState,
    QueryState,
    AnswerState,
    DriverOption,
    ClarificationState,
    QuestionExchange,
    QuestionsState,
    UtteranceState,
    VoiceState,
    ErrorDetail,
    *_ENVELOPE_TYPES,
    *_COMMAND_TYPES,
)


def _union_schema(kind: str, classes: tuple[type[_Model], ...]) -> dict[str, Any]:
    return {
        "oneOf": [{"$ref": f"#/$defs/{item.__name__}"} for item in classes],
        "discriminator": {"propertyName": kind},
    }


def export_schema() -> dict[str, Any]:
    """Devuelve el JSON Schema determinista del contrato."""
    defs: dict[str, Any] = {}
    for model in _MODEL_TYPES:
        schema = model.model_json_schema(ref_template="#/$defs/{model}")
        for name, definition in schema.pop("$defs", {}).items():
            defs.setdefault(name, definition)
        defs[model.__name__] = schema
    defs["StreamMessage"] = _union_schema("type", _ENVELOPE_TYPES)
    defs["Command"] = _union_schema("type", _COMMAND_TYPES)
    document = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "contract_version": CONTRACT_VERSION,
        "$defs": defs,
        "models": {
            name: {"$ref": f"#/$defs/{name}"}
            for name in ("Snapshot", "Delta", "StreamMessage", "Command")
        },
    }
    return json.loads(json.dumps(document, sort_keys=True))


def _safe(call: Callable[[], Any], default: Any) -> Any:
    try:
        return call()
    except Exception:  # noqa: BLE001 - un módulo caído no rompe el snapshot
        return default


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    return _safe(lambda: getattr(obj, name), default)


def _call(obj: Any, name: str) -> Any:
    return _safe(lambda: getattr(obj, name)(), None)


def _map(snapshot: Any, name: str) -> Mapping[str, int]:
    value = _attr(snapshot, name, {})
    return value if isinstance(value, Mapping) else {}


def _as_dict(value: Mapping[str, int]) -> dict[str, int]:
    return {str(key): int(count) for key, count in value.items()}


def _connection(port: SessionPort, stats: Any, now: float | None) -> ConnectionState:
    capture_path = _attr(port, "capture_path")
    last_packet = _attr(stats, "last_packet_monotonic")
    age = (
        max(0.0, now - float(last_packet))
        if now is not None and isinstance(last_packet, (int, float))
        else None
    )
    return ConnectionState(
        bound_port=int(_attr(port, "bound_port", 0) or 0),
        receiver_error=_attr(port, "receiver_error"),
        capture_path=str(capture_path) if capture_path is not None else None,
        received=_attr(stats, "received", 0),
        rejected_source=_attr(stats, "rejected_source", 0),
        invalid=_attr(stats, "invalid", 0),
        dropped_queue_full=_attr(stats, "dropped_queue_full", 0),
        bytes_received=_attr(stats, "bytes_received", 0),
        consumer_errors=_attr(stats, "consumer_errors", 0),
        sources=_as_dict(_map(stats, "sources")),
        rejected_sources=_as_dict(_map(stats, "rejected_sources")),
        capture_packets=_attr(stats, "capture_packets", 0),
        capture_bytes=_attr(stats, "capture_bytes", 0),
        last_packet_age_s=age,
    )


def _session(race: Any) -> SessionState:
    session = _attr(race, "session")
    return SessionState(
        uid=_attr(session, "uid"),
        session_type=_attr(session, "session_type"),
        track=_attr(session, "track"),
        total_laps=_attr(session, "total_laps"),
        started=_attr(session, "started"),
        ended=_attr(session, "ended"),
        weather=_attr(session, "weather"),
        track_temperature_c=_attr(session, "track_temperature_c"),
        air_temperature_c=_attr(session, "air_temperature_c"),
        safety_car_status=_attr(session, "safety_car_status"),
        session_time_left_s=_attr(session, "session_time_left_s"),
        track_length_m=_attr(session, "track_length_m"),
        pit_speed_limit_kph=_attr(session, "pit_speed_limit_kph"),
        pit_window_ideal_lap=_attr(session, "pit_window_ideal_lap"),
        pit_window_latest_lap=_attr(session, "pit_window_latest_lap"),
        pit_rejoin_position=_attr(session, "pit_rejoin_position"),
        game_paused=_attr(session, "game_paused"),
        safety_car_periods=_attr(session, "safety_car_periods"),
        virtual_safety_car_periods=_attr(session, "virtual_safety_car_periods"),
        red_flag_periods=_attr(session, "red_flag_periods"),
        weekend_structure=tuple(_attr(session, "weekend_structure", ()) or ()),
    )


def _player_car(car: Any) -> PlayerCar:
    return PlayerCar(
        car_index=_attr(car, "car_index", 0),
        name=_attr(car, "name"),
        team=_attr(car, "team"),
        grid_position=_attr(car, "grid_position"),
        position=_attr(car, "position"),
        current_lap=_attr(car, "current_lap"),
        pit_status=_attr(car, "pit_status"),
        pit_stops=_attr(car, "pit_stops"),
        fuel_kg=_attr(car, "fuel_kg"),
        fuel_remaining_laps=_attr(car, "fuel_remaining_laps"),
        actual_tyre_compound=_attr(car, "actual_tyre_compound"),
        visual_tyre_compound=_attr(car, "visual_tyre_compound"),
        tyre_age_laps=_attr(car, "tyre_age_laps"),
        last_lap_time_ms=_attr(car, "last_lap_time_ms"),
        current_lap_time_ms=_attr(car, "current_lap_time_ms"),
        sector1_time_ms=_attr(car, "sector1_time_ms"),
        sector2_time_ms=_attr(car, "sector2_time_ms"),
        delta_to_car_in_front_ms=_attr(car, "delta_to_car_in_front_ms"),
        delta_to_leader_ms=_attr(car, "delta_to_leader_ms"),
        penalties_s=_attr(car, "penalties_s"),
        current_lap_invalid=_attr(car, "current_lap_invalid"),
        telemetry_restricted=_attr(car, "telemetry_restricted"),
    )


def _rival_car(car: Any) -> RivalCar:
    return RivalCar(
        car_index=_attr(car, "car_index", 0),
        name=_attr(car, "name"),
        team=_attr(car, "team"),
        position=_attr(car, "position"),
        last_lap_time_ms=_attr(car, "last_lap_time_ms"),
        delta_to_leader_ms=_attr(car, "delta_to_leader_ms"),
        tyre_compound=_attr(car, "actual_tyre_compound"),
        tyre_age_laps=_attr(car, "tyre_age_laps"),
        pit_stops=_attr(car, "pit_stops"),
    )


def _race(race: Any) -> RaceState:
    player_index = _attr(race, "player_car_index")
    cars = tuple(_attr(race, "cars", ()) or ())
    player = None
    rivals = []
    for car in cars:
        if player_index is not None and _attr(car, "car_index") == player_index:
            player = _player_car(car)
        else:
            rivals.append(_rival_car(car))
    return RaceState(
        current_lap=_attr(race, "current_lap"),
        player_car_index=player_index,
        player=player,
        rivals=tuple(rivals),
    )


def _metric(metric: Any) -> MetricEntry:
    value = _attr(metric, "value")
    if isinstance(value, tuple):
        value = [str(item) for item in value]
    window = _attr(metric, "window")
    quality = _attr(metric, "quality")
    return MetricEntry(
        key=_attr(metric, "key", ""),
        value=value,
        unit=_attr(metric, "unit", ""),
        quality=str(getattr(quality, "value", quality) or "unavailable"),
        window_kind=str(_attr(window, "kind", "instant")),
        window_size=_attr(window, "size"),
        sample_count=_attr(metric, "sample_count", 0),
        computed_at_monotonic=_attr(metric, "computed_at_monotonic", 0.0),
    )


def _metrics(metrics: Any) -> KeyMetrics:
    entries = {
        str(key): _metric(metric) for key, metric in (_attr(metrics, "metrics", {}) or {}).items()
    }
    return KeyMetrics(
        metrics=entries,
        computed_at_monotonic=_attr(metrics, "computed_at_monotonic"),
        session_uid=_attr(metrics, "session_uid"),
    )


def _pair(value: Any) -> tuple[Any, Any] | None:
    items = tuple(value) if value is not None else ()
    return (items[0], items[1]) if len(items) == 2 else None


def _strategy(strategy: Any) -> StrategyState:
    evaluation = _attr(strategy, "evaluation")
    projected: StrategyEvaluationState | None = None
    if evaluation is not None:
        recommendation = _attr(evaluation, "recommendation")
        data_quality = _attr(evaluation, "data_quality")
        pit_loss_quality = _attr(evaluation, "pit_loss_quality")
        projected = StrategyEvaluationState(
            revision=_attr(evaluation, "revision", 0),
            session_uid=str(_attr(evaluation, "session_uid", "")),
            lap=_attr(evaluation, "lap", 0),
            laps_remaining=_attr(evaluation, "laps_remaining"),
            baseline=_attr(evaluation, "baseline", ""),
            action=str(getattr(_attr(recommendation, "action"), "value", "NO_CHANGE")),
            recommendation_key=_attr(recommendation, "key", ""),
            pit_lap=_attr(recommendation, "pit_lap"),
            compound=_attr(recommendation, "compound"),
            gain_vs_baseline_s=_attr(recommendation, "gain_vs_baseline_s"),
            gain_interval_s=_pair(_attr(recommendation, "gain_interval_s")),
            confidence=_attr(recommendation, "confidence"),
            data_quality=str(getattr(data_quality, "value", data_quality) or "unavailable"),
            assumptions=tuple(_attr(evaluation, "assumptions", ()) or ()),
            risks=tuple(_attr(evaluation, "risks", ()) or ()),
            pit_loss_s=_attr(evaluation, "pit_loss_s"),
            pit_loss_source=_attr(evaluation, "pit_loss_source"),
            pit_loss_quality=(
                str(getattr(pit_loss_quality, "value", pit_loss_quality))
                if pit_loss_quality is not None
                else None
            ),
            rejoin_position_range=_pair(_attr(evaluation, "rejoin_position_range")),
        )
    return StrategyState(
        available=bool(_attr(strategy, "available", False)),
        updated_at_monotonic=_attr(strategy, "updated_at_monotonic", 0.0),
        error=_attr(strategy, "error"),
        evaluation=projected,
    )


def _facts(facts: Any) -> tuple[FactEntry, ...]:
    return tuple(
        FactEntry(name=str(name), value=value)
        for name, value in (facts or ())
        if isinstance(name, str)
    )


def _active_event(event: Any) -> ActiveEvent:
    return ActiveEvent(
        rule=_attr(event, "rule", ""),
        event_id=_attr(event, "event_id", ""),
        phase=str(getattr(_attr(event, "phase"), "value", "opened")),
        priority=str(getattr(_attr(event, "priority"), "value", "informational")),
        category=_attr(event, "category", ""),
        message_key=_attr(event, "message_key", ""),
        facts=_facts(_attr(event, "facts")),
        material_key=_attr(event, "material_key"),
        lap=_attr(event, "lap", 0),
        observed_at=_attr(event, "observed_at", 0.0),
    )


def _events(events: Any) -> EventsState:
    return EventsState(
        active_events=tuple(
            _active_event(item) for item in (_attr(events, "active_events", ()) or ())
        ),
        counters=_as_dict(_map(events, "counters")),
        muted=bool(_attr(events, "muted", False)),
        error=_attr(events, "error"),
        reset_seq=_attr(events, "reset_seq", 0),
    )


def _radio_message(message: Any) -> RadioMessage:
    return RadioMessage(
        message_id=_attr(message, "message_id", ""),
        alert_id=_attr(message, "alert_id"),
        event_id=_attr(message, "event_id"),
        priority=str(getattr(_attr(message, "priority"), "value", "informational")),
        language=_attr(message, "language", ""),
        text=_attr(message, "text", ""),
        source=str(getattr(_attr(message, "source"), "value", "template")),
        used_facts=tuple(_attr(message, "used_facts", ()) or ()),
        lap=_attr(message, "lap", 0),
        emitted_at=_attr(message, "emitted_at", 0.0),
        interrupt=bool(_attr(message, "interrupt", False)),
        latency_s=_attr(message, "latency_s"),
        llm_call_id=_attr(message, "llm_call_id"),
        query_id=_attr(message, "query_id"),
        kind=_attr(message, "kind"),
    )


def _radio(agent: Any) -> RadioState:
    return RadioState(
        messages=tuple(_radio_message(item) for item in (_attr(agent, "messages", ()) or ())),
        counters=_as_dict(_map(agent, "counters")),
        last_latency_s=_attr(agent, "last_latency_s"),
        error=_attr(agent, "error"),
    )


def _llm(agent: Any) -> LlmState:
    health = _attr(agent, "llm_status")
    status = _attr(health, "status", "disabled")
    return LlmState(
        status=str(getattr(status, "value", status) or "disabled"),
        model=_attr(health, "model"),
        latency_s=_attr(health, "latency_s"),
        checked_at=_attr(health, "checked_at"),
        error=_attr(health, "error"),
    )


def _answer(answer: Any) -> AnswerState:
    tool_result = _attr(answer, "tool_result")
    quality = _attr(tool_result, "quality")
    parameters = _attr(answer, "params", {}) or {}
    return AnswerState(
        query_id=_attr(answer, "query_id", ""),
        intent=str(getattr(_attr(answer, "intent"), "value", "unknown")),
        kind=str(getattr(_attr(answer, "kind"), "value", "unknown")),
        text=_attr(answer, "text", ""),
        message_key=_attr(answer, "message_key", ""),
        params=_plain_params(parameters),
        quality=(str(getattr(quality, "value", quality)) if quality is not None else None),
        facts=tuple(
            FactEntry(name=_attr(fact, "name", ""), value=_attr(fact, "value"))
            for fact in (_attr(tool_result, "facts", ()) or ())
        ),
        missing=tuple(_attr(tool_result, "missing", ()) or ()),
        stale=bool(_attr(tool_result, "stale", False)),
        latency_s=_attr(answer, "latency_s"),
        followup_pending=bool(_attr(answer, "followup_pending", False)),
    )


def answer_from_pilot(answer: PilotAnswer) -> AnswerState:
    """Proyecta una respuesta del piloto al contrato público."""
    return _answer(answer)


def _questions(pilot: Any) -> QuestionsState:
    recent = tuple(
        QuestionExchange(
            query=QueryState(
                query_id=_attr(_attr(exchange, "query"), "query_id", ""),
                text=_attr(_attr(exchange, "query"), "text", ""),
                language=_attr(_attr(exchange, "query"), "language", ""),
                received_at=_attr(_attr(exchange, "query"), "received_at", 0.0),
                source=_attr(_attr(exchange, "query"), "source", "console"),
            ),
            answer=_answer(_attr(exchange, "answer")),
        )
        for exchange in (_attr(pilot, "recent", ()) or ())
    )
    clarification = _attr(pilot, "pending_clarification")
    pending = None
    if clarification is not None:
        pending = ClarificationState(
            message_key=_attr(clarification, "message_key", ""),
            options=tuple(
                DriverOption(
                    car_index=_attr(option, "car_index", 0),
                    name=_attr(option, "name", ""),
                    race_number=_attr(option, "race_number"),
                    position=_attr(option, "position"),
                    team=_attr(option, "team"),
                )
                for option in (_attr(clarification, "options", ()) or ())
            ),
            expires_at=_attr(clarification, "expires_at", 0.0),
        )
    return QuestionsState(
        recent=recent,
        pending_clarification=pending,
        counters=_as_dict(_map(pilot, "counters")),
    )


def _voice(voice: Any) -> VoiceState:
    utterance = _attr(voice, "last_utterance")
    projected = None
    if utterance is not None:
        projected = UtteranceState(
            utterance_id=_attr(utterance, "utterance_id", ""),
            text=_attr(utterance, "text", ""),
            confidence=_attr(utterance, "confidence", 0.0),
            duration_s=_attr(utterance, "duration_s", 0.0),
            stt_s=_attr(utterance, "stt_s", 0.0),
            language=_attr(utterance, "language", ""),
        )
    state = _attr(voice, "state", "disabled")
    return VoiceState(
        state=str(getattr(state, "value", state) or "disabled"),
        muted=bool(_attr(voice, "muted", False)),
        volume=_attr(voice, "volume", 1.0),
        rate=_attr(voice, "rate", 1.0),
        queue_len=_attr(voice, "queue_len", 0),
        last_utterance=projected,
        last_spoken=_attr(voice, "last_spoken"),
        counters=_as_dict(_map(voice, "counters")),
        error=_attr(voice, "error"),
    )


def snapshot_from_session(port: SessionPort, *, now: float | None = None) -> Snapshot:
    """Compone un ``Snapshot`` a partir de las instantáneas del puerto.

    Tolerante a módulos caídos o campos ausentes: publica ``None`` o vacío.
    """
    stats = _call(port, "snapshot")
    race = _call(port, "race_snapshot")
    metrics = _call(port, "metrics_snapshot")
    strategy = _call(port, "strategy_snapshot")
    events = _call(port, "events_snapshot")
    agent = _call(port, "agent_snapshot")
    pilot = _call(port, "pilot_snapshot")
    voice = _call(port, "voice_snapshot")
    return Snapshot(
        connection=_connection(port, stats, now),
        session=_session(race),
        race=_race(race),
        metrics=_metrics(metrics),
        strategy=_strategy(strategy),
        events=_events(events),
        radio=_radio(agent),
        llm=_llm(agent),
        questions=_questions(pilot),
        voice=_voice(voice),
    )
