import { useEffect, useRef, useState } from "react";
import { Dashboard } from "./Dashboard";
import { StreamClient, initialStreamState } from "./client/stream";
import type { StreamState } from "./client/stream";

const TOKEN_KEY = "f1-strategist.api-token";

function readInitialToken(): string {
  const params = new URLSearchParams(window.location.search);
  const fromUrl = params.get("token");
  if (fromUrl) {
    params.delete("token");
    const query = params.toString();
    const clean = `${window.location.pathname}${query ? `?${query}` : ""}${window.location.hash}`;
    window.history.replaceState(null, "", clean);
    window.sessionStorage.setItem(TOKEN_KEY, fromUrl);
    return fromUrl;
  }
  return window.sessionStorage.getItem(TOKEN_KEY) ?? "";
}

export function App() {
  const [token, setToken] = useState(readInitialToken);
  const [state, setState] = useState<StreamState>(initialStreamState);
  const clientRef = useRef<StreamClient | null>(null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    const client = new StreamClient({ token });
    clientRef.current = client;
    const unsubscribe = client.subscribe(setState);
    client.start();
    return () => {
      unsubscribe();
      client.stop();
      clientRef.current = null;
    };
  }, [token]);

  const handleTokenChange = (value: string) => {
    if (value) {
      window.sessionStorage.setItem(TOKEN_KEY, value);
    } else {
      window.sessionStorage.removeItem(TOKEN_KEY);
    }
    setToken(value);
  };

  return (
    <Dashboard
      state={state}
      token={token}
      now={now}
      onTokenChange={handleTokenChange}
      onAsk={(text) => {
        void clientRef.current?.ask(text);
      }}
      onSetMute={(muted) => {
        void clientRef.current?.setMuted(muted);
      }}
    />
  );
}
