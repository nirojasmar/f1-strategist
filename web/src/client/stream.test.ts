import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  StreamClient,
  isCompatibleContract,
  initialStreamState,
} from "./stream";
import type { FetchLike, SocketLike, StreamClientOptions } from "./stream";
import { CONTRACT_VERSION } from "../types";
import type { Snapshot } from "../types";

class FakeSocket implements SocketLike {
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event: { code?: number; reason?: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  readonly sent: string[] = [];

  constructor(readonly url: string) {}

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
  }

  open(): void {
    this.onopen?.();
  }

  message(value: unknown): void {
    this.onmessage?.({ data: JSON.stringify(value) });
  }

  serverClose(): void {
    this.closed = true;
    this.onclose?.({ code: 1006, reason: "" });
  }
}

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

const snapshot: Snapshot = {
  contract_version: CONTRACT_VERSION,
  connection: { received: 3, sources: { "10.0.0.2": 3 } },
  radio: {
    messages: [
      {
        message_id: "m0",
        text: "Box this lap",
        priority: "critical",
        lap: 12,
        source: "template",
      },
    ],
  },
};

function setup(overrides: StreamClientOptions = {}) {
  const sockets: FakeSocket[] = [];
  const fetchMock = vi.fn<FetchLike>().mockResolvedValue(jsonResponse({}));
  const client = new StreamClient({
    baseUrl: "http://api.test",
    createWebSocket: (url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket;
    },
    fetchImpl: fetchMock,
    reconnectBaseMs: 100,
    reconnectMaxMs: 400,
    ...overrides,
  });
  return { client, sockets, fetchMock };
}

describe("contrato", () => {
  it("acepta el mismo major y rechaza otro", () => {
    expect(isCompatibleContract("1.0.0")).toBe(true);
    expect(isCompatibleContract("1.9.3")).toBe(true);
    expect(isCompatibleContract("2.0.0")).toBe(false);
    expect(isCompatibleContract("no-es-version")).toBe(false);
  });
});

describe("StreamClient", () => {
  beforeEach(() => {
    vi.useRealTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("conecta al stream e incluye el token en la URL", () => {
    const { client, sockets } = setup({ token: "secreto" });
    client.start();
    expect(sockets).toHaveLength(1);
    expect(sockets[0].url).toBe(
      `ws://api.test/api/v1/stream?contract_version=${CONTRACT_VERSION}&token=secreto`,
    );
  });

  it("aplica snapshot, mensajes y eventos", () => {
    const { client, sockets } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message(snapshot);

    let state = client.getState();
    expect(state.status).toBe("open");
    expect(state.snapshot?.connection?.received).toBe(3);
    expect(state.feed[0].text).toBe("Box this lap");

    sockets[0].message({
      contract_version: CONTRACT_VERSION,
      seq: 1,
      agent_message: { message_id: "m1", text: "Safety car", priority: "strategic" },
    });
    sockets[0].message({
      contract_version: CONTRACT_VERSION,
      seq: 2,
      event: {
        rule: "sc",
        event_id: "e1",
        phase: "opened",
        priority: "critical",
        category: "safety_car",
        message_key: "event.sc",
      },
    });

    state = client.getState();
    expect(state.seq).toBe(2);
    expect(state.feed[0].text).toBe("Safety car");
    expect(state.activeEvents.map((event) => event.event_id)).toEqual(["e1"]);
  });

  it("detecta un hueco de seq y pide un snapshot fresco", async () => {
    const fresh: Snapshot = {
      contract_version: CONTRACT_VERSION,
      session: { track: "Monza" },
    };
    const { client, sockets, fetchMock } = setup();
    fetchMock.mockResolvedValue(jsonResponse(fresh));
    client.start();
    sockets[0].open();
    sockets[0].message(snapshot);
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 1 });
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 3 });

    await vi.waitFor(() =>
      expect(client.getState().snapshot?.session?.track).toBe("Monza"),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/api/v1/snapshot");
    expect(client.getState().seq).toBeNull();

    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 9 });
    expect(client.getState().seq).toBe(9);
  });

  it("marca una versión incompatible y deja de reconectar", () => {
    vi.useFakeTimers();
    const { client, sockets } = setup();
    client.start();
    sockets[0].message({ contract_version: "2.0.0", connection: {} });

    expect(client.getState().status).toBe("incompatible");
    expect(client.getState().error).toContain("2.0.0");
    expect(sockets[0].closed).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(sockets).toHaveLength(1);
  });

  it("reconecta solo con backoff creciente", () => {
    vi.useFakeTimers();
    const { client, sockets } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 1 });
    sockets[0].serverClose();

    vi.advanceTimersByTime(99);
    expect(sockets).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(2);

    sockets[1].open();
    sockets[1].message({ contract_version: CONTRACT_VERSION, seq: 1 });
    sockets[1].serverClose();
    vi.advanceTimersByTime(99);
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sockets).toHaveLength(3);
  });

  it("envía comandos por HTTP con el token en la cabecera", async () => {
    const { client, fetchMock } = setup({ token: "secreto" });
    fetchMock.mockResolvedValue(jsonResponse({}));
    const sent = await client.ask("¿Cuál es mi posición?");

    expect(sent).toBe(true);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/api/v1/commands/ask");
    const init = fetchMock.mock.calls[0][1];
    expect(init?.method).toBe("POST");
    expect((init?.headers as Record<string, string>).Authorization).toBe("Bearer secreto");
    expect(JSON.parse(String(init?.body))).toMatchObject({
      type: "ask",
      text: "¿Cuál es mi posición?",
      contract_version: CONTRACT_VERSION,
    });
  });

  it("trata un 401 como token ausente o incorrecto", async () => {
    const { client, sockets, fetchMock } = setup();
    fetchMock.mockResolvedValue(jsonResponse({ detail: "no" }, 401));
    client.start();
    sockets[0].open();
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 5 });

    await vi.waitFor(() => expect(client.getState().status).toBe("unauthorized"));
    expect(client.getState().error).toContain("Token");
  });

  it("aplica el snapshot del delta inicial sin pedir resync", () => {
    const { client, sockets, fetchMock } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 1, snapshot });

    expect(client.getState().snapshot?.connection?.received).toBe(3);
    expect(client.getState().seq).toBe(1);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("acepta un snapshot en un delta aunque haya salto de seq", () => {
    const { client, sockets, fetchMock } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 1, snapshot });
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 5, snapshot });

    expect(client.getState().seq).toBe(5);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("no pierde respuestas ni reordena el feed con los ticks de snapshot", () => {
    const { client, sockets } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message(snapshot);
    sockets[0].message({
      contract_version: CONTRACT_VERSION,
      seq: 1,
      agent_message: { message_id: "m1", text: "Safety car" },
    });
    sockets[0].message({
      contract_version: CONTRACT_VERSION,
      seq: 2,
      pilot_answer: { query_id: "q1", text: "Vas tercero.", latency_s: 1 },
    });
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 3, snapshot });

    expect(client.getState().feed.map((entry) => entry.text)).toEqual([
      "Vas tercero.",
      "Safety car",
      "Box this lap",
    ]);
  });

  it("conserva el error de comando al aplicar un snapshot", () => {
    const { client, sockets } = setup();
    client.start();
    sockets[0].open();
    sockets[0].message(snapshot);
    sockets[0].message({
      contract_version: CONTRACT_VERSION,
      seq: 1,
      error: { code: "core_unavailable", message_key: "api.core_unavailable" },
    });
    sockets[0].message({ contract_version: CONTRACT_VERSION, seq: 2, snapshot });

    expect(client.getState().error).toBe("core_unavailable");
  });

  it("detecta un 401 en el handshake y no reconecta", async () => {
    const { client, sockets, fetchMock } = setup();
    fetchMock.mockResolvedValue(jsonResponse({ detail: "no" }, 401));
    client.start();
    sockets[0].serverClose();

    await vi.waitFor(() => expect(client.getState().status).toBe("unauthorized"));
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/api/v1/health");
    const state = client.getState();
    expect(state.error).toContain("Token");
    expect(sockets).toHaveLength(1);
  });

  it("marca incompatible si el health del handshake no coincide", async () => {
    const { client, sockets, fetchMock } = setup();
    fetchMock.mockResolvedValue(jsonResponse({ contract_version: "2.0.0" }));
    client.start();
    sockets[0].serverClose();

    await vi.waitFor(() => expect(client.getState().status).toBe("incompatible"));
    expect(client.getState().error).toContain("2.0.0");
    expect(sockets).toHaveLength(1);
  });

  it("empieza en estado inicial", () => {
    expect(initialStreamState.status).toBe("idle");
    expect(initialStreamState.snapshot).toBeNull();
  });
});
