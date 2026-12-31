import { describe, expect, it } from "vitest";

import nextConfig from "@/next.config";

describe("frontend response security headers", () => {
  it("applies anti-framing and MIME/referrer protections to every route without restricting Next scripts", async () => {
    const headers = nextConfig.headers;
    if (!headers) throw new Error("Next.js headers are not configured.");
    const routes = await headers();
    const allRoutes = routes.find((route) => route.source === "/:path*");

    expect(allRoutes?.headers).toEqual([
      {
        key: "Content-Security-Policy",
        value: "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
      },
      { key: "X-Frame-Options", value: "DENY" },
      { key: "X-Content-Type-Options", value: "nosniff" },
      { key: "Referrer-Policy", value: "no-referrer" },
    ]);
  });
});
