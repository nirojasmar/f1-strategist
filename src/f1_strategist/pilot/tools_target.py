"""Crono objetivo frente a un rival (Fase 8, V21).

En carrera calcula el crono medio por vuelta necesario para cerrar el intervalo
actual en un horizonte de vueltas. En clasificación y práctica devuelve la mejor
vuelta del rival como tiempo a batir. El cálculo es puro y no lee el reloj.
"""

from __future__ import annotations

import re
from statistics import fmean

from ..metrics.history import LapRecord
from ..metrics.types import Quality
from ..race_state import CarSnapshot, RaceStateSnapshot
from .tools_compare import (
    _clean_lap_times,
    _metric_inputs,
    _rival_index,
    unresolved_reference_note,
)
from .types import (
    FactKind,
    Intent,
    RoutedQuery,
    ToolFact,
    ToolInputs,
    ToolResult,
)

_RACE_SESSION_TYPES = frozenset({"race", "race_2", "race_3"})
_RETIRED_STATUS = frozenset({"retired", "inactive", "invalid"})
_MIN_CLEAN_LAPS = 2
_HORIZON_PATTERN = re.compile(r"\b(\d{1,2})\s+vueltas?\b")
_SECTOR_FIELDS = ("sector1_s", "sector2_s", "sector3_s")

_MISSING_PLAYER = "target.player"
_MISSING_RIVAL = "target.rival"
_MISSING_RIVAL_PACE = "target.rival.pace_s"
_MISSING_RIVAL_BEST = "target.rival.best_lap_s"
_MISSING_INTERVAL = "target.interval_s"
_MISSING_HORIZON = "target.horizon_laps"
_MISSING_PLAYER_PACE = "target.player.pace_s"
_MISSING_PLAYER_BEST = "target.player.best_lap_s"

_NOTE_DRIVER_UNKNOWN = "pilot.driver_unknown"
_NOTE_DRIVER_RETIRED = "pilot.driver_retired"
_NOTE_ALREADY_AHEAD = "pilot.target.already_ahead"
_NOTE_OUT_OF_RANGE = "pilot.target.out_of_range"
# Marca para que el compositor añada el supuesto solo en carrera (V21).
ASSUMPTION_CONSTANT_DEGRADATION = "assumption.constant_degradation"


def _fact(
    name: str, value: float | int | str | bool | None, unit: str | None, kind: FactKind
) -> ToolFact:
    return ToolFact(name, value, unit, kind, Quality.OK)


def _result(
    quality: Quality,
    facts: tuple[ToolFact, ...],
    missing: tuple[str, ...],
    inputs: ToolInputs,
    notes: tuple[str, ...] = (),
) -> ToolResult:
    return ToolResult(
        Intent.TARGET_LAP_TIME,
        quality,
        facts=facts,
        missing=missing,
        data_lap=inputs.state.current_lap,
        notes=notes,
    )


def _car_name(car: CarSnapshot) -> tuple[ToolFact, ...]:
    if car.name is None:
        return ()
    return (_fact("target.rival.name", car.name, None, FactKind.MEASURED),)


def _best_lap(records: tuple[LapRecord, ...], car: CarSnapshot) -> LapRecord | None:
    candidates = [
        record
        for record in records
        if record.closed
        and record.lap_time_s is not None
        and record.valid is not False
        and not record.pit_entry
        and not record.pit_exit
        and (car.current_lap is None or record.lap_number <= car.current_lap)
    ]
    return min(candidates, key=lambda record: record.lap_time_s or 0.0, default=None)


def _leader_offset_ms(car: CarSnapshot) -> float | None:
    """Tiempo con el líder; el primero siempre está a cero (su delta llega como None)."""
    if car.position == 1:
        return 0.0
    if car.delta_to_leader_ms is None:
        return None
    return float(car.delta_to_leader_ms)


def _interval_s(player: CarSnapshot, rival: CarSnapshot) -> float | None:
    player_ms = _leader_offset_ms(player)
    rival_ms = _leader_offset_ms(rival)
    if player_ms is None or rival_ms is None:
        return None
    return (player_ms - rival_ms) / 1000.0


def _laps_remaining(state: RaceStateSnapshot) -> int | None:
    if state.session.ended is True:
        return 0
    if state.session.total_laps is None or state.current_lap is None:
        return None
    return max(state.session.total_laps - state.current_lap + 1, 0)


def _horizon(normalized_text: str, default: int, laps_remaining: int | None) -> int | None:
    """Vueltas del horizonte: las que diga la pregunta o el ajuste, acotadas."""
    match = _HORIZON_PATTERN.search(normalized_text)
    horizon = int(match.group(1)) if match is not None else default
    horizon = max(horizon, 1)
    if laps_remaining is None:
        return horizon
    if laps_remaining <= 0:
        return None
    return min(horizon, laps_remaining)


def _race_result(routed: RoutedQuery, inputs: ToolInputs, rival: CarSnapshot) -> ToolResult:
    metric_inputs = _metric_inputs(inputs)
    cars = {car.car_index: car for car in inputs.state.cars}
    player = cars.get(metric_inputs.car_index)
    if player is None:
        return _result(Quality.UNAVAILABLE, (), (_MISSING_PLAYER,), inputs)

    rival_index = rival.car_index
    missing: list[str] = []
    rival_clean = _clean_lap_times(metric_inputs, rival_index)
    if len(rival_clean) < _MIN_CLEAN_LAPS:
        missing.append(_MISSING_RIVAL_PACE)
    interval = _interval_s(player, rival)
    if interval is not None and interval <= 0:
        facts = [
            *_car_name(rival),
            _fact(_MISSING_INTERVAL, interval, "s", FactKind.MEASURED),
        ]
        return _result(Quality.OK, tuple(facts), (), inputs, notes=(_NOTE_ALREADY_AHEAD,))
    if interval is None:
        missing.append(_MISSING_INTERVAL)
    horizon = _horizon(
        routed.normalized_text,
        inputs.config.catch_horizon_laps,
        _laps_remaining(inputs.state),
    )
    if horizon is None:
        missing.append(_MISSING_HORIZON)
    if missing:
        return _result(Quality.INSUFFICIENT, _car_name(rival), tuple(missing), inputs)

    assert interval is not None and horizon is not None
    rival_pace = fmean(rival_clean)
    target = rival_pace - interval / horizon
    if target <= 0:
        return _result(
            Quality.LOW,
            (
                *_car_name(rival),
                _fact("target.rival.pace_s", rival_pace, "s/lap", FactKind.ESTIMATED),
                _fact(_MISSING_INTERVAL, interval, "s", FactKind.MEASURED),
                _fact(_MISSING_HORIZON, horizon, "laps", FactKind.ESTIMATED),
                _fact("target.viable", False, None, FactKind.ESTIMATED),
            ),
            (),
            inputs,
            notes=(_NOTE_OUT_OF_RANGE,),
        )
    facts = [
        *_car_name(rival),
        _fact("target.rival.pace_s", rival_pace, "s/lap", FactKind.ESTIMATED),
        _fact(_MISSING_INTERVAL, interval, "s", FactKind.MEASURED),
        _fact(_MISSING_HORIZON, horizon, "laps", FactKind.ESTIMATED),
        _fact("target.lap_time_s", target, "s", FactKind.ESTIMATED),
    ]

    own_clean = _clean_lap_times(metric_inputs, metric_inputs.car_index)
    if len(own_clean) >= _MIN_CLEAN_LAPS:
        facts.append(_fact(_MISSING_PLAYER_PACE, fmean(own_clean), "s/lap", FactKind.ESTIMATED))
    else:
        missing.append(_MISSING_PLAYER_PACE)

    own_best = _best_lap(inputs.history.records_for(metric_inputs.car_index), player)
    if own_best is not None and own_best.lap_time_s is not None:
        facts.append(_fact(_MISSING_PLAYER_BEST, own_best.lap_time_s, "s", FactKind.MEASURED))
        facts.append(
            _fact("target.viable", target >= own_best.lap_time_s, None, FactKind.ESTIMATED)
        )
    else:
        missing.append(_MISSING_PLAYER_BEST)

    quality = Quality.LOW if missing else Quality.OK
    return _result(
        quality,
        tuple(facts),
        tuple(missing),
        inputs,
        notes=(ASSUMPTION_CONSTANT_DEGRADATION,),
    )


def _qualifying_result(inputs: ToolInputs, rival: CarSnapshot) -> ToolResult:
    cars = {car.car_index: car for car in inputs.state.cars}
    player = cars.get(inputs.state.player_car_index or 0)
    rival_best = _best_lap(inputs.history.records_for(rival.car_index), rival)
    if rival_best is None or rival_best.lap_time_s is None:
        return _result(Quality.INSUFFICIENT, _car_name(rival), (_MISSING_RIVAL_BEST,), inputs)

    facts = [
        *_car_name(rival),
        _fact("target.lap_time_s", rival_best.lap_time_s, "s", FactKind.MEASURED),
    ]
    missing: list[str] = []
    own_best = None
    if player is not None:
        own_best = _best_lap(inputs.history.records_for(player.car_index), player)
    if own_best is not None and own_best.lap_time_s is not None:
        facts.append(_fact(_MISSING_PLAYER_BEST, own_best.lap_time_s, "s", FactKind.MEASURED))
        facts.append(
            _fact(
                "target.qualifying.delta_s",
                own_best.lap_time_s - rival_best.lap_time_s,
                "s",
                FactKind.MEASURED,
            )
        )
        for index, field in enumerate(_SECTOR_FIELDS, start=1):
            rival_sector = getattr(rival_best, field)
            own_sector = getattr(own_best, field)
            if rival_sector is not None and own_sector is not None:
                facts.append(
                    _fact(
                        f"target.sector{index}_delta_s",
                        own_sector - rival_sector,
                        "s",
                        FactKind.MEASURED,
                    )
                )
    else:
        missing.append(_MISSING_PLAYER_BEST)

    quality = Quality.LOW if missing else Quality.OK
    return _result(quality, tuple(facts), tuple(missing), inputs)


def target_lap_time(routed: RoutedQuery, inputs: ToolInputs) -> ToolResult:
    """Crono a batir en carrera o en clasificación/práctica frente a un rival."""
    player_index = inputs.state.player_car_index
    if player_index is None:
        return _result(Quality.UNAVAILABLE, (), (_MISSING_PLAYER,), inputs)

    note = unresolved_reference_note(routed)
    if note is not None:
        return _result(Quality.INSUFFICIENT, (), (_MISSING_RIVAL,), inputs, notes=(note,))

    rival_index = _rival_index(routed, player_index)
    if rival_index is None:
        return _result(Quality.INSUFFICIENT, (), (_MISSING_RIVAL,), inputs)

    cars = {car.car_index: car for car in inputs.state.cars}
    rival = cars.get(rival_index)
    if rival is None:
        return _result(
            Quality.INSUFFICIENT,
            (),
            (_MISSING_RIVAL,),
            inputs,
            notes=(_NOTE_DRIVER_UNKNOWN,),
        )

    if rival.result_status in _RETIRED_STATUS:
        return _result(
            Quality.UNAVAILABLE,
            _car_name(rival),
            (),
            inputs,
            notes=(_NOTE_DRIVER_RETIRED,),
        )

    raw_session_type = inputs.state.session.session_type
    if raw_session_type is None:
        return _result(Quality.INSUFFICIENT, (), ("target.session_type",), inputs)
    session_type = raw_session_type.strip().lower()
    if session_type in _RACE_SESSION_TYPES:
        return _race_result(routed, inputs, rival)
    return _qualifying_result(inputs, rival)


__all__ = ["target_lap_time"]
