import { useState } from "react";
import type { ReactNode } from "react";
import type { StreamState, StreamStatus } from "./client/stream";
import { CONTRACT_VERSION } from "./types";
import type { StrategyEvaluationState } from "./types";
import { formatAge, formatDeltaMs, formatDeltaSeconds, formatMs, formatNumber } from "./format";

const STATUS_LABELS: Record<StreamStatus, string> = {
  idle: "inactivo",
  connecting: "conectando",
  open: "conectado",
  reconnecting: "reconectando",
  closed: "cerrado",
  incompatible: "versión incompatible",
  unauthorized: "sin autorización",
};

const PRIORITY_LABELS: Record<string, string> = {
  critical: "crítica",
  strategic: "estratégica",
  informational: "informativa",
  answer: "respuesta",
};

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="field">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="panel">
      <h2>{title}</h2>
      {children}
    </section>
  );
}

function StatusDot({ status }: { status: StreamStatus }) {
  return <span className={`dot dot-${status}`} aria-hidden="true" />;
}

export interface DashboardProps {
  state: StreamState;
  token: string;
  now: number;
  onTokenChange: (token: string) => void;
  onAsk: (text: string) => void;
  onSetMute: (muted: boolean) => void;
}

export function Dashboard({ state, token, now, onTokenChange, onAsk, onSetMute }: DashboardProps) {
  const { snapshot } = state;
  const connection = snapshot?.connection;
  const sources = Object.entries(connection?.sources ?? {});
  const ageSeconds = connection
    ? (connection.last_packet_age_s ?? null)
    : state.lastMessageAt === null
      ? null
      : Math.max(0, (now - state.lastMessageAt) / 1000);

  return (
    <div className="app">
      <header className="topbar">
        <h1>F1 Strategist</h1>
        <span className="status">
          <StatusDot status={state.status} />
          {STATUS_LABELS[state.status]}
        </span>
      </header>

      {state.status === "incompatible" && (
        <p className="alert" role="alert">
          Versión de contrato incompatible: el servidor habla{" "}
          <strong>{state.contractVersion ?? "desconocida"}</strong> y este dashboard espera{" "}
          <strong>{CONTRACT_VERSION}</strong>. Actualiza el dashboard o el servidor.
        </p>
      )}
      {state.status === "unauthorized" && (
        <p className="alert" role="alert">
          Acceso denegado. Introduce el token de la API para continuar.
        </p>
      )}
      {state.status !== "incompatible" && state.status !== "unauthorized" && state.error && (
        <p className="alert" role="alert">
          {state.error}
        </p>
      )}

      <main className="grid">
        <Panel title="Conexión">
          <dl>
            <Field label="WebSocket">{STATUS_LABELS[state.status]}</Field>
            <Field label="Contrato">
              {state.contractVersion ?? "—"} <span className="muted">/ {CONTRACT_VERSION}</span>
            </Field>
            <Field label="Origen">
              {sources.length === 0
                ? "—"
                : sources.map(([ip, count]) => `${ip} (${count})`).join(", ")}
            </Field>
            <Field label="Antigüedad">{formatAge(ageSeconds)}</Field>
            <Field label="Reintentos">{state.reconnectAttempts}</Field>
            <Field label="Puerto">{connection?.bound_port ?? "—"}</Field>
          </dl>
          <dl className="counters">
            <Field label="Recibidos">{connection?.received ?? 0}</Field>
            <Field label="Inválidos">{connection?.invalid ?? 0}</Field>
            <Field label="Fuente rechazada">{connection?.rejected_source ?? 0}</Field>
            <Field label="Cola llena">{connection?.dropped_queue_full ?? 0}</Field>
            <Field label="Paquetes captura">{connection?.capture_packets ?? 0}</Field>
            <Field label="Errores consumidor">{connection?.consumer_errors ?? 0}</Field>
          </dl>
          {connection?.receiver_error && <p className="error">{connection.receiver_error}</p>}
          <TokenField key={token} token={token} onTokenChange={onTokenChange} />
        </Panel>

        <Panel title="Carrera">
          {snapshot ? (
            <dl>
              <Field label="Sesión">
                {snapshot.session?.session_type ?? "—"} · {snapshot.session?.track ?? "—"}
              </Field>
              <Field label="Vuelta">
                {snapshot.race?.current_lap ?? "—"} / {snapshot.session?.total_laps ?? "—"}
              </Field>
              <Field label="Posición">{snapshot.race?.player?.position ?? "—"}</Field>
              <Field label="Piloto">
                {snapshot.race?.player?.name ?? "—"}
                {snapshot.race?.player?.team ? ` · ${snapshot.race.player.team}` : ""}
              </Field>
              <Field label="Neumáticos">
                {snapshot.race?.player?.actual_tyre_compound ?? "—"}
                {snapshot.race?.player?.tyre_age_laps !== null &&
                snapshot.race?.player?.tyre_age_laps !== undefined
                  ? ` · ${snapshot.race.player.tyre_age_laps} vueltas`
                  : ""}
              </Field>
              <Field label="Combustible">
                {formatNumber(snapshot.race?.player?.fuel_kg, 1, "kg")}
                {snapshot.race?.player?.fuel_remaining_laps !== null &&
                snapshot.race?.player?.fuel_remaining_laps !== undefined
                  ? ` · ${formatNumber(snapshot.race.player.fuel_remaining_laps, 1)} vueltas`
                  : ""}
              </Field>
              <Field label="Intervalo delante">
                {formatDeltaMs(snapshot.race?.player?.delta_to_car_in_front_ms)}
              </Field>
              <Field label="Intervalo líder">
                {formatDeltaMs(snapshot.race?.player?.delta_to_leader_ms)}
              </Field>
              <Field label="Última vuelta">
                {formatMs(snapshot.race?.player?.last_lap_time_ms)}
              </Field>
              <Field label="Meteo">
                {snapshot.session?.weather ?? "—"} · pista{" "}
                {formatNumber(snapshot.session?.track_temperature_c, 1, "°C")}
              </Field>
            </dl>
          ) : (
            <p className="muted">Sin datos de carrera.</p>
          )}
        </Panel>

        <Panel title="Eventos activos">
          {state.activeEvents.length === 0 ? (
            <p className="muted">Sin eventos activos.</p>
          ) : (
            <ul className="events">
              {state.activeEvents.map((event) => (
                <li key={event.event_id}>
                  <span className={`tag tag-${event.priority}`}>
                    {PRIORITY_LABELS[event.priority] ?? event.priority}
                  </span>
                  <strong>{event.message_key}</strong>
                  <span className="muted">
                    {event.category} · vuelta {event.lap}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {snapshot?.events?.muted && <p className="muted">Avisos silenciados.</p>}
          {snapshot?.events?.error && <p className="error">{snapshot.events.error}</p>}
        </Panel>

        <Panel title="Estrategia">
          <StrategyContent
            available={snapshot?.strategy?.available ?? false}
            evaluation={snapshot?.strategy?.evaluation ?? null}
            error={snapshot?.strategy?.error ?? null}
          />
        </Panel>

        <Panel title="Radio">
          {state.feed.length === 0 ? (
            <p className="muted">Sin mensajes.</p>
          ) : (
            <ol className="feed">
              {state.feed.map((entry, index) => (
                <li key={`${entry.id}-${index}`} className={`feed-${entry.kind}`}>
                  <span className="muted">
                    {entry.kind === "answer" ? "Respuesta" : "Aviso"} ·{" "}
                    {PRIORITY_LABELS[entry.priority] ?? entry.priority}
                    {entry.lap ? ` · vuelta ${entry.lap}` : ""}
                  </span>
                  <p>{entry.text || "—"}</p>
                </li>
              ))}
            </ol>
          )}
          {snapshot?.radio?.error && <p className="error">{snapshot.radio.error}</p>}
        </Panel>

        <QuestionsPanel state={state} onAsk={onAsk} />
        <VoicePanel state={state} onSetMute={onSetMute} />
      </main>
    </div>
  );
}

function TokenField({ token, onTokenChange }: { token: string; onTokenChange: (value: string) => void }) {
  const [draft, setDraft] = useState(token);
  return (
    <form
      className="token"
      onSubmit={(event) => {
        event.preventDefault();
        onTokenChange(draft.trim());
      }}
    >
      <label htmlFor="api-token">Token de la API</label>
      <div className="row">
        <input
          id="api-token"
          type="password"
          autoComplete="off"
          placeholder="Solo para red local"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
        />
        <button type="submit">Aplicar</button>
      </div>
    </form>
  );
}

function StrategyContent({
  available,
  evaluation,
  error,
}: {
  available: boolean;
  evaluation: StrategyEvaluationState | null;
  error: string | null;
}) {
  if (error) {
    return <p className="error">{error}</p>;
  }
  if (!available || !evaluation) {
    return <p className="muted">Sin estrategia disponible.</p>;
  }
  return (
    <dl>
      <Field label="Acción">{evaluation.action}</Field>
      <Field label="Recomendación">{evaluation.recommendation_key || "—"}</Field>
      <Field label="Vuelta de parada">{evaluation.pit_lap ?? "—"}</Field>
      <Field label="Compuesto">{evaluation.compound ?? "—"}</Field>
      <Field label="Ganancia">{formatDeltaSeconds(evaluation.gain_vs_baseline_s)}</Field>
      <Field label="Confianza">{formatNumber(evaluation.confidence, 2)}</Field>
      <Field label="Calidad de datos">{evaluation.data_quality}</Field>
      {(evaluation.assumptions?.length ?? 0) > 0 && (
        <Field label="Supuestos">
          <ul className="plain">
            {evaluation.assumptions?.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </Field>
      )}
      {(evaluation.risks?.length ?? 0) > 0 && (
        <Field label="Riesgos">
          <ul className="plain">
            {evaluation.risks?.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </Field>
      )}
    </dl>
  );
}

function QuestionsPanel({ state, onAsk }: { state: StreamState; onAsk: (text: string) => void }) {
  const [text, setText] = useState("");
  const [pttNotice, setPttNotice] = useState(false);
  const recent = [...(state.snapshot?.questions?.recent ?? [])].slice(-5).reverse();
  const clarification = state.snapshot?.questions?.pending_clarification;

  return (
    <Panel title="Preguntas">
      <form
        className="ask"
        onSubmit={(event) => {
          event.preventDefault();
          const value = text.trim();
          if (!value) {
            return;
          }
          onAsk(value);
          setText("");
        }}
      >
        <label htmlFor="question">Pregunta al ingeniero</label>
        <div className="row">
          <input
            id="question"
            value={text}
            onChange={(event) => setText(event.target.value)}
            placeholder="¿Cuál es mi posición?"
          />
          <button type="submit" disabled={state.status !== "open"}>
            Preguntar
          </button>
        </div>
      </form>
      <button
        type="button"
        className={`ptt ${pttNotice ? "ptt-active" : ""}`}
        title="Push-to-talk en pantalla"
        onClick={() => setPttNotice(true)}
      >
        PTT
      </button>
      {pttNotice && (
        <p className="muted">
          El PTT en pantalla requiere el comando de voz del servidor, que no forma parte del
          contrato {CONTRACT_VERSION}. Usa el botón del volante o la consola.
        </p>
      )}

      {clarification && (
        <p className="notice">
          Aclaración pendiente:{" "}
          {clarification.options?.map((option) => option.name).join(", ") || "—"}
        </p>
      )}

      {recent.length > 0 && (
        <ol className="feed">
          {recent.map((exchange, index) => (
            <li key={`${exchange.query?.query_id ?? "q"}-${index}`}>
              <span className="muted">{exchange.query?.text || "—"}</span>
              <p>{exchange.answer?.text || "—"}</p>
            </li>
          ))}
        </ol>
      )}
    </Panel>
  );
}

function VoicePanel({ state, onSetMute }: { state: StreamState; onSetMute: (muted: boolean) => void }) {
  const voice = state.snapshot?.voice;
  const llm = state.snapshot?.llm;
  const muted = voice?.muted ?? false;

  return (
    <Panel title="Voz y LLM">
      <dl>
        <Field label="Estado">{voice?.state ?? "—"}</Field>
        <Field label="Mudo">{muted ? "sí" : "no"}</Field>
        <Field label="Volumen">{formatNumber(voice?.volume, 2)}</Field>
        <Field label="Velocidad">{formatNumber(voice?.rate, 2)}</Field>
        <Field label="Cola">{voice?.queue_len ?? 0}</Field>
        <Field label="Último hablado">{voice?.last_spoken ?? "—"}</Field>
        <Field label="LLM">{llm?.status ?? "—"}</Field>
        <Field label="Modelo">{llm?.model ?? "—"}</Field>
        <Field label="Latencia LLM">{formatNumber(llm?.latency_s, 2, "s")}</Field>
      </dl>
      <button type="button" disabled={state.status !== "open"} onClick={() => onSetMute(!muted)}>
        {muted ? "Reactivar voz" : "Silenciar voz"}
      </button>
      {voice?.error && <p className="error">{voice.error}</p>}
      {llm?.error && <p className="error">{llm.error}</p>}
    </Panel>
  );
}
