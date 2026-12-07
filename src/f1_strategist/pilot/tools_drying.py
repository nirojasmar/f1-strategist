"""Herramienta de fin de la lluvia y secado de la pista (V20)."""

from __future__ import annotations

from collections.abc import Iterable

from ..metrics.types import Quality
from ..race_state import WeatherForecastSnapshot
from .types import FactKind, Intent, RoutedQuery, ToolFact, ToolInputs, ToolResult

DEFAULT_RAIN_EXIT_PCT = 30.0
_DRY_WEATHER = frozenset({"clear", "light_cloud", "overcast"})
_RAIN_WEATHER = frozenset({"light_rain", "heavy_rain", "storm", "wet"})


def first_drying_point(
    forecast: Iterable[WeatherForecastSnapshot],
    *,
    rain_exit_pct: float = DEFAULT_RAIN_EXIT_PCT,
) -> WeatherForecastSnapshot | None:
    """Primer punto con poca lluvia y cielo nublado o mejor."""
    for point in sorted(forecast, key=lambda item: item.offset_minutes):
        if point.weather in _DRY_WEATHER and point.rain_percentage < rain_exit_pct:
            return point
    return None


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
    stale: bool = False,
    notes: tuple[str, ...] = (),
) -> ToolResult:
    return ToolResult(
        Intent.TRACK_DRYING,
        quality,
        facts,
        missing,
        stale=stale,
        data_lap=inputs.state.current_lap,
        notes=notes,
    )


def _stale(inputs: ToolInputs) -> bool:
    for freshness in inputs.state.freshness:
        if freshness.group == "session":
            return freshness.is_stale(inputs.now)
    return False


def track_drying(
    query: RoutedQuery,
    inputs: ToolInputs,
    *,
    rain_exit_pct: float | None = None,
) -> ToolResult:
    """Cuándo escampa según la previsión; el secado físico no se modela."""
    session = inputs.state.session
    stale = _stale(inputs)
    quality = Quality.STALE if stale else Quality.OK
    threshold = inputs.rain_exit_pct if rain_exit_pct is None else rain_exit_pct

    if session.weather is None or (
        session.weather not in _DRY_WEATHER and session.weather not in _RAIN_WEATHER
    ):
        return _result(
            inputs,
            Quality.INSUFFICIENT,
            stale=stale,
            notes=("pilot.track_drying.no_weather",),
        )
    if session.weather in _DRY_WEATHER:
        return _result(
            inputs,
            Quality.INSUFFICIENT,
            stale=stale,
            notes=("pilot.track_drying.no_rain",),
        )
    if not session.forecast:
        return _result(
            inputs,
            Quality.INSUFFICIENT,
            stale=stale,
            notes=("pilot.track_drying.no_forecast",),
        )

    point = first_drying_point(
        (item for item in session.forecast if item.session_type in (None, session.session_type)),
        rain_exit_pct=threshold,
    )
    if point is None:
        return _result(
            inputs,
            Quality.INSUFFICIENT,
            stale=stale,
            notes=("pilot.track_drying.no_clearing",),
        )

    facts = [
        _fact("drying_offset_min", point.offset_minutes, "min", FactKind.ESTIMATED, quality),
        _fact("drying_weather", point.weather, None, FactKind.ESTIMATED, quality),
        _fact("drying_rain_pct", point.rain_percentage, "%", FactKind.ESTIMATED, quality),
    ]
    missing: tuple[str, ...] = ()
    result_quality = quality
    if session.forecast_accuracy is None:
        missing = ("forecast_accuracy",)
        result_quality = Quality.LOW if not stale else Quality.STALE
    else:
        facts.append(
            _fact(
                "forecast_accuracy",
                session.forecast_accuracy,
                None,
                FactKind.ESTIMATED,
                quality,
            )
        )
    return _result(
        inputs,
        result_quality,
        facts=tuple(facts),
        missing=missing,
        stale=stale,
    )


__all__ = ["DEFAULT_RAIN_EXIT_PCT", "first_drying_point", "track_drying"]
