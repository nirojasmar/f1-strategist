"""Pruebas del contrato JSON de la API (Fase 8, V11)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import pytest
from pydantic import TypeAdapter, ValidationError

from f1_strategist.agent.types import AgentMessage, AgentSnapshot, MessageSource
from f1_strategist.api.contract import (
    CONTRACT_VERSION,
    AnswerState,
    Command,
    ContractVersionError,
    Delta,
    FactEntry,
    Snapshot,
    StreamMessage,
    answer_from_pilot,
    check_contract_version,
    export_schema,
    snapshot_from_session,
)
from f1_strategist.events.types import EventPhase, EventPriority, EventSignal, EventsSnapshot
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.types import Metric, Quality, Window
from f1_strategist.pilot.types import AnswerKind, Intent, PilotAnswer, PilotSnapshot
from f1_strategist.ports import SessionPort
from f1_strategist.race_state import CarSnapshot, RaceSessionSnapshot, RaceStateSnapshot
from f1_strategist.receiver import StatsSnapshot
from f1_strategist.strategy.types import StrategySnapshot
from f1_strategist.voice.types import VoiceSnapshot

ROOT = Path(__file__).resolve().parents[1]
RAW_TELEMETRY_FIELDS = {
    "last_header",
    "packets_by_id",
    "sequence_by_id",
    "parser_rejections",
    "ignored_packets_by_id",
    "unverified_game_versions",
    "ers_store_j",
    "ers_deployed_this_lap_j",
    "ers_harvested_mguk_j",
    "ers_harvested_mguh_j",
    "ers_deploy_mode",
    "drs_allowed",
    "fitted_tyre",
}


class _EmptyPort:
    pass


class _Port:
    bound_port = 20777
    receiver_error = None
    capture_path = Path("capture.f1cap")

    def snapshot(self) -> StatsSnapshot:
        return StatsSnapshot(started_monotonic=0.0, received=10)

    def race_snapshot(self) -> RaceStateSnapshot:
        session = RaceSessionSnapshot(
            uid=1,
            session_type="R",
            track="Test",
            total_laps=10,
            started=True,
            ended=False,
        )
        car = CarSnapshot(car_index=0, name="Pilot", team="Team", position=2, fuel_kg=12.5)
        return RaceStateSnapshot(
            session=session,
            current_lap=3,
            player_car_index=0,
            cars=(car,),
            freshness=(),
            events=(),
        )

    def metrics_snapshot(self) -> MetricsSnapshot:
        metric = Metric(
            key="fuel",
            value=12.5,
            unit="kg",
            window=Window(kind="instant"),
            quality=Quality.OK,
            sample_count=3,
            computed_at_monotonic=1.0,
        )
        return MetricsSnapshot(metrics={"fuel": metric})

    def strategy_snapshot(self) -> StrategySnapshot:
        return StrategySnapshot()

    def events_snapshot(self) -> EventsSnapshot:
        event = EventSignal(
            rule="fuel_low",
            event_id="e1",
            phase=EventPhase.OPENED,
            priority=EventPriority.CRITICAL,
            category="fuel",
            message_key="events.fuel_low",
            facts=(("gap", 1.5),),
            lap=3,
        )
        return EventsSnapshot(active_events=(event,), counters={"opened": 1})

    def agent_snapshot(self) -> AgentSnapshot:
        message = AgentMessage(
            message_id="m1",
            alert_id=None,
            event_id=None,
            priority=EventPriority.CRITICAL,
            language="es",
            text="hola",
            source=MessageSource.TEMPLATE,
        )
        return AgentSnapshot(messages=(message,), counters={"emitted": 1})

    def pilot_snapshot(self) -> PilotSnapshot:
        return PilotSnapshot()

    def voice_snapshot(self) -> VoiceSnapshot:
        return VoiceSnapshot()

    def ask_pilot(self, text: str) -> Any:
        raise NotImplementedError

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None:
        return None


def test_contract_version_accepts_same_major() -> None:
    assert check_contract_version("1.4.9") == "1.4.9"


@pytest.mark.parametrize("version", ["2.0.0", "0.9.0", "10.0.0"])
def test_contract_version_rejects_other_major(version: str) -> None:
    with pytest.raises(ContractVersionError, match="incompatible"):
        check_contract_version(version)


@pytest.mark.parametrize("version", ["1.0", "1.0.0.0", "x.y.z", ""])
def test_contract_version_rejects_malformed(version: str) -> None:
    with pytest.raises(ContractVersionError, match="MAJOR.MINOR.PATCH"):
        check_contract_version(version)


def test_answer_params_are_plain_json() -> None:
    params = MappingProxyType(
        {
            "nested": MappingProxyType({"value": 1}),
            "items": [MappingProxyType({"flag": True})],
        }
    )
    state = AnswerState.model_validate({"query_id": "q1", "params": params})
    assert state.params == {"nested": {"value": 1}, "items": [{"flag": True}]}
    assert json.loads(state.model_dump_json())["params"] == state.params


def test_fact_entry_preserves_booleans() -> None:
    assert FactEntry(name="flag", value=True).value is True
    assert FactEntry(name="flag", value=False).value is False
    assert '"value":true' in FactEntry(name="flag", value=True).model_dump_json()


def test_answer_from_pilot_projects_nested_params() -> None:
    answer = PilotAnswer(
        query_id="q1",
        intent=Intent.ASK_STRATEGY,
        kind=AnswerKind.ANSWER,
        text="Vas tercero.",
        message_key="pilot.answer",
        params=MappingProxyType({"nested": MappingProxyType({"value": 2})}),
        latency_s=0.5,
    )
    state = answer_from_pilot(answer)
    assert state.query_id == "q1"
    assert state.params == {"nested": {"value": 2}}
    json.loads(state.model_dump_json())


def test_connection_last_packet_age_is_computed_from_now() -> None:
    class PacketPort(_Port):
        def snapshot(self) -> StatsSnapshot:
            return StatsSnapshot(started_monotonic=0.0, received=10, last_packet_monotonic=5.0)

    port = PacketPort()
    assert snapshot_from_session(port, now=7.5).connection.last_packet_age_s == 2.5
    assert snapshot_from_session(port, now=4.0).connection.last_packet_age_s == 0.0
    assert snapshot_from_session(port).connection.last_packet_age_s is None


def test_snapshot_carries_contract_version() -> None:
    assert Snapshot().contract_version == CONTRACT_VERSION
    assert Snapshot(contract_version="1.9.9").contract_version == "1.9.9"
    with pytest.raises(ValidationError, match="incompatible"):
        Snapshot(contract_version="2.0.0")


def test_delta_rejects_negative_seq() -> None:
    assert Delta(seq=2).seq == 2
    with pytest.raises(ValidationError):
        Delta(seq=-1)


def test_commands_validate_and_forbid_extra_fields() -> None:
    adapter: TypeAdapter[Any] = TypeAdapter(Command)
    assert adapter.validate_python({"type": "ask", "text": "¿Puedo parar?"}).type == "ask"
    assert adapter.validate_python({"type": "mute"}).type == "mute"
    assert adapter.validate_python({"type": "set_voice", "volume": 0.5}).volume == 0.5
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "mute", "extra": 1})
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "set_voice", "volume": 1.5})
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "ask", "text": ""})


def test_stream_messages_are_discriminated() -> None:
    adapter: TypeAdapter[Any] = TypeAdapter(StreamMessage)
    message = adapter.validate_python(
        {
            "type": "agent_message",
            "message": {"message_id": "m1"},
        }
    )
    assert type(message).__name__ == "AgentMessageEnvelope"
    error = adapter.validate_python({"type": "error", "error": {"code": "internal"}})
    assert type(error).__name__ == "ErrorEnvelope"
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "agent_message", "message": {"message_id": "m1"}, "x": 1})


def test_export_schema_is_deterministic_and_matches_models() -> None:
    first = export_schema()
    assert first == export_schema()
    defs = first["$defs"]
    assert set(first["models"]) == {"Snapshot", "Delta", "StreamMessage", "Command"}
    for name, ref in first["models"].items():
        assert ref == {"$ref": f"#/$defs/{name}"}
        assert name in defs
    assert set(defs["Snapshot"]["properties"]) == set(Snapshot.model_fields)
    assert set(defs["Delta"]["properties"]) == set(Delta.model_fields)
    assert json.loads(json.dumps(first, sort_keys=True)) == first


def test_schema_exposes_no_raw_telemetry() -> None:
    defs = export_schema()["$defs"]

    def walk(node: Any) -> set[str]:
        names: set[str] = set()
        if isinstance(node, dict):
            names.update(node.get("properties", {}))
            for value in node.values():
                names.update(walk(value))
        elif isinstance(node, list):
            for item in node:
                names.update(walk(item))
        return names

    assert not (walk(defs) & RAW_TELEMETRY_FIELDS)


def test_snapshot_from_empty_port_uses_defaults() -> None:
    snapshot = snapshot_from_session(cast(SessionPort, _EmptyPort()))
    assert snapshot.contract_version == CONTRACT_VERSION
    assert snapshot.connection.received == 0
    assert snapshot.race.player is None
    assert snapshot.metrics.metrics == {}
    assert snapshot.voice.state == "disabled"


def test_snapshot_from_session_projects_sections() -> None:
    snapshot = snapshot_from_session(cast(SessionPort, _Port()))
    assert snapshot.connection.bound_port == 20777
    assert snapshot.connection.capture_path == "capture.f1cap"
    assert snapshot.connection.received == 10
    assert snapshot.session.track == "Test"
    assert snapshot.race.player is not None
    assert snapshot.race.player.name == "Pilot"
    assert snapshot.race.player.fuel_kg == 12.5
    assert snapshot.metrics.metrics["fuel"].value == 12.5
    assert snapshot.events.active_events[0].event_id == "e1"
    assert snapshot.events.active_events[0].facts[0].name == "gap"
    assert snapshot.events.counters == {"opened": 1}
    assert snapshot.radio.messages[0].text == "hola"
    assert snapshot.radio.messages[0].priority == "critical"
    assert snapshot.strategy.available is False


def _gen_types_module() -> Any:
    path = ROOT / "scripts" / "gen_types.py"
    spec = importlib.util.spec_from_file_location("gen_types", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_types_regeneration_is_idempotent() -> None:
    module = _gen_types_module()
    assert module.render_files() == module.render_files()


def test_generated_files_are_current() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_types.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
