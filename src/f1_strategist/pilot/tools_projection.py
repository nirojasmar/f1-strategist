"""Herramienta de posición proyectada tras las paradas obligatorias (Fase 8, V19).

Proyecta la posición del piloto suponiendo que cada rival al que le falta la
parada obligatoria de compuestos la cumple de inmediato. La pérdida en boxes es
la misma para todos, no hay coche de seguridad y los rivales sin datos se tratan
como si no pararan. El resultado es siempre una estimación con rango: nunca una
certeza.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import MetricsConfig, StrategyConfig
from ..metrics.history import MetricInputs
from ..metrics.types import Quality
from ..race_state import CarSnapshot
from ..strategy.pace_model import canonical_compound
from ..strategy.pit_model import estimate_pit_loss
from ..strategy.tyre_options import MANDATORY_DRY_COMPOUNDS, WET_COMPOUNDS, WET_WEATHER
from .types import FactKind, Intent, RoutedQuery, ToolFact, ToolInputs, ToolResult

_RACE_SESSION_TYPES = frozenset({"race", "race_2", "race_3"})
_RETIRED_STATUS = frozenset({"retired", "inactive", "invalid"})
_NO_SAFETY_CAR = "no_safety_car"
# Compuestos con código real (C1..C5) cuyo nombre visual no llegó: no se pueden verificar.
_CODED_COMPOUNDS = frozenset({"c1", "c2", "c3", "c4", "c5"})

NOTE_NOT_A_RACE = "pilot.projection.not_a_race"
NOTE_SPRINT = "pilot.projection.sprint"
NOTE_SHORT_RACE = "pilot.projection.short_race"
NOTE_WET = "pilot.projection.wet"
NOTE_SAFETY_CAR = "pilot.projection.safety_car"
NOTE_NONE_PENDING = "pilot.projection.none_pending"
NOTE_DRIVER_RETIRED = "pilot.driver_retired"

MISSING_PLAYER = "projection.player"
MISSING_PLAYER_POSITION = "position"
MISSING_PLAYER_COMPOUNDS = "projection.player_compounds"
MISSING_PLAYER_GAP = "projection.player_gap"
MISSING_RIVAL_COMPOUNDS = "projection.rival_compounds"
MISSING_RIVAL_GAPS = "projection.rival_gaps"
MISSING_PIT_LOSS = "pit_loss_s"

ASSUMPTION_SAME_PIT_LOSS = "assumption.same_pit_loss"
ASSUMPTION_RIVALS_PIT_NOW = "assumption.rivals_pit_now"
ASSUMPTION_NO_SAFETY_CAR = "assumption.no_safety_car"
ASSUMPTION_UNKNOWN_RIVALS_DO_NOT_STOP = "assumption.unknown_rivals_do_not_stop"

_QUALITY_RANK: dict[Quality, int] = {
    Quality.OK: 0,
    Quality.LOW: 1,
    Quality.STALE: 2,
    Quality.INSUFFICIENT: 3,
    Quality.UNAVAILABLE: 4,
}


@dataclass(frozen=True, slots=True)
class _CarProjection:
    """Posición actual, tiempo con el líder y parada pendiente de un coche."""

    car_index: int
    position: int
    base_s: float
    pending_stop: bool


def _worst_quality(*qualities: Quality) -> Quality:
    return max(qualities, key=_QUALITY_RANK.__getitem__)


def _fact(
    name: str,
    value: float | int | str | bool | None,
    unit: str | None,
    kind: FactKind,
    quality: Quality,
) -> ToolFact:
    return ToolFact(name, value, unit, kind, quality)


def _result(
    inputs: ToolInputs,
    quality: Quality,
    *,
    facts: tuple[ToolFact, ...] = (),
    missing: tuple[str, ...] = (),
    notes: tuple[str, ...] = (),
) -> ToolResult:
    return ToolResult(
        intent=Intent.PROJECTED_POSITION,
        quality=quality,
        facts=facts,
        missing=missing,
        data_lap=inputs.state.current_lap,
        notes=notes,
    )


def _note(inputs: ToolInputs, note: str) -> ToolResult:
    return _result(inputs, Quality.INSUFFICIENT, notes=(note,))


def _known_compounds(inputs: ToolInputs, car: CarSnapshot) -> frozenset[str]:
    values: set[str] = set()
    for stint in inputs.history.stints_for(car.car_index):
        for raw in (stint.compound, stint.visual_compound):
            compound = canonical_compound(raw)
            if compound is not None:
                values.add(compound)
    for raw in (car.actual_tyre_compound, car.visual_tyre_compound):
        compound = canonical_compound(raw)
        if compound is not None:
            values.add(compound)
    if car.fitted_tyre is not None:
        for raw in (car.fitted_tyre.actual_tyre_compound, car.fitted_tyre.visual_tyre_compound):
            compound = canonical_compound(raw)
            if compound is not None:
                values.add(compound)
    return frozenset(values)


def _needs_stop(compounds: frozenset[str]) -> bool:
    return not bool(compounds & MANDATORY_DRY_COMPOUNDS)


def _leader_offset_s(car: CarSnapshot) -> float | None:
    if car.position == 1:
        return 0.0
    if car.delta_to_leader_ms is None:
        return None
    return car.delta_to_leader_ms / 1000.0


def _projected(
    cars: tuple[_CarProjection, ...],
    player_index: int,
    loss_s: float,
) -> int:
    ordered = sorted(
        cars,
        key=lambda car: (car.base_s + (loss_s if car.pending_stop else 0.0), car.position),
    )
    return next(rank for rank, car in enumerate(ordered, start=1) if car.car_index == player_index)


def _pit_loss(inputs: ToolInputs) -> tuple[float | None, float | None, Quality]:
    evaluation = inputs.strategy.evaluation
    if evaluation is not None and evaluation.pit_loss_s is not None:
        quality = evaluation.pit_loss_quality or Quality.OK
        return evaluation.pit_loss_s, evaluation.pit_loss_band_s, quality
    state = inputs.state
    metric_inputs = MetricInputs(
        state,
        inputs.history,
        inputs.metrics_config or MetricsConfig(),
        inputs.now,
        state.player_car_index if state.player_car_index is not None else 0,
        inputs.profile,
    )
    estimate = estimate_pit_loss(metric_inputs, inputs.strategy_config or StrategyConfig())
    return estimate.value_s, estimate.band_s, estimate.quality


def _is_wet(
    inputs: ToolInputs,
    compounds: dict[int, frozenset[str]],
) -> bool:
    weather = (inputs.state.session.weather or "").strip().lower()
    if weather in WET_WEATHER:
        return True
    return any(values & WET_COMPOUNDS for values in compounds.values())


def projected_position(routed: RoutedQuery, inputs: ToolInputs) -> ToolResult:
    """Herramienta de la intención ``PROJECTED_POSITION``."""
    del routed  # La pregunta no indica un rival: se proyecta todo el campo.
    state = inputs.state
    player = state.player_car
    if player is None:
        return _result(inputs, Quality.INSUFFICIENT, missing=(MISSING_PLAYER,))
    if player.result_status in _RETIRED_STATUS:
        return _result(
            inputs,
            Quality.INSUFFICIENT,
            missing=(MISSING_PLAYER,),
            notes=(NOTE_DRIVER_RETIRED,),
        )
    if player.position is None:
        return _result(inputs, Quality.INSUFFICIENT, missing=(MISSING_PLAYER_POSITION,))

    session = state.session
    session_type = (session.session_type or "").strip().lower()
    if session_type not in _RACE_SESSION_TYPES:
        return _note(inputs, NOTE_NOT_A_RACE)
    if session_type == "race" and any(
        "sprint_shootout" in item for item in session.weekend_structure
    ):
        return _note(inputs, NOTE_SPRINT)
    if session.total_laps is None:
        return _result(inputs, Quality.INSUFFICIENT, missing=("total_laps",))
    if session.total_laps < inputs.config.mandatory_rule_min_laps:
        return _note(inputs, NOTE_SHORT_RACE)

    active = tuple(
        car
        for car in state.cars
        if car.position is not None and car.result_status not in _RETIRED_STATUS
    )
    compounds = {car.car_index: _known_compounds(inputs, car) for car in active}
    if _is_wet(inputs, compounds):
        return _note(inputs, NOTE_WET)
    if session.safety_car_status not in (None, _NO_SAFETY_CAR):
        return _note(inputs, NOTE_SAFETY_CAR)

    player_compounds = compounds.get(player.car_index, frozenset())
    if not player_compounds:
        return _result(inputs, Quality.INSUFFICIENT, missing=(MISSING_PLAYER_COMPOUNDS,))

    missing: list[str] = []
    unknown_rivals = False
    cars: list[_CarProjection] = []
    for car in active:
        offset = _leader_offset_s(car)
        if offset is None:
            if car.car_index == player.car_index:
                return _result(inputs, Quality.INSUFFICIENT, missing=(MISSING_PLAYER_GAP,))
            if MISSING_RIVAL_GAPS not in missing:
                missing.append(MISSING_RIVAL_GAPS)
            continue
        pending = _needs_stop(compounds[car.car_index])
        if not compounds[car.car_index] or (compounds[car.car_index] <= _CODED_COMPOUNDS):
            unknown_rivals = True
            if MISSING_RIVAL_COMPOUNDS not in missing:
                missing.append(MISSING_RIVAL_COMPOUNDS)
            pending = False
        cars.append(
            _CarProjection(
                car_index=car.car_index,
                position=car.position if car.position is not None else 0,
                base_s=offset,
                pending_stop=pending,
            )
        )

    if not any(car.pending_stop for car in cars):
        quality = Quality.LOW if missing else Quality.OK
        projected = player.position
        facts = (
            _fact("position", projected, None, FactKind.MEASURED, Quality.OK),
            _fact("projected_position", projected, None, FactKind.ESTIMATED, quality),
            _fact("projected_position_low", projected, None, FactKind.ESTIMATED, quality),
            _fact("projected_position_high", projected, None, FactKind.ESTIMATED, quality),
            _fact("projection.pending_rivals", 0, None, FactKind.ESTIMATED, quality),
        )
        notes = (NOTE_NONE_PENDING,) if not missing else ()
        if unknown_rivals:
            notes += (ASSUMPTION_UNKNOWN_RIVALS_DO_NOT_STOP,)
        return _result(inputs, quality, facts=facts, missing=tuple(missing), notes=notes)

    pit_loss_s, band_s, pit_quality = _pit_loss(inputs)
    if pit_loss_s is None:
        return _result(inputs, Quality.INSUFFICIENT, missing=(MISSING_PIT_LOSS,))
    band = band_s if band_s is not None else 0.0
    player_index = player.car_index
    entry_tuple = tuple(cars)
    projected = _projected(entry_tuple, player_index, pit_loss_s)
    low = _projected(entry_tuple, player_index, max(0.0, pit_loss_s - band))
    high = _projected(entry_tuple, player_index, pit_loss_s + band)
    low, high = min(low, high), max(low, high)
    pending_rivals = sum(1 for car in cars if car.car_index != player_index and car.pending_stop)
    quality = _worst_quality(pit_quality, Quality.LOW if missing else Quality.OK)

    facts = (
        _fact("position", player.position, None, FactKind.MEASURED, Quality.OK),
        _fact("projected_position", projected, None, FactKind.ESTIMATED, quality),
        _fact("projected_position_low", low, None, FactKind.ESTIMATED, quality),
        _fact("projected_position_high", high, None, FactKind.ESTIMATED, quality),
        _fact("pit_loss_s", pit_loss_s, "s", FactKind.ESTIMATED, pit_quality),
        _fact(
            "projection.pending_rivals",
            pending_rivals,
            None,
            FactKind.ESTIMATED,
            quality,
        ),
    )
    notes = (
        ASSUMPTION_SAME_PIT_LOSS,
        ASSUMPTION_RIVALS_PIT_NOW,
        ASSUMPTION_NO_SAFETY_CAR,
    )
    if unknown_rivals:
        notes += (ASSUMPTION_UNKNOWN_RIVALS_DO_NOT_STOP,)
    return _result(inputs, quality, facts=facts, missing=tuple(missing), notes=notes)


__all__ = [
    "ASSUMPTION_NO_SAFETY_CAR",
    "ASSUMPTION_RIVALS_PIT_NOW",
    "ASSUMPTION_SAME_PIT_LOSS",
    "ASSUMPTION_UNKNOWN_RIVALS_DO_NOT_STOP",
    "NOTE_NONE_PENDING",
    "NOTE_NOT_A_RACE",
    "NOTE_SAFETY_CAR",
    "NOTE_SHORT_RACE",
    "NOTE_SPRINT",
    "NOTE_WET",
    "projected_position",
]
