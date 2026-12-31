import "server-only";

import {
  createCipheriv,
  createDecipheriv,
  createHash,
  randomBytes,
} from "node:crypto";

import { getRequestProtocol } from "@/lib/server/request";

export const SESSION_COOKIE = "sre_session";
export const SESSION_TTL_SECONDS = 8 * 60 * 60;

const VERSION = 1;
const IV_BYTES = 12;
const TAG_BYTES = 16;
const AAD = Buffer.from("ai-sre-session-v1");

interface SessionPayload {
  apiKey: string;
  expiresAt: number;
}

export function getSessionKey(): Buffer | null {
  const secret = process.env.SESSION_SECRET;
  if (!secret || Buffer.byteLength(secret, "utf8") < 32) return null;
  return createHash("sha256").update(secret, "utf8").digest();
}

export function createSessionToken(apiKey: string, key: Buffer, now = Date.now()): string {
  const iv = randomBytes(IV_BYTES);
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  cipher.setAAD(AAD);
  const payload: SessionPayload = {
    apiKey,
    expiresAt: now + SESSION_TTL_SECONDS * 1000,
  };
  const encrypted = Buffer.concat([
    cipher.update(JSON.stringify(payload), "utf8"),
    cipher.final(),
  ]);
  return Buffer.concat([Buffer.from([VERSION]), iv, cipher.getAuthTag(), encrypted]).toString("base64url");
}

export function decryptSessionToken(token: string, key: Buffer, now = Date.now()): string | null {
  try {
    if (!/^[A-Za-z0-9_-]+$/.test(token)) return null;
    const bytes = Buffer.from(token, "base64url");
    if (bytes.toString("base64url") !== token || bytes.length <= 1 + IV_BYTES + TAG_BYTES) {
      return null;
    }
    if (bytes[0] !== VERSION) return null;

    const ivStart = 1;
    const tagStart = ivStart + IV_BYTES;
    const encryptedStart = tagStart + TAG_BYTES;
    const decipher = createDecipheriv("aes-256-gcm", key, bytes.subarray(ivStart, tagStart));
    decipher.setAAD(AAD);
    decipher.setAuthTag(bytes.subarray(tagStart, encryptedStart));
    const decrypted = Buffer.concat([
      decipher.update(bytes.subarray(encryptedStart)),
      decipher.final(),
    ]);
    const payload = JSON.parse(decrypted.toString("utf8")) as Partial<SessionPayload>;
    if (
      typeof payload.apiKey !== "string" ||
      payload.apiKey.length === 0 ||
      typeof payload.expiresAt !== "number" ||
      !Number.isFinite(payload.expiresAt) ||
      payload.expiresAt <= now
    ) {
      return null;
    }
    return payload.apiKey;
  } catch {
    return null;
  }
}

export function getRequestApiKey(request: Request, key: Buffer, now = Date.now()): string | null {
  const cookieHeader = request.headers.get("Cookie");
  if (!cookieHeader) return null;

  for (const part of cookieHeader.split(";")) {
    const separator = part.indexOf("=");
    if (separator < 0 || part.slice(0, separator).trim() !== SESSION_COOKIE) continue;
    return decryptSessionToken(part.slice(separator + 1).trim(), key, now);
  }
  return null;
}

export function createSessionCookie(request: Request, apiKey: string, key: Buffer, now = Date.now()): string {
  const token = createSessionToken(apiKey, key, now);
  return sessionCookie(request, token, SESSION_TTL_SECONDS, new Date(now + SESSION_TTL_SECONDS * 1000));
}

export function clearSessionCookie(request: Request): string {
  return sessionCookie(request, "", 0, new Date(0));
}

function sessionCookie(request: Request, value: string, maxAge: number, expires: Date): string {
  const secure = getRequestProtocol(request) === "https:" ? "; Secure" : "";
  return `${SESSION_COOKIE}=${value}; Path=/; HttpOnly; SameSite=Strict; Max-Age=${maxAge}; Expires=${expires.toUTCString()}${secure}`;
}
