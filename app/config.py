"""Validation and root-side route management. This module uses only the stdlib."""

import argparse
import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, fields
import http.client
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import tempfile

HEALTH_PATH = "/__proxy/health"
CONFIG_DIR = Path("/etc/proxy")
PORT_PATTERN = re.compile(r"[1-9][0-9]{3,4}", re.ASCII)
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
ADDRESS_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)", re.ASCII)
TOKEN_PATTERN = re.compile(r"[a-f0-9]{64}", re.ASCII)
PRIVATE_SUFFIXES = {"localhost", "local", "internal", "localdomain", "lan", "home"}
MAX_CONFIG_SIZE = 8192


def validate_port(value: str) -> int:
    if not PORT_PATTERN.fullmatch(value) or not 1024 <= int(value) <= 65535:
        raise ValueError("Port must be canonical decimal in 1024–65535.")
    return int(value)


def validate_host(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 253:
        raise ValueError("Hosts must be bare public DNS names.")
    host = value.lower()
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(LABEL.fullmatch(label) for label in labels)
        or labels[-1] in PRIVATE_SUFFIXES
        or ADDRESS_LABEL.fullmatch(labels[-1])
        or host.endswith(".home.arpa")
    ):
        raise ValueError("Hosts must be bare public DNS names.")
    return host


def validate_route(port: str, domain: str, worker: str) -> tuple[int, str, str]:
    result = validate_port(port), validate_host(domain), validate_host(worker)
    if result[1] == result[2]:
        raise ValueError("Worker and provider must be different hosts.")
    return result


@dataclass(frozen=True, repr=False)
class RouteConfig:
    port: int
    domain: str
    worker: str
    auth_token: str
    connect_timeout_s: int = 10
    read_idle_timeout_s: int = 120


def unique_object(items: list[tuple]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate configuration fields.")
    return result


def parse_config(data: Mapping, expected_port: int) -> RouteConfig:
    if not isinstance(data, dict) or data.keys() != {field.name for field in fields(RouteConfig)}:
        raise ValueError("Invalid configuration schema.")
    if type(data["port"]) is not int or data["port"] != expected_port:
        raise ValueError("Configuration port mismatch.")
    port, domain, worker = validate_route(str(data["port"]), data["domain"], data["worker"])
    token = data["auth_token"]
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Invalid configuration token.")
    timeouts = data["connect_timeout_s"], data["read_idle_timeout_s"]
    if not all(type(value) is int and 0 < value <= 86400 for value in timeouts):
        raise ValueError("Invalid configuration timeouts.")
    return RouteConfig(port, domain, worker, token, *timeouts)


def read_config(path: Path, port: int, *, managed: bool = False) -> RouteConfig:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            managed and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600)
        ):
            raise ValueError("Configuration file is not a managed regular file.")
        data = file.read(MAX_CONFIG_SIZE + 1)
    if len(data) > MAX_CONFIG_SIZE:
        raise ValueError("Configuration file is too large.")
    return parse_config(json.loads(data, object_pairs_hook=unique_object), port)


def config_path(port: int) -> Path:
    return CONFIG_DIR / f"{port}.json"


def write_config(route: RouteConfig) -> None:
    data = {field.name: getattr(route, field.name) for field in fields(RouteConfig)}
    destination = config_path(route.port)
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG_DIR, prefix=".route-",
                                     encoding="utf-8", delete=False) as file:
        temp = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            json.dump(data, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            os.link(temp, destination)
        finally:
            temp.unlink()
    directory_fd = os.open(CONFIG_DIR, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def managed_routes() -> list[RouteConfig]:
    routes = []
    for path in CONFIG_DIR.iterdir():
        if path.suffix == ".json" and PORT_PATTERN.fullmatch(path.stem):
            try:
                port = validate_port(path.stem)
                routes.append(read_config(path, port, managed=True))
            except (OSError, ValueError):
                raise ValueError(f"Invalid managed configuration for port {path.stem}.") from None
    return sorted(routes, key=lambda route: route.port)


def probe_bind(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))


async def ready_response(port: int) -> bool:
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=4096)
    try:
        writer.write(f"GET {HEALTH_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                     "Connection: close\r\n\r\n".encode("ascii"))
        await writer.drain()
        raw_headers = await reader.readuntil(b"\r\n\r\n")
        status_line, header_lines = raw_headers.split(b"\r\n", 1)
        if status_line.split(b" ")[1:2] != [b"200"]:
            return False
        headers = http.client.parse_headers(io.BytesIO(header_lines))
        lengths = headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,3}", lengths[0]):
            return False
        size = int(lengths[0])
        if not 0 < size <= 256 or "Transfer-Encoding" in headers:
            return False
        body = json.loads(await reader.readexactly(size))
        return (isinstance(body, dict) and body.keys() == {"ready", "port"}
                and body["ready"] is True and type(body["port"]) is int and body["port"] == port)
    finally:
        writer.close()


async def wait_ready(port: int, seconds: float) -> bool:
    try:
        async with asyncio.timeout(seconds):
            while True:
                try:
                    async with asyncio.timeout(0.5):
                        if await ready_response(port):
                            return True
                except (OSError, ValueError, http.client.HTTPException,
                        asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    pass
                await asyncio.sleep(0.1)
    except TimeoutError:
        return False


def probe_ready(port: int, seconds: float = 10) -> bool:
    return asyncio.run(wait_ready(port, seconds))


def admin(args: argparse.Namespace) -> None:
    command = args.command
    if command == "list":
        for route in managed_routes():
            print(route.port, route.domain, route.worker, sep="\t")
        return
    port = validate_port(args.port)
    if command in {"validate-route", "check-new", "write"}:
        port, domain, worker = validate_route(args.port, args.domain, args.worker)
        if command == "validate-route":
            print(port, domain, worker, sep="\t")
        elif command == "check-new":
            if any(route.domain == domain for route in managed_routes()):
                raise ValueError("A port already serves this provider.")
            try:
                probe_bind(port)
            except OSError:
                raise ValueError("Cannot bind the requested loopback port.") from None
        else:
            old_umask = os.umask(0o077)
            try:
                write_config(RouteConfig(port, domain, worker, secrets.token_hex(32)))
            finally:
                os.umask(old_umask)
    elif command == "probe":
        if not probe_ready(port):
            raise ValueError("The listener did not become ready within 10 seconds.")
    else:
        route = read_config(config_path(port), port, managed=True)
        if command == "remove":
            config_path(port).unlink()
        elif command == "show":
            if not sys.stdout.isatty():
                raise ValueError("A terminal is required to display the new token.")
            print(f"Port: {port}\nProvider: {route.domain}\nWorker: {route.worker}\n"
                  f"Base URL: http://127.0.0.1:{port}\nService: proxy@{port}.service\n"
                  f"Route token: {route.auth_token}\nRemote setup is pending. "
                  "Add the route to the Worker's ROUTES_JSON secret.")


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate-route", "check-new", "write", "validate-port", "probe",
                 "require", "remove", "show"):
        command = sub.add_parser(name)
        command.add_argument("port")
        if name in {"validate-route", "check-new", "write"}:
            command.add_argument("domain")
            command.add_argument("worker")
    sub.add_parser("list")
    args = parser.parse_args()
    try:
        if args.command == "validate-port":
            validate_port(args.port)
        else:
            admin(args)
    except (OSError, ValueError) as error:
        if args.command.startswith("validate") or (
            args.command in {"list", "check-new", "probe"} and type(error) is ValueError
        ):
            print(f"Proxy V1: {error}", file=sys.stderr)
        else:
            print(f"Proxy V1: configuration operation failed ({args.command}).", file=sys.stderr)
        return 2 if args.command.startswith("validate") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
