const METHODS = new Set(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]);
const BODYLESS = new Set([204, 205, 304]);
const LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const ADDRESS_LABEL = /^(?:[0-9]+|0x[0-9a-f]*)$/;
const TOKEN = /^[a-f0-9]{64}$/;
const PRIVATE_SUFFIXES = new Set(["localhost", "local", "internal", "localdomain", "lan", "home"]);
const HOP_HEADERS = [
  "connection", "keep-alive", "proxy-connection", "proxy-authenticate", "proxy-authorization",
  "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
  "x-auth-key", "x-target-domain",
];
const FORWARDING_HEADERS = new Set([
  "forwarded", "x-real-ip", "true-client-ip", "x-client-ip", "cdn-loop", "x-original-host",
  "x-original-url", "x-rewrite-url",
]);

function validHost(host) {
  if (host.length > 253 || /[^a-z0-9.-]/.test(host)) return false;
  const labels = host.split(".");
  const suffix = labels.at(-1);
  return labels.length >= 2 && labels.every(label => LABEL.test(label))
    && !PRIVATE_SUFFIXES.has(suffix) && !ADDRESS_LABEL.test(suffix) && !host.endsWith(".home.arpa");
}

function validToken(token) {
  return typeof token === "string" && token.length === 64 && TOKEN.test(token);
}

export function parseRoutes(secret) {
  if (typeof secret !== "string") return null;
  let object;
  try {
    object = JSON.parse(secret);
  } catch {
    return null;
  }
  if (!object || Object.getPrototypeOf(object) !== Object.prototype) return null;
  const entries = Object.entries(object);
  if (entries.length === 0) return null;

  const routes = new Map();
  for (const [host, token] of entries) {
    if (!validHost(host) || !validToken(token) || routes.has(token)) return null;
    routes.set(token, host);
  }
  // JSON.parse keeps only the last repeated key. Count keys of the validated flat object.
  let keys = 0;
  for (const match of secret.matchAll(/"(?:[^"\\]|\\.)*"\s*(:)?/g)) {
    if (match[1]) keys++;
  }
  return keys === entries.length ? routes : null;
}

export function selectRoute(routes, key, target, ownHost) {
  if (!routes) return { status: 503 };
  if (!validToken(key) || !routes.has(key)) return { status: 401 };
  const host = routes.get(key);
  if (target !== host || host === ownHost.replace(/\.$/, "")) return { status: 403 };
  return { host };
}

function connectionFields(headers) {
  return (headers.get("connection") ?? "").split(",").map(field => field.trim().toLowerCase());
}

export function filterHeaders(headers, outgoingRequest = false) {
  const blocked = new Set([...HOP_HEADERS, ...connectionFields(headers)]);
  const filtered = new Headers();
  // Workers exposes getAll only for Set-Cookie, while current Node exposes getSetCookie.
  const cookies = typeof headers.getSetCookie === "function" ? headers.getSetCookie()
    : typeof headers.getAll === "function" ? headers.getAll("Set-Cookie") : null;
  for (const [name, value] of headers) {
    if (blocked.has(name) || (name === "set-cookie" && cookies)) continue;
    if (outgoingRequest && (FORWARDING_HEADERS.has(name)
      || name.startsWith("x-forwarded-") || name.startsWith("cf-"))) continue;
    filtered.append(name, value);
  }
  if (cookies && !blocked.has("set-cookie")) {
    for (const cookie of cookies) filtered.append("set-cookie", cookie);
  }
  return filtered;
}

export function providerURL(incoming, host) {
  if (incoming.pathname.startsWith("//") || incoming.pathname.includes("\\")) {
    throw new TypeError("Invalid request path");
  }
  const destination = new URL(`https://${host}/`);
  destination.pathname = incoming.pathname;
  destination.search = incoming.search;
  if (destination.protocol !== "https:" || destination.host !== host
      || destination.username || destination.password || destination.hash) {
    throw new TypeError("Invalid provider authority");
  }
  return destination;
}

function failure(status) {
  const messages = {
    400: "Invalid request",
    401: "Unauthorized",
    403: "Forbidden",
    405: "Method not allowed",
    502: "Upstream transport error",
    503: "Route configuration unavailable",
  };
  return new Response(messages[status], {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}

export async function relay(request, env, send = (...args) => fetch(...args)) {
  const routes = parseRoutes(env?.ROUTES_JSON);
  if (!routes) return failure(503);
  let incoming;
  try {
    incoming = new URL(request.url);
  } catch {
    return failure(400);
  }
  if (incoming.protocol !== "https:" || incoming.username || incoming.password || incoming.hash) {
    return failure(400);
  }
  if (!METHODS.has(request.method)) return failure(405);
  const noRequestBody = request.method === "GET" || request.method === "HEAD";
  if (request.headers.has("upgrade") || connectionFields(request.headers).includes("upgrade")
      || (noRequestBody && (request.body !== null || request.headers.has("transfer-encoding")
        || ![null, "0"].includes(request.headers.get("content-length"))))) {
    return failure(400);
  }

  const selection = selectRoute(routes, request.headers.get("x-auth-key"),
    request.headers.get("x-target-domain"), incoming.hostname);
  if (!selection.host) return failure(selection.status);

  let url;
  try {
    url = providerURL(incoming, selection.host);
  } catch {
    return failure(400);
  }
  try {
    const options = {
      method: request.method,
      headers: filterHeaders(request.headers, true),
      redirect: "manual",
      cache: "no-store",
      signal: request.signal,
    };
    if (!noRequestBody && request.body !== null) {
      options.body = request.body;
      options.duplex = "half";
    }
    const response = await send(url.href, options);
    if (response.status < 200) {
      await response.body?.cancel();
      return failure(502);
    }
    const headers = filterHeaders(response.headers);
    headers.set("Cache-Control", "no-store");
    const skipBody = request.method === "HEAD" || BODYLESS.has(response.status);
    if (skipBody) await response.body?.cancel();
    // The Workers runtime retains the encoding of an unread fetch body passed through directly.
    return new Response(skipBody ? null : response.body, { status: response.status, headers });
  } catch {
    return failure(502);
  }
}

export default {
  async fetch(request, env, _ctx) {
    return relay(request, env);
  },
};
