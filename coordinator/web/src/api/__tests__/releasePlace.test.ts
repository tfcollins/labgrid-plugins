import { describe, it, expect, vi, beforeEach } from "vitest";
import { api } from "../client";

describe("api.releasePlace", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) });
    vi.stubGlobal("fetch", fetchMock);
  });

  const url = () => fetchMock.mock.calls[0][0] as string;

  it("sends a plain release by default", async () => {
    await api.releasePlace("tron");
    expect(url()).toBe("/api/places/tron/release");
  });

  it("sends the holder the admin confirmed with a force release", async () => {
    await api.releasePlace("tron", { force: true, expectedHolder: "ci-host/runner" });
    expect(url()).toBe("/api/places/tron/release?force=true&expected_holder=ci-host%2Frunner");
  });

  it("sends the acquire time of the hold the admin confirmed", async () => {
    await api.releasePlace("tron", {
      force: true,
      expectedHolder: "host/web-dashboard",
      expectedAcquiredAt: 1798848000.123456,
    });
    expect(url()).toBe(
      "/api/places/tron/release?force=true&expected_holder=host%2Fweb-dashboard" +
        "&expected_acquired_at=1798848000.123456",
    );
  });

  it("never sends an expected holder without force", async () => {
    await api.releasePlace("tron", { expectedHolder: "ci-host/runner", expectedAcquiredAt: 5 });
    expect(url()).toBe("/api/places/tron/release");
  });
});
