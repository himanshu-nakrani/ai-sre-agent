const DEFAULT_API_URL = "http://127.0.0.1:8000";

export function buildApiTarget(path: string[], search = ""): URL {
  const target = new URL(process.env.API_INTERNAL_URL ?? DEFAULT_API_URL);
  if (target.protocol !== "http:" && target.protocol !== "https:") {
    throw new Error("Unsupported API protocol");
  }
  const basePath = target.pathname.replace(/\/+$/, "");
  const encodedPath = path.map((segment) => encodeURIComponent(segment)).join("/");
  target.pathname = `${basePath}/${encodedPath}`;
  target.search = search;
  return target;
}
