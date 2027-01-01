import { describe, it, expect } from "vitest";
import {
  describeHold,
  describeLimit,
  effectiveLimit,
  formatDuration,
  holdStatus,
  type PlaceTimeouts,
} from "../holdTime";

const NOW = 1_700_000_000;
const H = 3600;
const timeouts: PlaceTimeouts = { default_seconds: 8 * H, overrides: { soak: 0, quick: 1 * H } };
const held = (name: string, hours: number) => ({
  name,
  acquired: "ci-host/runner",
  acquired_at: NOW - hours * H,
});

describe("formatDuration", () => {
  it("covers minutes, hours and days", () => {
    expect(formatDuration(20)).toBe("<1m");
    expect(formatDuration(45 * 60)).toBe("45m");
    expect(formatDuration(8 * H)).toBe("8h");
    expect(formatDuration(9 * H + 5 * 60)).toBe("9h 5m");
    expect(formatDuration(48 * H)).toBe("2d");
    expect(formatDuration(51 * H + 10 * 60)).toBe("2d 3h");
    expect(formatDuration(-5)).toBe("<1m");
  });
});

describe("effectiveLimit", () => {
  it("prefers a per-place override, including 0", () => {
    expect(effectiveLimit("soak", timeouts)).toEqual({ seconds: 0, source: "place" });
    expect(effectiveLimit("quick", timeouts)).toEqual({ seconds: H, source: "place" });
    expect(effectiveLimit("other", timeouts)).toEqual({ seconds: 8 * H, source: "default" });
    expect(effectiveLimit("other", undefined)).toBeNull();
  });
});

describe("holdStatus", () => {
  it("is null for a free place or an unknown acquire time", () => {
    expect(holdStatus({ name: "p", acquired: null, acquired_at: null }, timeouts, NOW)).toBeNull();
    expect(holdStatus({ name: "p", acquired: "x" }, timeouts, NOW)).toBeNull();
  });

  it("counts down against the default", () => {
    const s = holdStatus(held("p", 3), timeouts, NOW)!;
    expect(s.heldSeconds).toBe(3 * H);
    expect(s.remainingSeconds).toBe(5 * H);
    expect(s.overdue).toBe(false);
    expect(describeHold(s)).toBe("held 3h · auto-release in 5h");
  });

  it("flags a hold past its limit", () => {
    const s = holdStatus(held("quick", 2), timeouts, NOW)!;
    expect(s.overdue).toBe(true);
    expect(s.remainingSeconds).toBe(0);
    expect(describeHold(s)).toBe("held 2h · auto-release due");
  });

  it("has no countdown when the place has no limit", () => {
    const s = holdStatus(held("soak", 100), timeouts, NOW)!;
    expect(s.remainingSeconds).toBeNull();
    expect(describeHold(s)).toBe("held 4d 4h · no limit");
  });

  it("treats missing settings as no limit", () => {
    expect(holdStatus(held("p", 3), undefined, NOW)!.remainingSeconds).toBeNull();
  });
});

describe("describeLimit", () => {
  it("names zero as no limit", () => {
    expect(describeLimit(0)).toBe("no limit");
    expect(describeLimit(8 * H)).toBe("8h");
  });
});
