import { useCallback, useEffect, useRef, useState } from "react";
import { onTokenChange } from "../api/authToken";
import { fetchMediaModels, type MediaOverviewResponse } from "../api/mediaClient";

/** How long a fetched Studio media snapshot is reused before asking again. */
export const MEDIA_MODELS_STALE_MS = 10_000;
const MEDIA_REFRESH_MS = 15_000;

interface Entry {
  data: MediaOverviewResponse;
  at: number;
}

const entries = new Map<string, Entry>();
const inflight = new Map<string, Promise<MediaOverviewResponse>>();
const subscribers = new Map<string, Set<(data: MediaOverviewResponse) => void>>();

function notify(sparkId: string, data: MediaOverviewResponse) {
  const subs = subscribers.get(sparkId);
  if (!subs) return;
  for (const fn of [...subs]) fn(data);
}

/** Last cached media overview for a Spark, however old, or null. */
export function getCachedMediaModels(sparkId: string): MediaOverviewResponse | null {
  return entries.get(sparkId)?.data ?? null;
}

/** Force the next cached fetch to hit the server. */
export function invalidateMediaModels(sparkId: string): void {
  const e = entries.get(sparkId);
  if (e) e.at = 0;
}

/**
 * Fetch Studio media models for a Spark, deduplicating concurrent requests across
 * Overview cards, ComfyPanel, and LlmModelsPanel.
 */
export function fetchMediaModelsCached(
  sparkId: string,
  opts: { force?: boolean; maxAgeMs?: number; now?: () => number } = {}
): Promise<MediaOverviewResponse> {
  const { force = false, maxAgeMs = MEDIA_MODELS_STALE_MS, now = Date.now } = opts;
  const cached = entries.get(sparkId);
  if (!force && cached && now() - cached.at < maxAgeMs) return Promise.resolve(cached.data);
  const pending = inflight.get(sparkId);
  if (pending) return pending;
  const request = fetchMediaModels(sparkId)
    .then((data) => {
      entries.set(sparkId, { data, at: now() });
      notify(sparkId, data);
      return data;
    })
    .finally(() => {
      inflight.delete(sparkId);
    });
  inflight.set(sparkId, request);
  return request;
}

/**
 * Shared subscription hook for Studio media models. Errors are swallowed cleanly so
 * hosts without Media Manager (and unit tests that do not mock the route) render as
 * if no Studio media backend is attached.
 */
export function useMediaModels(sparkId: string, enabled: boolean): {
  data: MediaOverviewResponse | null;
  refresh: (force?: boolean) => Promise<MediaOverviewResponse | null>;
} {
  const [data, setData] = useState<MediaOverviewResponse | null>(() =>
    enabled ? getCachedMediaModels(sparkId) : null
  );
  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const refresh = useCallback(
    async (force = false): Promise<MediaOverviewResponse | null> => {
      if (!enabled) return null;
      try {
        const next = await fetchMediaModelsCached(sparkId, { force });
        if (aliveRef.current) setData(next);
        return next;
      } catch {
        return null;
      }
    },
    [sparkId, enabled]
  );

  useEffect(() => {
    if (!enabled) {
      setData(null);
      return;
    }
    setData(getCachedMediaModels(sparkId));
    let subs = subscribers.get(sparkId);
    if (!subs) {
      subs = new Set();
      subscribers.set(sparkId, subs);
    }
    const onData = (next: MediaOverviewResponse) => {
      if (aliveRef.current) setData(next);
    };
    subs.add(onData);
    void refresh(false);

    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh(false);
    }, MEDIA_REFRESH_MS);
    const onVisible = () => {
      if (!document.hidden) void refresh(false);
    };
    document.addEventListener("visibilitychange", onVisible);
    const offToken = onTokenChange(() => {
      invalidateMediaModels(sparkId);
      void refresh(true);
    });

    return () => {
      subs?.delete(onData);
      if (subs && subs.size === 0) subscribers.delete(sparkId);
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
      offToken();
    };
  }, [sparkId, enabled, refresh]);

  return { data, refresh };
}

/** Test helper. */
export function _resetMediaModelsCache(): void {
  entries.clear();
  inflight.clear();
  subscribers.clear();
}
