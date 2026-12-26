import assert from "node:assert/strict";
import { gzipSync } from "node:zlib";
import test from "node:test";
import { parseRoutes, relay, selectRoute } from "../worker/src/index.js";

const first = "a".repeat(64);
const second = "b".repeat(64);
const provider = "api.example.com";
const worker = "https://relay-a.example.net";
const env = { ROUTES_JSON: JSON.stringify({ [provider]: first, "api.example.org": second }) };

function makeRequest(path, options = {}) {
  const { key = first, target = provider, origin = worker, extra, ...rest } = options;
  const headers = new Headers(extra);
  if (key !== null) headers.append("X-Auth-Key", key);
  if (target !== null) headers.append("X-Target-Domain", target);
  return new Request(origin + path, { headers, ...rest });
}

test("invalid configuration, auth, mismatches and invalid requests never call fetch", async () => {
  let called = 0;
  const send = async () => { called++; return new Response("unexpected"); };
  const cases = [
    [makeRequest("/"), {}, 503],
    [makeRequest("/"), { ROUTES_JSON: "{" }, 503],
    [makeRequest("/"), { ROUTES_JSON: "{}" }, 503],
    [makeRequest("/"), { ROUTES_JSON: "[]" }, 503],
    [makeRequest("/"), { ROUTES_JSON: JSON.stringify({ "127.0.0.1": first }) }, 503],
    [makeRequest("/"), { ROUTES_JSON: JSON.stringify({ "0x7f.0x1": first }) }, 503],
    [makeRequest("/"), { ROUTES_JSON: JSON.stringify({ "a.internal": first }) }, 503],
    [makeRequest("/"), { ROUTES_JSON: JSON.stringify({ "a.example": first, "b.example": first }) }, 503],
    [makeRequest("/"), { ROUTES_JSON: `{"a.example":"${first}","a.example":"${second}"}` }, 503],
    [makeRequest("/", { key: null }), env, 401],
    [makeRequest("/", { key: "c".repeat(64) }), env, 401],
    [makeRequest("/", { key: "x" }), env, 401],
    [makeRequest("/", { extra: [["x-auth-key", first]] }), env, 401],
    [makeRequest("/", { target: null }), env, 403],
    [makeRequest("/", { target: "api.example.org" }), env, 403],
    [makeRequest("/", { extra: [["x-target-domain", provider]] }), env, 403],
    [makeRequest("/", { origin: "https://api.example.com" }), env, 403],
    [makeRequest("/", { origin: "http://relay-a.example.net" }), env, 400],
    [makeRequest("//other.example/x"), env, 400],
    [makeRequest("/", { method: "PROPFIND" }), env, 405],
    [makeRequest("/", { extra: [["upgrade", "websocket"]] }), env, 400],
  ];
  for (const [request, bindings, status] of cases) {
    const result = await relay(request, bindings, send);
    assert.equal(result.status, status, request.url);
    assert.equal(result.headers.get("cache-control"), "no-store");
  }
  assert.equal(called, 0);
  assert.deepEqual(selectRoute(parseRoutes(env.ROUTES_JSON), second, "api.example.org",
    "relay-b.example.net"), { host: "api.example.org" });
});

test("fixed provider receives exact bytes, escaped path, query, and provider authentication", async () => {
  const path = "/escaped%2fpath?tag=a&tag=b&plus=a+b&escaped=%2F";
  const requestBody = gzipSync(Buffer.from([0, 255, 1, 254]));
  const responseBody = gzipSync("response");
  const request = makeRequest(path, {
    method: "POST", body: requestBody, extra: [
      ["Authorization", "Bearer dummy-provider"], ["x-api-key", "dummy-key"],
      ["Content-Type", "application/octet-stream"], ["Content-Encoding", "gzip"],
      ["Content-Length", String(requestBody.length)], ["Host", "untrusted.example"],
      ["Connection", "x-secret"], ["Connection", "x-ignored"], ["x-secret", "private"],
      ["x-ignored", "private"], ["X-Forwarded-Host", "untrusted.example"],
      ["CF-Connecting-IP", "127.0.0.1"],
    ],
  });
  const response = await relay(request, env, async (url, options) => {
    assert.equal(url, "https://api.example.com" + path);
    assert.equal(options.redirect, "manual");
    assert.equal(options.cache, "no-store");
    assert.equal(options.signal, request.signal);
    assert.equal(options.body, request.body);
    assert.equal(options.headers.get("authorization"), "Bearer dummy-provider");
    assert.equal(options.headers.get("x-api-key"), "dummy-key");
    assert.equal(options.headers.get("content-encoding"), "gzip");
    for (const name of ["x-auth-key", "x-target-domain", "host", "x-secret", "x-ignored",
      "content-length", "x-forwarded-host", "cf-connecting-ip"]) {
      assert.equal(options.headers.get(name), null);
    }
    assert.deepEqual(Buffer.from(await new Response(options.body).arrayBuffer()), requestBody);
    return new Response(responseBody, { status: 201, headers: [
      ["Content-Encoding", "gzip"], ["Content-Length", "123"],
      ["Set-Cookie", "a=1"], ["Set-Cookie", "b=2"], ["X-Auth-Key", first],
      ["Connection", "x-ignored"], ["X-Ignored", "private"],
    ] });
  });
  assert.equal(response.status, 201);
  assert.equal(response.headers.get("x-auth-key"), null);
  assert.equal(response.headers.get("x-ignored"), null);
  assert.equal(response.headers.get("content-length"), null);
  assert.equal(response.headers.get("content-encoding"), "gzip");
  assert.deepEqual(response.headers.getSetCookie(), ["a=1", "b=2"]);
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), responseBody);
});

test("statuses and redirect locations survive, unsupported bodies are absent", async () => {
  for (const status of [302, 401, 429, 500, 204, 205, 304]) {
    let calls = 0;
    const headers = { "Location": "https://outside.example/", "Retry-After": "5" };
    const response = await relay(makeRequest("/"), env, async (_, { redirect }) => {
      calls++;
      assert.equal(redirect, "manual");
      return new Response([204, 205, 304].includes(status) ? null : "provider", { status, headers });
    });
    assert.equal(response.status, status);
    assert.equal(calls, 1);
    if (status === 302) assert.equal(response.headers.get("location"), headers.Location);
    if (status === 429) assert.equal(response.headers.get("retry-after"), headers["Retry-After"]);
    if ([204, 205, 304].includes(status)) assert.equal(response.body, null);
  }
  let cancelled = false;
  const upstream = new ReadableStream({ cancel() { cancelled = true; } });
  const head = await relay(makeRequest("/", { method: "HEAD" }), env, async (_, options) => {
    assert.equal(options.body, undefined);
    return new Response(upstream);
  });
  assert.equal(head.body, null);
  assert.equal(cancelled, true);
});

test("stream begins before completion, abort signal and transport error are handled", async () => {
  const encoder = new TextEncoder();
  let controller;
  const body = new ReadableStream({ start(value) { controller = value; } });
  const abort = new AbortController();
  const request = makeRequest("/", { signal: abort.signal });
  const response = await relay(request, env, async (_, options) => {
    assert.equal(options.signal.aborted, false);
    abort.abort();
    assert.equal(options.signal.aborted, true);
    return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
  });
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  controller.enqueue(encoder.encode("data: one\n\n"));
  const reader = response.body.getReader();
  assert.equal(new TextDecoder().decode((await reader.read()).value), "data: one\n\n");
  controller.close();
  assert.equal((await reader.read()).done, true);

  const failure = await relay(makeRequest("/"), env, async () => {
    throw new Error("private token and URL");
  });
  assert.equal(failure.status, 502);
  assert.doesNotMatch(await failure.text(), /private|token|URL/i);
});
