import { describe, it, expect } from "vitest";
import type { Place } from "../../api/client";
import { mergeInitialPlaces, mergePlaceUpdate } from "../wsPlaces";

const place = (over: Partial<Place>): Place => ({
  name: "p",
  aliases: [],
  comment: "",
  tags: {},
  matches: [],
  acquired: null,
  acquired_resources: [],
  allowed: [],
  created: 0,
  changed: 0,
  reservation: null,
  acquired_username: null,
  acquired_at: null,
  ...over,
});

const DASH = "host/web-dashboard";

describe("mergePlaceUpdate", () => {
  it("keeps the known owner when the same hold is updated", () => {
    const old = [place({ acquired: DASH, acquired_at: 100, acquired_username: "alice" })];
    const { places, ownerUnknown } = mergePlaceUpdate(
      old,
      place({ acquired: DASH, acquired_at: 100, comment: "edited" }),
    );
    expect(places[0].acquired_username).toBe("alice");
    expect(places[0].comment).toBe("edited");
    expect(ownerUnknown).toBe(false);
  });

  it("drops the owner and asks for a refetch when the holder changes", () => {
    const old = [place({ acquired: DASH, acquired_at: 100, acquired_username: "alice" })];
    const { places, ownerUnknown } = mergePlaceUpdate(
      old,
      place({ acquired: "ci-host/runner", acquired_at: 200 }),
    );
    expect(places[0].acquired_username).toBeNull();
    expect(ownerUnknown).toBe(true);
  });

  it("does not carry one dashboard user's name over to the next dashboard hold", () => {
    const old = [place({ acquired: DASH, acquired_at: 100, acquired_username: "alice" })];
    const { places, ownerUnknown } = mergePlaceUpdate(old, place({ acquired: DASH, acquired_at: 300 }));
    expect(places[0].acquired_username).toBeNull();
    expect(ownerUnknown).toBe(true);
  });

  it("clears the owner on release without a refetch", () => {
    const old = [place({ acquired: DASH, acquired_at: 100, acquired_username: "alice" })];
    const { places, ownerUnknown } = mergePlaceUpdate(old, place({}));
    expect(places[0].acquired_username).toBeNull();
    expect(ownerUnknown).toBe(false);
  });

  it("appends a place it has not seen", () => {
    const { places, ownerUnknown } = mergePlaceUpdate(undefined, place({ name: "new" }));
    expect(places.map((p) => p.name)).toEqual(["new"]);
    expect(ownerUnknown).toBe(false);
  });
});

describe("mergeInitialPlaces", () => {
  it("keeps owners it already knows and flags holds it does not", () => {
    const old = [
      place({ name: "a", acquired: DASH, acquired_at: 100, acquired_username: "alice" }),
      place({ name: "gone" }),
    ];
    const { places, ownerUnknown } = mergeInitialPlaces(old, [
      place({ name: "a", acquired: DASH, acquired_at: 100 }),
      place({ name: "b", acquired: "ci-host/runner", acquired_at: 50 }),
    ]);
    expect(places.map((p) => [p.name, p.acquired_username])).toEqual([
      ["a", "alice"],
      ["b", null],
    ]);
    expect(ownerUnknown).toBe(true);
  });

  it("needs no refetch when nothing is held", () => {
    expect(mergeInitialPlaces(undefined, [place({})]).ownerUnknown).toBe(false);
  });
});
