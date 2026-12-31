"use client";

import { useEffect, useState } from "react";

import { asApiError, getEvents, type ApiError } from "@/lib/api";
import type { EventOut } from "@/lib/types";

interface EventState {
  events: EventOut[];
  error: ApiError | null;
  loading: boolean;
}

export function useIncidentEvents(incidentId: string, resetKey: number): EventState {
  const [state, setState] = useState<EventState>({ events: [], error: null, loading: true });

  useEffect(() => {
    let active = true;
    let running = false;
    let cursor = 0;
    let timer: NodeJS.Timeout | undefined;
    let controller: AbortController | undefined;

    setState({ events: [], error: null, loading: true });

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
              const bySequence = new Map(previous.events.map((event) => [event.sequence, event]));
              for (const event of page) bySequence.set(event.sequence, event);
              return {
                events: Array.from(bySequence.values()).sort((a, b) => a.sequence - b.sequence),
                error: null,
                loading: false,
              };
            });
          }
          if (page.length < 500) break;
        }
        if (active) {
          setState((previous) => ({ ...previous, error: null, loading: false }));
        }
      } catch (error) {
        if (!active || requestController.signal.aborted) return;
        setState((previous) => ({ ...previous, error: asApiError(error), loading: false }));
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
  }, [incidentId, resetKey]);

  return state;
}
