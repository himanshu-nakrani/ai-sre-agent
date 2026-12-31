import { randomUUID } from "node:crypto";

export const MAX_BODY_BYTES = 64 * 1024;

const CORRELATION_ID = /^[A-Za-z0-9._-]{8,64}$/;
const MUTATION_METHODS: Record<string, true> = {
  POST: true,
  PUT: true,
  PATCH: true,
  DELETE: true,
};

export class BodyTooLargeError extends Error {
  constructor() {
    super(`Request bodies are limited to ${MAX_BODY_BYTES} bytes.`);
    this.name = "BodyTooLargeError";
  }
}

export function getCorrelationId(request: Request): string {
  const supplied = request.headers.get("X-Correlation-ID") ?? "";
  return CORRELATION_ID.test(supplied) ? supplied : randomUUID();
}

export function errorResponse(
  status: number,
  code: string,
  message: string,
  correlationId: string,
): Response {
  return Response.json(
    { error: { code, message }, correlation_id: correlationId },
    {
      status,
      headers: { "X-Correlation-ID": correlationId, "Cache-Control": "no-store" },
    },
  );
}

export function getRequestProtocol(request: Request): string {
  const requestProtocol = new URL(request.url).protocol;
  if (requestProtocol === "https:") return requestProtocol;
  const forwarded = request.headers.get("X-Forwarded-Proto")?.split(",", 1)[0].trim().toLowerCase();
  if (forwarded === "http" || forwarded === "https") return `${forwarded}:`;
  return requestProtocol;
}

export function isSameOriginRequest(request: Request): boolean {
  if (!MUTATION_METHODS[request.method.toUpperCase()]) return true;
  if (request.headers.get("Sec-Fetch-Site")?.trim().toLowerCase() === "cross-site") return false;

  const originHeader = request.headers.get("Origin");
  if (!originHeader) return false;

  try {
    const requestUrl = new URL(request.url);
    const protocol = getRequestProtocol(request);
    const host = request.headers.get("Host") ?? requestUrl.host;
    const expected = new URL(`${protocol}//${host}`);
    const origin = new URL(originHeader);
    if (
      (expected.protocol !== "http:" && expected.protocol !== "https:") ||
      (origin.protocol !== "http:" && origin.protocol !== "https:") ||
      expected.username ||
      expected.password ||
      origin.username ||
      origin.password ||
      origin.pathname !== "/" ||
      origin.search ||
      origin.hash
    ) {
      return false;
    }
    return origin.origin === expected.origin;
  } catch {
    return false;
  }
}

export async function readBoundedBody(request: Request): Promise<ArrayBuffer | undefined> {
  const contentLength = request.headers.get("Content-Length")?.trim();
  if (contentLength && /^\d+$/.test(contentLength)) {
    const length = Number(contentLength);
    if (!Number.isSafeInteger(length) || length > MAX_BODY_BYTES) throw new BodyTooLargeError();
  }

  if (!request.body) return undefined;

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (total + value.byteLength > MAX_BODY_BYTES) {
      await reader.cancel().catch(() => undefined);
      throw new BodyTooLargeError();
    }
    chunks.push(value);
    total += value.byteLength;
  }

  if (total === 0) return undefined;
  const body = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return body.buffer;
}
