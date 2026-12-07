"""Huella determinista de una ejecución offline y metadatos que la produjeron."""

from __future__ import annotations

import hashlib
import json
import math
import platform
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from . import __version__
from .config import AppConfig, MetricsConfig, StrategyConfig
from .metrics.engine import MetricsEngine, MetricsSnapshot
from .metrics.history import LapHistory, LapHistorySnapshot
from .offline import OfflineResult, run_capture_offline
from .parser import PARSER_VERSION, ParsedPacket
from .pilot.types import PilotExchange
from .race_state import RaceEvent, RaceState, RaceStateSnapshot
from .strategy.types import STRATEGY_SCHEMA_VERSION
from .weekend_profile import WeekendProfile

FINGERPRINT_SCHEMA_VERSION = 1
GATE_FINGERPRINT_SCHEMA_VERSION = 1
AGENT_FINGERPRINT_SCHEMA_VERSION = 1
PILOT_FINGERPRINT_SCHEMA_VERSION = 1
VOICE_FINGERPRINT_SCHEMA_VERSION = 1

_IGNORED_KEYS = frozenset({"capture_path"})

#: Campos volátiles o identificadores que no deben alterar la huella de voz.
_VOICE_VOLATILE_KEYS = frozenset(
    {
        "seq",
        "t_sim_s",
        "utterance_id",
        "speech_id",
        "query_id",
        "alert_id",
        "stt_s",
        "first_audio_s",
        "total_s",
    }
)


@dataclass(frozen=True, slots=True)
class RunInfo:
    """Metadatos reproducibles de una ejecución."""

    tool_version: str
    parser_version: str
    config_hash: str
    capture_sha256: str
    python_version: str
    platform: str

    def to_dict(self) -> dict[str, str]:
        return {
            "tool_version": self.tool_version,
            "parser_version": self.parser_version,
            "config_hash": self.config_hash,
            "capture_sha256": self.capture_sha256,
            "python_version": self.python_version,
            "platform": self.platform,
        }


@dataclass(frozen=True, slots=True)
class FingerprintRun:
    """Resultado de procesar una captura y calcular su huella."""

    fingerprint: str
    run_info: RunInfo
    offline: OfflineResult
    state: RaceStateSnapshot | None
    metrics: MetricsSnapshot
    history: LapHistorySnapshot
    events: tuple[RaceEvent, ...]


def build_run_info(
    config: AppConfig | MetricsConfig | None = None,
    capture_path: Path | None = None,
) -> RunInfo:
    """Construye los metadatos de una ejecución a partir de su configuración.

    ``config_hash`` cubre la configuración completa suministrada; si se recibe
    solo ``MetricsConfig``, las demás secciones usan sus valores por defecto.
    """
    resolved = _complete_config(config)
    config_hash = compute_config_hash(resolved)
    capture_sha256 = file_sha256(capture_path) if capture_path is not None else ""
    return RunInfo(
        tool_version=__version__,
        parser_version=PARSER_VERSION,
        config_hash=config_hash,
        capture_sha256=capture_sha256,
        python_version=platform.python_version(),
        platform=platform.platform(),
    )


def compute_config_hash(config: AppConfig | MetricsConfig) -> str:
    """Hash canónico de lo suministrado: toda ``AppConfig`` o solo ``MetricsConfig``."""
    payload = _config_value(config.model_dump())
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_strategy_fingerprint(config: StrategyConfig) -> str:
    """Huella de la configuración de estrategia, ajena a la huella de captura."""
    payload = {
        "schema_version": STRATEGY_SCHEMA_VERSION,
        "config": config.model_dump(mode="json"),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_gate_fingerprint(records: Iterable[object]) -> str:
    """Huella independiente de plataforma y del orden de señales/decisiones."""
    accumulator = GateFingerprintAccumulator()
    accumulator.add(records)
    return accumulator.fingerprint


def compute_agent_fingerprint(records: Iterable[object]) -> str:
    """Huella del agente, independiente de plataforma y del orden de mensajes."""
    accumulator = AgentFingerprintAccumulator()
    accumulator.add(records)
    return accumulator.fingerprint


def compute_pilot_fingerprint(exchanges: Iterable[object]) -> str:
    """Huella determinista de las preguntas y respuestas, sin relojes ni latencias."""
    accumulator = PilotFingerprintAccumulator()
    accumulator.add(exchanges)
    return accumulator.fingerprint


def compute_voice_fingerprint(records: Iterable[object]) -> str:
    """Huella determinista de la voz, sin relojes, identificadores ni latencias."""
    accumulator = VoiceFingerprintAccumulator()
    accumulator.add(records)
    return accumulator.fingerprint


class _RecordFingerprintAccumulator:
    """Bounded-memory, order-independent accumulator for persisted records."""

    __slots__ = ("_count", "_xor", "_sum")
    _schema_version = 1

    def __init__(self) -> None:
        self._count = 0
        self._xor = 0
        self._sum = 0

    def copy(self) -> _RecordFingerprintAccumulator:
        result = type(self)()
        result._count = self._count
        result._xor = self._xor
        result._sum = self._sum
        return result

    def add(self, records: Iterable[object]) -> None:
        for record in records:
            encoded = _canonical_json(self._value(record)).encode("utf-8")
            digest = int.from_bytes(hashlib.sha256(encoded).digest(), "big")
            self._count += 1
            self._xor ^= digest
            self._sum = (self._sum + digest) % (1 << 256)

    @staticmethod
    def _value(record: object) -> Any:
        return _gate_value(record)

    @property
    def fingerprint(self) -> str:
        payload = {
            "schema_version": self._schema_version,
            "count": self._count,
            "xor": f"{self._xor:064x}",
            "sum": f"{self._sum:064x}",
        }
        return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


class GateFingerprintAccumulator(_RecordFingerprintAccumulator):
    __slots__ = ()
    _schema_version = GATE_FINGERPRINT_SCHEMA_VERSION


class AgentFingerprintAccumulator(_RecordFingerprintAccumulator):
    __slots__ = ()
    _schema_version = AGENT_FINGERPRINT_SCHEMA_VERSION


class VoiceFingerprintAccumulator(_RecordFingerprintAccumulator):
    __slots__ = ()
    _schema_version = VOICE_FINGERPRINT_SCHEMA_VERSION

    @staticmethod
    def _value(record: object) -> Any:
        value = _gate_value(record)
        if not isinstance(value, dict):
            return value
        return {key: item for key, item in value.items() if key not in _VOICE_VOLATILE_KEYS}


class PilotFingerprintAccumulator:
    """Huella encadenada de intercambios; ignora identificadores y tiempos."""

    __slots__ = ("_count", "_digest")

    def __init__(self) -> None:
        self._count = 0
        self._digest = hashlib.sha256()

    def copy(self) -> PilotFingerprintAccumulator:
        result = type(self)()
        result._count = self._count
        result._digest = self._digest.copy()
        return result

    def add(self, exchanges: Iterable[object]) -> None:
        for exchange in exchanges:
            encoded = _canonical_json(_pilot_exchange_value(exchange)).encode("utf-8")
            self._digest.update(encoded)
            self._count += 1

    @property
    def fingerprint(self) -> str:
        payload = {
            "schema_version": PILOT_FINGERPRINT_SCHEMA_VERSION,
            "count": self._count,
            "digest": self._digest.hexdigest(),
        }
        return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def pilot_exchange_value(exchange: PilotExchange) -> dict[str, Any]:
    """Valor canónico del intercambio, apto para persistir y recomponer la huella."""
    return _pilot_exchange_value(exchange)


def _pilot_exchange_value(exchange: object) -> Any:
    if not isinstance(exchange, PilotExchange):
        return _gate_value(exchange)
    answer = exchange.answer
    return {
        "text": exchange.query.text,
        "language": exchange.query.language,
        "source": exchange.query.source,
        "answer": {
            "intent": answer.intent.value,
            "kind": answer.kind.value,
            "text": answer.text,
            "message_key": answer.message_key,
            "params": _gate_value(dict(answer.params)),
            "tool_result": _gate_value(answer.tool_result),
            "followup_pending": answer.followup_pending,
        },
    }


def _gate_value(value: object) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _gate_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Enum):
        return _gate_value(value.value)
    if isinstance(value, Mapping):
        return {str(key): _gate_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_gate_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_gate_value(item) for item in value), key=_canonical_json)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _effective_metrics_config(config: AppConfig | MetricsConfig | None) -> MetricsConfig:
    """Extrae la configuración de métricas que realmente usa el motor."""
    if config is None:
        return MetricsConfig()
    if isinstance(config, AppConfig):
        return config.metrics
    return config


def _complete_config(config: AppConfig | MetricsConfig | None) -> AppConfig:
    if config is None:
        return AppConfig()
    if isinstance(config, AppConfig):
        return config
    return AppConfig(metrics=config)


def compute_fingerprint(
    events: Iterable[RaceEvent] | RaceStateSnapshot,
    laps: LapHistory | LapHistorySnapshot,
    final_metrics: MetricsSnapshot | Mapping[str, Any],
    *,
    float_digits: int = 9,
) -> str:
    """Devuelve una huella estable de los datos derivados de una ejecución.

    Los tiempos de captura (``observed_at``) son deterministas y forman parte
    de la huella, aunque sus campos conserven el sufijo ``_at_monotonic``; se
    serializan como ``*_at_s``. Solo se excluyen las rutas y los valores que
    dependen del reloj de pared. Los flotantes se redondean antes de serializar
    el JSON canónico.
    """
    if isinstance(float_digits, bool) or not isinstance(float_digits, int) or float_digits < 0:
        raise ValueError("float_digits debe ser un entero no negativo")

    if isinstance(events, RaceStateSnapshot):
        event_values: Iterable[RaceEvent] = events.events
    else:
        event_values = events
    if isinstance(laps, LapHistory):
        lap_values: object = laps.snapshot()
    else:
        lap_values = laps
    normalized_events = _normalize_iterable(event_values, float_digits)
    payload = {
        "schema_version": FINGERPRINT_SCHEMA_VERSION,
        "events": normalized_events,
        "laps": _normalize(lap_values, float_digits),
        "metrics": _normalize(final_metrics, float_digits),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_capture_fingerprint(
    events: Iterable[RaceEvent] | RaceStateSnapshot,
    laps: LapHistory | LapHistorySnapshot,
    metrics: MetricsSnapshot,
    config: AppConfig | MetricsConfig | None = None,
    capture_path: Path | None = None,
    *,
    run_info: RunInfo | None = None,
    float_digits: int = 9,
) -> str:
    """Calcula la huella canónica de una captura con su configuración y metadatos.

    Es la misma construcción que usa ``fingerprint_capture`` para el comando
    ``verify``; ``ingest`` la reutiliza para que ambas huellas coincidan.
    """
    complete_config = _complete_config(config)
    info = run_info if run_info is not None else build_run_info(complete_config, capture_path)
    return compute_fingerprint(
        events,
        laps,
        {
            "metrics": metrics,
            "config": _config_value(complete_config.model_dump()),
            "run_info": {
                "parser_version": info.parser_version,
                "capture_sha256": info.capture_sha256,
            },
        },
        float_digits=float_digits,
    )


def fingerprint_capture(
    path: Path,
    config: AppConfig | MetricsConfig | None = None,
    *,
    float_digits: int = 9,
    profiles_by_uid: Mapping[int, WeekendProfile] | None = None,
) -> FingerprintRun:
    """Reproduce una captura offline y calcula su huella determinista."""
    metrics_config = _effective_metrics_config(config)
    complete_config = _complete_config(config)
    collector = _FingerprintCollector(
        MetricsEngine(metrics_config),
        profiles_by_uid=profiles_by_uid or {},
    )
    offline = run_capture_offline(path, [collector])
    if collector.last_state is not None and collector.last_observed_at is not None:
        collector.engine.finalize(collector.last_state, collector.last_observed_at)

    state = collector.last_state
    metrics = collector.engine.snapshot()
    history = collector.engine.history.snapshot()
    events = tuple(collector.events)
    run_info = build_run_info(complete_config, path)
    fingerprint = compute_capture_fingerprint(
        events,
        history,
        metrics,
        complete_config,
        path,
        run_info=run_info,
        float_digits=float_digits,
    )
    return FingerprintRun(
        fingerprint=fingerprint,
        run_info=run_info,
        offline=offline,
        state=state,
        metrics=metrics,
        history=history,
        events=events,
    )


class _FingerprintCollector:
    def __init__(
        self,
        engine: MetricsEngine,
        *,
        profiles_by_uid: Mapping[int, WeekendProfile] | None = None,
    ) -> None:
        self.engine = engine
        self.profiles_by_uid = dict(profiles_by_uid or {})
        self.events: list[RaceEvent] = []
        self.state = RaceState(self.events.append)
        self.last_state: RaceStateSnapshot | None = None
        self.last_observed_at: float | None = None

    def apply(self, packet: ParsedPacket, observed_at: float) -> None:
        self.state.apply(packet, observed_at)
        self.last_state = self.state.snapshot()
        self.last_observed_at = observed_at
        session = self.last_state.session
        self.engine.set_profile(
            self.profiles_by_uid.get(session.uid)
            if session.uid is not None
            and session.session_type is not None
            and session.session_type.lower() in {"race", "race_2", "race_3"}
            else None
        )
        self.engine.apply(packet, observed_at, self.last_state)


def _normalize_iterable(values: Iterable[RaceEvent], float_digits: int) -> list[Any]:
    normalized = [_normalize(value, float_digits) for value in values]
    if isinstance(values, (set, frozenset)):
        normalized.sort(key=_canonical_json)
    return normalized


def _normalize(value: object, float_digits: int) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {
            _normalize_key(field.name): _normalize(getattr(value, field.name), float_digits)
            for field in fields(value)
            if not _is_ignored_key(field.name)
        }
    if isinstance(value, Mapping):
        return {
            _normalize_key(str(key)): _normalize(item, float_digits)
            for key, item in value.items()
            if not _is_ignored_key(str(key))
        }
    if isinstance(value, Enum):
        return _normalize(value.value, float_digits)
    if isinstance(value, (frozenset, set)):
        return sorted(
            (_normalize(item, float_digits) for item in value),
            key=_canonical_json,
        )
    if isinstance(value, (list, tuple)):
        return [_normalize(item, float_digits) for item in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("La huella no admite valores flotantes no finitos")
        rounded = round(value, float_digits)
        return 0.0 if rounded == 0 else rounded
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return str(value)


def _config_value(value: object) -> object:
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, Mapping):
        return {str(key): _config_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_config_value(item) for item in value]
    return value


def _normalize_key(key: str) -> str:
    """Nombra los tiempos de captura como segundos sin depender del reloj de pared."""
    if key.endswith("_at_monotonic"):
        return f"{key.removesuffix('_at_monotonic')}_at_s"
    return key


def _is_ignored_key(key: str) -> bool:
    return key in _IGNORED_KEYS


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def file_sha256(path: Path) -> str:
    """Devuelve el SHA-256 de un archivo leyéndolo por bloques."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
