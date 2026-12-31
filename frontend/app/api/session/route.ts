import type { Me } from "@/lib/types";
import {
  BodyTooLargeError,
  errorResponse,
  getCorrelationId,
  isSameOriginRequest,
  readBoundedBody,
} from "@/lib/server/request";
import {
  clearSessionCookie,
  createSessionCookie,
  getSessionKey,
} from "@/lib/server/session";
import { buildApiTarget } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROLES: Record<string, true> = { source: true, viewer: true, commander: true };
const PERMISSIONS: Record<string, true> = {
  "alert:send": true,
  "incident:read": true,
  "incident:manage": true,
  "review:write": true,
};

function csrfResponse(correlationId: string): Response {
  return errorResponse(
    403,
    "csrf_rejected",
    "Cross-site and invalid-origin mutations are forbidden.",
    correlationId,
  );
}

function readApiKey(body: ArrayBuffer | undefined): string | null {
  if (!body) return null;
  try {
    const payload = JSON.parse(new TextDecoder().decode(body)) as unknown;
    if (!payload || typeof payload !== "object") return null;
    const apiKey = (payload as Record<string, unknown>).apiKey;
    return typeof apiKey === "string" && apiKey.length > 0 ? apiKey : null;
  } catch {
    return null;
  }
}

function readMe(payload: unknown): Me | null {
  if (!payload || typeof payload !== "object") return null;
  const value = payload as Record<string, unknown>;
  if (
    typeof value.tenant !== "string" ||
    typeof value.actor !== "string" ||
    typeof value.role !== "string" ||
    !Object.hasOwn(ROLES, value.role) ||
    !Array.isArray(value.permissions) ||
    !value.permissions.every(
      (permission) => typeof permission === "string" && Object.hasOwn(PERMISSIONS, permission),
    )
  ) {
    return null;
  }
  return {
    tenant: value.tenant,
    actor: value.actor,
    role: value.role as Me["role"],
    permissions: value.permissions as Me["permissions"],
  };
}

export async function POST(request: Request): Promise<Response> {
  const correlationId = getCorrelationId(request);
  if (!isSameOriginRequest(request)) return csrfResponse(correlationId);

  const sessionKey = getSessionKey();
  if (!sessionKey) {
    return errorResponse(
      503,
      "session_not_configured",
      "Secure sign-in is not configured on the console server.",
      correlationId,
    );
  }

  let body: ArrayBuffer | undefined;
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

  const apiKey = readApiKey(body);
  if (!apiKey) {
    return errorResponse(
      400,
      "invalid_request",
      "Enter a valid individual API key.",
      correlationId,
    );
  }

  let target: URL;
  try {
    target = buildApiTarget(["v1", "me"]);
  } catch {
    return errorResponse(
      503,
      "proxy_configuration_error",
      "The server-only API destination is not configured correctly.",
      correlationId,
    );
  }

  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: "GET",
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${apiKey}`,
        "X-Correlation-ID": correlationId,
      },
      cache: "no-store",
      redirect: "manual",
      signal: request.signal,
    });
  } catch {
    return errorResponse(
      503,
      "upstream_unavailable",
      "The incident API is unavailable. Try sign-in again.",
      correlationId,
    );
  }

  if (!upstream.ok) {
    if (upstream.status === 401 || upstream.status === 403) {
      return errorResponse(
        401,
        "invalid_api_key",
        "The incident API rejected this API key.",
        correlationId,
      );
    }
    return errorResponse(
      502,
      "upstream_rejected",
      "The incident API could not verify this sign-in request.",
      correlationId,
    );
  }

  let payload: unknown;
  try {
    payload = await upstream.json();
  } catch {
    return errorResponse(
      502,
      "invalid_upstream_response",
      "The incident API returned an unreadable identity response.",
      correlationId,
    );
  }
  const me = readMe(payload);
  if (!me) {
    return errorResponse(
      502,
      "invalid_upstream_response",
      "The incident API returned an invalid identity response.",
      correlationId,
    );
  }

  return Response.json(me, {
    status: 200,
    headers: {
      "Cache-Control": "no-store",
      "Set-Cookie": createSessionCookie(request, apiKey, sessionKey),
      "X-Correlation-ID": correlationId,
    },
  });
}

export async function DELETE(request: Request): Promise<Response> {
  const correlationId = getCorrelationId(request);
  if (!isSameOriginRequest(request)) return csrfResponse(correlationId);

  return new Response(null, {
    status: 204,
    headers: {
      "Cache-Control": "no-store",
      "Set-Cookie": clearSessionCookie(request),
      "X-Correlation-ID": correlationId,
    },
  });
}
