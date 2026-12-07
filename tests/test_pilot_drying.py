"""Pruebas de la herramienta de fin de la lluvia y secado de la pista (V20)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from f1_strategist.config import (
    AppConfig,
    EventsConfig,
    PilotConfig,
    WeatherEventsConfig,
)
from f1_strategist.events.types import EventsSnapshot
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.history import LapHistorySnapshot
from f1_strategist.metrics.types import Quality
from f1_strategist.pilot.answers import compose_answer
from f1_strategist.pilot.engine import PilotEngine, PilotInputs
from f1_strategist.pilot.entities import DriverDirectory
from f1_strategist.pilot.router import route
from f1_strategist.pilot.tools_drying import (
    DEFAULT_RAIN_EXIT_PCT,
    first_drying_point,
    track_drying,
)
from f1_strategist.pilot.types import Intent, PilotQuery, RoutedQuery, ToolInputs
from f1_strategist.race_state import (
    PacketFreshness,
    RaceSessionSnapshot,
    RaceStateSnapshot,
    WeatherForecastSnapshot,
)
from f1_strategist.strategy.types import StrategySnapshot

NOW = 10.0


def _point(
    offset: int,
    weather: str | None,
    rain: int,
    session_type: str | None = None,
) -> WeatherForecastSnapshot:
    return WeatherForecastSnapshot(
        offset_minutes=offset,
        weather=weather,
        track_temperature_c=28.0,
        air_temperature_c=20.0,
        rain_percentage=rain,
        session_type=session_type,
    )


def _state(
    *,
    weather: str | None = "light_rain",
    forecast: tuple[WeatherForecastSnapshot, ...] = (),
    forecast_accuracy: str | None = "perfect",
) -> RaceStateSnapshot:
    session = RaceSessionSnapshot(
        uid=1,
        session_type="race",
        track="test",
        total_laps=57,
        started=True,
        ended=False,
        weather=weather,
        safety_car_status="none",
        forecast=forecast,
        forecast_accuracy=forecast_accuracy,
    )
    return RaceStateSnapshot(
        session=session,
        current_lap=20,
        player_car_index=None,
        cars=(),
        freshness=(),
        events=(),
    )


def _inputs(state: RaceStateSnapshot) -> ToolInputs:
    return ToolInputs(
        state=state,
        metrics=MetricsSnapshot(),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(),
        config=PilotConfig(),
        now=NOW,
    )


def _query() -> RoutedQuery:
    return RoutedQuery(
        query=PilotQuery(query_id="q1", text="¿En cuánto escampa?", language="es", received_at=NOW),
        intent=Intent.TRACK_DRYING,
        confidence=0.9,
    )


def _facts(result) -> dict[str, object]:
    return {fact.name: fact.value for fact in result.facts}


def test_first_drying_point_prefers_earliest_qualifying_offset() -> None:
    forecast = (
        _point(30, "overcast", 55),
        _point(10, "overcast", 55),
        _point(20, "light_cloud", 20),
        _point(40, "clear", 5),
    )

    point = first_drying_point(forecast)

    assert point is not None
    assert point.offset_minutes == 20
    assert point.weather == "light_cloud"


def test_first_drying_point_skips_wet_or_unknown_weather() -> None:
    forecast = (
        _point(10, "light_rain", 20),
        _point(20, None, 10),
        _point(30, "overcast", 30),
        _point(40, "overcast", 10),
    )

    point = first_drying_point(forecast)

    assert point is not None
    assert point.offset_minutes == 40


def test_first_drying_point_uses_strict_threshold_and_override() -> None:
    forecast = (_point(10, "overcast", int(DEFAULT_RAIN_EXIT_PCT)),)

    assert first_drying_point(forecast) is None
    assert first_drying_point(forecast, rain_exit_pct=31.0) is not None


def test_track_drying_reports_first_point_and_accuracy() -> None:
    state = _state(
        forecast=(
            _point(10, "light_rain", 60),
            _point(25, "overcast", 20),
            _point(40, "clear", 5),
        ),
        forecast_accuracy="approximate",
    )

    result = track_drying(_query(), _inputs(state))

    assert result.intent is Intent.TRACK_DRYING
    assert result.quality is Quality.OK
    assert result.stale is False
    assert result.notes == ()
    facts = _facts(result)
    assert facts["drying_offset_min"] == 25
    assert facts["drying_weather"] == "overcast"
    assert facts["drying_rain_pct"] == 20
    assert facts["forecast_accuracy"] == "approximate"


def test_track_drying_without_accuracy_is_low_quality_and_names_missing() -> None:
    state = _state(
        forecast=(_point(25, "overcast", 20),),
        forecast_accuracy=None,
    )

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.LOW
    assert "forecast_accuracy" in result.missing
    assert "forecast_accuracy" not in _facts(result)


def test_track_drying_declares_no_rain() -> None:
    state = _state(weather="clear", forecast=(_point(10, "clear", 0),))

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.INSUFFICIENT
    assert result.facts == ()
    assert result.notes == ("pilot.track_drying.no_rain",)


def test_track_drying_declares_unknown_current_weather() -> None:
    state = _state(weather=None, forecast=(_point(10, "clear", 0),))

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == ("pilot.track_drying.no_weather",)


def test_track_drying_declares_missing_forecast() -> None:
    state = _state(weather="heavy_rain", forecast=())

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == ("pilot.track_drying.no_forecast",)


def test_track_drying_declares_forecast_that_does_not_clear() -> None:
    state = _state(
        forecast=(
            _point(10, "heavy_rain", 80),
            _point(25, "light_rain", 50),
            _point(40, "overcast", 40),
        )
    )

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.INSUFFICIENT
    assert result.notes == ("pilot.track_drying.no_clearing",)


def test_track_drying_answer_never_promises_a_dry_track() -> None:
    state = _state(forecast=(_point(25, "overcast", 20),))

    result = track_drying(_query(), _inputs(state))
    answer = compose_answer(_query(), result, language="es", cfg=PilotConfig())

    assert "no llega por UDP" in answer.text
    assert "pista seca" not in answer.text.lower()
    assert "25 min" in answer.text
    assert "estimado" in answer.text


@pytest.mark.parametrize(
    "state",
    [
        _state(weather="clear", forecast=(_point(10, "clear", 0),)),
        _state(weather=None, forecast=(_point(10, "clear", 0),)),
        _state(weather="heavy_rain", forecast=()),
        _state(forecast=(_point(10, "heavy_rain", 80),)),
    ],
)
def test_track_drying_explicit_answers_declare_the_model_limit(
    state: RaceStateSnapshot,
) -> None:
    result = track_drying(_query(), _inputs(state))
    answer = compose_answer(_query(), result, language="es", cfg=PilotConfig())

    assert "no llega por UDP" in answer.text


class _Drivers(DriverDirectory):
    """Directorio vacío: no hay pilotos que resolver."""


class _Dialogue:
    def last_intent(self, now: float) -> None:
        return None

    def pending_clarification(self, now: float) -> None:
        return None

    def resolve_clarification(self, text: str, now: float) -> None:
        return None

    def cancel_clarification(self) -> None:
        return None


@pytest.mark.parametrize(
    "text",
    [
        "¿En cuánto escampa?",
        "¿Cuándo deja de llover?",
        "¿Cuándo para la lluvia?",
        "¿Cuándo se seca la pista?",
    ],
)
def test_track_drying_routing_covers_sample_22_variants(text: str) -> None:
    routed = route(
        text,
        language="es",
        drivers=_Drivers(),
        dialogue=_Dialogue(),
        cfg=PilotConfig(),
        now=NOW,
    )

    assert routed.intent is Intent.TRACK_DRYING


def test_forecast_is_filtered_by_session_type() -> None:
    state = _state(
        forecast=(
            _point(10, "clear", 5, session_type="qualifying"),
            _point(25, "overcast", 20, session_type="race"),
        )
    )

    result = track_drying(_query(), _inputs(state))

    assert result.quality is Quality.OK
    assert _facts(result)["drying_offset_min"] == 25


def test_rain_exit_pct_comes_from_tool_inputs() -> None:
    state = _state(forecast=(_point(20, "overcast", 20),))
    inputs = _inputs(state)

    strict = track_drying(_query(), replace(inputs, rain_exit_pct=10.0))
    relaxed = track_drying(_query(), replace(inputs, rain_exit_pct=30.0))

    assert strict.notes == ("pilot.track_drying.no_clearing",)
    assert relaxed.quality is Quality.OK


def test_engine_reads_rain_exit_pct_from_app_config() -> None:
    state = replace(
        _state(forecast=(_point(20, "overcast", 20),)),
        freshness=(PacketFreshness("lap_data", 5.0, 10.0),),
    )
    snapshots = PilotInputs(
        state=state,
        metrics=MetricsSnapshot(),
        strategy=StrategySnapshot(),
        history=LapHistorySnapshot(),
        events=EventsSnapshot(),
    )
    strict = PilotEngine(
        AppConfig(events=EventsConfig(weather=WeatherEventsConfig(rain_exit_pct=10.0))),
        snapshots=lambda: snapshots,
    )
    relaxed = PilotEngine(
        AppConfig(events=EventsConfig(weather=WeatherEventsConfig(rain_exit_pct=30.0))),
        snapshots=lambda: snapshots,
    )

    strict_answer = strict.ask("¿En cuánto escampa?", now=NOW)
    relaxed_answer = relaxed.ask("¿En cuánto escampa?", now=NOW)

    assert strict_answer.intent is Intent.TRACK_DRYING
    assert strict_answer.tool_result is not None
    assert strict_answer.tool_result.quality is Quality.INSUFFICIENT
    assert relaxed_answer.intent is Intent.TRACK_DRYING
    assert relaxed_answer.tool_result is not None
    assert relaxed_answer.tool_result.quality is Quality.OK
