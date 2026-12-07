"""Herramienta de última parada de un piloto (V18)."""

from __future__ import annotations

from ..metrics.history import LapRecord
from ..metrics.types import Quality
from .tools_compare import unresolved_reference_note
from .types import FactKind, Intent, RoutedQuery, ToolFact, ToolInputs, ToolResult

_RETIRED_STATUS = frozenset({"retired", "inactive", "invalid"})
_IN_PIT_STATUS = frozenset({"pitting", "in_pit_area"})


def _target_index(routed: RoutedQuery, inputs: ToolInputs) -> int | None:
    for entity in routed.entities:
        if entity.car_index is not None:
            return entity.car_index
    return inputs.state.player_car_index


def _closed_records(inputs: ToolInputs, car_index: int) -> tuple[LapRecord, ...]:
    return tuple(
        sorted(
            (record for record in inputs.history.records_for(car_index) if record.closed),
            key=lambda record: record.lap_number,
        )
    )


def _fact(
    name: str,
    value: float | int | str | bool | None,
    kind: FactKind,
    unit: str | None = None,
) -> ToolFact:
    return ToolFact(name, value, unit, kind, Quality.OK)


def _result(
    quality: Quality,
    facts: list[ToolFact],
    missing: list[str],
    inputs: ToolInputs,
    *,
    notes: tuple[str, ...] = (),
) -> ToolResult:
    return ToolResult(
        Intent.LAST_PIT_STATUS,
        quality,
        tuple(facts),
        tuple(missing),
        data_lap=inputs.state.current_lap,
        notes=notes,
    )


def last_pit_status(routed: RoutedQuery, inputs: ToolInputs) -> ToolResult:
    """Publica la última salida de boxes, su tiempo y el estado actual del piloto."""
    note = unresolved_reference_note(routed)
    if note is not None:
        return _result(Quality.INSUFFICIENT, [], ["last_pit.car"], inputs, notes=(note,))
    car_index = _target_index(routed, inputs)
    car = next((item for item in inputs.state.cars if item.car_index == car_index), None)
    if car_index is None or car is None:
        return _result(
            Quality.INSUFFICIENT, [], ["last_pit.car"], inputs, notes=("pilot.driver_unknown",)
        )
    if car.result_status in _RETIRED_STATUS:
        return _result(
            Quality.UNAVAILABLE,
            [_fact("last_pit.name", car.name, FactKind.MEASURED)],
            [],
            inputs,
            notes=("pilot.driver_retired",),
        )

    records = _closed_records(inputs, car_index)
    last_exit = next((record for record in reversed(records) if record.pit_exit), None)
    in_pit = car.pit_status in _IN_PIT_STATUS
    stops = car.pit_stops
    if stops is None and records:
        stops = sum(1 for record in records if record.pit_entry)

    facts = [_fact("last_pit.name", car.name, FactKind.MEASURED)]
    missing: list[str] = []
    if stops is None:
        missing.append("last_pit.stops")
    else:
        facts.append(_fact("last_pit.stops", stops, FactKind.MEASURED))
    facts.append(_fact("last_pit.in_pit", in_pit, FactKind.MEASURED))

    latest = records[-1] if records else None
    compound = car.actual_tyre_compound or (latest.compound if latest is not None else None)
    age = car.tyre_age_laps
    if age is None and latest is not None:
        age = latest.tyre_age_end
    if compound is None:
        missing.append("last_pit.compound")
    else:
        facts.append(_fact("last_pit.compound", compound, FactKind.MEASURED))
    if age is None:
        missing.append("last_pit.tyre_age_laps")
    else:
        facts.append(_fact("last_pit.tyre_age_laps", age, FactKind.MEASURED, "vueltas"))

    if last_exit is None:
        if stops == 0 and not in_pit:
            return _result(Quality.OK, facts, missing, inputs, notes=("pilot.last_pit.none",))
        missing.extend(["last_pit.laps_since_exit", "last_pit.elapsed_min"])
        has_history = stops is not None or compound is not None or age is not None
        quality = Quality.LOW if has_history else Quality.INSUFFICIENT
        return _result(quality, facts, missing, inputs)

    current_lap = car.current_lap if car.current_lap is not None else inputs.state.current_lap
    if current_lap is None and latest is not None:
        current_lap = latest.lap_number
    if current_lap is None or current_lap < last_exit.lap_number:
        missing.append("last_pit.laps_since_exit")
        laps_since_exit: int | None = None
    else:
        laps_since_exit = current_lap - last_exit.lap_number
        facts.append(
            _fact(
                "last_pit.laps_since_exit",
                laps_since_exit,
                FactKind.MEASURED,
                "vueltas",
            )
        )

    after = [record for record in records if record.lap_number > last_exit.lap_number]
    times = [record.lap_time_s for record in after if record.lap_time_s is not None]
    if laps_since_exit is not None and laps_since_exit > 0:
        if after and len(times) == len(after):
            elapsed_s = sum(times)
            facts.append(
                _fact("last_pit.elapsed_min", round(elapsed_s / 60.0, 1), FactKind.ESTIMATED, "min")
            )
        else:
            # Faltan vueltas cerradas del tramo: mejor desconocido que un cero falso.
            missing.append("last_pit.elapsed_min")
    elif laps_since_exit == 0:
        facts.append(_fact("last_pit.elapsed_min", 0.0, FactKind.ESTIMATED, "min"))
    else:
        missing.append("last_pit.elapsed_min")

    quality = Quality.LOW if missing else Quality.OK
    return _result(quality, facts, missing, inputs)
