import asyncio
from contextlib import asynccontextmanager
import gzip
from pathlib import Path
import sys
import unittest

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from config import RouteConfig
from listener import create_app, worker_url


class ListenerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.incoming = []
        self.produced = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.proxy_disconnected = asyncio.Event()
        self.stream_entered = asyncio.Event()
        self.slow_started = asyncio.Event()
        self.release = asyncio.Event()
        self.route = RouteConfig(8084, "api.example.com", "relay-a.example.net", "a" * 64)
        self.compressed = gzip.compress(b"provider response" * 100)

        upstream = web.Application(handler_args={"auto_decompress": False})
        upstream.router.add_route("*", "/{path:.*}", self.upstream)
        self.upstream_addr = await self.start(upstream)
        self.client = aiohttp.ClientSession(auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                                            timeout=aiohttp.ClientTimeout(total=8))
        self.addAsyncCleanup(self.client.close)
        self.addr = await self.start(create_app(self.route, self.transport))

    async def start(self, app):
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=0.25)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        return f"http://127.0.0.1:{port}"

    @asynccontextmanager
    async def transport(self, method, url, **options):
        self.seen.append((method, url, options["headers"].copy(), options["allow_redirects"]))
        if url.raw_path == "/timeout":
            raise TimeoutError("private query")
        if url.raw_path == "/network":
            raise aiohttp.ClientConnectionError("private authorization")
        try:
            async with self.client.request(
                method, URL(self.upstream_addr + url.raw_path_qs, encoded=True), **options
            ) as response:
                yield response
        except asyncio.CancelledError:
            self.proxy_disconnected.set()
            raise

    async def upstream(self, request):
        path = request.path
        if path in {"/sse", "/disconnect", "/truncated", "/slow"}:
            if path == "/truncated":
                response = web.StreamResponse(headers={"Content-Length": "1000"})
            elif path == "/slow":
                response = web.StreamResponse()
            else:
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b"data: one\n\n")
            if path == "/truncated":
                request.transport.abort()
                return response
            if path == "/disconnect":
                self.stream_entered.set()
                try:
                    await self.release.wait()
                finally:
                    self.disconnected.set()
            if path == "/slow":
                self.slow_started.set()
                await self.release.wait()
                await response.write(b"end")
                return response
            if path == "/sse":
                for event in (b"two", b"three"):
                    await asyncio.sleep(1)
                    await response.write(b"data: " + event + b"\n\n")
                self.produced.set()
            return response
        if path == "/redirect":
            return web.Response(status=302, headers={"Location": "https://other.example/secret"})
        if path == "/ratelimit":
            return web.Response(status=429, headers={"Retry-After": "4"})
        if path in {"/401", "/500", "/204", "/205", "/304"}:
            return web.Response(status=int(path[1:]))
        data = await request.read()
        self.incoming.append((request.raw_path, request.headers.copy(), data))
        headers = CIMultiDict([
            ("Content-Encoding", "gzip"), ("Content-Type", "application/octet-stream"),
            ("Connection", "X-Hidden"), ("X-Hidden", "excluded"), ("X-Auth-Key", "never-return"),
            ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"),
        ])
        return web.Response(headers=headers, body=self.compressed)

    async def raw(self, request):
        port = URL(self.addr).port
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(request)
            await writer.drain()
            return await asyncio.wait_for(reader.read(), 2)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_health_and_distinct_routes(self):
        async with self.client.get(self.addr + "/__proxy/health") as response:
            self.assertEqual(await response.json(), {"ready": True, "port": 8084})
            self.assertEqual(self.seen, [])
        second = RouteConfig(8087, "api.example.org", "relay-b.example.net", "b" * 64)
        address = await self.start(create_app(second, self.transport))
        for url in (self.addr + "/401", address + "/401"):
            async with self.client.get(url) as response:
                self.assertEqual(response.status, 401)
        self.assertEqual([str(entry[1]) for entry in self.seen],
                         ["https://relay-a.example.net/401", "https://relay-b.example.net/401"])
        self.assertEqual(self.seen[1][2]["X-Target-Domain"], "api.example.org")

    async def test_headers_raw_path_and_gzip_both_ways(self):
        body = gzip.compress(bytes(range(256)) * 300)
        path = "/v1/a%2fb?tag=a&tag=b&plus=a+b&escape=%2f"
        headers = CIMultiDict([
            ("Host", "attacker.example"), ("x-AUTH-key", "spoof"), ("X-Auth-KEY", "other"),
            ("x-target-domain", "attacker.example"), ("X-Target-Domain", "other.example"),
            ("Connection", "X-Hide"), ("Connection", "X-Hide-Also"),
            ("X-Hide", "one"), ("X-Hide-Also", "two"), ("Content-Encoding", "gzip"),
            ("Authorization", "Bearer dummy-provider"), ("Content-Type", "application/octet-stream"),
            ("X-API-Key", "dummy-key"), ("X-Forwarded-Host", "attacker.example"),
        ])
        async with self.client.post(URL(self.addr + path, encoded=True), headers=headers, data=body) as reply:
            self.assertEqual(reply.status, 200)
            self.assertEqual(reply.headers.getall("Set-Cookie"), ["a=1", "b=2"])
            self.assertEqual(reply.headers["Content-Encoding"], "gzip")
            self.assertNotIn("X-Hidden", reply.headers)
            self.assertNotIn("X-Auth-Key", reply.headers)
            self.assertEqual(await reply.read(), self.compressed)
        _, url, sent, redirects = self.seen[-1]
        self.assertEqual(str(url), "https://relay-a.example.net" + path)
        self.assertFalse(redirects)
        self.assertEqual(sent.getall("X-Auth-Key"), [self.route.auth_token])
        self.assertEqual(sent.getall("X-Target-Domain"), [self.route.domain])
        for name in ("Host", "X-Hide", "X-Hide-Also", "Content-Length", "X-Forwarded-Host"):
            self.assertNotIn(name, sent)
        actual_path, actual_headers, actual_body = self.incoming[-1]
        self.assertEqual(actual_path, path)
        self.assertEqual(actual_headers["Authorization"], "Bearer dummy-provider")
        self.assertEqual(actual_headers["X-API-Key"], "dummy-key")
        self.assertEqual(actual_body, body)

    async def test_target_method_and_body_rejections(self):
        cases = [
            (b"GET https://attacker.example/__proxy/health", b"", 400),
            (b"GET //attacker.example/path", b"", 400),
            (b"GET /a\\b", b"", 400),
            (b"GET /a", b"Upgrade: websocket\r\n", 400),
            (b"GET /a", b"Content-Length: 4\r\n", 400),
            (b"HEAD /a", b"Content-Length: 4\r\n", 400),
            (b"TRACE /a", b"", 405),
            (b"CONNECT attacker.example:443", b"", 405),
        ]
        for line, headers, status in cases:
            with self.subTest(line=line, headers=headers):
                payload = b"body" if b"Content-Length" in headers else b""
                wire = await self.raw(line + b" HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                                      + headers + b"\r\n" + payload)
                self.assertIn(f" {status} ".encode(), wire.split(b"\r\n", 1)[0])
        self.assertEqual(self.seen, [])
        with self.assertRaises(ValueError):
            worker_url("https://attacker.example/", self.route.worker)

    async def test_statuses_and_empty_bodies(self):
        statuses = {"/redirect": 302, "/ratelimit": 429, "/401": 401, "/500": 500,
                    "/204": 204, "/205": 205, "/304": 304}
        for path, status in statuses.items():
            async with self.client.get(self.addr + path, allow_redirects=False) as response:
                self.assertEqual(response.status, status)
                if status == 302:
                    self.assertEqual(response.headers["Location"], "https://other.example/secret")
                if status == 429:
                    self.assertEqual(response.headers["Retry-After"], "4")
                if status in {204, 205, 304}:
                    self.assertEqual(await response.read(), b"")
        async with self.client.head(self.addr + "/headers") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), b"")
        self.assertEqual(len(self.seen), len(statuses) + 1)

    async def test_sse_delivers_before_completion(self):
        async with self.client.get(self.addr + "/sse") as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")
            self.assertEqual(await response.content.readexactly(11), b"data: one\n\n")
            self.assertFalse(self.produced.is_set())
            self.assertEqual(await response.read(), b"data: two\n\ndata: three\n\n")

    async def test_concurrency_and_disconnect(self):
        slow = await self.client.get(self.addr + "/slow")
        self.addCleanup(slow.close)
        abandoned = await self.client.get(self.addr + "/disconnect")
        self.addCleanup(abandoned.close)
        await asyncio.wait_for(self.slow_started.wait(), 2)
        await asyncio.wait_for(self.stream_entered.wait(), 2)
        abandoned.close()
        await asyncio.wait_for(self.proxy_disconnected.wait(), 2)
        await asyncio.wait_for(self.disconnected.wait(), 2)

        async def regular():
            async with self.client.get(self.addr + "/headers") as response:
                return await response.read()

        results = await asyncio.wait_for(asyncio.gather(*(regular() for _ in range(8))), 3)
        self.assertEqual(results, [self.compressed] * 8)
        self.release.set()
        self.assertEqual(await slow.read(), b"data: one\n\nend")

    async def test_failures_and_safe_logs(self):
        with self.assertLogs("proxy", "INFO") as captured:
            for path, status in (("/timeout", 504), ("/network", 502)):
                async with self.client.get(self.addr + path + "?key=private-query",
                                           headers={"Authorization": "Bearer private-auth"}) as response:
                    self.assertEqual(response.status, status)
            async with self.client.get(self.addr + "/truncated") as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.content.readexactly(11), b"data: one\n\n")
                with self.assertRaises(aiohttp.ClientPayloadError):
                    await response.read()
        output = "\n".join(captured.output)
        for secret in ("private-query", "private-auth", "private authorization", self.route.auth_token):
            self.assertNotIn(secret, output)
        self.assertIn("status=504 stage=upstream", output)
        self.assertIn("status=200 stage=stream", output)

    async def test_production_session_settings(self):
        other = create_app(self.route)
        await self.start(other)
        from listener import TRANSPORT
        session = other[TRANSPORT].__self__
        self.assertFalse(session.auto_decompress)
        self.assertFalse(session.trust_env)
        self.assertFalse(session._retry_connection)
        self.assertIsInstance(session.cookie_jar, aiohttp.DummyCookieJar)
        self.assertEqual(session.connector.limit, 64)
        self.assertEqual(session.timeout.sock_read, self.route.read_idle_timeout_s)
        self.assertIsNone(session.timeout.total)
