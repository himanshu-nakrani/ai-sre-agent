"use client";

import { useEffect, useState } from "react";

import { asApiError, getEvents, type ApiError } from "@/lib/api";
import type { EventOut } from "@/lib/types";
import { shouldDiscardCachedData } from "@/lib/use-polling";

interface EventState {
  events: EventOut[];
  error: ApiError | null;
  loading: boolean;
}

interface KeyedEventState extends EventState {
  key: string;
}

export function useIncidentEvents(incidentId: string, resetKey: string): EventState {
  const key = JSON.stringify([incidentId, resetKey]);
  const [state, setState] = useState<KeyedEventState>({ key, events: [], error: null, loading: true });

  useEffect(() => {
    let active = true;
    let running = false;
    let cursor = 0;
    let timer: NodeJS.Timeout | undefined;
    let controller: AbortController | undefined;

    function schedule() {
      if (active) timer = setTimeout(() => void poll(), 4000);
    }

    async function poll() {
      if (!active || running) return;
      if (document.visibilityState === "hidden") {
        schedule();
        return;
      }

      running = true;
      const requestController = new AbortController();
      controller = requestController;
      try {
        while (active) {
          const page = await getEvents(incidentId, cursor, requestController.signal);
          if (page.length === 0) break;
          cursor = Math.max(cursor, ...page.map((event) => event.sequence));
          if (active) {
            setState((previous) => {
              const retained = previous.key === key ? previous.events : [];
              const bySequence = new Map(retained.map((event) => [event.sequence, event]));
              for (const event of page) bySequence.set(event.sequence, event);
              return {
                key,
                events: Array.from(bySequence.values()).sort((a, b) => a.sequence - b.sequence),
                error: null,
                loading: false,
              };
            });
          }
          if (page.length < 500) break;
        }
        if (active) {
          setState((previous) => ({
            key,
            events: previous.key === key ? previous.events : [],
            error: null,
            loading: false,
          }));
        }
      } catch (error) {
        if (!active || requestController.signal.aborted) return;
        const apiError = asApiError(error);
        setState((previous) => {
          const preserve = previous.key === key && !shouldDiscardCachedData(apiError);
          return {
            key,
            events: preserve ? previous.events : [],
            error: apiError,
            loading: false,
          };
        });
      } finally {
        running = false;
        schedule();
      }
    }

    function onVisibilityChange() {
      if (document.visibilityState !== "visible") return;
      clearTimeout(timer);
      void poll();
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    void poll();
    return () => {
      active = false;
      clearTimeout(timer);
      controller?.abort();
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [incidentId, resetKey, key]);

  if (state.key !== key) {
    return { events: [], error: null, loading: true };
  }
  return state;
}
