export function formatMs(ms?: number | null): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) {
    return "—";
  }
  const sign = ms < 0 ? "-" : "";
  const abs = Math.abs(ms);
  const minutes = Math.floor(abs / 60000);
  const seconds = Math.floor((abs % 60000) / 1000);
  const millis = Math.round(abs % 1000);
  return `${sign}${minutes}:${String(seconds).padStart(2, "0")}.${String(millis).padStart(3, "0")}`;
}

export function formatDeltaMs(ms?: number | null): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) {
    return "—";
  }
  const seconds = ms / 1000;
  return `${seconds >= 0 ? "+" : ""}${seconds.toFixed(3)} s`;
}

export function formatDeltaSeconds(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return "—";
  }
  return `${seconds >= 0 ? "+" : ""}${seconds.toFixed(3)} s`;
}

export function formatNumber(
  value?: number | null,
  digits = 1,
  unit = "",
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—";
  }
  const text = value.toFixed(digits);
  return unit ? `${text} ${unit}` : text;
}

export function formatAge(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return "sin datos";
  }
  if (seconds < 1) {
    return "ahora";
  }
  if (seconds < 60) {
    return `hace ${Math.round(seconds)} s`;
  }
  if (seconds < 3600) {
    return `hace ${Math.floor(seconds / 60)} min`;
  }
  return `hace ${Math.floor(seconds / 3600)} h`;
}
