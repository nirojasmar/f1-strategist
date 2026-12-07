import { CONTRACT_VERSION } from "../types";
import type {
  ActiveEvent,
  AnswerState,
  Command,
  Delta,
  RadioMessage,
  Snapshot,
  StreamMessage,
} from "../types";

export type StreamStatus =
  | "idle"
  | "connecting"
  | "open"
  | "reconnecting"
  | "closed"
  | "incompatible"
  | "unauthorized";

export interface FeedEntry {
  id: string;
  kind: "message" | "answer";
  text: string;
  priority: string;
  lap: number;
  source: string;
}

export interface StreamState {
  status: StreamStatus;
  snapshot: Snapshot | null;
  feed: FeedEntry[];
  activeEvents: ActiveEvent[];
  seq: number | null;
  lastMessageAt: number | null;
  reconnectAttempts: number;
  error: string | null;
  contractVersion: string | null;
}

export interface SocketLike {
  onopen: (() => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event: { code?: number; reason?: string }) => void) | null;
  onerror: (() => void) | null;
  close(code?: number, reason?: string): void;
  send(data: string): void;
}

export interface FetchLike {
  (input: string, init?: RequestInit): Promise<Response>;
}

export interface StreamClientOptions {
  token?: string;
  baseUrl?: string;
  createWebSocket?: (url: string) => SocketLike;
  fetchImpl?: FetchLike;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
}

export type StreamAction =
  | { type: "status"; status: StreamStatus; error?: string | null }
  | { type: "snapshot"; snapshot: Snapshot; at: number }
  | { type: "delta"; delta: Delta; at: number }
  | { type: "envelope"; envelope: StreamMessage; at: number }
  | { type: "error"; error: string };

export const initialStreamState: StreamState = {
  status: "idle",
  snapshot: null,
  feed: [],
  activeEvents: [],
  seq: null,
  lastMessageAt: null,
  reconnectAttempts: 0,
  error: null,
  contractVersion: null,
};

const MAX_FEED = 100;

export function isCompatibleContract(version: string, expected = CONTRACT_VERSION): boolean {
  const incoming = version.split(".");
  const wanted = expected.split(".");
  if (incoming.length !== 3 || wanted.length !== 3) {
    return false;
  }
  return incoming.every((part) => /^\d+$/.test(part)) && incoming[0] === wanted[0];
}

function feedFromMessage(message: RadioMessage): FeedEntry {
  return {
    id: message.message_id,
    kind: "message",
    text: message.text ?? "",
    priority: message.priority ?? "informational",
    lap: message.lap ?? 0,
    source: message.source ?? "template",
  };
}

function feedFromAnswer(answer: AnswerState): FeedEntry {
  return {
    id: `answer-${answer.query_id ?? ""}-${answer.latency_s ?? ""}`,
    kind: "answer",
    text: answer.text ?? "",
    priority: "answer",
    lap: 0,
    source: "pilot",
  };
}

function mergeEvent(events: ActiveEvent[], event: ActiveEvent): ActiveEvent[] {
  const rest = events.filter((item) => item.event_id !== event.event_id);
  return [event, ...rest];
}

function mergeFeed(entries: FeedEntry[]): FeedEntry[] {
  const seen = new Set<string>();
  const merged: FeedEntry[] = [];
  for (const entry of entries) {
    if (seen.has(entry.id)) {
      continue;
    }
    seen.add(entry.id);
    merged.push(entry);
  }
  return merged.slice(0, MAX_FEED);
}

function snapshotFeed(snapshot: Snapshot): FeedEntry[] {
  const messages = (snapshot.radio?.messages ?? []).map(feedFromMessage);
  const answers = (snapshot.questions?.recent ?? []).flatMap((exchange) =>
    exchange.answer ? [feedFromAnswer(exchange.answer)] : [],
  );
  return mergeFeed([...answers, ...messages]);
}

function withSnapshot(state: StreamState, snapshot: Snapshot, at: number): StreamState {
  // Conserva el orden ya mostrado y solo antepone lo que aún no estaba.
  const known = new Set(state.feed.map((entry) => entry.id));
  const incoming = snapshotFeed(snapshot).filter((entry) => !known.has(entry.id));
  return {
    ...state,
    snapshot,
    feed: mergeFeed([...incoming, ...state.feed]),
    activeEvents: snapshot.events?.active_events ?? [],
    lastMessageAt: at,
    contractVersion: snapshot.contract_version ?? state.contractVersion,
  };
}

export function reduce(state: StreamState, action: StreamAction): StreamState {
  switch (action.type) {
    case "status":
      return {
        ...state,
        status: action.status,
        error: action.error !== undefined ? action.error : state.error,
        reconnectAttempts: action.status === "open" ? 0 : state.reconnectAttempts,
      };
    case "snapshot":
      return withSnapshot(state, action.snapshot, action.at);
    case "delta": {
      const { delta, at } = action;
      if (delta.snapshot) {
        return { ...withSnapshot(state, delta.snapshot, at), seq: delta.seq ?? state.seq };
      }
      let next: StreamState = {
        ...state,
        seq: delta.seq ?? state.seq,
        lastMessageAt: at,
        contractVersion: delta.contract_version ?? state.contractVersion,
      };
      if (delta.agent_message) {
        next = {
          ...next,
          feed: mergeFeed([feedFromMessage(delta.agent_message), ...next.feed]),
        };
      }
      if (delta.pilot_answer) {
        next = {
          ...next,
          feed: mergeFeed([feedFromAnswer(delta.pilot_answer), ...next.feed]),
        };
      }
      if (delta.event) {
        next = { ...next, activeEvents: mergeEvent(next.activeEvents, delta.event) };
      }
      if (delta.error) {
        next = { ...next, error: delta.error.detail ?? delta.error.code };
      }
      return next;
    }
    case "envelope": {
      const { envelope, at } = action;
      let next: StreamState = {
        ...state,
        lastMessageAt: at,
        contractVersion: envelope.contract_version ?? state.contractVersion,
      };
      switch (envelope.type) {
        case "agent_message":
          next = {
            ...next,
            feed: mergeFeed([feedFromMessage(envelope.message), ...next.feed]),
          };
          break;
        case "pilot_answer":
          next = {
            ...next,
            feed: mergeFeed([feedFromAnswer(envelope.answer), ...next.feed]),
          };
          break;
        case "event":
          next = { ...next, activeEvents: mergeEvent(next.activeEvents, envelope.event) };
          break;
        case "error":
          next = { ...next, error: envelope.error.detail ?? envelope.error.code };
          break;
      }
      return next;
    }
    case "error":
      return { ...state, error: action.error };
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isStreamMessage(value: Record<string, unknown>): value is Record<string, unknown> & StreamMessage {
  return ["agent_message", "pilot_answer", "event", "error"].includes(String(value.type));
}

function isSnapshot(value: Record<string, unknown>): value is Record<string, unknown> & Snapshot {
  return (
    "connection" in value ||
    "race" in value ||
    ("session" in value && "strategy" in value && "voice" in value)
  );
}

export class StreamClient {
  private readonly options: Required<
    Pick<StreamClientOptions, "reconnectBaseMs" | "reconnectMaxMs" | "createWebSocket" | "fetchImpl">
  > &
    StreamClientOptions;
  private state: StreamState = initialStreamState;
  private readonly listeners = new Set<(state: StreamState) => void>();
  private socket: SocketLike | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private attempts = 0;
  private stopped = true;
  private blocked = false;
  private resyncing = false;
  private token: string;

  constructor(options: StreamClientOptions = {}) {
    this.options = {
      reconnectBaseMs: options.reconnectBaseMs ?? 500,
      reconnectMaxMs: options.reconnectMaxMs ?? 8000,
      createWebSocket: options.createWebSocket ?? ((url) => new WebSocket(url) as unknown as SocketLike),
      fetchImpl: options.fetchImpl ?? ((input, init) => fetch(input, init)),
      ...options,
    };
    this.token = options.token?.trim() ?? "";
  }

  getState(): StreamState {
    return this.state;
  }

  subscribe(listener: (state: StreamState) => void): () => void {
    this.listeners.add(listener);
    listener(this.state);
    return () => this.listeners.delete(listener);
  }

  start(): void {
    this.stopped = false;
    this.blocked = false;
    this.connect();
  }

  stop(): void {
    this.stopped = true;
    this.clearReconnect();
    this.closeSocket();
    this.update({ type: "status", status: "closed", error: null });
  }

  async ask(text: string): Promise<boolean> {
    return this.sendCommand({ type: "ask", text });
  }

  async setMuted(muted: boolean): Promise<boolean> {
    return this.sendCommand({ type: muted ? "mute" : "unmute" });
  }

  async sendCommand(command: Command): Promise<boolean> {
    try {
      const response = await this.options.fetchImpl(this.httpUrl(`/api/v1/commands/${command.type}`), {
        method: "POST",
        headers: { ...this.headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ contract_version: CONTRACT_VERSION, ...command }),
      });
      if (response.status === 401) {
        this.handleUnauthorized();
        return false;
      }
      if (!response.ok) {
        this.dispatch({ type: "error", error: `El servidor rechazó el comando (${response.status}).` });
        return false;
      }
      return true;
    } catch {
      this.dispatch({ type: "error", error: "No se pudo enviar el comando al servidor." });
      return false;
    }
  }

  private connect(): void {
    if (this.stopped || this.blocked) {
      return;
    }
    this.update({ type: "status", status: this.attempts === 0 ? "connecting" : "reconnecting" });
    const socket = this.options.createWebSocket(this.wsUrl());
    this.socket = socket;
    let opened = false;
    let received = false;
    socket.onopen = () => {
      opened = true;
      this.attempts = 0;
      this.update({ type: "status", status: "open", error: null });
    };
    socket.onmessage = (event) => {
      received = true;
      this.handleEvent(event.data);
    };
    socket.onerror = () => {
      /* onclose programa la reconexión */
    };
    socket.onclose = (event) => {
      if (this.socket === socket) {
        this.socket = null;
      }
      if (this.stopped || this.blocked) {
        return;
      }
      if (!opened || !received || event?.code === 1008) {
        // Cierre en el handshake: puede ser 401 o contrato incompatible.
        void this.probeHealth();
        return;
      }
      this.scheduleReconnect();
    };
  }

  private async probeHealth(): Promise<void> {
    try {
      const response = await this.options.fetchImpl(this.httpUrl("/api/v1/health"), {
        headers: this.headers(),
      });
      if (response.status === 401) {
        this.handleUnauthorized();
        return;
      }
      if (response.ok) {
        const body = (await response.json()) as { contract_version?: unknown };
        if (typeof body.contract_version === "string" && !isCompatibleContract(body.contract_version)) {
          this.markIncompatible(body.contract_version);
          return;
        }
      }
    } catch {
      /* sin salud: se reintenta la conexión */
    }
    if (!this.stopped && !this.blocked) {
      this.scheduleReconnect();
    }
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer !== null) {
      return;
    }
    const delay = Math.min(
      this.options.reconnectBaseMs * 2 ** this.attempts,
      this.options.reconnectMaxMs,
    );
    this.attempts += 1;
    this.update({
      type: "status",
      status: "reconnecting",
      error: "Conexión perdida; reintentando.",
    });
    this.state = { ...this.state, reconnectAttempts: this.attempts };
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  private handleEvent(raw: unknown): void {
    let message: unknown;
    try {
      message = typeof raw === "string" ? JSON.parse(raw) : raw;
    } catch {
      this.dispatch({ type: "error", error: "El servidor envió un mensaje que no es JSON." });
      return;
    }
    if (!isObject(message)) {
      this.dispatch({ type: "error", error: "El servidor envió un mensaje desconocido." });
      return;
    }
    const version = message.contract_version;
    if (typeof version === "string" && !isCompatibleContract(version)) {
      this.markIncompatible(version);
      return;
    }
    const at = Date.now();
    if (isStreamMessage(message)) {
      this.dispatch({ type: "envelope", envelope: message, at });
      return;
    }
    if ("seq" in message) {
      this.handleDelta(message as unknown as Delta, at);
      return;
    }
    if (isSnapshot(message)) {
      this.dispatch({ type: "snapshot", snapshot: message as unknown as Snapshot, at });
      return;
    }
    this.dispatch({ type: "error", error: "El servidor envió un mensaje desconocido." });
  }

  private handleDelta(delta: Delta, at: number): void {
    if (delta.snapshot) {
      // El delta trae estado completo: se aplica aunque falte snapshot o haya hueco.
      this.dispatch({ type: "delta", delta, at });
      return;
    }
    const seq = typeof delta.seq === "number" ? delta.seq : null;
    const gap = this.state.seq !== null && seq !== null && seq > this.state.seq + 1;
    const missingSnapshot = this.state.snapshot === null;
    if (gap || missingSnapshot) {
      void this.resync();
      return;
    }
    this.dispatch({ type: "delta", delta, at });
  }

  private async resync(): Promise<void> {
    if (this.resyncing) {
      return;
    }
    this.resyncing = true;
    try {
      const response = await this.options.fetchImpl(this.httpUrl("/api/v1/snapshot"), {
        headers: this.headers(),
      });
      if (response.status === 401) {
        this.handleUnauthorized();
        return;
      }
      if (!response.ok) {
        this.dispatch({ type: "error", error: `No se pudo recuperar el snapshot (${response.status}).` });
        return;
      }
      const snapshot = (await response.json()) as Snapshot;
      if (snapshot.contract_version && !isCompatibleContract(snapshot.contract_version)) {
        this.markIncompatible(snapshot.contract_version);
        return;
      }
      this.dispatch({ type: "snapshot", snapshot, at: Date.now() });
      this.state = { ...this.state, seq: null };
      this.emit();
    } catch {
      this.dispatch({ type: "error", error: "No se pudo recuperar el snapshot." });
    } finally {
      this.resyncing = false;
    }
  }

  private markIncompatible(version: string): void {
    this.blocked = true;
    this.clearReconnect();
    this.closeSocket();
    this.update({
      type: "status",
      status: "incompatible",
      error: `Contrato ${version} incompatible con el dashboard (${CONTRACT_VERSION}).`,
    });
    this.state = { ...this.state, contractVersion: version };
    this.emit();
  }

  private handleUnauthorized(): void {
    this.blocked = true;
    this.clearReconnect();
    this.closeSocket();
    this.update({
      type: "status",
      status: "unauthorized",
      error: "Token de acceso ausente o incorrecto.",
    });
  }

  private dispatch(action: StreamAction): void {
    this.state = reduce(this.state, action);
    this.emit();
  }

  private update(action: StreamAction): void {
    this.dispatch(action);
  }

  private emit(): void {
    for (const listener of this.listeners) {
      listener(this.state);
    }
  }

  private closeSocket(): void {
    const socket = this.socket;
    this.socket = null;
    if (socket) {
      socket.onclose = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onopen = null;
      socket.close();
    }
  }

  private clearReconnect(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private origin(): string {
    const base = this.options.baseUrl ?? "";
    return base || window.location.origin;
  }

  private httpUrl(path: string): string {
    return new URL(path, this.origin()).toString();
  }

  private wsUrl(): string {
    const origin = this.origin().replace(/^http/, "ws");
    const url = new URL("/api/v1/stream", origin);
    url.searchParams.set("contract_version", CONTRACT_VERSION);
    return this.addToken(url).toString();
  }

  private addToken(url: URL): URL {
    if (this.token) {
      url.searchParams.set("token", this.token);
    }
    return url;
  }

  private headers(): Record<string, string> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (this.token) {
      headers.Authorization = `Bearer ${this.token}`;
    }
    return headers;
  }
}
