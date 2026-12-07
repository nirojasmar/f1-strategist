"""Pruebas del servidor de la API (Fase 8, V12)."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from rich.console import Console

import f1_strategist.api.server as api_server
import f1_strategist.cli as cli_module
from f1_strategist.agent.types import AgentMessage, AgentSnapshot, MessageSource
from f1_strategist.api.bridge import ClientFeed, CoreBridge, FeedClosed
from f1_strategist.api.contract import (
    CONTRACT_VERSION,
    ActiveEvent,
    Delta,
    Snapshot,
)
from f1_strategist.api.server import create_app
from f1_strategist.config import ApiConfig
from f1_strategist.events.types import EventPhase, EventPriority, EventSignal, EventsSnapshot
from f1_strategist.metrics.engine import MetricsSnapshot
from f1_strategist.metrics.types import Metric, Quality, Window
from f1_strategist.pilot.types import (
    AnswerKind,
    Intent,
    PilotAnswer,
    PilotExchange,
    PilotQuery,
    PilotSnapshot,
)
from f1_strategist.race_state import CarSnapshot, RaceSessionSnapshot, RaceStateSnapshot
from f1_strategist.receiver import StatsSnapshot
from f1_strategist.strategy.types import StrategySnapshot
from f1_strategist.voice.types import VoiceSnapshot

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
pytest.importorskip("starlette")

TestClient = importlib.import_module("fastapi.testclient").TestClient
WebSocketDisconnect = importlib.import_module("starlette.websockets").WebSocketDisconnect


def _message(message_id: str, text: str = "hola") -> AgentMessage:
    return AgentMessage(
        message_id=message_id,
        alert_id=None,
        event_id=None,
        priority=EventPriority.CRITICAL,
        language="es",
        text=text,
        source=MessageSource.TEMPLATE,
    )


def _signal(event_id: str) -> EventSignal:
    return EventSignal(
        rule="fuel_low",
        event_id=event_id,
        phase=EventPhase.OPENED,
        priority=EventPriority.CRITICAL,
        category="fuel",
        message_key="events.fuel_low",
        facts=(("gap", 1.5),),
        lap=3,
    )


class FakePort:
    """Puerto en memoria que se puede mutar entre instantáneas."""

    def __init__(self) -> None:
        self.bound_port = 20777
        self.receiver_error: str | None = None
        self.capture_path: Path | None = Path("capture.f1cap")
        self.messages: tuple[AgentMessage, ...] = ()
        self.events: tuple[EventSignal, ...] = ()
        self.answers: tuple[PilotExchange, ...] = ()
        self.asked: list[str] = []
        self.voice: dict[str, Any] = {}
        self.session_uid = 1
        self.reset_seq = 0

    def snapshot(self) -> StatsSnapshot:
        return StatsSnapshot(started_monotonic=0.0, received=10)

    def race_snapshot(self) -> RaceStateSnapshot:
        session = RaceSessionSnapshot(
            uid=self.session_uid,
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
        return EventsSnapshot(
            active_events=self.events, counters={"opened": 1}, reset_seq=self.reset_seq
        )

    def agent_snapshot(self) -> AgentSnapshot:
        return AgentSnapshot(messages=self.messages, counters={"emitted": 1})

    def ask_pilot(self, text: str) -> PilotAnswer:
        self.asked.append(text)
        query = PilotQuery(query_id="q1", text=text, language="es", received_at=1.0)
        answer = PilotAnswer(
            query_id="q1",
            intent=Intent.ASK_STRATEGY,
            kind=AnswerKind.ANSWER,
            text="Sí",
            message_key="pilot.answer",
        )
        self.answers = (PilotExchange(query=query, answer=answer),)
        return answer

    def pilot_snapshot(self) -> PilotSnapshot:
        return PilotSnapshot(recent=self.answers)

    def voice_snapshot(self) -> VoiceSnapshot:
        return VoiceSnapshot()

    def set_voice(
        self,
        *,
        mute: bool | None = None,
        volume: float | None = None,
        rate: float | None = None,
    ) -> None:
        self.voice = {"mute": mute, "volume": volume, "rate": rate}


class BrokenPort:
    """Núcleo caído: todas las instantáneas fallan."""

    bound_port = 0
    receiver_error = "receiver caído"
    capture_path = None

    def _fail(self) -> Any:
        raise RuntimeError("core caído")

    def snapshot(self) -> Any:
        return self._fail()

    def race_snapshot(self) -> Any:
        return self._fail()

    def metrics_snapshot(self) -> Any:
        return self._fail()

    def strategy_snapshot(self) -> Any:
        return self._fail()

    def events_snapshot(self) -> Any:
        return self._fail()

    def agent_snapshot(self) -> Any:
        return self._fail()

    def pilot_snapshot(self) -> Any:
        return self._fail()

    def voice_snapshot(self) -> Any:
        return self._fail()

    def ask_pilot(self, text: str) -> Any:
        return self._fail()

    def set_voice(self, **_kwargs: Any) -> None:
        self._fail()


def test_bridge_first_snapshot_does_not_replay_history() -> None:
    async def scenario() -> tuple[Delta, Delta, bool]:
        port = FakePort()
        port.messages = (_message("m1"),)
        port.events = (_signal("e1"),)
        bridge = CoreBridge(port, state_hz=10, max_clients=2, client_queue=10)
        feed = bridge.subscribe()
        await bridge.tick()
        first = await feed.get()
        await bridge.tick()
        second = await feed.get()
        try:
            await asyncio.wait_for(feed.get(), timeout=0.01)
        except TimeoutError:
            drained = True
        else:
            drained = False
        return first, second, drained

    first, second, drained = asyncio.run(scenario())
    assert first.snapshot is not None
    assert first.agent_message is None and first.event is None
    assert second.snapshot is not None
    assert second.agent_message is None and second.event is None
    assert second.seq > first.seq
    assert drained


def test_bridge_emits_new_messages_and_events_with_increasing_seq() -> None:
    async def scenario() -> tuple[Delta, list[Delta]]:
        port = FakePort()
        bridge = CoreBridge(port, state_hz=10, max_clients=2, client_queue=10)
        feed = bridge.subscribe()
        await bridge.tick()
        first = await feed.get()
        port.messages = (_message("m1"),)
        port.events = (_signal("e1"),)
        await bridge.tick()
        following = [await feed.get() for _ in range(3)]
        return first, following

    first, following = asyncio.run(scenario())
    seqs = [first.seq, *(delta.seq for delta in following)]
    assert seqs == sorted(set(seqs))
    messages = [delta.agent_message for delta in following if delta.agent_message is not None]
    events = [delta.event for delta in following if delta.event is not None]
    assert [message.message_id for message in messages] == ["m1"]
    assert [event.event_id for event in events] == ["e1"]


def test_slow_client_conflates_states_but_keeps_events() -> None:
    async def scenario() -> tuple[Delta, Delta, Delta, list[int], list[int]]:
        feed = ClientFeed(2)
        feed.push(Delta(seq=10, snapshot=Snapshot()), conflate=True)
        feed.push(Delta(seq=20, snapshot=Snapshot()), conflate=True)
        conflated = await feed.get()
        feed.push(Delta(seq=30, event=_active_event("e1")), conflate=True)
        feed.push(Delta(seq=40, snapshot=Snapshot()), conflate=True)
        feed.push(Delta(seq=50, snapshot=Snapshot()), conflate=True)
        first = await feed.get()
        second = await feed.get()
        ordered = ClientFeed(4)
        ordered.push(Delta(seq=60, snapshot=Snapshot()), conflate=True)
        ordered.push(Delta(seq=70, event=_active_event("e1")), conflate=True)
        ordered.push(Delta(seq=80, snapshot=Snapshot()), conflate=True)
        ordered_seqs = [(await ordered.get()).seq, (await ordered.get()).seq]
        closed = ClientFeed(2)
        closed.push(Delta(seq=90, event=_active_event("e1")), conflate=True)
        closed.push(Delta(seq=91, event=_active_event("e2")), conflate=True)
        closed.push(Delta(seq=92, event=_active_event("e3")), conflate=True)
        drained: list[int] = []
        with pytest.raises(FeedClosed):
            while True:
                drained.append((await closed.get()).seq)
        return conflated, first, second, ordered_seqs, drained

    conflated, first, second, ordered_seqs, drained = asyncio.run(scenario())
    # La numeración es por cliente, monótona y sin huecos.
    assert conflated.snapshot is not None and conflated.seq == 1
    assert first.event is not None and first.event.event_id == "e1" and first.seq == 2
    assert second.snapshot is not None and second.seq == 3
    assert ordered_seqs == [1, 2]
    assert drained == [1, 2, 3]


def test_ws_resync_returns_full_snapshot() -> None:
    fake = FakePort()
    with (
        TestClient(create_app(fake, ApiConfig())) as client,
        client.websocket_connect("/api/v1/stream") as websocket,
    ):
        first = json.loads(websocket.receive_text())
        assert first["contract_version"] == CONTRACT_VERSION
        assert first["snapshot"]["connection"]["bound_port"] == 20777
        websocket.send_json({"type": "resync"})
        resynced = False
        for _ in range(10):
            delta = json.loads(websocket.receive_text())
            if delta["seq"] > first["seq"] and delta["snapshot"] is not None:
                resynced = True
                break
        assert resynced


def test_ws_reconnection_starts_fresh() -> None:
    fake = FakePort()
    with TestClient(create_app(fake, ApiConfig())) as client:
        for _ in range(2):
            with client.websocket_connect("/api/v1/stream") as websocket:
                delta = json.loads(websocket.receive_text())
                assert delta["contract_version"] == CONTRACT_VERSION
                assert delta["snapshot"]["connection"]["bound_port"] == 20777


def test_token_required_on_http_and_ws() -> None:
    cfg = ApiConfig(token=SecretStr("secret"))
    with TestClient(create_app(FakePort(), cfg)) as client:
        denied = client.get("/api/v1/snapshot")
        assert denied.status_code == 401
        assert denied.json() == {"detail": "unauthorized"}
        assert "secret" not in denied.text
        assert client.get("/api/v1/health").status_code == 401
        assert client.get("/api/v1/health", params={"token": "secret"}).status_code == 200
        assert client.get("/api/v1/snapshot", params={"token": "wrong"}).status_code == 401
        assert client.get("/api/v1/snapshot", params={"token": "secret"}).status_code == 200
        allowed = client.get("/api/v1/snapshot", headers={"Authorization": "Bearer secret"})
        assert allowed.status_code == 200
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/api/v1/stream"):
            pass
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/api/v1/stream?token=wrong"),
        ):
            pass


def test_ws_rejects_incompatible_contract_version() -> None:
    with (
        TestClient(create_app(FakePort(), ApiConfig())) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/v1/stream?contract_version=2.0.0"),
    ):
        pass


def test_client_limit_rejects_extra_connections() -> None:
    with (
        TestClient(create_app(FakePort(), ApiConfig(max_clients=1))) as client,
        client.websocket_connect("/api/v1/stream") as websocket,
    ):
        websocket.receive_text()
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/api/v1/stream"):
            pass


def test_commands_are_forwarded_to_the_core() -> None:
    fake = FakePort()
    with TestClient(create_app(fake, ApiConfig())) as client:
        asked = client.post("/api/v1/commands/ask", json={"text": "¿Puedo parar?"})
        assert asked.status_code == 200
        body = asked.json()
        assert body["type"] == "pilot_answer"
        assert body["answer"]["query_id"] == "q1"
        assert body["answer"]["text"] == "Sí"
        assert fake.asked == ["¿Puedo parar?"]

        assert client.post("/api/v1/commands/mute").status_code == 200
        assert fake.voice["mute"] is True
        assert client.post("/api/v1/commands/unmute").status_code == 200
        assert fake.voice["mute"] is False
        voiced = client.post("/api/v1/commands/set_voice", json={"volume": 0.4})
        assert voiced.status_code == 200
        assert fake.voice["volume"] == 0.4
        assert client.post("/api/v1/commands/speak_ack").status_code == 200


def test_commands_reject_mismatched_or_invalid_payloads() -> None:
    with TestClient(create_app(FakePort(), ApiConfig())) as client:
        mismatched = client.post("/api/v1/commands/ask", json={"type": "mute"})
        assert mismatched.status_code == 400
        invalid = client.post("/api/v1/commands/ask", json={"text": ""})
        assert invalid.status_code == 422
        extra = client.post("/api/v1/commands/mute", json={"extra": 1})
        assert extra.status_code == 422
        body = client.post(
            "/api/v1/commands/mute", content=b"not json", headers={"Content-Type": "text/plain"}
        )
        assert body.status_code == 400


def test_snapshot_survives_a_dead_core() -> None:
    with TestClient(create_app(BrokenPort(), ApiConfig())) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["contract_version"] == CONTRACT_VERSION
        snapshot = client.get("/api/v1/snapshot")
        assert snapshot.status_code == 200
        body = snapshot.json()
        assert body["connection"]["receiver_error"] == "receiver caído"
        assert body["session"]["track"] is None
        with client.websocket_connect("/api/v1/stream") as websocket:
            delta = json.loads(websocket.receive_text())
            assert delta["snapshot"]["connection"]["bound_port"] == 0


def test_static_dashboard_is_served(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<h1>dashboard</h1>", encoding="utf-8")
    app = create_app(FakePort(), ApiConfig(), static_dir=tmp_path)
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "dashboard" in response.text


async def _drain(feed: ClientFeed) -> list[Delta]:
    items: list[Delta] = []
    while True:
        try:
            items.append(await asyncio.wait_for(feed.get(), timeout=0.02))
        except TimeoutError:
            return items


def test_bridge_replays_history_after_session_restart() -> None:
    async def scenario() -> tuple[list[Delta], list[Delta]]:
        port = FakePort()
        port.messages = (_message("m1"),)
        bridge = CoreBridge(port, state_hz=10, max_clients=2, client_queue=10)
        feed = bridge.subscribe()
        await bridge.tick()
        await feed.get()
        await bridge.tick()
        steady = await _drain(feed)
        port.session_uid = 2
        port.messages = ()
        await bridge.tick()
        await _drain(feed)
        port.messages = (_message("m1"),)
        await bridge.tick()
        return steady, await _drain(feed)

    steady, after = asyncio.run(scenario())
    assert not any(delta.agent_message for delta in steady)
    assert [delta.agent_message.message_id for delta in after if delta.agent_message] == ["m1"]


def test_bridge_replays_history_after_flashback() -> None:
    async def scenario() -> list[Delta]:
        port = FakePort()
        port.messages = (_message("m1"),)
        bridge = CoreBridge(port, state_hz=10, max_clients=2, client_queue=10)
        feed = bridge.subscribe()
        await bridge.tick()
        await feed.get()
        port.reset_seq = 1
        port.messages = ()
        await bridge.tick()
        await _drain(feed)
        port.messages = (_message("m1"),)
        await bridge.tick()
        return await _drain(feed)

    after = asyncio.run(scenario())
    assert [delta.agent_message.message_id for delta in after if delta.agent_message] == ["m1"]


def test_bridge_emits_event_updates_for_the_same_event_id() -> None:
    async def scenario() -> list[Delta]:
        port = FakePort()
        port.events = (_signal("e1"),)
        bridge = CoreBridge(port, state_hz=10, max_clients=2, client_queue=10)
        feed = bridge.subscribe()
        await bridge.tick()
        await feed.get()
        port.events = (replace(_signal("e1"), phase=EventPhase.UPDATED, observed_at=2.0),)
        await bridge.tick()
        return await _drain(feed)

    after = asyncio.run(scenario())
    events = [delta.event for delta in after if delta.event is not None]
    assert [event.phase for event in events] == ["updated"]


def test_commands_return_503_when_the_core_fails() -> None:
    with TestClient(create_app(BrokenPort(), ApiConfig())) as client:
        asked = client.post("/api/v1/commands/ask", json={"text": "¿Puedo parar?"})
        assert asked.status_code == 503
        body = asked.json()
        assert body["error"]["code"] == "core_unavailable"
        assert body["error"]["retryable"] is True
        assert "core caído" not in asked.text
        assert "Traceback" not in asked.text
        assert client.post("/api/v1/commands/mute").status_code == 503


def test_ask_answer_is_projected_without_recent_exchange() -> None:
    class EmptyRecentPort(FakePort):
        def pilot_snapshot(self) -> PilotSnapshot:
            return PilotSnapshot()

    with TestClient(create_app(EmptyRecentPort(), ApiConfig())) as client:
        asked = client.post("/api/v1/commands/ask", json={"text": "¿Puedo parar?"})
        assert asked.status_code == 200
        assert asked.json()["answer"]["query_id"] == "q1"
        assert asked.json()["answer"]["text"] == "Sí"


def test_rejected_client_keeps_active_client_seq_consecutive() -> None:
    with (
        TestClient(create_app(FakePort(), ApiConfig(max_clients=1))) as client,
        client.websocket_connect("/api/v1/stream") as websocket,
    ):
        first = json.loads(websocket.receive_text())
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/api/v1/stream"):
            pass
        websocket.send_json({"type": "resync"})
        seqs = [first["seq"]]
        for _ in range(3):
            seqs.append(json.loads(websocket.receive_text())["seq"])
        assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))


def test_cors_allows_loopback_origins() -> None:
    with TestClient(create_app(FakePort(), ApiConfig())) as client:
        for origin in ("http://127.0.0.1:8765", "http://localhost:8765"):
            response = client.get("/api/v1/health", headers={"Origin": origin})
            assert response.headers["access-control-allow-origin"] == origin


def test_cors_formats_ipv6_origins() -> None:
    with TestClient(create_app(FakePort(), ApiConfig(host="::1"))) as client:
        response = client.get("/api/v1/health", headers={"Origin": "http://[::1]:8765"})
        assert response.headers["access-control-allow-origin"] == "http://[::1]:8765"


def test_token_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with TestClient(create_app(FakePort(), ApiConfig(token=SecretStr("super-secreto")))) as client:
        assert client.get("/api/v1/health", params={"token": "super-secreto"}).status_code == 200
    server_records = [record for record in caplog.records if record.name != "httpx"]
    assert "super-secreto" not in "\n".join(record.getMessage() for record in server_records)


class _ServeSession:
    def __init__(self, _cfg: Any) -> None:
        self.receiver_error: str | None = None
        self.capture_path: Path | None = None
        self.stopped = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True

    def snapshot(self) -> Any:
        return SimpleNamespace(received=0)


def _serve_args(tmp_path: Path) -> Any:
    return SimpleNamespace(
        config=None,
        listen_address=None,
        port=None,
        allow_sources=None,
        no_capture=True,
        capture_dir=None,
        static_dir=tmp_path,
        headless=True,
    )


def _patch_serve(monkeypatch: pytest.MonkeyPatch, *, started: bool) -> tuple[dict[str, Any], Any]:
    captured: dict[str, Any] = {"started": started}

    class FakeConfig:
        def __init__(self, _app: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

    class FakeServer:
        def __init__(self, config: FakeConfig) -> None:
            self.config = config
            self.started = captured["started"]
            self.should_exit = False

        def run(self) -> None:
            pass

    module = SimpleNamespace(Config=FakeConfig, Server=FakeServer)
    monkeypatch.setattr(cli_module, "CaptureSession", _ServeSession)
    monkeypatch.setattr(cli_module, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(cli_module.importlib, "import_module", lambda _name: module)
    monkeypatch.setattr(api_server, "create_app", lambda *_args, **_kwargs: object())
    return captured, module


def test_cmd_serve_disables_access_log_and_exits_when_uvicorn_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured, _ = _patch_serve(monkeypatch, started=True)
    code = cli_module._cmd_serve(
        _serve_args(tmp_path), Console(file=io.StringIO()), Console(file=io.StringIO())
    )
    assert code == 0
    assert captured["access_log"] is False


def test_cmd_serve_stops_the_thread_when_startup_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured, _ = _patch_serve(monkeypatch, started=False)
    sessions: list[Any] = []
    original = cli_module.CaptureSession

    def build(cfg: Any) -> Any:
        session = original(cfg)
        sessions.append(session)
        return session

    monkeypatch.setattr(cli_module, "CaptureSession", build)
    code = cli_module._cmd_serve(
        _serve_args(tmp_path), Console(file=io.StringIO()), Console(file=io.StringIO())
    )
    assert code == 2
    assert captured["started"] is False
    assert sessions[0].stopped


def _active_event(event_id: str) -> ActiveEvent:
    return ActiveEvent(
        rule="fuel_low",
        event_id=event_id,
        phase="opened",
        priority="critical",
        category="fuel",
        message_key="events.fuel_low",
    )
