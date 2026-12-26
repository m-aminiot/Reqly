import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { gzipSync, gunzipSync } from "node:zlib";

const require = createRequire(import.meta.url);
const { Miniflare, Response: RuntimeResponse, convertV4MiniflareOptions } = require("miniflare");

test("workerd loads Wrangler compatibility date and relays against a local outbound service", async () => {
  const worker = new URL("../worker/", import.meta.url);
  const config = await readFile(new URL("wrangler.toml", worker), "utf8");
  const compatibilityDate = config.match(/^compatibility_date = "([^"]+)"/m)[1];
  const token = "a".repeat(64);
  const provider = "api.example.com";
  const bytes = gzipSync("binary fixture");
  const seen = [];
  const runtime = new Miniflare(convertV4MiniflareOptions({
    telemetry: { enabled: false },
    cf: false,
    enableDevRegistry: false,
    modules: true,
    scriptPath: fileURLToPath(new URL("src/index.js", worker)),
    compatibilityDate,
    bindings: { ROUTES_JSON: JSON.stringify({ [provider]: token }) },
    outboundService: async request => {
      seen.push({
        url: request.url,
        headers: new Headers(request.headers),
        body: Buffer.from(await request.arrayBuffer()),
      });
      return new RuntimeResponse(bytes, {
        status: 429,
        headers: {
          "Content-Encoding": "gzip", "Content-Type": "application/octet-stream",
          "Retry-After": "4", "X-Target-Domain": "internal",
        },
      });
    },
  }));

  try {
    const base = "https://relay.example.net/v1/a%2Fb?tag=a&tag=b";
    const headers = {
      "X-Target-Domain": provider, "X-Auth-Key": "b".repeat(64),
      "Authorization": "Bearer dummy-provider", "Content-Encoding": "gzip",
      "Accept-Encoding": "gzip",
    };
    const rejected = await runtime.dispatchFetch(base, { headers });
    assert.equal(rejected.status, 401);
    await rejected.text();
    assert.equal(seen.length, 0);

    headers["X-Auth-Key"] = token;
    const accepted = await runtime.dispatchFetch(base, { method: "POST", headers, body: bytes });
    assert.equal(accepted.status, 429);
    assert.equal(accepted.headers.get("retry-after"), "4");
    assert.equal(accepted.headers.get("cache-control"), "no-store");
    assert.equal(accepted.headers.get("x-target-domain"), null);
    const encoding = accepted.headers.get("content-encoding");
    const payload = Buffer.from(await accepted.arrayBuffer());
    if (encoding === "gzip") {
      assert.deepEqual(gunzipSync(payload), gunzipSync(bytes));
    } else {
      assert.equal(encoding, null);
      assert.deepEqual(payload, gunzipSync(bytes));
    }
    assert.equal(seen.length, 1);
    assert.equal(seen[0].url, "https://api.example.com/v1/a%2Fb?tag=a&tag=b");
    assert.equal(seen[0].headers.get("authorization"), "Bearer dummy-provider");
    assert.equal(seen[0].headers.get("x-auth-key"), null);
    assert.equal(seen[0].headers.get("x-target-domain"), null);
    assert.deepEqual(seen[0].body, bytes);
  } finally {
    await runtime.dispose();
  }
});
