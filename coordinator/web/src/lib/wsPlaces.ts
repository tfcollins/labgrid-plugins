import type { Place } from "../api/client";

/**
 * Websocket place payloads come straight from the coordinator and never carry
 * `acquired_username` (which dashboard user owns the hold); only the REST
 * endpoints know that. Keep the owner already known for an unchanged holder,
 * and report when a held place's owner is unknown so the caller can refetch.
 */
function withKnownOwner(incoming: Place, previous: Place | undefined): Place {
  if (!incoming.acquired) return { ...incoming, acquired_username: null };
  if (incoming.acquired_username != null) return incoming;
  const sameHold =
    previous !== undefined &&
    previous.acquired === incoming.acquired &&
    (previous.acquired_at ?? null) === (incoming.acquired_at ?? null);
  return { ...incoming, acquired_username: sameHold ? previous.acquired_username : null };
}

export interface MergedPlaces {
  places: Place[];
  /** True when a hold appeared or changed and its owner has to be fetched. */
  ownerUnknown: boolean;
}

function holdChanged(incoming: Place, previous: Place | undefined): boolean {
  if (!incoming.acquired) return false;
  return (
    previous === undefined ||
    previous.acquired !== incoming.acquired ||
    (previous.acquired_at ?? null) !== (incoming.acquired_at ?? null)
  );
}

export function mergePlaceUpdate(old: Place[] | undefined, incoming: Place): MergedPlaces {
  const list = old ?? [];
  const idx = list.findIndex((p) => p.name === incoming.name);
  const previous = idx >= 0 ? list[idx] : undefined;
  const merged = withKnownOwner(incoming, previous);
  const places = idx >= 0 ? list.map((p, i) => (i === idx ? merged : p)) : [...list, merged];
  return { places, ownerUnknown: holdChanged(incoming, previous) };
}

export function mergeInitialPlaces(old: Place[] | undefined, incoming: Place[]): MergedPlaces {
  const byName = new Map((old ?? []).map((p) => [p.name, p]));
  let ownerUnknown = false;
  const places = incoming.map((p) => {
    const previous = byName.get(p.name);
    if (holdChanged(p, previous)) ownerUnknown = true;
    return withKnownOwner(p, previous);
  });
  return { places, ownerUnknown };
}
