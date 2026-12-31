import { afterEach, describe, expect, it } from "vitest";

import { buildApiTarget } from "@/lib/server/upstream";

const ORIGINAL_API_URL = process.env.API_INTERNAL_URL;

afterEach(() => {
  if (ORIGINAL_API_URL === undefined) delete process.env.API_INTERNAL_URL;
  else process.env.API_INTERNAL_URL = ORIGINAL_API_URL;
});

describe("upstream URL construction", () => {
  it("uses the local API default when no internal URL is configured", () => {
    delete process.env.API_INTERNAL_URL;
    expect(buildApiTarget(["v1", "me"], "?full=true").href).toBe(
      "http://127.0.0.1:8000/v1/me?full=true",
    );
  });

  it("preserves a base path while removing trailing slashes", () => {
    process.env.API_INTERNAL_URL = "https://api.internal/root///";
    expect(buildApiTarget(["v1", "me"]).href).toBe("https://api.internal/root/v1/me");
  });

  it("preserves repeated query parameters, blank values, and encoded unicode", () => {
    process.env.API_INTERNAL_URL = "http://api.internal";
    const search = "?state=high&state=critical&empty=&unicode=caf%C3%A9";
    expect(buildApiTarget(["v1", "incidents"], search).search).toBe(search);
  });

  it.each([
    { segment: "café", encoded: "caf%C3%A9" },
    { segment: "a b", encoded: "a%20b" },
    { segment: "a/b", encoded: "a%2Fb" },
    { segment: "100%", encoded: "100%25" },
    { segment: "#?", encoded: "%23%3F" },
  ])("encodes path segment $segment without changing its meaning", ({ segment, encoded }) => {
    process.env.API_INTERNAL_URL = "http://api.internal";
    expect(buildApiTarget(["v1", segment]).pathname).toBe(`/v1/${encoded}`);
  });

  it.each(["javascript:alert(1)", "file:///tmp/api", "ftp://api.internal"])(
    "rejects unsupported API protocol in %s",
    (url) => {
      process.env.API_INTERNAL_URL = url;
      expect(() => buildApiTarget(["v1", "me"])).toThrow("Unsupported API protocol");
    },
  );

  it.fails("BUG-001: rejects a current-directory dot segment instead of normalizing it", () => {
    process.env.API_INTERNAL_URL = "http://api.internal/root/";
    expect(() => buildApiTarget(["v1", "incidents", ".", "admin"])).toThrow(/dot segment/i);
  });

  it.fails("BUG-001: rejects a parent-directory dot segment instead of changing the route", () => {
    process.env.API_INTERNAL_URL = "http://api.internal/root/";
    expect(() => buildApiTarget(["v1", "incidents", "..", "admin"])).toThrow(/dot segment/i);
  });
});
