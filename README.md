# Proxy V1

**English** · [فارسی](./README.fa.md)

Route an API client through a Cloudflare Worker by changing its base URL. Each local port points to one provider and one Worker. Your application keeps its existing API key, request paths and payloads.

**Experimental** · Debian 12 / Ubuntu 24.04 · Python 3.11+ · systemd 252+

[Quick start](#quick-start) · [Manage routes](#manage-routes) · [Troubleshooting](#troubleshooting) · [Tests](#scope-and-tests)

## How it works

```mermaid
sequenceDiagram
    participant A as API client
    participant L as Local listener
    participant W as Your Worker
    participant P as API provider
    A->>L: HTTP on 127.0.0.1
    L->>W: HTTPS with route token and target
    W->>W: Check the token and target
    W->>P: HTTPS with provider credentials
    P-->>W: Response or event stream
    W-->>L: Forward response
    L-->>A: Return status, headers and body
```

The local listener uses Python and aiohttp. Each port runs as a separate systemd instance with its own virtual environment and route token. The Worker checks the requested domain against its configured routes and removes both internal headers before forwarding the request.

Use this to compare network paths. An extra hop can increase latency. Measure from the machine that will actually run the client.

> [!IMPORTANT]
> Use a trusted, single-tenant Linux host and a Worker you control. Any process that can reach the local port can use the route. Both the listener and the Worker can read provider credentials and request bodies. Keep all real keys, tokens, route maps and command logs out of Git.

## Quick start

### 1. Deploy the Worker

Create a Cloudflare Worker. Paste [worker/src/index.js](worker/src/index.js) into its module editor, use the compatibility date from [wrangler.toml](worker/wrangler.toml), and deploy. Copy the Worker hostname. You will add the route secret after creating the local port.

If you deployed through the dashboard, skip this command. To deploy from the terminal instead, sign in to Wrangler and run this from the repository root:

```bash
(cd worker && wrangler deploy --config wrangler.toml)
```

The Worker returns 503 until it has a valid route map.

### 2. Install on Linux

On a fresh Debian 12 or Ubuntu 24.04 host with systemd as PID 1, review [install.sh](install.sh) and run it from the repository root:

```bash
sudo bash ./install.sh
```

The installer checks prerequisites, uses apt if needed, and downloads pinned Python packages. It installs the project under `/opt/proxy`, registers a systemd template and links `/usr/local/bin/proxy`. Creating additional ports uses the local wheel cache.

The installer checks the installed files and Python ABI on reruns. It refuses in-place upgrades when the installation fingerprint changes. Keep an existing working installation running until you have a migration plan.

### 3. Create a local route

Replace the example Worker hostname with yours. Pass bare hostnames without a scheme, port or path. Run this in an interactive terminal.

```bash
sudo proxy --port 2020 \
  --domain generativelanguage.googleapis.com \
  --worker my-relay.example.workers.dev
```

Save the 64-character route token printed during creation. The application still uses its own Gemini API key. The route token authenticates the listener to your Worker.

### 4. Register the route

In the Worker's **Settings → Variables and Secrets**, add a **Secret** named `ROUTES_JSON`. Replace the placeholder below with the token from step 3 and deploy the change.

```json
{
  "generativelanguage.googleapis.com": "REPLACE_WITH_THE_64_CHARACTER_ROUTE_TOKEN"
}
```

If you prefer Wrangler, use this command instead of the dashboard and enter the same JSON at the prompt:

```bash
(cd worker && wrangler secret put ROUTES_JSON --config wrangler.toml)
```

Each Worker has its own map. When adding another provider to the same Worker, include all existing entries in the new value. Replacing the secret overwrites the entire map. Keep a private copy outside the repository.

### 5. Verify the route

Check the listener first. This does not contact Cloudflare or the provider.

```bash
curl --noproxy '*' -fsS http://127.0.0.1:2020/__proxy/health
```

You should see `{"ready": true, "port": 2020}`.

Then request the Gemini model list through the entire route. This Bash example reads the provider key silently and passes it to curl through standard input.

```bash
(
  read -rsp 'Gemini API key: ' GEMINI_KEY
  printf '\n'
  printf 'x-goog-api-key: %s\n' "$GEMINI_KEY" |
    curl --noproxy '*' -sS -H @- \
      -w '\nHTTP %{http_code} | TTFB %{time_starttransfer}s | Total %{time_total}s\n' \
      http://127.0.0.1:2020/v1beta/models
)
```

A successful request returns HTTP 200 and a model list. To use the route in an application, replace only the origin in its base URL. Keep any existing API version prefix exactly once.

| Before | After |
| --- | --- |
| `https://generativelanguage.googleapis.com/v1beta` | `http://127.0.0.1:2020/v1beta` |

## Manage routes

| Command | Action |
| --- | --- |
| `sudo proxy --list` | List configured ports, providers, Workers and states |
| `sudo proxy --status 2020` | Inspect the systemd instance |
| `sudo proxy --logs 2020` | Read the service journal |
| `sudo proxy --restart 2020` | Restart the listener with the same token |
| `sudo proxy --remove 2020` | Remove the local instance, config and virtual environment |

**Revocation is separate.** Remove the corresponding entry from the Worker secret as well. If it was the last route, remove the secret or disable the Worker. To rotate a token, revoke the old entry, recreate the local route and register the new token.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Connection refused | Confirm the port and service status. The client must share the listener's network namespace. |
| Health works but Worker returns 503 | Check the secret name, JSON syntax and unique 64-character lowercase hex tokens. |
| Plain-text 401 or 403 from the Worker | Check that the local token and target match the same entry on the correct Worker. |
| Provider JSON error | Inspect the provider's API key, endpoint and permissions. |
| 502 or 504 | Check service logs, DNS, TLS and upstream availability. |
| Response arrives all at once | Use a streaming endpoint and a client that reads incrementally. For curl, try `-N`. |

## Scope and tests

V1 supports ordinary HTTP APIs and streamed responses, including SSE. The relay does not follow redirects automatically. Disable automatic cross-origin redirects in authenticated clients. WebSocket upgrades, CONNECT tunnels and transparent traffic interception are outside the scope of this release.

Run local tests from the repository root with the locked Python dependencies in an isolated environment and a recent Node.js runtime:

```bash
python3 -m unittest discover -s tests -v
node --test tests/worker.test.js
```

The optional [Worker runtime test](tests/worker-runtime.test.js) requires Miniflare. The [Linux integration test](tests/integration-linux.sh) changes host networking, trust settings and services. Run it only in a disposable VM. Mock tests do not verify a live Worker deployment.
