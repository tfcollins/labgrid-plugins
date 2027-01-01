/** Hold limits: how long a place may stay acquired before it is released for its holder. */

export interface PlaceTimeouts {
  /** Seconds; 0 means no limit. */
  default_seconds: number;
  /** Per-place limits that replace the default; 0 means no limit for that place. */
  overrides: Record<string, number>;
}

export interface HoldStatus {
  heldSeconds: number;
  /** 0 when the place has no limit. */
  limitSeconds: number;
  /** Seconds until auto-release, clamped at 0; null when there is no limit. */
  remainingSeconds: number | null;
  overdue: boolean;
}

/** "<1m" / "45m" / "9h" / "9h 5m" / "2d" / "2d 3h". */
export function formatDuration(seconds: number): string {
  const totalMinutes = Math.floor(Math.max(0, seconds) / 60);
  if (totalMinutes < 1) return "<1m";
  const days = Math.floor(totalMinutes / 1440);
  const hours = Math.floor((totalMinutes % 1440) / 60);
  const minutes = totalMinutes % 60;
  if (days > 0) return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
  if (hours > 0) return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
  return `${minutes}m`;
}

/** "8h" for a limit, "no limit" for 0. */
export function describeLimit(seconds: number): string {
  return seconds > 0 ? formatDuration(seconds) : "no limit";
}

export function effectiveLimit(
  placeName: string,
  timeouts: PlaceTimeouts | undefined,
): { seconds: number; source: "place" | "default" } | null {
  if (!timeouts) return null;
  const override = timeouts.overrides[placeName];
  if (override !== undefined) return { seconds: override, source: "place" };
  return { seconds: timeouts.default_seconds, source: "default" };
}

/** Null when the place is free or its acquire time is unknown. */
export function holdStatus(
  place: { name: string; acquired: string | null; acquired_at?: number | null },
  timeouts: PlaceTimeouts | undefined,
  nowSeconds: number,
): HoldStatus | null {
  if (!place.acquired || place.acquired_at == null) return null;
  const heldSeconds = Math.max(0, nowSeconds - place.acquired_at);
  const limitSeconds = effectiveLimit(place.name, timeouts)?.seconds ?? 0;
  if (limitSeconds <= 0) {
    return { heldSeconds, limitSeconds: 0, remainingSeconds: null, overdue: false };
  }
  const remaining = limitSeconds - heldSeconds;
  return {
    heldSeconds,
    limitSeconds,
    remainingSeconds: Math.max(0, remaining),
    overdue: remaining <= 0,
  };
}

/** "held 3h 12m · auto-release in 4h 48m" */
export function describeHold(status: HoldStatus): string {
  const held = `held ${formatDuration(status.heldSeconds)}`;
  if (status.remainingSeconds === null) return `${held} · no limit`;
  if (status.overdue) return `${held} · auto-release due`;
  return `${held} · auto-release in ${formatDuration(status.remainingSeconds)}`;
}
