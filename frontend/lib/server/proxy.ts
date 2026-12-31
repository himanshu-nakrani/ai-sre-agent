import "server-only";

import {
  BodyTooLargeError,
  errorResponse,
  getCorrelationId,
  isSameOriginRequest,
  readBoundedBody,
} from "@/lib/server/request";
import {
  getRequestApiKey,
  getSessionKey,
} from "@/lib/server/session";
import { buildApiTarget } from "@/lib/server/upstream";

const FORWARDED_REQUEST_HEADERS = ["accept", "content-type", "idempotency-key"] as const;
const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "cache-control",
  "retry-after",
  "www-authenticate",
] as const;

export async function proxyBackend(request: Request, path: string[]): Promise<Response> {
  const correlationId = getCorrelationId(request);
  if (!isSameOriginRequest(request)) {
    return errorResponse(
      403,
      "csrf_rejected",
      "Cross-site and invalid-origin mutations are forbidden.",
      correlationId,
    );
  }

  const sessionKey = getSessionKey();
  if (!sessionKey) {
    return errorResponse(
      503,
      "session_not_configured",
      "Secure sign-in is not configured on the console server.",
      correlationId,
    );
  }
  const apiKey = getRequestApiKey(request, sessionKey);
  if (!apiKey) {
    return errorResponse(
      401,
      "invalid_session",
      "Your session is missing or invalid. Sign in again.",
      correlationId,
    );
  }

  let target: URL;
  try {
    target = buildApiTarget(path, new URL(request.url).search);
  } catch {
    return errorResponse(
      503,
      "proxy_configuration_error",
      "The server-only API destination is not configured correctly.",
      correlationId,
    );
  }

  const headers = new Headers();
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("Authorization", `Bearer ${apiKey}`);
  headers.set("X-Correlation-ID", correlationId);

  const method = request.method.toUpperCase();
  let body: ArrayBuffer | undefined;
  if (method !== "GET" && method !== "HEAD") {
    try {
      body = await readBoundedBody(request);
    } catch (error) {
      if (error instanceof BodyTooLargeError) {
        return errorResponse(
          413,
          "body_too_large",
          "Request bodies are limited to 64 KiB.",
          correlationId,
        );
      }
      throw error;
    }
  }

  try {
    const upstream = await fetch(target, {
      method,
      headers,
      body,
      cache: "no-store",
      redirect: "manual",
      signal: request.signal,
    });
    const responseHeaders = new Headers();
    for (const name of FORWARDED_RESPONSE_HEADERS) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    responseHeaders.set("X-Correlation-ID", upstream.headers.get("X-Correlation-ID") ?? correlationId);
    responseHeaders.set("Cache-Control", "no-store");

    return new Response(method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  } catch {
    return errorResponse(
      503,
      "upstream_unavailable",
      "The incident API is unavailable. Polling will retry automatically.",
      correlationId,
    );
  }
}
