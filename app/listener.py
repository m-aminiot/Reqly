"""Loopback HTTP listener for a single, preconfigured HTTPS Worker."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
import secrets
import sys
import time

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from config import HEALTH_PATH, RouteConfig, read_config, validate_port

METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
BODYLESS = {204, 205, 304}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
    "host", "content-length", "x-auth-key", "x-target-domain",
}
FORWARDING_HEADERS = {
    "forwarded", "x-real-ip", "true-client-ip", "x-client-ip",
    "cdn-loop", "x-original-host", "x-original-url", "x-rewrite-url",
}
FORWARDING_PREFIXES = ("x-forwarded-", "cf-")
CHUNK_SIZE = 65536
TRANSPORT = web.AppKey("transport")
ROUTE = web.AppKey("route", RouteConfig)
PROGRESS = web.RequestKey("progress", dict)
LOG = logging.getLogger("proxy")


def connection_fields(headers) -> set[str]:
    return {
        field.strip().lower()
        for value in headers.getall("Connection", ())
        for field in value.split(",")
        if field.strip()
    }


def filter_headers(headers, *, outgoing_request=False) -> CIMultiDict:
    blocked = HOP_HEADERS | connection_fields(headers)
    prefix = FORWARDING_PREFIXES if outgoing_request else ()
    if outgoing_request:
        blocked |= FORWARDING_HEADERS
    result = CIMultiDict()
    for name, value in headers.items():
        lower = name.lower()
        if lower not in blocked and not lower.startswith(prefix):
            result.add(name, value)
    return result


def worker_url(raw_target: str, worker: str) -> URL:
    if (
        not raw_target.startswith("/")
        or raw_target.startswith("//")
        or not raw_target.isascii()
        or any(ord(char) <= 32 or ord(char) == 127 for char in raw_target)
        or "\\" in raw_target
        or "#" in raw_target
    ):
        raise ValueError("Invalid origin-form target.")
    url = URL(f"https://{worker}{raw_target}", encoded=True)
    if (url.scheme, url.raw_host, url.port, url.raw_user, url.raw_password) != (
        "https", worker, 443, None, None
    ):
        raise ValueError("Unexpected Worker authority.")
    return url


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ready": True, "port": request.app[ROUTE].port})


def error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status, headers={"Cache-Control": "no-store"})


def request_problem(request: web.Request) -> web.Response | None:
    if request.method not in METHODS:
        return error(405, "Unsupported method")
    if "Upgrade" in request.headers or "upgrade" in connection_fields(request.headers):
        return error(400, "Protocol upgrades are unsupported")
    if request.method in {"GET", "HEAD"} and (
        request.content_length or "Transfer-Encoding" in request.headers or request.can_read_body
    ):
        return error(400, "GET and HEAD bodies are unsupported")
    try:
        worker_url(request.raw_path, request.app[ROUTE].worker)
    except ValueError:
        return error(400, "Invalid request target")
    return None


async def relay(request: web.Request, progress: dict) -> web.StreamResponse:
    route = request.app[ROUTE]
    url = worker_url(request.raw_path, route.worker)
    headers = filter_headers(request.headers, outgoing_request=True)
    headers["X-Auth-Key"] = route.auth_token
    headers["X-Target-Domain"] = route.domain
    body = request.content.iter_chunked(CHUNK_SIZE) if request.can_read_body else None

    downstream = None
    stage = "upstream"
    try:
        async with request.app[TRANSPORT](request.method, url, headers=headers, data=body,
                                          allow_redirects=False) as upstream:
            if upstream.status < 200:
                progress["stage"] = "upstream-protocol"
                return error(502, "Unsupported upstream response")
            stage = "stream"
            downstream = web.StreamResponse(status=upstream.status,
                                            headers=filter_headers(upstream.headers))
            if upstream.status == 205:
                downstream.content_length = 0
            await downstream.prepare(request)
            progress["status"] = upstream.status
            if request.method != "HEAD" and upstream.status not in BODYLESS:
                async for block in upstream.content.iter_chunked(CHUNK_SIZE):
                    await downstream.write(block)
            await downstream.write_eof()
            return downstream
    except asyncio.CancelledError:
        progress["stage"] = "cancelled"
        raise
    except (TimeoutError, aiohttp.ClientError, OSError) as exc:
        progress["stage"] = stage
        if downstream is not None and downstream.prepared:
            if request.transport is not None:
                request.transport.abort()
            return downstream
        if isinstance(exc, TimeoutError):
            return error(504, "Upstream timeout")
        return error(502, "Upstream transport error")


@web.middleware
async def request_log(request: web.Request, handler):
    start = time.monotonic()
    request_id = secrets.token_hex(8)
    progress = {"status": 0, "stage": "none"}
    try:
        request[PROGRESS] = progress
        problem = request_problem(request)
        response = problem if problem is not None else await handler(request)
        if progress["status"] == 0 and progress["stage"] == "none" and response.status in {400, 405}:
            progress["stage"] = "request"
        progress["status"] = response.status
        return response
    except asyncio.CancelledError:
        progress["stage"] = "cancelled"
        raise
    except web.HTTPException as exc:
        progress.update(status=exc.status, stage="request")
        return error(exc.status, "Request rejected")
    except Exception:
        progress.update(status=500, stage="internal")
        if request.transport is not None:
            request.transport.abort()
        return error(500, "Internal relay error")
    finally:
        LOG.info("request_id=%s port=%s elapsed_ms=%d status=%s stage=%s",
                 request_id, request.app[ROUTE].port, (time.monotonic() - start) * 1000,
                 progress["status"], progress["stage"])


async def relay_handler(request: web.Request) -> web.StreamResponse:
    return await relay(request, request[PROGRESS])


def create_app(route: RouteConfig, transport=None) -> web.Application:
    """Override the outgoing request callable only from test code."""
    protocol_logger = logging.Logger("proxy.protocol", logging.CRITICAL + 1)
    app = web.Application(middlewares=[request_log],
                          handler_args={"auto_decompress": False, "logger": protocol_logger})
    app[ROUTE] = route

    async def upstream_session(application):
        if transport is not None:
            application[TRANSPORT] = transport
            yield
            return
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=route.connect_timeout_s,
                                        connect=route.connect_timeout_s,
                                        sock_read=route.read_idle_timeout_s)
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=64, limit_per_host=64),
            timeout=timeout, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            auto_decompress=False,
            skip_auto_headers={"Accept", "Accept-Encoding", "User-Agent", "Content-Type"},
        ) as session:
            # aiohttp 3.14.5 has no public switch for retrying stale pooled connections.
            session._retry_connection = False
            application[TRANSPORT] = session.request
            yield

    app.cleanup_ctx.append(upstream_session)
    app.router.add_route("GET", HEALTH_PATH, health)
    app.router.add_route("*", "/{path:.*}", relay_handler)
    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        port = validate_port(args.port)
        config = read_config(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "route.json", port)
    except (KeyError, OSError, ValueError):
        print("Proxy V1: unable to load a valid route credential.", file=sys.stderr)
        return 1
    if Path(sys.prefix) != Path(f"/opt/proxy/venvs/{port}"):
        LOG.error("startup port=%d stage=unexpected-venv", port)
        return 1
    LOG.info("startup port=%d python_prefix=%s", port, sys.prefix)
    try:
        web.run_app(create_app(config), host="127.0.0.1", port=port, access_log=None,
                    handler_cancellation=True, shutdown_timeout=5, print=None)
    except Exception:
        LOG.error("startup port=%d stage=listener", port)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
