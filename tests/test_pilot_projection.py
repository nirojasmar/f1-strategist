from __future__ import annotations

from dataclasses import replace
from typing import cast

from f1_strategist.config import PilotConfig, StrategyConfig
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.history import LapHistorySnapshot, LapRecord, TyreStint
from f1_strategist.metrics.types import Quality
from f1_strategist.pilot.entities import DriverDirectory
from f1_strategist.pilot.router import route
from f1_strategist.pilot.tools_projection import (
    NOTE_NONE_PENDING,
    NOTE_NOT_A_RACE,
    NOTE_SAFETY_CAR,
    NOTE_SHORT_RACE,
    NOTE_SPRINT,
    NOTE_WET,
    projected_position,
)
from f1_strategist.pilot.types import (
    Intent,
    PilotQuery,
    RoutedQuery,
    ToolInputs,
    ToolResult,
)
from f1_strategist.race_state import CarSnapshot, RaceState
from f1_strategist.strategy.types import StrategySnapshot


class _Drivers(DriverDirectory):
    """Directorio vacío: no hay pilotos que resolver."""


def _car(
    car_index: int,
    name: str = "Rival",
    *,
    position: int = 5,
    compound: str | None = "medium",
    status: str | None = None,
    delta_to_leader_s: float | None = None,
    current_lap: int = 10,
) -> CarSnapshot:
    return CarSnapshot(
        car_index,
        name=name,
        position=position,
        current_lap=current_lap,
        actual_tyre_compound=compound,
        result_status=status,
        delta_to_leader_ms=(
            None if delta_to_leader_s is None else round(delta_to_leader_s * 1000.0)
        ),
    )


def _lap(
    car_index: int,
    lap_number: int,
    *,
    compound: str = "medium",
) -> LapRecord:
    return LapRecord(
        car_index,
        lap_number,
        lap_time_s=90.0,
        valid=True,
        closed=True,
        compound=compound,
        tyre_age_start=0,
        tyre_age_end=1,
    )


def _inputs(
    cars: tuple[CarSnapshot, ...],
    *,
    player_index: int = 0,
    current_lap: int = 10,
    session_type: str = "race",
    total_laps: int | None = 20,
    weather: str = "dry",
    weekend_structure: tuple[str, ...] = (),
    safety_car_status: str | None = None,
    records: dict[int, tuple[LapRecord, ...]] | None = None,
    stints: dict[int, tuple[TyreStint, ...]] | None = None,
    strategy_config: StrategyConfig | None = None,
) -> ToolInputs:
    state = RaceState().snapshot()
    session = replace(
        state.session,
        session_type=session_type,
        total_laps=total_laps,
        weather=weather,
        weekend_structure=weekend_structure,
        safety_car_status=safety_car_status,
    )
    state = replace(
        state,
        session=session,
        cars=cars,
        player_car_index=player_index,
        current_lap=current_lap,
    )
    return ToolInputs(
        state=state,
        metrics=MetricsSnapshot(metrics={}),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(records=records or {}, tyre_stints=stints or {}),
        config=PilotConfig(),
        now=10.0,
        strategy_config=strategy_config,
    )


def _routed() -> RoutedQuery:
    query = PilotQuery(
        query_id="q1",
        text="¿Cuál es mi posición real?",
        language="es",
        received_at=1.0,
    )
    return RoutedQuery(query, Intent.PROJECTED_POSITION, 0.99)


def _fact(result: ToolResult, name: str) -> object:
    return next(fact.value for fact in result.facts if fact.name == name)


def _has_fact(result: ToolResult, name: str) -> bool:
    return any(fact.name == name for fact in result.facts)


def _loss_config() -> StrategyConfig:
    return StrategyConfig(pit_loss_override_s=20.0, pit_loss_band_s=3.0)


def test_mixed_field_matches_manual_calculation() -> None:
    cars = (
        _car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound="medium"),
        _car(2, "Rival", position=3, compound="soft", delta_to_leader_s=8.0),
        _car(3, "Rival", position=4, compound="hard", delta_to_leader_s=24.0),
    )

    result = projected_position(_routed(), _inputs(cars, strategy_config=_loss_config()))

    assert result.intent is Intent.PROJECTED_POSITION
    assert result.quality is Quality.OK
    assert _fact(result, "position") == 2
    assert _fact(result, "projected_position") == 3
    assert _fact(result, "projected_position_low") == 2
    assert _fact(result, "projected_position_high") == 3
    assert _fact(result, "pit_loss_s") == 20.0
    assert _fact(result, "projection.pending_rivals") == 1
    assert result.missing == ()
    assert set(result.notes) == {
        "assumption.same_pit_loss",
        "assumption.rivals_pit_now",
        "assumption.no_safety_car",
    }


def test_no_pending_stops_keeps_current_position() -> None:
    cars = (
        _car(0, "Player", position=2, compound="medium", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound="hard"),
    )

    result = projected_position(_routed(), _inputs(cars, strategy_config=_loss_config()))

    assert result.quality is Quality.OK
    assert result.notes == (NOTE_NONE_PENDING,)
    assert _fact(result, "projected_position") == 2
    assert _fact(result, "projected_position_low") == 2
    assert _fact(result, "projected_position_high") == 2
    assert _fact(result, "projection.pending_rivals") == 0


def test_player_compound_history_removes_pending_stop() -> None:
    cars = (
        _car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound="hard"),
    )
    stints = {0: (TyreStint(compound="medium", start_lap=1, end_lap=5),)}

    result = projected_position(
        _routed(),
        _inputs(cars, stints=stints, strategy_config=_loss_config()),
    )

    assert result.quality is Quality.OK
    assert result.notes == (NOTE_NONE_PENDING,)
    assert "projection.player_compounds" not in result.missing
    assert _fact(result, "projected_position") == 2


def test_unknown_rival_compounds_are_reported_and_not_pitting() -> None:
    cars = (
        _car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound=None),
    )

    result = projected_position(_routed(), _inputs(cars, strategy_config=_loss_config()))

    assert result.quality is Quality.LOW
    assert "projection.rival_compounds" in result.missing
    assert "assumption.unknown_rivals_do_not_stop" in result.notes
    assert _fact(result, "projected_position") == 2


def test_missing_pit_loss_is_insufficient() -> None:
    cars = (
        _car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound="medium"),
    )

    result = projected_position(_routed(), _inputs(cars))

    assert result.quality is Quality.INSUFFICIENT
    assert "pit_loss_s" in result.missing


def test_non_race_session_explains_rule_does_not_apply() -> None:
    cars = (_car(0, "Player", position=2, compound="soft"),)

    result = projected_position(
        _routed(),
        _inputs(cars, session_type="qualifying", strategy_config=_loss_config()),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_NOT_A_RACE,)


def test_short_race_explains_rule_does_not_apply() -> None:
    cars = (_car(0, "Player", position=2, compound="soft"),)

    result = projected_position(
        _routed(),
        _inputs(cars, total_laps=5, strategy_config=_loss_config()),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_SHORT_RACE,)


def test_wet_weather_explains_rule_does_not_apply() -> None:
    cars = (_car(0, "Player", position=2, compound="medium"),)

    result = projected_position(
        _routed(),
        _inputs(cars, weather="light_rain", strategy_config=_loss_config()),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_WET,)


def test_intermediate_compound_explains_rule_does_not_apply() -> None:
    cars = (_car(0, "Player", position=2, compound="intermediate"),)

    result = projected_position(
        _routed(),
        _inputs(cars, strategy_config=_loss_config()),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_WET,)


def test_sprint_weekend_explains_rule_does_not_apply() -> None:
    cars = (_car(0, "Player", position=2, compound="soft"),)

    result = projected_position(
        _routed(),
        _inputs(
            cars,
            weekend_structure=("sprint_shootout_1", "race"),
            strategy_config=_loss_config(),
        ),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_SPRINT,)


def test_safety_car_explains_projection_not_possible() -> None:
    cars = (_car(0, "Player", position=2, compound="soft"),)

    result = projected_position(
        _routed(),
        _inputs(
            cars,
            safety_car_status="full_safety_car",
            strategy_config=_loss_config(),
        ),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == (NOTE_SAFETY_CAR,)


def test_sample_eleven_routes_to_projection_and_sample_twenty_three_does_not() -> None:
    drivers = _Drivers()

    routed = route(
        "¿Cuál es mi posición real?",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )
    estimated = route(
        "Posición estimada",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )

    assert routed.intent is Intent.PROJECTED_POSITION
    assert estimated.intent is Intent.GENERAL_RACE_STATE


def test_total_laps_unknown_is_insufficient_not_short_race() -> None:
    cars = (_car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),)

    result = projected_position(
        _routed(),
        _inputs(cars, total_laps=None, strategy_config=_loss_config()),
    )

    assert result.quality is Quality.INSUFFICIENT
    assert result.missing == ("total_laps",)
    assert NOTE_SHORT_RACE not in result.notes


def test_mandatory_rule_min_laps_is_configurable() -> None:
    cars = (_car(0, "Player", position=2, compound="soft", delta_to_leader_s=5.0),)
    inputs = replace(
        _inputs(cars, total_laps=8, strategy_config=_loss_config()),
        config=PilotConfig(mandatory_rule_min_laps=10),
    )

    short = projected_position(_routed(), inputs)
    long_enough = projected_position(
        _routed(),
        replace(
            inputs,
            state=replace(
                inputs.state,
                session=replace(inputs.state.session, total_laps=12),
            ),
        ),
    )

    assert short.notes == (NOTE_SHORT_RACE,)
    assert NOTE_SHORT_RACE not in long_enough.notes


def test_projected_range_never_inverts_with_pending_leader() -> None:
    cars = (
        _car(0, "Player", position=2, compound="medium", delta_to_leader_s=5.0),
        _car(1, "Leader", position=1, compound="soft"),
        _car(2, "Rival", position=3, compound="hard", delta_to_leader_s=10.0),
    )
    strategy = StrategyConfig(pit_loss_override_s=5.0, pit_loss_band_s=2.0)

    result = projected_position(_routed(), _inputs(cars, strategy_config=strategy))

    low = cast(int, _fact(result, "projected_position_low"))
    projected = cast(int, _fact(result, "projected_position"))
    high = cast(int, _fact(result, "projected_position_high"))
    assert low <= projected <= high
