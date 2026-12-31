"use client";

import { useEffect, useRef, useState } from "react";

import { asApiError, type ApiError } from "@/lib/api";

export interface PollingState<T> {
  data: T | null;
  error: ApiError | null;
  loading: boolean;
  updatedAt: number | null;
}

interface KeyedPollingState<T> extends PollingState<T> {
  key: string;
}

export function shouldDiscardCachedData(error: ApiError): boolean {
  return error.status === 401 || error.status === 403 || error.status === 404;
}

export function usePolling<T>(
  key: string,
  fetcher: (signal: AbortSignal) => Promise<T>,
  intervalMs = 5000,
): PollingState<T> {
  const fetcherRef = useRef(fetcher);
  const [state, setState] = useState<KeyedPollingState<T>>({
    key,
    data: null,
    error: null,
    loading: true,
    updatedAt: null,
  });

  useEffect(() => {
    fetcherRef.current = fetcher;
  });

  useEffect(() => {
    let active = true;
    let running = false;
    let timer: NodeJS.Timeout | undefined;
    let controller: AbortController | undefined;

    function schedule() {
      if (active) timer = setTimeout(() => void poll(), intervalMs);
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
        const data = await fetcherRef.current(requestController.signal);
        if (active) {
          setState({ key, data, error: null, loading: false, updatedAt: Date.now() });
        }
      } catch (error) {
        if (!active || requestController.signal.aborted) return;
        const apiError = asApiError(error);
        setState((previous) => {
          const preserve = previous.key === key && !shouldDiscardCachedData(apiError);
          return {
            key,
            data: preserve ? previous.data : null,
            error: apiError,
            loading: false,
            updatedAt: preserve ? previous.updatedAt : null,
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
  }, [key, intervalMs]);

  if (state.key !== key) {
    return { data: null, error: null, loading: true, updatedAt: null };
  }
  return state;
}
