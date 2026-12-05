"""Acceso al almacén SQLite de sesiones grabadas.

Cada instancia de :class:`SessionStore` posee su propia conexión y debe usarse
desde un único hilo. Las lecturas pueden abrirse en modo solo lectura mientras
otra conexión escribe (WAL).
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..metrics.history import LapRecord
from ..metrics.stint_summary import StintSummary
from ..metrics.types import Quality
from .schema import (
    LAP_BOOL_COLUMNS,
    LAP_COLUMN_TYPES,
    LAP_JSON_COLUMNS,
    MIGRATIONS,
    Migration,
    StoreError,
    apply_migrations,
    check_supported_version,
)

BUSY_TIMEOUT_MS = 5000
SessionSource = Literal["live", "ingest"]
SESSION_SOURCES: frozenset[str] = frozenset({"live", "ingest"})
WeekendSource = Literal["game_ids", "manual"]
WEEKEND_SOURCES: frozenset[str] = frozenset({"game_ids", "manual"})
InventoryKind = Literal["session_end", "race_start"]
INVENTORY_KINDS: frozenset[str] = frozenset({"session_end", "race_start"})

_SESSION_COLUMNS: tuple[str, ...] = (
    "id",
    "session_uid",
    "source",
    "started_at_utc",
    "ended_at_utc",
    "incomplete",
    "game_format",
    "game_year",
    "game_version",
    "track",
    "session_type",
    "total_laps",
    "capture_path",
    "capture_sha256",
    "tool_version",
    "parser_version",
    "config_hash",
    "config_json",
    "fingerprint",
    "final_metrics_json",
    "season_link_id",
    "weekend_link_id",
    "session_link_id",
    "weekend_structure_json",
    "weekend_id",
    "profile_json",
    "profile_hash",
    "strategy_fingerprint",
    "gate_fingerprint",
    "agent_fingerprint",
    "pilot_fingerprint",
    "voice_fingerprint",
)

_WEEKEND_COLUMNS: tuple[str, ...] = (
    "id",
    "label",
    "track",
    "weekend_link_id",
    "season_link_id",
    "source",
    "created_at_utc",
)

_LAP_COLUMNS: tuple[str, ...] = tuple(LAP_COLUMN_TYPES)
_LAP_WRITE_COLUMNS: tuple[str, ...] = ("session_id", *_LAP_COLUMNS)
_LAP_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    column for column in _LAP_COLUMNS if column not in {"car_index", "lap_number"}
)

_UPSERT_LAP_SQL = (
    f"INSERT INTO laps ({', '.join(_LAP_WRITE_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _LAP_WRITE_COLUMNS)}) "
    "ON CONFLICT(session_id, car_index, lap_number) DO UPDATE SET "
    + ", ".join(f"{column} = excluded.{column}" for column in _LAP_UPDATE_COLUMNS)
)


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """Metadatos de una sesión grabada.

    Al crear una sesión, ``id`` se deja a ``None``; las lecturas lo rellenan.
    """

    session_uid: int
    source: SessionSource
    started_at_utc: str
    id: int | None = None
    ended_at_utc: str | None = None
    incomplete: bool = False
    game_format: str | None = None
    game_year: int | None = None
    game_version: str | None = None
    track: str | None = None
    session_type: str | None = None
    total_laps: int | None = None
    capture_path: str | None = None
    capture_sha256: str | None = None
    tool_version: str | None = None
    parser_version: str | None = None
    config_hash: str | None = None
    config_json: str | None = None
    fingerprint: str | None = None
    final_metrics_json: str | None = None
    season_link_id: int | None = None
    weekend_link_id: int | None = None
    session_link_id: int | None = None
    weekend_structure_json: str | None = None
    weekend_id: int | None = None
    profile_json: str | None = None
    profile_hash: str | None = None
    strategy_fingerprint: str | None = None
    gate_fingerprint: str | None = None
    agent_fingerprint: str | None = None
    pilot_fingerprint: str | None = None
    voice_fingerprint: str | None = None

    def __post_init__(self) -> None:
        if self.session_uid < 0 or self.session_uid > 2**64 - 1:
            raise ValueError("session_uid debe ser un entero sin signo de 64 bits")
        if self.source not in SESSION_SOURCES:
            raise ValueError(f"source no válido: {self.source!r}")
        if self.id is not None and self.id < 1:
            raise ValueError("id debe ser positivo")
        # Un identificador a cero significa «sin enlace» y se guarda como NULL.
        for name in ("season_link_id", "weekend_link_id", "session_link_id"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                object.__setattr__(self, name, None)
        if self.weekend_id is not None and self.weekend_id < 1:
            raise ValueError("weekend_id debe ser positivo")


@dataclass(frozen=True, slots=True)
class WeekendInfo:
    """Un fin de semana que agrupa sesiones del mismo circuito."""

    id: int
    source: WeekendSource
    created_at_utc: str
    label: str | None = None
    track: str | None = None
    weekend_link_id: int | None = None
    season_link_id: int | None = None

    def __post_init__(self) -> None:
        if self.id < 1:
            raise ValueError("id debe ser positivo")
        if self.source not in WEEKEND_SOURCES:
            raise ValueError(f"source no válido: {self.source!r}")


@dataclass(frozen=True, slots=True)
class Participant:
    """Un coche presente en la sesión."""

    car_index: int
    name: str | None = None
    team: str | None = None
    ai_controlled: bool | None = None

    def __post_init__(self) -> None:
        if self.car_index < 0:
            raise ValueError("car_index no puede ser negativo")


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """Evento de carrera tal como se guarda en la tabla ``events``."""

    seq: int
    kind: str
    t_sim_s: float
    car_index: int | None = None
    lap_number: int | None = None
    value: str | None = None
    previous_value: str | None = None


@dataclass(frozen=True, slots=True)
class MetricSample:
    """Muestra de una métrica; se guarda cuando cambia su valor o calidad."""

    t_sim_s: float
    key: str
    quality: str
    unit: str
    sample_count: int = 0
    t_session_s: float | None = None
    lap: int | None = None
    value_num: float | None = None
    value_text: str | None = None


@dataclass(frozen=True, slots=True)
class StoredError:
    """Error del consumidor asociado a una sesión."""

    t_sim_s: float
    code: str
    params_json: str | None = None


@dataclass(frozen=True, slots=True)
class TyreInventorySnapshot:
    """Una fila de ``tyre_inventory_snapshots``: un juego de neumáticos del piloto."""

    kind: InventoryKind
    set_index: int
    actual_tyre_compound: str | None
    visual_tyre_compound: str | None
    wear_pct: float
    available: bool | None
    lifespan_laps: int
    usable_life_laps: int
    lap_delta_time_ms: int
    recommended_session: str | None
    fitted: bool | None

    def __post_init__(self) -> None:
        if self.kind not in INVENTORY_KINDS:
            raise ValueError(f"kind no válido: {self.kind!r}")
        if self.set_index < 0:
            raise ValueError("set_index no puede ser negativo")


@dataclass(frozen=True, slots=True)
class StoredStrategyEvaluation:
    """Evaluación de estrategia serializada para persistencia."""

    seq: int
    t_sim_s: float
    lap: int
    action: str
    recommended_key: str
    gain_vs_baseline_s: float | None
    gain_low_s: float | None
    gain_high_s: float | None
    confidence: float | None
    data_quality: str
    inputs_hash: str
    profile_hash: str | None
    evaluation_json: str
    forecast_car_index: int | None = None
    forecast_compound: str | None = None
    projected_lap_times_s: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if self.seq < 1:
            raise ValueError("seq debe ser positivo")
        if self.lap < 1:
            raise ValueError("lap debe ser positivo")
        for name in (
            "t_sim_s",
            "gain_vs_baseline_s",
            "gain_low_s",
            "gain_high_s",
            "confidence",
        ):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} debe ser finito")
        if self.confidence is not None and not 0 <= self.confidence <= 1:
            raise ValueError("confidence debe estar entre 0 y 1")
        if self.forecast_car_index is not None and self.forecast_car_index < 0:
            raise ValueError("forecast_car_index no puede ser negativo")
        if self.forecast_compound is not None and not self.forecast_compound:
            raise ValueError("forecast_compound no puede estar vacío")
        if self.projected_lap_times_s is not None:
            projected_lap_times = tuple(self.projected_lap_times_s)
            for value in projected_lap_times:
                if not math.isfinite(value) or value <= 0.0:
                    raise ValueError("projected_lap_times_s debe contener tiempos positivos")
            if self.forecast_car_index is None or self.forecast_compound is None:
                raise ValueError("La proyección requiere coche y compuesto")
            object.__setattr__(self, "projected_lap_times_s", projected_lap_times)
        for name in (
            "action",
            "recommended_key",
            "data_quality",
            "inputs_hash",
            "evaluation_json",
        ):
            if not getattr(self, name):
                raise ValueError(f"{name} no puede estar vacío")


@dataclass(frozen=True, slots=True)
class StoredDetectedEvent:
    seq: int
    t_sim_s: float
    lap: int | None
    rule: str
    event_id: str
    phase: str
    priority: str
    category: str
    message_key: str
    facts_json: str
    material_key: str | None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")


@dataclass(frozen=True, slots=True)
class StoredGateDecision:
    seq: int
    t_sim_s: float
    event_id: str
    phase: str
    outcome: str
    reason: str
    alert_id: str | None
    interrupt: bool | None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")


@dataclass(frozen=True, slots=True)
class StoredLLMCall:
    seq: int
    t_sim_s: float
    kind: str
    model: str
    outcome: str
    alert_id: str | None = None
    endpoint_host: str | None = None
    prompt_version: str | None = None
    parameters_json: str | None = None
    context_hash: str | None = None
    context_json: str | None = None
    response_text: str | None = None
    reply_json: str | None = None
    validation_valid: bool | None = None
    validation_errors_json: str | None = None
    fallback_reason: str | None = None
    error: str | None = None
    ttft_s: float | None = None
    total_s: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")
        for name in ("kind", "model", "outcome"):
            if not getattr(self, name):
                raise ValueError(f"{name} no puede estar vacío")


@dataclass(frozen=True, slots=True)
class StoredAgentMessage:
    seq: int
    t_sim_s: float
    message_id: str
    priority: str
    language: str
    text: str
    source: str
    alert_id: str | None = None
    event_id: str | None = None
    used_facts_json: str | None = None
    lap: int | None = None
    llm_call_id: str | None = None
    interrupt: bool = False
    query_id: str | None = None
    kind: str | None = None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")
        for name in ("message_id", "priority", "language", "source"):
            if not getattr(self, name):
                raise ValueError(f"{name} no puede estar vacío")


@dataclass(frozen=True, slots=True)
class StoredPilotQuery:
    """Consulta del piloto registrada con su respuesta y su seguimiento."""

    seq: int
    t_sim_s: float
    query_id: str
    language: str
    intent: str
    answer_text: str
    answer_kind: str
    message_key: str
    text: str | None = None
    confidence: float | None = None
    entities_json: str = "[]"
    clarification_json: str | None = None
    facts_json: str = "[]"
    missing_json: str = "[]"
    latency_s: float | None = None
    followup_status: str = "none"
    followup_message: str | None = None
    exchange_json: str | None = None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")
        for name in ("query_id", "language", "intent", "answer_kind", "message_key"):
            if not getattr(self, name):
                raise ValueError(f"{name} no puede estar vacío")
        if self.confidence is not None and not 0.0 <= self.confidence <= 1.0:
            raise ValueError("confidence debe estar entre 0 y 1")
        if self.latency_s is not None and not math.isfinite(self.latency_s):
            raise ValueError("latency_s debe ser finito")

    def to_dict(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "t_sim_s": self.t_sim_s,
            "query_id": self.query_id,
            "text": self.text,
            "language": self.language,
            "intent": self.intent,
            "confidence": self.confidence,
            "entities_json": self.entities_json,
            "clarification_json": self.clarification_json,
            "facts_json": self.facts_json,
            "missing_json": self.missing_json,
            "answer_text": self.answer_text,
            "answer_kind": self.answer_kind,
            "message_key": self.message_key,
            "latency_s": self.latency_s,
            "followup_status": self.followup_status,
            "followup_message": self.followup_message,
            "exchange_json": self.exchange_json,
        }


@dataclass(frozen=True, slots=True)
class VoiceUtteranceRecord:
    """Pregunta reconocida tal como la entrega el motor de voz."""

    utterance_id: str
    confidence: float
    duration_s: float
    stt_s: float
    language: str
    text: str | None = None
    action: str | None = None
    query_id: str | None = None

    def __post_init__(self) -> None:
        _validate_utterance(
            self.utterance_id,
            self.confidence,
            self.duration_s,
            self.stt_s,
            self.language,
            self.text,
        )


@dataclass(frozen=True, slots=True)
class SpeechEventRecord:
    """Resultado de una petición de habla listo para registrar."""

    speech_id: str
    priority: str
    outcome: str
    first_audio_s: float | None = None
    total_s: float | None = None
    alert_id: str | None = None
    query_id: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        _validate_speech_event(
            self.speech_id,
            self.priority,
            self.outcome,
            self.first_audio_s,
            self.total_s,
        )


@dataclass(frozen=True, slots=True)
class StoredVoiceUtterance:
    """Una fila de ``voice_utterances``."""

    seq: int
    t_sim_s: float
    utterance_id: str
    confidence: float
    duration_s: float
    stt_s: float
    language: str
    text: str | None = None
    action: str | None = None
    query_id: str | None = None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")
        _validate_utterance(
            self.utterance_id,
            self.confidence,
            self.duration_s,
            self.stt_s,
            self.language,
            self.text,
        )


@dataclass(frozen=True, slots=True)
class StoredSpeechEvent:
    """Una fila de ``speech_events``."""

    seq: int
    t_sim_s: float
    speech_id: str
    priority: str
    outcome: str
    first_audio_s: float | None = None
    total_s: float | None = None
    alert_id: str | None = None
    query_id: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        if self.seq < 1 or not math.isfinite(self.t_sim_s):
            raise ValueError("seq debe ser positivo y t_sim_s finito")
        _validate_speech_event(
            self.speech_id,
            self.priority,
            self.outcome,
            self.first_audio_s,
            self.total_s,
        )


class SessionStore:
    """Conexión a una base de sesiones con API de escritura y lectura."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        readonly: bool = False,
        migrations: tuple[Migration, ...] = MIGRATIONS,
    ) -> SessionStore:
        """Abre (y si hace falta crea y migra) una base de sesiones."""
        location = str(path)
        connection = _open_readonly(location) if readonly else _open_writable(location)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            if readonly:
                check_supported_version(connection)
            else:
                apply_migrations(connection, migrations)
                connection.execute("PRAGMA journal_mode = WAL").fetchone()
                connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            connection.close()
            raise
        return cls(connection)

    @property
    def connection(self) -> sqlite3.Connection:
        """Conexión subyacente, para diagnósticos y pruebas."""
        return self._connection

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Transacciones y escritura
    # ------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Agrupa varias escrituras en una sola transacción.

        Si ya hay una transacción abierta se reutiliza, de modo que los métodos
        de escritura pueden invocarse tanto sueltos como dentro de un lote.
        """
        if self._connection.in_transaction:
            yield self._connection
            return
        self._connection.execute("BEGIN")
        try:
            yield self._connection
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise

    def create_session(self, info: SessionInfo) -> int:
        """Inserta la cabecera de una sesión y devuelve su id.

        Si la sesión trae un identificador de fin de semana del juego distinto de
        cero, se crea (o se reutiliza) el fin de semana correspondiente. Un
        identificador nulo o cero deja la sesión sin enlace.
        """
        values = [
            str(info.session_uid),
            info.source,
            info.started_at_utc,
            info.ended_at_utc,
            int(info.incomplete),
            info.game_format,
            info.game_year,
            info.game_version,
            info.track,
            info.session_type,
            info.total_laps,
            info.capture_path,
            info.capture_sha256,
            info.tool_version,
            info.parser_version,
            info.config_hash,
            info.config_json,
            info.fingerprint,
            info.final_metrics_json,
            info.season_link_id,
            info.weekend_link_id,
            info.session_link_id,
            info.weekend_structure_json,
            info.weekend_id,
            info.profile_json,
            info.profile_hash,
            info.strategy_fingerprint,
            info.gate_fingerprint,
            info.agent_fingerprint,
            info.pilot_fingerprint,
            info.voice_fingerprint,
        ]
        columns = _SESSION_COLUMNS[1:]
        weekend_index = _SESSION_COLUMNS.index("weekend_id") - 1
        with self.transaction() as connection:
            if info.weekend_id is None and info.weekend_link_id is not None:
                values[weekend_index] = self._ensure_game_weekend(
                    connection,
                    weekend_link_id=info.weekend_link_id,
                    season_link_id=info.season_link_id,
                    track=info.track,
                )
            cursor = connection.execute(
                f"INSERT INTO sessions ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                values,
            )
        if cursor.lastrowid is None:
            raise StoreError("SQLite no devolvió el id de la sesión creada")
        return int(cursor.lastrowid)

    def finish_session(
        self,
        session_id: int,
        *,
        ended_at_utc: str,
        incomplete: bool = False,
        fingerprint: str | None = None,
        final_metrics_json: str | None = None,
        capture_sha256: str | None = None,
    ) -> None:
        """Cierra una sesión abierta con su estado final."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET ended_at_utc = ?, incomplete = ?, "
                "fingerprint = COALESCE(?, fingerprint), "
                "final_metrics_json = COALESCE(?, final_metrics_json), "
                "capture_sha256 = COALESCE(?, capture_sha256) WHERE id = ?",
                (
                    ended_at_utc,
                    int(incomplete),
                    fingerprint,
                    final_metrics_json,
                    capture_sha256,
                    session_id,
                ),
            )
        if cursor.rowcount == 0:
            raise StoreError(f"No existe la sesión {session_id}")

    def update_session(self, session_id: int, info: SessionInfo) -> None:
        """Completa los metadatos de una sesión sin borrar los ya conocidos.

        Solo se rellenan los campos que llegan con valor; los que ya estaban
        guardados se conservan mediante ``COALESCE``.
        """
        with self.transaction() as connection:
            weekend_id = info.weekend_id
            if weekend_id is None and info.weekend_link_id is not None:
                current = connection.execute(
                    "SELECT weekend_id FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if current is not None and _optional_int(current["weekend_id"]) is None:
                    weekend_id = self._ensure_game_weekend(
                        connection,
                        weekend_link_id=info.weekend_link_id,
                        season_link_id=info.season_link_id,
                        track=info.track,
                    )
            cursor = connection.execute(
                "UPDATE sessions SET "
                "game_format = COALESCE(?, game_format), "
                "game_year = COALESCE(?, game_year), "
                "game_version = COALESCE(?, game_version), "
                "track = COALESCE(?, track), "
                "session_type = COALESCE(?, session_type), "
                "total_laps = COALESCE(?, total_laps), "
                "capture_path = COALESCE(?, capture_path), "
                "capture_sha256 = COALESCE(?, capture_sha256), "
                "tool_version = COALESCE(?, tool_version), "
                "parser_version = COALESCE(?, parser_version), "
                "config_hash = COALESCE(?, config_hash), "
                "config_json = COALESCE(?, config_json), "
                "season_link_id = COALESCE(?, season_link_id), "
                "weekend_link_id = COALESCE(?, weekend_link_id), "
                "session_link_id = COALESCE(?, session_link_id), "
                "weekend_structure_json = COALESCE(?, weekend_structure_json), "
                "weekend_id = COALESCE(?, weekend_id), "
                "profile_json = COALESCE(?, profile_json), "
                "profile_hash = COALESCE(?, profile_hash), "
                "strategy_fingerprint = COALESCE(?, strategy_fingerprint), "
                "gate_fingerprint = COALESCE(?, gate_fingerprint), "
                "agent_fingerprint = COALESCE(?, agent_fingerprint), "
                "pilot_fingerprint = COALESCE(?, pilot_fingerprint), "
                "voice_fingerprint = COALESCE(?, voice_fingerprint) "
                "WHERE id = ?",
                (
                    info.game_format,
                    info.game_year,
                    info.game_version,
                    info.track,
                    info.session_type,
                    info.total_laps,
                    info.capture_path,
                    info.capture_sha256,
                    info.tool_version,
                    info.parser_version,
                    info.config_hash,
                    info.config_json,
                    info.season_link_id,
                    info.weekend_link_id,
                    info.session_link_id,
                    info.weekend_structure_json,
                    weekend_id,
                    info.profile_json,
                    info.profile_hash,
                    info.strategy_fingerprint,
                    info.gate_fingerprint,
                    info.agent_fingerprint,
                    info.pilot_fingerprint,
                    info.voice_fingerprint,
                    session_id,
                ),
            )
        if cursor.rowcount == 0:
            raise StoreError(f"No existe la sesión {session_id}")

    def clear_pilot_fingerprint(self, session_id: int) -> None:
        """Invalida la huella del piloto, que ya no puede recomponerse."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET pilot_fingerprint = NULL WHERE id = ?",
                (session_id,),
            )
        if cursor.rowcount == 0:
            raise StoreError(f"No existe la sesión {session_id}")

    def update_capture_sha256(self, session_id: int, sha256: str) -> None:
        """Asocia el hash de una captura ya cerrada a una sesión de esa ejecución."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET capture_sha256 = ? WHERE id = ?",
                (sha256, session_id),
            )
        if cursor.rowcount == 0:
            raise StoreError(f"No existe la sesión {session_id}")

    def add_participants(self, session_id: int, participants: Iterable[Participant]) -> None:
        """Inserta o actualiza los participantes de una sesión."""
        rows = [
            (
                session_id,
                participant.car_index,
                participant.name,
                participant.team,
                _bool_or_none(participant.ai_controlled),
            )
            for participant in participants
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO participants (session_id, car_index, name, team, ai_controlled) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, car_index) DO UPDATE SET "
                "name = excluded.name, team = excluded.team, "
                "ai_controlled = excluded.ai_controlled",
                rows,
            )

    def upsert_laps(self, session_id: int, laps: Iterable[LapRecord]) -> None:
        """Inserta o actualiza vueltas (el tiempo oficial puede llegar tarde)."""
        rows = [
            (
                session_id,
                *(_encode_lap_column(name, getattr(record, name)) for name in _LAP_COLUMNS),
            )
            for record in laps
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(_UPSERT_LAP_SQL, rows)

    def add_events(self, session_id: int, events: Iterable[StoredEvent]) -> None:
        """Añade eventos de carrera."""
        rows = [
            (
                session_id,
                event.seq,
                event.kind,
                event.t_sim_s,
                event.car_index,
                event.lap_number,
                event.value,
                event.previous_value,
            )
            for event in events
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO events "
                "(session_id, seq, kind, t_sim_s, car_index, lap_number, value, previous_value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def add_metric_samples(self, session_id: int, samples: Iterable[MetricSample]) -> None:
        """Añade muestras de métricas (una fila por cambio de valor o calidad)."""
        rows = [
            (
                session_id,
                sample.t_session_s,
                sample.t_sim_s,
                sample.lap,
                sample.key,
                sample.value_num,
                sample.value_text,
                sample.unit,
                sample.quality,
                sample.sample_count,
            )
            for sample in samples
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO metric_samples "
                "(session_id, t_session_s, t_sim_s, lap, key, value_num, value_text, unit, "
                "quality, sample_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def add_errors(self, session_id: int, errors: Iterable[StoredError]) -> None:
        """Añade errores del consumidor."""
        rows = [(session_id, error.t_sim_s, error.code, error.params_json) for error in errors]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO app_errors (session_id, t_sim_s, code, params_json) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def delete_session(self, session_id: int) -> None:
        """Elimina una sesión y todos sus datos asociados (cascada)."""
        with self.transaction() as connection:
            cursor = connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        if cursor.rowcount == 0:
            raise StoreError(f"No existe la sesión {session_id}")

    def add_stint_summaries(
        self,
        session_id: int,
        summaries: Iterable[StintSummary],
    ) -> None:
        """Guarda los resúmenes de tanda, reemplazando los de la misma tanda."""
        rows = [
            (
                session_id,
                summary.car_index,
                summary.stint_index,
                summary.start_lap,
                summary.end_lap,
                summary.laps,
                summary.compound,
                summary.visual_compound,
                summary.clean_laps,
                summary.tyre_age_start,
                summary.tyre_age_end,
                summary.fuel_start_kg,
                summary.fuel_end_kg,
                summary.pace_mean_s,
                summary.pace_mean_fuel_corrected_s,
                summary.pace_trend_s_per_lap,
                summary.pace_trend_fuel_corrected_s_per_lap,
                summary.wear_start_pct,
                summary.wear_end_pct,
                summary.wear_rate_pct_per_lap,
                summary.track_temperature_mean_c,
                json.dumps(list(summary.weather), ensure_ascii=False, separators=(",", ":")),
                int(summary.representative),
                summary.quality.value,
            )
            for summary in summaries
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT OR REPLACE INTO stint_summaries "
                "(session_id, car_index, stint_index, start_lap, end_lap, laps, compound, "
                "visual_compound, clean_laps, tyre_age_start, tyre_age_end, fuel_start_kg, "
                "fuel_end_kg, pace_mean_s, pace_mean_fuel_corrected_s, pace_trend_s_per_lap, "
                "pace_trend_fuel_corrected_s_per_lap, wear_start_pct, wear_end_pct, "
                "wear_rate_pct_per_lap, track_temperature_mean_c, weather_json, "
                "representative, quality) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def add_tyre_inventory(
        self,
        session_id: int,
        snapshots: Iterable[TyreInventorySnapshot],
    ) -> None:
        """Guarda una instantánea del inventario de neumáticos del piloto.

        La clave incluye el tipo de instantánea, así que volver a escribir la misma
        sesión no duplica filas.
        """
        rows = [
            (
                session_id,
                snapshot.kind,
                snapshot.set_index,
                snapshot.actual_tyre_compound,
                snapshot.visual_tyre_compound,
                snapshot.wear_pct,
                _bool_or_none(snapshot.available),
                snapshot.lifespan_laps,
                snapshot.usable_life_laps,
                snapshot.lap_delta_time_ms,
                snapshot.recommended_session,
                _bool_or_none(snapshot.fitted),
            )
            for snapshot in snapshots
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT OR REPLACE INTO tyre_inventory_snapshots "
                "(session_id, kind, set_index, actual_tyre_compound, visual_tyre_compound, "
                "wear_pct, available, lifespan_laps, usable_life_laps, lap_delta_time_ms, "
                "recommended_session, fitted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def add_strategy_evaluations(
        self,
        session_id: int,
        evaluations: Iterable[StoredStrategyEvaluation],
    ) -> None:
        """Inserta o reemplaza evaluaciones por su secuencia dentro de la sesión."""
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.lap,
                item.action,
                item.recommended_key,
                item.gain_vs_baseline_s,
                item.gain_low_s,
                item.gain_high_s,
                item.confidence,
                item.data_quality,
                item.inputs_hash,
                item.profile_hash,
                item.evaluation_json,
                item.forecast_car_index,
                item.forecast_compound,
                (
                    None
                    if item.projected_lap_times_s is None
                    else json.dumps(
                        item.projected_lap_times_s,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                ),
            )
            for item in evaluations
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO strategy_evaluations "
                "(session_id, seq, t_sim_s, lap, action, recommended_key, "
                "gain_vs_baseline_s, gain_low_s, gain_high_s, confidence, data_quality, "
                "inputs_hash, profile_hash, evaluation_json, forecast_car_index, "
                "forecast_compound, projected_lap_times_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET "
                "t_sim_s = excluded.t_sim_s, lap = excluded.lap, action = excluded.action, "
                "recommended_key = excluded.recommended_key, "
                "gain_vs_baseline_s = excluded.gain_vs_baseline_s, "
                "gain_low_s = excluded.gain_low_s, gain_high_s = excluded.gain_high_s, "
                "confidence = excluded.confidence, data_quality = excluded.data_quality, "
                "inputs_hash = excluded.inputs_hash, profile_hash = excluded.profile_hash, "
                "evaluation_json = excluded.evaluation_json, "
                "forecast_car_index = excluded.forecast_car_index, "
                "forecast_compound = excluded.forecast_compound, "
                "projected_lap_times_json = excluded.projected_lap_times_json",
                rows,
            )

    def iter_strategy_evaluations(
        self,
        session_id: int,
    ) -> Iterator[StoredStrategyEvaluation]:
        """Itera las evaluaciones de estrategia en orden de secuencia."""
        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(strategy_evaluations)")
        }
        forecast_car_index = "forecast_car_index" if "forecast_car_index" in columns else "NULL"
        forecast_compound = "forecast_compound" if "forecast_compound" in columns else "NULL"
        projected_lap_times = (
            "projected_lap_times_json" if "projected_lap_times_json" in columns else "NULL"
        )
        cursor = self._connection.execute(
            "SELECT seq, t_sim_s, lap, action, recommended_key, gain_vs_baseline_s, "
            "gain_low_s, gain_high_s, confidence, data_quality, inputs_hash, profile_hash, "
            "evaluation_json, "
            f"{forecast_car_index} AS forecast_car_index, "
            f"{forecast_compound} AS forecast_compound, "
            f"{projected_lap_times} AS projected_lap_times_json "
            "FROM strategy_evaluations WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            yield StoredStrategyEvaluation(
                seq=int(row["seq"]),
                t_sim_s=float(row["t_sim_s"]),
                lap=int(row["lap"]),
                action=str(row["action"]),
                recommended_key=str(row["recommended_key"]),
                gain_vs_baseline_s=_optional_float(row["gain_vs_baseline_s"]),
                gain_low_s=_optional_float(row["gain_low_s"]),
                gain_high_s=_optional_float(row["gain_high_s"]),
                confidence=_optional_float(row["confidence"]),
                data_quality=str(row["data_quality"]),
                inputs_hash=str(row["inputs_hash"]),
                profile_hash=_optional_str(row["profile_hash"]),
                evaluation_json=str(row["evaluation_json"]),
                forecast_car_index=_optional_int(row["forecast_car_index"]),
                forecast_compound=_optional_str(row["forecast_compound"]),
                projected_lap_times_s=_optional_float_tuple_from_json(
                    row["projected_lap_times_json"]
                ),
            )

    def add_detected_events(self, session_id: int, events: Iterable[StoredDetectedEvent]) -> None:
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.lap,
                item.rule,
                item.event_id,
                item.phase,
                item.priority,
                item.category,
                item.message_key,
                item.facts_json,
                item.material_key,
            )
            for item in events
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO detected_events (session_id, seq, t_sim_s, lap, rule, event_id, "
                "phase, priority, category, message_key, facts_json, material_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "lap=excluded.lap, rule=excluded.rule, event_id=excluded.event_id, "
                "phase=excluded.phase, priority=excluded.priority, category=excluded.category, "
                "message_key=excluded.message_key, facts_json=excluded.facts_json, "
                "material_key=excluded.material_key",
                rows,
            )

    def add_gate_decisions(self, session_id: int, decisions: Iterable[StoredGateDecision]) -> None:
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.event_id,
                item.phase,
                item.outcome,
                item.reason,
                item.alert_id,
                None if item.interrupt is None else int(item.interrupt),
            )
            for item in decisions
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO gate_decisions (session_id, seq, t_sim_s, event_id, phase, "
                "outcome, reason, alert_id, interrupt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "event_id=excluded.event_id, phase=excluded.phase, outcome=excluded.outcome, "
                "reason=excluded.reason, alert_id=excluded.alert_id, interrupt=excluded.interrupt",
                rows,
            )

    def iter_detected_events(self, session_id: int) -> Iterator[StoredDetectedEvent]:
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,lap,rule,event_id,phase,priority,category,message_key,facts_json,"
            "material_key FROM detected_events WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            yield StoredDetectedEvent(
                int(row["seq"]),
                float(row["t_sim_s"]),
                _optional_int(row["lap"]),
                str(row["rule"]),
                str(row["event_id"]),
                str(row["phase"]),
                str(row["priority"]),
                str(row["category"]),
                str(row["message_key"]),
                str(row["facts_json"]),
                _optional_str(row["material_key"]),
            )

    def iter_gate_decisions(self, session_id: int) -> Iterator[StoredGateDecision]:
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,event_id,phase,outcome,reason,alert_id,interrupt "
            "FROM gate_decisions WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            interrupt = _optional_int(row["interrupt"])
            yield StoredGateDecision(
                int(row["seq"]),
                float(row["t_sim_s"]),
                str(row["event_id"]),
                str(row["phase"]),
                str(row["outcome"]),
                str(row["reason"]),
                _optional_str(row["alert_id"]),
                None if interrupt is None else bool(interrupt),
            )

    def add_llm_calls(self, session_id: int, calls: Iterable[StoredLLMCall]) -> None:
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.alert_id,
                item.kind,
                item.model,
                item.endpoint_host,
                item.prompt_version,
                item.parameters_json,
                item.context_hash,
                item.context_json,
                item.response_text,
                item.reply_json,
                None if item.validation_valid is None else int(item.validation_valid),
                item.validation_errors_json,
                item.outcome,
                item.fallback_reason,
                item.error,
                item.ttft_s,
                item.total_s,
                item.prompt_tokens,
                item.completion_tokens,
            )
            for item in calls
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO llm_calls (session_id, seq, t_sim_s, alert_id, kind, model, "
                "endpoint_host, prompt_version, parameters_json, context_hash, context_json, "
                "response_text, reply_json, validation_valid, validation_errors_json, outcome, "
                "fallback_reason, error, ttft_s, total_s, prompt_tokens, completion_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "alert_id=excluded.alert_id, kind=excluded.kind, model=excluded.model, "
                "endpoint_host=excluded.endpoint_host, prompt_version=excluded.prompt_version, "
                "parameters_json=excluded.parameters_json, context_hash=excluded.context_hash, "
                "context_json=excluded.context_json, response_text=excluded.response_text, "
                "reply_json=excluded.reply_json, validation_valid=excluded.validation_valid, "
                "validation_errors_json=excluded.validation_errors_json, "
                "outcome=excluded.outcome, fallback_reason=excluded.fallback_reason, "
                "error=excluded.error, ttft_s=excluded.ttft_s, total_s=excluded.total_s, "
                "prompt_tokens=excluded.prompt_tokens, "
                "completion_tokens=excluded.completion_tokens",
                rows,
            )

    def iter_llm_calls(self, session_id: int) -> Iterator[StoredLLMCall]:
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,alert_id,kind,model,endpoint_host,prompt_version,"
            "parameters_json,context_hash,context_json,response_text,reply_json,"
            "validation_valid,validation_errors_json,outcome,fallback_reason,error,ttft_s,"
            "total_s,prompt_tokens,completion_tokens FROM llm_calls "
            "WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            validation_valid = _optional_int(row["validation_valid"])
            yield StoredLLMCall(
                int(row["seq"]),
                float(row["t_sim_s"]),
                str(row["kind"]),
                str(row["model"]),
                str(row["outcome"]),
                _optional_str(row["alert_id"]),
                _optional_str(row["endpoint_host"]),
                _optional_str(row["prompt_version"]),
                _optional_str(row["parameters_json"]),
                _optional_str(row["context_hash"]),
                _optional_str(row["context_json"]),
                _optional_str(row["response_text"]),
                _optional_str(row["reply_json"]),
                None if validation_valid is None else bool(validation_valid),
                _optional_str(row["validation_errors_json"]),
                _optional_str(row["fallback_reason"]),
                _optional_str(row["error"]),
                _optional_float(row["ttft_s"]),
                _optional_float(row["total_s"]),
                _optional_int(row["prompt_tokens"]),
                _optional_int(row["completion_tokens"]),
            )

    def add_agent_messages(self, session_id: int, messages: Iterable[StoredAgentMessage]) -> None:
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.message_id,
                item.alert_id,
                item.event_id,
                item.priority,
                item.language,
                item.text,
                item.source,
                item.used_facts_json,
                item.lap,
                item.llm_call_id,
                int(item.interrupt),
                item.query_id,
                item.kind,
            )
            for item in messages
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO agent_messages (session_id, seq, t_sim_s, message_id, alert_id, "
                "event_id, priority, language, text, source, used_facts_json, lap, llm_call_id, "
                "interrupt, query_id, kind) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "message_id=excluded.message_id, alert_id=excluded.alert_id, "
                "event_id=excluded.event_id, priority=excluded.priority, "
                "language=excluded.language, text=excluded.text, source=excluded.source, "
                "used_facts_json=excluded.used_facts_json, lap=excluded.lap, "
                "llm_call_id=excluded.llm_call_id, interrupt=excluded.interrupt, "
                "query_id=excluded.query_id, kind=excluded.kind",
                rows,
            )

    def iter_agent_messages(self, session_id: int) -> Iterator[StoredAgentMessage]:
        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(agent_messages)")
        }
        query_id = "query_id" if "query_id" in columns else "NULL"
        kind = "kind" if "kind" in columns else "NULL"
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,message_id,alert_id,event_id,priority,language,text,source,"
            "used_facts_json,lap,llm_call_id,interrupt,"
            f"{query_id} AS query_id, {kind} AS kind FROM agent_messages "
            "WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            yield StoredAgentMessage(
                int(row["seq"]),
                float(row["t_sim_s"]),
                str(row["message_id"]),
                str(row["priority"]),
                str(row["language"]),
                str(row["text"]),
                str(row["source"]),
                _optional_str(row["alert_id"]),
                _optional_str(row["event_id"]),
                _optional_str(row["used_facts_json"]),
                _optional_int(row["lap"]),
                _optional_str(row["llm_call_id"]),
                bool(row["interrupt"]),
                _optional_str(row["query_id"]),
                _optional_str(row["kind"]),
            )

    def add_pilot_queries(self, session_id: int, queries: Iterable[StoredPilotQuery]) -> None:
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.query_id,
                item.text,
                item.language,
                item.intent,
                item.confidence,
                item.entities_json,
                item.clarification_json,
                item.facts_json,
                item.missing_json,
                item.answer_text,
                item.answer_kind,
                item.message_key,
                item.latency_s,
                item.followup_status,
                item.followup_message,
                item.exchange_json,
            )
            for item in queries
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO pilot_queries (session_id, seq, t_sim_s, query_id, text, language, "
                "intent, confidence, entities_json, clarification_json, facts_json, missing_json, "
                "answer_text, answer_kind, message_key, latency_s, followup_status, "
                "followup_message, exchange_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "query_id=excluded.query_id, text=excluded.text, language=excluded.language, "
                "intent=excluded.intent, confidence=excluded.confidence, "
                "entities_json=excluded.entities_json, "
                "clarification_json=excluded.clarification_json, "
                "facts_json=excluded.facts_json, missing_json=excluded.missing_json, "
                "answer_text=excluded.answer_text, answer_kind=excluded.answer_kind, "
                "message_key=excluded.message_key, latency_s=excluded.latency_s, "
                "followup_status=excluded.followup_status, "
                "followup_message=excluded.followup_message, "
                "exchange_json=excluded.exchange_json",
                rows,
            )

    def iter_pilot_queries(
        self, session_id: int, *, intent: str | None = None
    ) -> Iterator[StoredPilotQuery]:
        columns = {
            str(row["name"]) for row in self._connection.execute("PRAGMA table_info(pilot_queries)")
        }
        exchange_json = "exchange_json" if "exchange_json" in columns else "NULL"
        sql = (
            "SELECT seq,t_sim_s,query_id,text,language,intent,confidence,entities_json,"
            "clarification_json,facts_json,missing_json,answer_text,answer_kind,message_key,"
            "latency_s,followup_status,followup_message,"
            f"{exchange_json} AS exchange_json "
            "FROM pilot_queries WHERE session_id=?"
        )
        parameters: tuple[object, ...] = (session_id,)
        if intent is not None:
            sql += " AND intent=?"
            parameters += (intent,)
        cursor = self._connection.execute(sql + " ORDER BY seq", parameters)
        for row in cursor:
            yield StoredPilotQuery(
                int(row["seq"]),
                float(row["t_sim_s"]),
                str(row["query_id"]),
                str(row["language"]),
                str(row["intent"]),
                str(row["answer_text"]),
                str(row["answer_kind"]),
                str(row["message_key"]),
                _optional_str(row["text"]),
                _optional_float(row["confidence"]),
                str(row["entities_json"]),
                _optional_str(row["clarification_json"]),
                str(row["facts_json"]),
                str(row["missing_json"]),
                _optional_float(row["latency_s"]),
                str(row["followup_status"]),
                _optional_str(row["followup_message"]),
                _optional_str(row["exchange_json"]),
            )

    def add_voice_utterances(
        self, session_id: int, utterances: Iterable[StoredVoiceUtterance]
    ) -> None:
        """Inserta o reescribe preguntas reconocidas por su secuencia."""
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.utterance_id,
                item.text,
                item.confidence,
                item.duration_s,
                item.stt_s,
                item.language,
                item.action,
                item.query_id,
            )
            for item in utterances
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO voice_utterances "
                "(session_id, seq, t_sim_s, utterance_id, text, confidence, duration_s, "
                "stt_s, language, action, query_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "utterance_id=excluded.utterance_id, text=excluded.text, "
                "confidence=excluded.confidence, duration_s=excluded.duration_s, "
                "stt_s=excluded.stt_s, language=excluded.language, action=excluded.action, "
                "query_id=excluded.query_id",
                rows,
            )

    def iter_voice_utterances(self, session_id: int) -> Iterator[StoredVoiceUtterance]:
        """Itera las preguntas reconocidas en orden de secuencia."""
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,utterance_id,text,confidence,duration_s,stt_s,language,"
            "action,query_id FROM voice_utterances WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            yield StoredVoiceUtterance(
                seq=int(row["seq"]),
                t_sim_s=float(row["t_sim_s"]),
                utterance_id=str(row["utterance_id"]),
                confidence=float(row["confidence"]),
                duration_s=float(row["duration_s"]),
                stt_s=float(row["stt_s"]),
                language=str(row["language"]),
                text=_optional_str(row["text"]),
                action=_optional_str(row["action"]),
                query_id=_optional_str(row["query_id"]),
            )

    def add_speech_events(self, session_id: int, events: Iterable[StoredSpeechEvent]) -> None:
        """Inserta o reescribe resultados de habla por su secuencia."""
        rows = [
            (
                session_id,
                item.seq,
                item.t_sim_s,
                item.speech_id,
                item.priority,
                item.outcome,
                item.first_audio_s,
                item.total_s,
                item.alert_id,
                item.query_id,
                item.error,
            )
            for item in events
        ]
        if not rows:
            return
        with self.transaction() as connection:
            connection.executemany(
                "INSERT INTO speech_events "
                "(session_id, seq, t_sim_s, speech_id, priority, outcome, first_audio_s, "
                "total_s, alert_id, query_id, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, seq) DO UPDATE SET t_sim_s=excluded.t_sim_s, "
                "speech_id=excluded.speech_id, priority=excluded.priority, "
                "outcome=excluded.outcome, first_audio_s=excluded.first_audio_s, "
                "total_s=excluded.total_s, alert_id=excluded.alert_id, "
                "query_id=excluded.query_id, error=excluded.error",
                rows,
            )

    def iter_speech_events(self, session_id: int) -> Iterator[StoredSpeechEvent]:
        """Itera los resultados de habla en orden de secuencia."""
        cursor = self._connection.execute(
            "SELECT seq,t_sim_s,speech_id,priority,outcome,first_audio_s,total_s,"
            "alert_id,query_id,error FROM speech_events WHERE session_id=? ORDER BY seq",
            (session_id,),
        )
        for row in cursor:
            yield StoredSpeechEvent(
                seq=int(row["seq"]),
                t_sim_s=float(row["t_sim_s"]),
                speech_id=str(row["speech_id"]),
                priority=str(row["priority"]),
                outcome=str(row["outcome"]),
                first_audio_s=_optional_float(row["first_audio_s"]),
                total_s=_optional_float(row["total_s"]),
                alert_id=_optional_str(row["alert_id"]),
                query_id=_optional_str(row["query_id"]),
                error=_optional_str(row["error"]),
            )

    # ------------------------------------------------------------------
    # Fines de semana
    # ------------------------------------------------------------------

    def create_weekend(
        self,
        *,
        source: WeekendSource,
        label: str | None = None,
        track: str | None = None,
        weekend_link_id: int | None = None,
        season_link_id: int | None = None,
        created_at_utc: str | None = None,
    ) -> int:
        """Crea un fin de semana y devuelve su id."""
        created = created_at_utc or datetime.now(UTC).isoformat()
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO weekends "
                "(label, track, weekend_link_id, season_link_id, source, created_at_utc) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    label or _weekend_label(track, season_link_id, weekend_link_id),
                    track,
                    weekend_link_id,
                    season_link_id,
                    source,
                    created,
                ),
            )
        if cursor.lastrowid is None:
            raise StoreError("SQLite no devolvió el id del fin de semana creado")
        return int(cursor.lastrowid)

    def get_weekend(self, weekend_id: int) -> WeekendInfo | None:
        """Devuelve un fin de semana por id, o ``None`` si no existe."""
        row = self._connection.execute(
            f"SELECT {', '.join(_WEEKEND_COLUMNS)} FROM weekends WHERE id = ?",
            (weekend_id,),
        ).fetchone()
        return None if row is None else _weekend_from_row(row)

    def list_weekends(self) -> list[WeekendInfo]:
        """Devuelve todos los fines de semana, del más antiguo al más reciente."""
        rows = self._connection.execute(
            f"SELECT {', '.join(_WEEKEND_COLUMNS)} FROM weekends ORDER BY id"
        ).fetchall()
        return [_weekend_from_row(row) for row in rows]

    def find_weekend(
        self,
        *,
        weekend_link_id: int,
        season_link_id: int | None = None,
    ) -> WeekendInfo | None:
        """Busca el fin de semana que corresponde a los identificadores del juego."""
        row = self._connection.execute(
            f"SELECT {', '.join(_WEEKEND_COLUMNS)} FROM weekends "
            "WHERE weekend_link_id = ? AND season_link_id IS ? ORDER BY id LIMIT 1",
            (weekend_link_id, season_link_id),
        ).fetchone()
        return None if row is None else _weekend_from_row(row)

    def list_weekend_sessions(self, weekend_id: int) -> list[SessionInfo]:
        """Devuelve las sesiones enlazadas a un fin de semana, por orden de id."""
        rows = self._connection.execute(
            f"SELECT {_session_select_columns(self._connection)} FROM sessions "
            "WHERE weekend_id = ? ORDER BY id",
            (weekend_id,),
        ).fetchall()
        return [_session_from_row(row) for row in rows]

    def unlinked_sessions(self) -> list[SessionInfo]:
        """Devuelve las sesiones que no pertenecen a ningún fin de semana."""
        rows = self._connection.execute(
            f"SELECT {_session_select_columns(self._connection)} FROM sessions "
            "WHERE weekend_id IS NULL ORDER BY id"
        ).fetchall()
        return [_session_from_row(row) for row in rows]

    def link_sessions(self, session_ids: Sequence[int], *, label: str | None = None) -> int:
        """Enlaza manualmente sesiones del mismo circuito en un fin de semana.

        Rechaza sesiones sin circuito conocido y sesiones de circuitos distintos.
        Si todas las sesiones ya comparten un fin de semana, lo reutiliza y solo
        incorpora las que falten. Devuelve el id del fin de semana resultante.
        """
        unique_ids = list(dict.fromkeys(session_ids))
        if not unique_ids:
            raise StoreError("Indica al menos una sesión para enlazar.")
        with self.transaction() as connection:
            tracks: list[str] = []
            current_weekends: list[int | None] = []
            for session_id in unique_ids:
                row = connection.execute(
                    "SELECT track, weekend_id FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    raise StoreError(f"No existe la sesión {session_id}")
                track = _optional_str(row["track"])
                if track is None:
                    raise StoreError(
                        f"La sesión {session_id} no tiene circuito conocido; "
                        "no se puede validar el enlace."
                    )
                tracks.append(track)
                current_weekends.append(_optional_int(row["weekend_id"]))
            distinct = sorted(set(tracks))
            if len(distinct) > 1:
                raise StoreError(
                    "No se pueden enlazar sesiones de circuitos distintos: " + ", ".join(distinct)
                )
            track = distinct[0]
            existing = {weekend for weekend in current_weekends if weekend is not None}
            if len(existing) == 1:
                weekend_id = next(iter(existing))
                connection.executemany(
                    "UPDATE sessions SET weekend_id = ? WHERE id = ?",
                    [(weekend_id, session_id) for session_id in unique_ids],
                )
                if label is not None:
                    connection.execute(
                        "UPDATE weekends SET label = ? WHERE id = ?", (label, weekend_id)
                    )
                return weekend_id

            cursor = connection.execute(
                "INSERT INTO weekends "
                "(label, track, weekend_link_id, season_link_id, source, created_at_utc) "
                "VALUES (?, ?, NULL, NULL, 'manual', ?)",
                (label or track, track, datetime.now(UTC).isoformat()),
            )
            if cursor.lastrowid is None:
                raise StoreError("SQLite no devolvió el id del fin de semana creado")
            weekend_id = int(cursor.lastrowid)
            connection.executemany(
                "UPDATE sessions SET weekend_id = ? WHERE id = ?",
                [(weekend_id, session_id) for session_id in unique_ids],
            )
            for previous in existing:
                if previous is None or previous == weekend_id:
                    continue
                remaining = connection.execute(
                    "SELECT COUNT(*) FROM sessions WHERE weekend_id = ?", (previous,)
                ).fetchone()[0]
                if remaining == 0:
                    connection.execute("DELETE FROM weekends WHERE id = ?", (previous,))
        return weekend_id

    def unlink_session(self, session_id: int) -> int | None:
        """Desvincula una sesión de su fin de semana.

        Devuelve el id del fin de semana del que se separó, o ``None`` si no estaba
        enlazada. Un fin de semana que se queda sin sesiones se elimina.
        """
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT weekend_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"No existe la sesión {session_id}")
            weekend_id = _optional_int(row["weekend_id"])
            if weekend_id is None:
                return None
            connection.execute("UPDATE sessions SET weekend_id = NULL WHERE id = ?", (session_id,))
            remaining = connection.execute(
                "SELECT COUNT(*) FROM sessions WHERE weekend_id = ?", (weekend_id,)
            ).fetchone()[0]
            if remaining == 0:
                connection.execute("DELETE FROM weekends WHERE id = ?", (weekend_id,))
        return weekend_id

    def _ensure_game_weekend(
        self,
        connection: sqlite3.Connection,
        *,
        weekend_link_id: int,
        season_link_id: int | None,
        track: str | None,
    ) -> int:
        """Devuelve el fin de semana de los identificadores del juego, creándolo si falta."""
        row = connection.execute(
            "SELECT id, track FROM weekends WHERE weekend_link_id = ? "
            "AND season_link_id IS ? ORDER BY id LIMIT 1",
            (weekend_link_id, season_link_id),
        ).fetchone()
        if row is not None:
            weekend_id = int(row["id"])
            if track is not None and _optional_str(row["track"]) is None:
                connection.execute(
                    "UPDATE weekends SET track = ?, label = COALESCE(label, ?) WHERE id = ?",
                    (track, _weekend_label(track, season_link_id, weekend_link_id), weekend_id),
                )
            return weekend_id
        cursor = connection.execute(
            "INSERT INTO weekends "
            "(label, track, weekend_link_id, season_link_id, source, created_at_utc) "
            "VALUES (?, ?, ?, ?, 'game_ids', ?)",
            (
                _weekend_label(track, season_link_id, weekend_link_id),
                track,
                weekend_link_id,
                season_link_id,
                datetime.now(UTC).isoformat(),
            ),
        )
        if cursor.lastrowid is None:  # pragma: no cover - defensivo
            raise StoreError("SQLite no devolvió el id del fin de semana creado")
        return int(cursor.lastrowid)

    # ------------------------------------------------------------------
    # Lectura
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[SessionInfo]:
        """Devuelve todas las sesiones, de la más antigua a la más reciente."""
        rows = self._connection.execute(
            f"SELECT {_session_select_columns(self._connection)} FROM sessions ORDER BY id"
        ).fetchall()
        return [_session_from_row(row) for row in rows]

    def get_session(self, session_id: int) -> SessionInfo | None:
        """Devuelve una sesión por id, o ``None`` si no existe."""
        row = self._connection.execute(
            f"SELECT {_session_select_columns(self._connection)} FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return None if row is None else _session_from_row(row)

    def iter_laps(self, session_id: int, *, car_index: int | None = None) -> Iterator[LapRecord]:
        """Itera las vueltas de una sesión ordenadas por coche y número de vuelta."""
        sql = (
            f"SELECT {', '.join(_LAP_COLUMNS)} FROM laps WHERE session_id = ?"
            + (" AND car_index = ?" if car_index is not None else "")
            + " ORDER BY car_index, lap_number"
        )
        parameters: tuple[Any, ...] = (
            (session_id, car_index) if car_index is not None else (session_id,)
        )
        for row in self._connection.execute(sql, parameters):
            yield _lap_from_row(row)

    def iter_events(self, session_id: int, *, kind: str | None = None) -> Iterator[StoredEvent]:
        """Itera los eventos de una sesión en orden de secuencia."""
        sql = (
            "SELECT seq, kind, t_sim_s, car_index, lap_number, value, previous_value "
            "FROM events WHERE session_id = ?"
            + (" AND kind = ?" if kind is not None else "")
            + " ORDER BY seq, id"
        )
        parameters: tuple[Any, ...] = (session_id, kind) if kind is not None else (session_id,)
        for row in self._connection.execute(sql, parameters):
            yield StoredEvent(
                seq=int(row["seq"]),
                kind=str(row["kind"]),
                t_sim_s=float(row["t_sim_s"]),
                car_index=_optional_int(row["car_index"]),
                lap_number=_optional_int(row["lap_number"]),
                value=_optional_str(row["value"]),
                previous_value=_optional_str(row["previous_value"]),
            )

    def iter_metric_samples(
        self,
        session_id: int,
        *,
        key: str | None = None,
        lap: int | None = None,
    ) -> Iterator[MetricSample]:
        """Itera las muestras de métricas en orden de inserción."""
        clauses = ["session_id = ?"]
        parameters: list[Any] = [session_id]
        if key is not None:
            clauses.append("key = ?")
            parameters.append(key)
        if lap is not None:
            clauses.append("lap = ?")
            parameters.append(lap)
        sql = (
            "SELECT t_session_s, t_sim_s, lap, key, value_num, value_text, unit, quality, "
            "sample_count FROM metric_samples WHERE " + " AND ".join(clauses) + " ORDER BY id"
        )
        for row in self._connection.execute(sql, parameters):
            yield MetricSample(
                t_sim_s=float(row["t_sim_s"]),
                key=str(row["key"]),
                quality=str(row["quality"]),
                unit=str(row["unit"]),
                sample_count=int(row["sample_count"]),
                t_session_s=_optional_float(row["t_session_s"]),
                lap=_optional_int(row["lap"]),
                value_num=_optional_float(row["value_num"]),
                value_text=_optional_str(row["value_text"]),
            )

    def iter_errors(self, session_id: int) -> Iterator[StoredError]:
        """Itera los errores registrados de una sesión en orden de inserción."""
        for row in self._connection.execute(
            "SELECT t_sim_s, code, params_json FROM app_errors WHERE session_id = ? ORDER BY id",
            (session_id,),
        ):
            yield StoredError(
                t_sim_s=float(row["t_sim_s"]),
                code=str(row["code"]),
                params_json=_optional_str(row["params_json"]),
            )

    def iter_stint_summaries(self, session_id: int) -> Iterator[StintSummary]:
        """Itera los resúmenes de tanda de una sesión por coche y tanda."""
        cursor = self._connection.execute(
            "SELECT car_index, stint_index, start_lap, end_lap, laps, compound, "
            "visual_compound, clean_laps, tyre_age_start, tyre_age_end, fuel_start_kg, "
            "fuel_end_kg, pace_mean_s, pace_mean_fuel_corrected_s, pace_trend_s_per_lap, "
            "pace_trend_fuel_corrected_s_per_lap, wear_start_pct, wear_end_pct, "
            "wear_rate_pct_per_lap, track_temperature_mean_c, weather_json, representative, "
            "quality FROM stint_summaries WHERE session_id = ? "
            "ORDER BY car_index, stint_index",
            (session_id,),
        )
        for row in cursor:
            yield StintSummary(
                car_index=int(row["car_index"]),
                stint_index=int(row["stint_index"]),
                start_lap=int(row["start_lap"]),
                end_lap=_optional_int(row["end_lap"]),
                laps=int(row["laps"]),
                compound=_optional_str(row["compound"]),
                visual_compound=_optional_str(row["visual_compound"]),
                clean_laps=int(row["clean_laps"]),
                tyre_age_start=_optional_int(row["tyre_age_start"]),
                tyre_age_end=_optional_int(row["tyre_age_end"]),
                fuel_start_kg=_optional_float(row["fuel_start_kg"]),
                fuel_end_kg=_optional_float(row["fuel_end_kg"]),
                pace_mean_s=_optional_float(row["pace_mean_s"]),
                pace_mean_fuel_corrected_s=_optional_float(row["pace_mean_fuel_corrected_s"]),
                pace_trend_s_per_lap=_optional_float(row["pace_trend_s_per_lap"]),
                pace_trend_fuel_corrected_s_per_lap=_optional_float(
                    row["pace_trend_fuel_corrected_s_per_lap"]
                ),
                wear_start_pct=_optional_float(row["wear_start_pct"]),
                wear_end_pct=_optional_float(row["wear_end_pct"]),
                wear_rate_pct_per_lap=_optional_float(row["wear_rate_pct_per_lap"]),
                track_temperature_mean_c=_optional_float(row["track_temperature_mean_c"]),
                weather=tuple(str(item) for item in json.loads(row["weather_json"])),
                representative=bool(row["representative"]),
                quality=Quality(str(row["quality"])),
            )

    def iter_tyre_inventory(
        self,
        session_id: int,
        *,
        kind: InventoryKind | None = None,
    ) -> Iterator[TyreInventorySnapshot]:
        """Itera las instantáneas del inventario de neumáticos de una sesión."""
        sql = (
            "SELECT kind, set_index, actual_tyre_compound, visual_tyre_compound, wear_pct, "
            "available, lifespan_laps, usable_life_laps, lap_delta_time_ms, "
            "recommended_session, fitted FROM tyre_inventory_snapshots WHERE session_id = ?"
            + (" AND kind = ?" if kind is not None else "")
            + " ORDER BY kind, set_index"
        )
        parameters: tuple[Any, ...] = (session_id, kind) if kind is not None else (session_id,)
        for row in self._connection.execute(sql, parameters):
            yield TyreInventorySnapshot(
                kind=row["kind"],
                set_index=int(row["set_index"]),
                actual_tyre_compound=_optional_str(row["actual_tyre_compound"]),
                visual_tyre_compound=_optional_str(row["visual_tyre_compound"]),
                wear_pct=float(row["wear_pct"]),
                available=_bool_from_column(row["available"]),
                lifespan_laps=int(row["lifespan_laps"]),
                usable_life_laps=int(row["usable_life_laps"]),
                lap_delta_time_ms=int(row["lap_delta_time_ms"]),
                recommended_session=_optional_str(row["recommended_session"]),
                fitted=_bool_from_column(row["fitted"]),
            )


def _open_writable(location: str) -> sqlite3.Connection:
    if location == ":memory:":
        path = location
    else:
        expanded = Path(location).expanduser()
        expanded.parent.mkdir(parents=True, exist_ok=True)
        path = str(expanded)
    return sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000,
        check_same_thread=False,
    )


def _open_readonly(location: str) -> sqlite3.Connection:
    if location == ":memory:":
        raise StoreError("Una base en memoria no puede abrirse en solo lectura")
    path = Path(location).expanduser().resolve()
    if not path.is_file():
        raise StoreError(f"No existe la base de datos: {path}")
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000
        )
    except sqlite3.Error as exc:  # pragma: no cover - defensivo
        raise StoreError(f"No se pudo abrir la base de datos {path}: {exc}") from exc
    connection.execute("PRAGMA query_only = ON")
    return connection


def _session_select_columns(connection: sqlite3.Connection) -> str:
    available = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
    }
    return ", ".join(
        f"NULL AS {column}" if column not in available else column for column in _SESSION_COLUMNS
    )


def _session_from_row(row: sqlite3.Row) -> SessionInfo:
    row_values = dict(row)
    return SessionInfo(
        id=int(row["id"]),
        session_uid=int(row["session_uid"]),
        source=row["source"],
        started_at_utc=str(row["started_at_utc"]),
        ended_at_utc=_optional_str(row["ended_at_utc"]),
        incomplete=bool(row["incomplete"]),
        game_format=_optional_str(row["game_format"]),
        game_year=_optional_int(row["game_year"]),
        game_version=_optional_str(row["game_version"]),
        track=_optional_str(row["track"]),
        session_type=_optional_str(row["session_type"]),
        total_laps=_optional_int(row["total_laps"]),
        capture_path=_optional_str(row["capture_path"]),
        capture_sha256=_optional_str(row["capture_sha256"]),
        tool_version=_optional_str(row["tool_version"]),
        parser_version=_optional_str(row["parser_version"]),
        config_hash=_optional_str(row["config_hash"]),
        config_json=_optional_str(row["config_json"]),
        fingerprint=_optional_str(row["fingerprint"]),
        final_metrics_json=_optional_str(row["final_metrics_json"]),
        season_link_id=_optional_int(row["season_link_id"]),
        weekend_link_id=_optional_int(row["weekend_link_id"]),
        session_link_id=_optional_int(row["session_link_id"]),
        weekend_structure_json=_optional_str(row["weekend_structure_json"]),
        weekend_id=_optional_int(row["weekend_id"]),
        profile_json=_optional_str(row["profile_json"]),
        profile_hash=_optional_str(row["profile_hash"]),
        strategy_fingerprint=_optional_str(row["strategy_fingerprint"]),
        gate_fingerprint=(_optional_str(row_values.get("gate_fingerprint"))),
        agent_fingerprint=_optional_str(row_values.get("agent_fingerprint")),
        pilot_fingerprint=_optional_str(row_values.get("pilot_fingerprint")),
        voice_fingerprint=_optional_str(row_values.get("voice_fingerprint")),
    )


def _weekend_from_row(row: sqlite3.Row) -> WeekendInfo:
    return WeekendInfo(
        id=int(row["id"]),
        source=row["source"],
        created_at_utc=str(row["created_at_utc"]),
        label=_optional_str(row["label"]),
        track=_optional_str(row["track"]),
        weekend_link_id=_optional_int(row["weekend_link_id"]),
        season_link_id=_optional_int(row["season_link_id"]),
    )


def _weekend_label(
    track: str | None, season_link_id: int | None, weekend_link_id: int | None
) -> str | None:
    """Etiqueta legible cuando no se indica una explícita."""
    if track and weekend_link_id is not None and season_link_id is not None:
        return f"{track} (T{season_link_id} · fin de semana {weekend_link_id})"
    if track and weekend_link_id is not None:
        return f"{track} (fin de semana {weekend_link_id})"
    return track


def _lap_from_row(row: sqlite3.Row) -> LapRecord:
    values = {column: _decode_lap_column(column, row[column]) for column in _LAP_COLUMNS}
    return LapRecord(**values)


def _encode_lap_column(name: str, value: Any) -> Any:
    if name in LAP_JSON_COLUMNS:
        if value is None:
            return None
        return json.dumps(
            _json_value(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    if name in LAP_BOOL_COLUMNS:
        return _bool_or_none(value)
    return value


def _decode_lap_column(name: str, value: Any) -> Any:
    if name in LAP_JSON_COLUMNS:
        if value is None:
            return None
        parsed = json.loads(value)
        if name in {"track_status_seen", "weather_seen", "flags"}:
            return frozenset(parsed)
        return tuple(parsed)
    if name in LAP_BOOL_COLUMNS:
        return None if value is None else bool(value)
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, (frozenset, set)):
        return sorted(_json_value(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _bool_or_none(value: bool | None) -> int | None:
    return None if value is None else int(value)


def _bool_from_column(value: Any) -> bool | None:
    """Interpreta una columna entera como booleano, conservando NULL."""
    return None if value is None else bool(value)


def _validate_utterance(
    utterance_id: str,
    confidence: float,
    duration_s: float,
    stt_s: float,
    language: str,
    text: str | None,
) -> None:
    if not utterance_id or not language:
        raise ValueError("utterance_id y language no pueden estar vacíos")
    if text is not None and not isinstance(text, str):
        raise ValueError("text debe ser texto o None")
    for name, value in (
        ("confidence", confidence),
        ("duration_s", duration_s),
        ("stt_s", stt_s),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} debe ser un número finito")
        if not math.isfinite(value):
            raise ValueError(f"{name} debe ser un número finito")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence debe estar entre 0 y 1")
    if duration_s < 0 or stt_s < 0:
        raise ValueError("duration_s y stt_s no pueden ser negativos")


def _validate_speech_event(
    speech_id: str,
    priority: str,
    outcome: str,
    first_audio_s: float | None,
    total_s: float | None,
) -> None:
    for name, value in (
        ("speech_id", speech_id),
        ("priority", priority),
        ("outcome", outcome),
    ):
        if not value:
            raise ValueError(f"{name} no puede estar vacío")
    for name, value in (("first_audio_s", first_audio_s), ("total_s", total_s)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} debe ser un número finito")
        if not math.isfinite(value):
            raise ValueError(f"{name} debe ser un número finito")
        if value < 0:
            raise ValueError(f"{name} no puede ser negativo")


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _optional_float_tuple_from_json(value: Any) -> tuple[float, ...] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise StoreError("La proyección de vueltas guardada no es JSON válido.") from exc
    if not isinstance(parsed, list) or any(
        isinstance(item, bool)
        or not isinstance(item, (int, float))
        or not math.isfinite(item)
        or item <= 0.0
        for item in parsed
    ):
        raise StoreError("La proyección de vueltas guardada contiene valores no válidos.")
    return tuple(float(item) for item in parsed)


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)
