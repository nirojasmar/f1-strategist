"""Puente entre el núcleo síncrono y el bucle asyncio del servidor de la API."""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict, deque
from collections.abc import Hashable
from typing import Any

from f1_strategist.api.contract import CONTRACT_VERSION, Delta, Snapshot, snapshot_from_session
from f1_strategist.ports import SessionPort

_SEEN_LIMIT = 512


class FeedClosed(RuntimeError):
    """El cliente no consume: se cierra para no perder eventos."""


class TooManyClients(RuntimeError):
    """Se alcanzó ``api.max_clients``."""


def _state_only(delta: Delta) -> bool:
    return (
        delta.snapshot is not None
        and delta.agent_message is None
        and delta.pilot_answer is None
        and delta.event is None
        and delta.error is None
    )


def _remember(bucket: OrderedDict[Hashable, None], key: Hashable) -> bool:
    """Registra ``key`` y devuelve ``True`` si era nueva, acotando el tamaño."""
    if key in bucket:
        return False
    bucket[key] = None
    while len(bucket) > _SEEN_LIMIT:
        bucket.popitem(last=False)
    return True


def _event_key(event: Any) -> tuple[str, str, float]:
    return (str(event.event_id), str(event.phase), float(event.observed_at or 0.0))


class ClientFeed:
    """Cola acotada por cliente.

    Los estados intermedios se descartan (conflación); los eventos y mensajes
    nunca se descartan. Si la cola se llena solo de eventos se marca cerrada:
    el cliente recibe lo pendiente y después se le desconecta.

    El número de secuencia se asigna al extraer, de modo que la conflación de
    estados no deja huecos: cada cliente ve una serie consecutiva.
    """

    def __init__(self, maxsize: int) -> None:
        self._maxsize = maxsize
        self._items: deque[Delta] = deque()
        self._ready = asyncio.Event()
        self._next_seq = 1
        self.closed = False

    def number(self, delta: Delta) -> Delta:
        """Devuelve una copia con el siguiente ``seq`` de este cliente."""
        numbered = delta.model_copy(update={"seq": self._next_seq})
        self._next_seq += 1
        return numbered

    def push(self, delta: Delta, *, conflate: bool = False) -> None:
        if self.closed:
            return
        state_only = _state_only(delta)
        if conflate and state_only:
            for index in range(len(self._items) - 1, -1, -1):
                if _state_only(self._items[index]):
                    del self._items[index]
                    self._items.append(delta)
                    self._ready.set()
                    return
        if len(self._items) >= self._maxsize and not self._drop_state():
            if state_only and conflate:
                return
            if not state_only:
                self.closed = True
        self._items.append(delta)
        self._ready.set()

    def clear_pending(self) -> None:
        """Descarta lo encolado antes de entregar el estado inicial."""
        self._items.clear()
        self._ready.clear()

    def _drop_state(self) -> bool:
        for index, delta in enumerate(self._items):
            if _state_only(delta):
                del self._items[index]
                return True
        return False

    async def get(self) -> Delta:
        while not self._items:
            if self.closed:
                raise FeedClosed
            self._ready.clear()
            await self._ready.wait()
        return self.number(self._items.popleft())


class CoreBridge:
    """Publica instantáneas del núcleo como deltas numerados y acotados."""

    def __init__(
        self,
        port: SessionPort,
        *,
        state_hz: int = 10,
        max_clients: int = 4,
        client_queue: int = 100,
    ) -> None:
        self._port = port
        self._interval_s = 1.0 / state_hz
        self._max_clients = max_clients
        self._client_queue = client_queue
        self._feeds: set[ClientFeed] = set()
        self._latest: Snapshot | None = None
        self._reset_key: tuple[Any, int] | None = None
        self._seen_messages: OrderedDict[Hashable, None] = OrderedDict()
        self._seen_events: OrderedDict[Hashable, None] = OrderedDict()
        self._seen_answers: OrderedDict[Hashable, None] = OrderedDict()
        self._task: asyncio.Task[None] | None = None

    @property
    def client_count(self) -> int:
        return len(self._feeds)

    @property
    def latest(self) -> Snapshot | None:
        return self._latest

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._pump(), name="api-bridge")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for feed in self._feeds:
            feed.closed = True
        self._feeds.clear()

    async def _pump(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # el servidor no debe caer si el núcleo falla
                pass
            await asyncio.sleep(self._interval_s)

    async def tick(self) -> None:
        """Recoge una instantánea fuera del bucle y la publica."""
        now = asyncio.get_running_loop().time()
        snapshot = await asyncio.to_thread(snapshot_from_session, self._port, now=now)
        self.publish(snapshot)

    def subscribe(self) -> ClientFeed:
        if self.client_count >= self._max_clients:
            raise TooManyClients
        feed = ClientFeed(self._client_queue)
        self._feeds.add(feed)
        return feed

    def unsubscribe(self, feed: ClientFeed) -> None:
        self._feeds.discard(feed)

    async def current_delta(self) -> Delta:
        """Delta con la instantánea más reciente; sirve para conectar y resincronizar."""
        if self._latest is None:
            await self.tick()
        return self.new_delta(snapshot=self._latest)

    async def refresh(self) -> None:
        """Fuerza una nueva instantánea (p. ej. tras un comando)."""
        await self.tick()

    def publish(self, snapshot: Snapshot) -> None:
        first = self._latest is None
        self._latest = snapshot
        self._broadcast(self.new_delta(snapshot=snapshot), conflate=True)
        reset_key = (snapshot.session.uid, snapshot.events.reset_seq)
        if first or reset_key != self._reset_key:
            self._reset_key = reset_key
            self._seen_messages.clear()
            self._seen_events.clear()
            self._seen_answers.clear()
            for message in snapshot.radio.messages:
                _remember(self._seen_messages, message.message_id)
            for event in snapshot.events.active_events:
                _remember(self._seen_events, _event_key(event))
            for exchange in snapshot.questions.recent:
                _remember(self._seen_answers, exchange.query.query_id)
            return
        for message in snapshot.radio.messages:
            if _remember(self._seen_messages, message.message_id):
                self._broadcast(self.new_delta(agent_message=message))
        for event in snapshot.events.active_events:
            if _remember(self._seen_events, _event_key(event)):
                self._broadcast(self.new_delta(event=event))
        for exchange in snapshot.questions.recent:
            if _remember(self._seen_answers, exchange.query.query_id):
                self._broadcast(self.new_delta(pilot_answer=exchange.answer))

    def new_delta(self, **payload: Any) -> Delta:
        # El número real lo asigna cada ClientFeed al entregar.
        return Delta(seq=0, contract_version=CONTRACT_VERSION, **payload)

    def _broadcast(self, delta: Delta, *, conflate: bool = False) -> None:
        for feed in tuple(self._feeds):
            feed.push(delta, conflate=conflate)
