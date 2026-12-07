from __future__ import annotations

from dataclasses import replace

from f1_strategist.config import PilotConfig
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.history import LapHistorySnapshot, LapRecord
from f1_strategist.metrics.types import Quality
from f1_strategist.pilot.entities import DriverDirectory
from f1_strategist.pilot.router import route
from f1_strategist.pilot.tools_lastpit import last_pit_status
from f1_strategist.pilot.types import (
    EntityRef,
    Intent,
    PilotQuery,
    RoutedQuery,
    ToolInputs,
    ToolResult,
)
from f1_strategist.race_state import CarSnapshot, RaceState
from f1_strategist.strategy.types import StrategySnapshot


def _car(
    car_index: int,
    name: str = "Rival",
    *,
    position: int = 5,
    stops: int | None = 1,
    compound: str | None = "medium",
    age: int | None = 2,
    status: str | None = None,
    pit_status: str | None = "none",
    current_lap: int | None = 6,
) -> CarSnapshot:
    return CarSnapshot(
        car_index,
        name=name,
        position=position,
        current_lap=current_lap,
        tyre_age_laps=age,
        actual_tyre_compound=compound,
        pit_stops=stops,
        result_status=status,
        pit_status=pit_status,
    )


def _lap(
    car_index: int,
    lap_number: int,
    time_s: float = 90.0,
    *,
    pit_entry: bool = False,
    pit_exit: bool = False,
    compound: str = "medium",
    tyre_age_end: int = 0,
) -> LapRecord:
    return LapRecord(
        car_index,
        lap_number,
        lap_time_s=time_s,
        valid=True,
        closed=True,
        compound=compound,
        tyre_age_start=0,
        tyre_age_end=tyre_age_end,
        pit_entry=pit_entry,
        pit_exit=pit_exit,
    )


def _inputs(
    cars: tuple[CarSnapshot, ...],
    records: dict[int, tuple[LapRecord, ...]] | None = None,
    *,
    player_index: int = 0,
    current_lap: int = 6,
) -> ToolInputs:
    state = RaceState().snapshot()
    state = replace(state, cars=cars, player_car_index=player_index, current_lap=current_lap)
    return ToolInputs(
        state=state,
        metrics=MetricsSnapshot(metrics={}),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(records=records or {}),
        config=PilotConfig(),
        now=10.0,
    )


def _routed(car_index: int | None = None) -> RoutedQuery:
    entities = (EntityRef("Piloto", car_index=car_index),) if car_index is not None else ()
    query = PilotQuery(query_id="q1", text="¿Hace cuánto paró?", language="es", received_at=1.0)
    return RoutedQuery(query, Intent.LAST_PIT_STATUS, 0.9, entities=entities)


def _fact(result: ToolResult, name: str) -> object:
    return next(fact.value for fact in result.facts if fact.name == name)


def _has_fact(result: ToolResult, name: str) -> bool:
    return any(fact.name == name for fact in result.facts)


def test_one_stop_reports_laps_minutes_and_current_tyres() -> None:
    car = _car(1, "Hugo Sterling")
    records = {
        1: (
            _lap(1, 1),
            _lap(1, 2, 100.0, pit_entry=True),
            _lap(1, 3, 95.0, pit_exit=True),
            _lap(1, 4),
            _lap(1, 5),
            _lap(1, 6),
        )
    }

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records))

    assert result.intent is Intent.LAST_PIT_STATUS
    assert result.quality is Quality.OK
    assert _fact(result, "last_pit.stops") == 1
    assert _fact(result, "last_pit.laps_since_exit") == 3
    assert _fact(result, "last_pit.elapsed_min") == 4.5
    assert _fact(result, "last_pit.compound") == "medium"
    assert _fact(result, "last_pit.tyre_age_laps") == 2
    assert _fact(result, "last_pit.in_pit") is False
    assert result.missing == ()


def test_two_stops_uses_the_last_exit() -> None:
    car = _car(1, "Hugo Sterling", stops=2, current_lap=8)
    records = {
        1: (
            _lap(1, 1),
            _lap(1, 2, pit_entry=True),
            _lap(1, 3, pit_exit=True),
            _lap(1, 4),
            _lap(1, 5, pit_entry=True),
            _lap(1, 6, pit_exit=True),
            _lap(1, 7),
            _lap(1, 8),
        )
    }

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records, current_lap=8))

    assert result.quality is Quality.OK
    assert _fact(result, "last_pit.stops") == 2
    assert _fact(result, "last_pit.laps_since_exit") == 2
    assert _fact(result, "last_pit.elapsed_min") == 3.0


def test_driver_in_pit_now_does_not_invent_laps_since_exit() -> None:
    car = _car(1, "Hugo Sterling", pit_status="pitting", current_lap=2, age=1)
    records = {1: (_lap(1, 1), _lap(1, 2, pit_entry=True))}

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records, current_lap=2))

    assert result.quality is Quality.LOW
    assert _fact(result, "last_pit.in_pit") is True
    assert _fact(result, "last_pit.stops") == 1
    assert not _has_fact(result, "last_pit.laps_since_exit")
    assert not _has_fact(result, "last_pit.elapsed_min")
    assert "last_pit.laps_since_exit" in result.missing
    assert "last_pit.elapsed_min" in result.missing


def test_driver_without_stops_gets_explicit_answer() -> None:
    car = _car(1, "Hugo Sterling", stops=0, age=5)
    records = {1: (_lap(1, 1), _lap(1, 2))}

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records))

    assert result.quality is Quality.OK
    assert result.notes == ("pilot.last_pit.none",)
    assert _fact(result, "last_pit.stops") == 0
    assert not _has_fact(result, "last_pit.laps_since_exit")


def test_retired_driver_is_unavailable() -> None:
    car = _car(1, "Declan Shaw", status="retired")

    result = last_pit_status(_routed(1), _inputs((_car(0), car)))

    assert result.quality is Quality.UNAVAILABLE
    assert result.notes == ("pilot.driver_retired",)


def test_no_history_reports_insufficient_data() -> None:
    car = _car(1, "Hugo Sterling", stops=None, compound=None, age=None)

    result = last_pit_status(_routed(1), _inputs((_car(0), car)))

    assert result.quality is Quality.INSUFFICIENT
    assert not _has_fact(result, "last_pit.stops")
    assert not _has_fact(result, "last_pit.compound")
    assert not _has_fact(result, "last_pit.tyre_age_laps")
    assert "last_pit.stops" in result.missing
    assert "last_pit.compound" in result.missing
    assert "last_pit.tyre_age_laps" in result.missing


def test_unresolved_driver_gets_unknown_note() -> None:
    routed = RoutedQuery(
        PilotQuery(query_id="q1", text="¿Hace cuánto paró?", language="es", received_at=1.0),
        Intent.LAST_PIT_STATUS,
        0.9,
        entities=(EntityRef("Fulano", car_index=None, reason="driver_not_found"),),
    )

    result = last_pit_status(routed, _inputs((_car(0),)))

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == ("pilot.driver_unknown",)
    assert result.missing == ("last_pit.car",)


def test_no_entity_targets_the_player_car() -> None:
    car = _car(0, "Adrian Vance")

    result = last_pit_status(_routed(), _inputs((car,), player_index=0))

    assert _fact(result, "last_pit.name") == "Adrian Vance"


def test_compound_and_age_fall_back_to_latest_record() -> None:
    car = _car(1, "Hugo Sterling", compound=None, age=None)
    records = {
        1: (
            _lap(1, 1, compound="hard"),
            _lap(1, 2, 100.0, pit_entry=True, compound="hard"),
            _lap(1, 3, 95.0, pit_exit=True, compound="hard", tyre_age_end=1),
            _lap(1, 4, compound="hard", tyre_age_end=2),
        )
    }

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records, current_lap=4))

    assert _fact(result, "last_pit.compound") == "hard"
    assert _fact(result, "last_pit.tyre_age_laps") == 2


def test_real_router_resolves_hamilton_for_last_pit() -> None:
    cars = (_car(0, "Adrian Vance"), _car(1, "Lewis Hamilton"))
    inputs = _inputs(cars)
    drivers = DriverDirectory.from_state(inputs.state)

    routed = route(
        "¿Hace cuánto paró Hamilton?",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )

    assert routed.intent is Intent.LAST_PIT_STATUS
    assert routed.entities[0].car_index == 1


def test_ambiguous_rival_asks_for_clarification() -> None:
    cars = (_car(0, "Adrian Vance"), _car(1, "Leo Marchetti"), _car(2, "Leo Marchand"))
    inputs = _inputs(cars)
    drivers = DriverDirectory.from_state(inputs.state)

    routed = route(
        "¿Hace cuánto paró Leo?",
        language="es",
        drivers=drivers,
        dialogue=None,
        cfg=PilotConfig(),
        now=1.0,
    )

    assert routed.intent is Intent.LAST_PIT_STATUS
    assert routed.clarification is not None


def test_missing_lap_time_since_exit_is_not_invented() -> None:
    car = _car(1, "Hugo Sterling", current_lap=4)
    records = {
        1: (
            _lap(1, 1),
            _lap(1, 2, pit_exit=True),
            replace(_lap(1, 3), lap_time_s=None),
            replace(_lap(1, 4), lap_time_s=None),
        )
    }

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records, current_lap=4))

    assert _fact(result, "last_pit.laps_since_exit") == 2
    assert not _has_fact(result, "last_pit.elapsed_min")
    assert "last_pit.elapsed_min" in result.missing
    assert result.quality is Quality.LOW


def test_partial_lap_times_since_exit_are_not_invented() -> None:
    car = _car(1, "Hugo Sterling", current_lap=5)
    records = {
        1: (
            _lap(1, 1),
            _lap(1, 2, pit_exit=True),
            _lap(1, 3),
            replace(_lap(1, 4), lap_time_s=None),
            replace(_lap(1, 5), lap_time_s=None),
        )
    }

    result = last_pit_status(_routed(1), _inputs((_car(0), car), records, current_lap=5))

    assert not _has_fact(result, "last_pit.elapsed_min")
    assert "last_pit.elapsed_min" in result.missing
