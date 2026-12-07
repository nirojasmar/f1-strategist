from __future__ import annotations

from dataclasses import replace

import pytest

from f1_strategist.config import PilotConfig
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.history import LapHistorySnapshot, LapRecord
from f1_strategist.metrics.types import Quality
from f1_strategist.pilot.answers import compose_answer
from f1_strategist.pilot.entities import DriverDirectory
from f1_strategist.pilot.router import route
from f1_strategist.pilot.tools_target import target_lap_time
from f1_strategist.pilot.types import (
    EntityRef,
    FactKind,
    Intent,
    PilotQuery,
    RoutedQuery,
    ToolInputs,
    ToolResult,
)
from f1_strategist.race_state import CarSnapshot, RaceSessionSnapshot, RaceState
from f1_strategist.strategy.types import StrategySnapshot


def _car(
    car_index: int,
    name: str = "Rival",
    *,
    position: int = 5,
    delta_to_leader_ms: int | None = None,
    status: str | None = None,
    current_lap: int | None = 6,
    age: int | None = 0,
    sectors: tuple[int | None, int | None] = (None, None),
) -> CarSnapshot:
    return CarSnapshot(
        car_index,
        name=name,
        position=position,
        current_lap=current_lap,
        tyre_age_laps=age,
        actual_tyre_compound="medium",
        result_status=status,
        delta_to_leader_ms=delta_to_leader_ms,
        sector1_time_ms=sectors[0],
        sector2_time_ms=sectors[1],
    )


def _lap(
    car_index: int,
    lap_number: int,
    time_s: float = 90.0,
    *,
    valid: bool = True,
    sector1_s: float | None = None,
    sector2_s: float | None = None,
    sector3_s: float | None = None,
    tyre_age_start: int = 0,
) -> LapRecord:
    return LapRecord(
        car_index,
        lap_number,
        lap_time_s=time_s,
        valid=valid,
        closed=True,
        compound="medium",
        tyre_age_start=tyre_age_start,
        sector1_s=sector1_s,
        sector2_s=sector2_s,
        sector3_s=sector3_s,
    )


def _inputs(
    cars: tuple[CarSnapshot, ...],
    records: dict[int, tuple[LapRecord, ...]] | None = None,
    *,
    session_type: str = "race",
    total_laps: int = 20,
    current_lap: int = 6,
) -> ToolInputs:
    state = RaceState().snapshot()
    session = RaceSessionSnapshot(
        uid=1,
        session_type=session_type,
        track="Test",
        total_laps=total_laps,
        started=True,
        ended=False,
    )
    state = replace(
        state,
        session=session,
        cars=cars,
        player_car_index=0,
        current_lap=current_lap,
    )
    return ToolInputs(
        state=state,
        metrics=MetricsSnapshot(metrics={}),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(records=records or {}),
        config=PilotConfig(),
        now=10.0,
    )


def _routed(
    car_index: int | None = 1,
    *,
    text: str = "¿Qué crono necesito para alcanzar a Rival?",
    reason: str | None = None,
    normalized: str | None = None,
) -> RoutedQuery:
    entities = (EntityRef("Rival", car_index=car_index, reason=reason),)
    query = PilotQuery(query_id="q1", text=text, language="es", received_at=1.0)
    return RoutedQuery(
        query,
        Intent.TARGET_LAP_TIME,
        0.9,
        entities=entities,
        normalized_text=normalized if normalized is not None else text.lower(),
    )


def _fact(result: ToolResult, name: str) -> object:
    return next(fact.value for fact in result.facts if fact.name == name)


def _has_fact(result: ToolResult, name: str) -> bool:
    return any(fact.name == name for fact in result.facts)


def _race_inputs(
    *,
    player_delta: int | None = 10_000,
    rival_delta: int | None = 5_000,
    rival_times: tuple[float, ...] = (91.0, 90.5, 90.5, 90.5),
) -> ToolInputs:
    player = _car(0, "Adrian Vance", position=5, delta_to_leader_ms=player_delta, age=5)
    rival = _car(1, "Leo Marchetti", position=4, delta_to_leader_ms=rival_delta, age=5)
    records = {
        0: (
            _lap(0, 1, 89.5, tyre_age_start=0),
            _lap(0, 2, 91.0, tyre_age_start=1),
            _lap(0, 3, 90.0, tyre_age_start=2),
            _lap(0, 4, 90.0, tyre_age_start=3),
            _lap(0, 5, 90.0, tyre_age_start=4),
        ),
        1: tuple(
            _lap(1, index + 1, time, tyre_age_start=index) for index, time in enumerate(rival_times)
        ),
    }
    return _inputs((player, rival), records)


def test_race_target_is_closed_form_estimate() -> None:
    result = target_lap_time(_routed(1), _race_inputs())

    assert result.intent is Intent.TARGET_LAP_TIME
    assert result.quality is Quality.OK
    assert _fact(result, "target.rival.pace_s") == pytest.approx(90.5)
    assert _fact(result, "target.interval_s") == pytest.approx(5.0)
    assert _fact(result, "target.horizon_laps") == 5
    assert _fact(result, "target.lap_time_s") == pytest.approx(89.5)
    assert _fact(result, "target.player.pace_s") == pytest.approx(90.0)
    assert _fact(result, "target.player.best_lap_s") == pytest.approx(89.5)
    assert _fact(result, "target.viable") is True
    assert result.missing == ()


def test_slower_rival_makes_the_target_achievable() -> None:
    result = target_lap_time(_routed(1), _race_inputs(rival_times=(92, 91, 91, 91)))

    assert _fact(result, "target.lap_time_s") == pytest.approx(90.0)
    assert _fact(result, "target.viable") is True


def test_faster_rival_makes_the_target_unachievable() -> None:
    result = target_lap_time(_routed(1), _race_inputs(rival_times=(89, 88.5, 88.5, 88.5)))

    assert _fact(result, "target.lap_time_s") == pytest.approx(87.5)
    assert _fact(result, "target.viable") is False


def test_explicit_horizon_overrides_the_default() -> None:
    result = target_lap_time(
        _routed(1, normalized="que crono necesito para alcanzar a rival en 3 vueltas"),
        _race_inputs(),
    )

    assert _fact(result, "target.horizon_laps") == 3
    assert _fact(result, "target.lap_time_s") == pytest.approx(90.5 - 5.0 / 3)


def test_horizon_is_clamped_to_laps_remaining() -> None:
    result = target_lap_time(
        _routed(1, normalized="que crono necesito en 10 vueltas"),
        _inputs(
            (
                _car(0, "Adrian Vance", position=5, delta_to_leader_ms=10_000, age=3),
                _car(1, "Leo Marchetti", position=4, delta_to_leader_ms=5_000, age=3),
            ),
            {
                0: (
                    _lap(0, 1, 89.5, tyre_age_start=0),
                    _lap(0, 2, 90.0, tyre_age_start=1),
                    _lap(0, 3, 90.0, tyre_age_start=2),
                ),
                1: (
                    _lap(1, 1, 90.5, tyre_age_start=0),
                    _lap(1, 2, 90.5, tyre_age_start=1),
                    _lap(1, 3, 90.5, tyre_age_start=2),
                ),
            },
            total_laps=10,
            current_lap=7,
        ),
    )

    assert _fact(result, "target.horizon_laps") == 4
    assert _fact(result, "target.lap_time_s") == pytest.approx(90.5 - 5.0 / 4)


def test_without_rival_clean_laps_there_is_insufficient_data() -> None:
    inputs = _race_inputs(rival_times=(91.0, 90.0))
    records = dict(inputs.history.records)
    records[1] = (_lap(1, 1, 91.0, valid=False), _lap(1, 2, 90.0, valid=False))
    inputs = replace(inputs, history=LapHistorySnapshot(records=records))

    result = target_lap_time(_routed(1), inputs)

    assert result.quality is Quality.INSUFFICIENT
    assert "target.rival.pace_s" in result.missing


def test_without_interval_there_is_insufficient_data() -> None:
    result = target_lap_time(_routed(1), _race_inputs(player_delta=None, rival_delta=None))

    assert result.quality is Quality.INSUFFICIENT
    assert "target.interval_s" in result.missing


def test_unresolved_rival_reports_unknown_driver() -> None:
    result = target_lap_time(_routed(None, reason="driver_not_found"), _race_inputs())

    assert result.quality is Quality.INSUFFICIENT
    assert result.missing == ("target.rival",)
    assert result.notes == ("pilot.driver_unknown",)


def test_retired_rival_is_unavailable() -> None:
    inputs = _race_inputs()
    cars = tuple(
        replace(car, result_status="retired") if car.car_index == 1 else car
        for car in inputs.state.cars
    )
    inputs = replace(inputs, state=replace(inputs.state, cars=cars))

    result = target_lap_time(_routed(1), inputs)

    assert result.quality is Quality.UNAVAILABLE
    assert result.notes == ("pilot.driver_retired",)


def test_qualifying_uses_rival_best_lap_and_sector_deltas() -> None:
    player = _car(0, "Adrian Vance", position=5, current_lap=3)
    rival = _car(1, "Leo Marchetti", position=4, current_lap=3)
    records = {
        0: (_lap(0, 1, 88.4, sector1_s=28.2, sector2_s=31.0, sector3_s=29.2),),
        1: (_lap(1, 1, 88.0, sector1_s=28.0, sector2_s=31.0, sector3_s=29.0),),
    }

    result = target_lap_time(
        _routed(1), _inputs((player, rival), records, session_type="qualifying_1")
    )

    assert result.quality is Quality.OK
    target = next(fact for fact in result.facts if fact.name == "target.lap_time_s")
    assert target.kind is FactKind.MEASURED
    assert _fact(result, "target.lap_time_s") == pytest.approx(88.0)
    assert _fact(result, "target.player.best_lap_s") == pytest.approx(88.4)
    assert _fact(result, "target.qualifying.delta_s") == pytest.approx(0.4)
    assert _fact(result, "target.sector1_delta_s") == pytest.approx(0.2)
    assert _fact(result, "target.sector2_delta_s") == pytest.approx(0.0)
    assert _fact(result, "target.sector3_delta_s") == pytest.approx(0.2)


def test_qualifying_without_own_lap_is_partial() -> None:
    rival = _car(1, "Leo Marchetti", position=4, current_lap=2)
    records = {1: (_lap(1, 1, 88.0),)}

    result = target_lap_time(
        _routed(1), _inputs((_car(0, current_lap=2), rival), records, session_type="practice_1")
    )

    assert result.quality is Quality.LOW
    assert "target.player.best_lap_s" in result.missing
    assert _has_fact(result, "target.lap_time_s")


def test_real_router_resolves_sample_25_piastri() -> None:
    cars = (
        _car(0, "Adrian Vance", position=4, delta_to_leader_ms=10_000),
        _car(1, "Oscar Piastri", position=1),
    )
    inputs = _inputs(cars)
    drivers = DriverDirectory.from_state(inputs.state)

    routed = route(
        "¿Qué crono necesito para alcanzar a Piastri?",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )

    assert routed.intent is Intent.TARGET_LAP_TIME
    assert routed.entities[0].car_index == 1


def test_ambiguous_rival_asks_for_clarification() -> None:
    cars = (
        _car(0, "Adrian Vance", position=4, delta_to_leader_ms=10_000),
        _car(1, "Leo Marchetti", position=2, delta_to_leader_ms=5_000),
        _car(2, "Leo Marchand", position=3, delta_to_leader_ms=7_000),
    )
    inputs = _inputs(cars)
    drivers = DriverDirectory.from_state(inputs.state)

    routed = route(
        "¿Qué crono necesito para alcanzar a Leo?",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )

    assert routed.intent is Intent.TARGET_LAP_TIME
    assert routed.clarification is not None


def test_leader_has_zero_gap_and_can_be_targeted() -> None:
    player = _car(0, "Adrian Vance", position=2, delta_to_leader_ms=5_000, age=5)
    leader = _car(1, "Leader", position=1, delta_to_leader_ms=None, age=5)
    records = {
        0: (_lap(0, 1, 90.0, tyre_age_start=0), _lap(0, 2, 90.0, tyre_age_start=1)),
        1: (_lap(1, 1, 89.0, tyre_age_start=0), _lap(1, 2, 89.0, tyre_age_start=1)),
    }

    result = target_lap_time(_routed(1), _inputs((player, leader), records))

    assert result.quality is Quality.OK
    assert _fact(result, "target.interval_s") == pytest.approx(5.0)
    assert _fact(result, "target.lap_time_s") == pytest.approx(88.0)


def test_rival_already_behind_is_answered_explicitly() -> None:
    player = _car(0, "Adrian Vance", position=2, delta_to_leader_ms=5_000, age=5)
    rival = _car(1, "Rival", position=6, delta_to_leader_ms=20_000, age=5)
    records = {
        0: (_lap(0, 1, 90.0), _lap(0, 2, 90.0)),
        1: (_lap(1, 1, 90.0), _lap(1, 2, 90.0)),
    }

    result = target_lap_time(_routed(1), _inputs((player, rival), records))

    assert result.quality is Quality.OK
    assert result.notes == ("pilot.target.already_ahead",)
    assert not _has_fact(result, "target.lap_time_s")


def test_degradation_assumption_only_appears_in_race() -> None:
    race = target_lap_time(_routed(1), _race_inputs())
    player = _car(0, "Adrian Vance", position=2, current_lap=3)
    rival = _car(1, "Leo Marchetti", position=1, current_lap=3)
    records = {
        0: (_lap(0, 1, 88.4),),
        1: (_lap(1, 1, 88.0),),
    }
    qualifying = target_lap_time(
        _routed(1), _inputs((player, rival), records, session_type="qualifying_1")
    )

    race_text = compose_answer(_routed(1), race, language="es", cfg=PilotConfig()).text
    qualifying_text = compose_answer(_routed(1), qualifying, language="es", cfg=PilotConfig()).text

    assert "degradación" in race_text.lower()
    assert "degradación" not in qualifying_text.lower()


def test_catch_horizon_laps_is_configurable() -> None:
    inputs = replace(_race_inputs(), config=PilotConfig(catch_horizon_laps=3))
    routed = _routed(1, normalized="que crono necesito para alcanzar a rival")

    result = target_lap_time(routed, inputs)

    assert _fact(result, "target.horizon_laps") == 3


def test_unknown_session_type_is_insufficient() -> None:
    inputs = _race_inputs()
    inputs = replace(
        inputs,
        state=replace(inputs.state, session=replace(inputs.state.session, session_type=None)),
    )

    result = target_lap_time(_routed(1), inputs)

    assert result.quality is Quality.INSUFFICIENT
    assert result.missing == ("target.session_type",)
