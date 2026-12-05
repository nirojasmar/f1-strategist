"""Servidor local de la API (Fase 8, V12): HTTP, WebSocket y estáticos.

``fastapi`` y ``uvicorn`` son opcionales (extra ``api``). Este módulo se puede
importar sin ellos; ``create_app`` falla con un mensaje claro si faltan.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import secrets
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f1_strategist.api.bridge import CoreBridge, TooManyClients
from f1_strategist.api.contract import (
    CONTRACT_VERSION,
    AnswerState,
    Command,
    ContractVersionError,
    PilotAnswerEnvelope,
    check_contract_version,
    snapshot_from_session,
)
from f1_strategist.config import ApiConfig
from f1_strategist.ports import SessionPort

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import Request, WebSocket  # pyright: ignore[reportMissingImports]

_API_EXTRA_HINT = "La API requiere el extra 'api'; instala con `uv sync --extra api`."

_WebSocketDisconnect: Any = None
_JSONResponse: Any = None

try:  # pragma: no cover - depende del entorno
    _fastapi = importlib.import_module("fastapi")
    _cors = importlib.import_module("fastapi.middleware.cors")
    _static = importlib.import_module("fastapi.staticfiles")
    _WebSocketDisconnect = importlib.import_module("starlette.websockets").WebSocketDisconnect
    _JSONResponse = importlib.import_module("fastapi.responses").JSONResponse
    # ``get_type_hints`` resuelve las anotaciones con los globales del módulo.
    globals()["Request"] = _fastapi.Request
    globals()["WebSocket"] = _fastapi.WebSocket
except ImportError:  # pragma: no cover
    _fastapi = None
    _cors = None
    _static = None
    _WebSocketDisconnect = None
    _JSONResponse = None


def _provided_token(headers: Mapping[str, str], query: Mapping[str, str]) -> str | None:
    authorization = headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        return token or None
    return query.get("token")


def _authorized(cfg: ApiConfig, provided: str | None) -> bool:
    expected = cfg.resolved_token
    if expected is None:
        return True
    return provided is not None and secrets.compare_digest(provided, expected)


def create_app(
    port: SessionPort,
    cfg: ApiConfig,
    *,
    static_dir: Path | None = None,
) -> Any:
    """Crea la aplicación FastAPI que expone el estado y reenvía comandos."""
    if _fastapi is None or _cors is None or _static is None:
        raise RuntimeError(_API_EXTRA_HINT)
    try:
        from pydantic import TypeAdapter
    except ImportError as exc:  # pragma: no cover - pydantic es obligatorio
        raise RuntimeError("pydantic es obligatorio para la API") from exc

    bridge = CoreBridge(
        port,
        state_hz=cfg.state_hz,
        max_clients=cfg.max_clients,
        client_queue=cfg.client_queue,
    )

    @asynccontextmanager
    async def lifespan(_app: Any):
        bridge.start()
        try:
            yield
        finally:
            await bridge.stop()

    app = _fastapi.FastAPI(lifespan=lifespan, title="f1-strategist", version=CONTRACT_VERSION)
    app.state.bridge = bridge
    app.state.port = port
    app.state.config = cfg
    adapter: Any = TypeAdapter(Command)

    if cfg.port:
        hosts = {cfg.host}
        if cfg.host == "127.0.0.1":
            hosts.add("localhost")
        origins = [f"http://{host}:{cfg.port}" for host in sorted(hosts)]
        app.add_middleware(
            _cors.CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
        )

    def _unauthorized() -> Any:
        return _JSONResponse(status_code=401, content={"detail": "unauthorized"})

    @app.get("/api/v1/health")
    async def health(request: Request) -> Any:
        if not _authorized(cfg, _provided_token(request.headers, request.query_params)):
            return _unauthorized()
        return {
            "status": "ok",
            "contract_version": CONTRACT_VERSION,
            "clients": bridge.client_count,
        }

    @app.get("/api/v1/snapshot")
    async def snapshot(request: Request) -> Any:
        if not _authorized(cfg, _provided_token(request.headers, request.query_params)):
            return _unauthorized()
        return await asyncio.to_thread(snapshot_from_session, port)

    @app.post("/api/v1/commands/{command}")
    async def command(command: str, request: Request) -> Any:
        if not _authorized(cfg, _provided_token(request.headers, request.query_params)):
            return _unauthorized()
        try:
            payload = json.loads(await request.body() or b"{}")
        except (ValueError, UnicodeDecodeError):
            return _JSONResponse(status_code=400, content={"detail": "invalid body"})
        if not isinstance(payload, dict):
            return _JSONResponse(status_code=400, content={"detail": "invalid body"})
        payload.setdefault("type", command)
        try:
            parsed = adapter.validate_python(payload)
        except Exception:
            return _JSONResponse(status_code=422, content={"detail": "invalid command"})
        if parsed.type != command:
            return _JSONResponse(status_code=400, content={"detail": "invalid command"})

        if parsed.type == "ask":
            answer = await asyncio.to_thread(port.ask_pilot, parsed.text)
            latest = await asyncio.to_thread(snapshot_from_session, port)
            state = next(
                (
                    exchange.answer
                    for exchange in reversed(latest.questions.recent)
                    if exchange.answer.query_id == answer.query_id
                ),
                AnswerState(query_id=answer.query_id),
            )
            await bridge.refresh()
            return PilotAnswerEnvelope(answer=state)
        if parsed.type in {"mute", "unmute"}:
            await asyncio.to_thread(port.set_voice, mute=parsed.type == "mute")
        elif parsed.type == "set_voice":
            await asyncio.to_thread(
                port.set_voice, mute=parsed.mute, volume=parsed.volume, rate=parsed.rate
            )
        # speak_ack no tiene efecto en el núcleo: la confirmación es de la interfaz.
        await bridge.refresh()
        return {"status": "accepted"}

    @app.websocket("/api/v1/stream")
    async def stream(websocket: WebSocket) -> None:
        if not _authorized(cfg, _provided_token(websocket.headers, websocket.query_params)):
            await websocket.close(code=1008)
            return
        requested = websocket.query_params.get("contract_version")
        if requested is not None:
            try:
                check_contract_version(requested)
            except ContractVersionError:
                await websocket.close(code=1008)
                return
        initial = await bridge.current_delta()
        try:
            feed = bridge.subscribe()
        except TooManyClients:
            await websocket.close(code=1008)
            return
        try:
            await websocket.accept()
            await websocket.send_text(initial.model_dump_json())
        except Exception:
            bridge.unsubscribe(feed)
            return

        async def send_loop() -> None:
            while True:
                delta = await feed.get()
                await websocket.send_text(delta.model_dump_json())

        async def receive_loop() -> None:
            while True:
                try:
                    payload = await websocket.receive_json()
                except _WebSocketDisconnect:
                    return
                if isinstance(payload, dict) and payload.get("type") in {"resync", "snapshot"}:
                    feed.push(await bridge.current_delta())

        sender = asyncio.create_task(send_loop())
        receiver = asyncio.create_task(receive_loop())
        try:
            done, pending = await asyncio.wait(
                {sender, receiver}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                with suppress(Exception):
                    task.result()
        finally:
            bridge.unsubscribe(feed)

    if static_dir is not None and static_dir.is_dir():
        app.mount(
            "/",
            _static.StaticFiles(directory=str(static_dir), html=True),
            name="dashboard",
        )

    return app
