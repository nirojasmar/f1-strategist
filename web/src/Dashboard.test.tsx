import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Dashboard } from "./Dashboard";
import { initialStreamState } from "./client/stream";
import type { StreamState } from "./client/stream";
import { CONTRACT_VERSION } from "./types";
import type { Snapshot } from "./types";

const snapshot: Snapshot = {
  contract_version: CONTRACT_VERSION,
  connection: {
    bound_port: 8765,
    received: 120,
    invalid: 2,
    rejected_source: 1,
    dropped_queue_full: 3,
    capture_packets: 9,
    consumer_errors: 0,
    last_packet_age_s: 2,
    sources: { "192.168.1.5": 120 },
  },
  session: {
    session_type: "race",
    track: "Sakhir",
    total_laps: 57,
    weather: "clear",
    track_temperature_c: 31.5,
  },
  race: {
    current_lap: 12,
    player: {
      car_index: 0,
      name: "Nico",
      team: "Ferrari",
      position: 3,
      actual_tyre_compound: "C3",
      tyre_age_laps: 4,
      fuel_kg: 42.1,
      fuel_remaining_laps: 12.4,
      delta_to_car_in_front_ms: 1234,
      delta_to_leader_ms: 5678,
      last_lap_time_ms: 90000,
    },
  },
  events: {
    active_events: [
      {
        rule: "pit_window",
        event_id: "e1",
        phase: "opened",
        priority: "critical",
        category: "pit",
        message_key: "pit.window.open",
        lap: 12,
      },
    ],
    muted: false,
  },
  strategy: {
    available: true,
    evaluation: {
      action: "pit_now",
      recommendation_key: "strategy.pit_now",
      pit_lap: 12,
      compound: "C2",
      gain_vs_baseline_s: 1.85,
      confidence: 0.82,
      data_quality: "measured",
      assumptions: ["sin safety car"],
      risks: ["tráfico en la salida"],
    },
  },
  radio: {
    messages: [
      {
        message_id: "m1",
        text: "Entra a boxes esta vuelta",
        priority: "critical",
        lap: 12,
        source: "template",
      },
    ],
  },
  questions: {
    recent: [
      {
        query: { query_id: "q1", text: "¿Cuál es mi posición?", source: "console" },
        answer: { text: "Vas tercero.", intent: "general_race_state" },
      },
    ],
  },
  voice: {
    state: "listening",
    muted: true,
    volume: 0.8,
    rate: 1.1,
    queue_len: 2,
    last_spoken: "Entra a boxes",
  },
  llm: { status: "ready", model: "gemma-e2b", latency_s: 0.8 },
};

function makeState(overrides: Partial<StreamState> = {}): StreamState {
  return {
    ...initialStreamState,
    status: "open",
    snapshot,
    feed: [
      {
        id: "m1",
        kind: "message",
        text: "Entra a boxes esta vuelta",
        priority: "critical",
        lap: 12,
        source: "template",
      },
    ],
    activeEvents: snapshot.events?.active_events ?? [],
    seq: 4,
    lastMessageAt: 1_000,
    contractVersion: CONTRACT_VERSION,
    ...overrides,
  };
}

function renderDashboard(state: StreamState, handlers: Partial<Parameters<typeof Dashboard>[0]> = {}) {
  return render(
    <Dashboard
      state={state}
      token=""
      now={3_000}
      onTokenChange={vi.fn()}
      onAsk={vi.fn()}
      onSetMute={vi.fn()}
      {...handlers}
    />,
  );
}

describe("Dashboard", () => {
  it("muestra conexión, carrera, eventos, estrategia, radio, voz y LLM", () => {
    renderDashboard(makeState());

    expect(screen.getByText("192.168.1.5 (120)")).toBeInTheDocument();
    expect(screen.getByText("hace 2 s")).toBeInTheDocument();
    expect(screen.getByText(/Sakhir/)).toBeInTheDocument();
    expect(screen.getAllByText("1:30.000").length).toBeGreaterThan(0);
    expect(screen.getByText("pit.window.open")).toBeInTheDocument();
    expect(screen.getByText("strategy.pit_now")).toBeInTheDocument();
    expect(screen.getByText("Entra a boxes esta vuelta")).toBeInTheDocument();
    expect(screen.getByText("listening")).toBeInTheDocument();
    expect(screen.getByText("gemma-e2b")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reactivar voz" })).toBeInTheDocument();
  });

  it("envía la pregunta escrita y ofrece el botón de PTT", () => {
    const onAsk = vi.fn();
    renderDashboard(makeState(), { onAsk });

    fireEvent.change(screen.getByLabelText("Pregunta al ingeniero"), {
      target: { value: "¿Qué neumático llevo?" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Preguntar" }));

    expect(onAsk).toHaveBeenCalledWith("¿Qué neumático llevo?");
    expect(screen.getByRole("button", { name: "PTT" })).toBeInTheDocument();
  });

  it("muestra la versión incompatible de forma explícita", () => {
    renderDashboard(
      makeState({ status: "incompatible", contractVersion: "2.0.0", error: "incompatible" }),
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("2.0.0");
    expect(alert).toHaveTextContent(CONTRACT_VERSION);
  });
});
