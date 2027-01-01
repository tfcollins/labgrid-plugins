import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";

const KEY = ["place-timeouts"];

export function usePlaceTimeouts() {
  return useQuery({ queryKey: KEY, queryFn: api.getPlaceTimeouts, refetchInterval: 60_000 });
}

/** seconds: 0 = no limit. */
export function useSetDefaultPlaceTimeout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (seconds: number) => api.setDefaultPlaceTimeout(seconds),
    onSuccess: (data) => qc.setQueryData(KEY, data),
  });
}

/** seconds: null = follow the default again, 0 = no limit for this place. */
export function useSetPlaceTimeout(placeName: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (seconds: number | null) => api.setPlaceTimeout(placeName, seconds),
    onSuccess: (data) => qc.setQueryData(KEY, data),
  });
}

/** Current time in epoch seconds, refreshed on an interval so countdowns move. */
export function useNowSeconds(intervalMs = 30_000): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() / 1000), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}
