import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import socket
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.mock_dir = patch.object(config, "CONFIG_DIR", self.directory)
        self.mock_dir.start()
        self.addCleanup(self.mock_dir.stop)
        self.route = config.RouteConfig(8084, "api.example.com", "relay.example.net", "a" * 64)

    def test_input(self):
        for value in ("0", "08084", "+8084", "8084 ", "65536", "１０２４", "1023"):
            with self.subTest(port=value), self.assertRaises(ValueError):
                config.validate_port(value)
        for value in ("127.0.0.1", "0x7f.0x1", "[::1]", "1.127", "localhost", "api.localhost",
                      "api.internal", "a.home.arpa", "a..com", "a.com.", "-a.example", "a-.example",
                      "a.example:443", "https://a.example", "u@a.example", "*.example", "a.ß",
                      "x" * 64 + ".com", "a.com\n", "a.example/path"):
            with self.subTest(host=value), self.assertRaises(ValueError):
                config.validate_host(value)
        self.assertEqual(config.validate_route("1024", "API.example.com", "Relay.EXAMPLE.NET"),
                         (1024, "api.example.com", "relay.example.net"))
        self.assertEqual(config.validate_port("65535"), 65535)
        with self.assertRaises(ValueError):
            config.validate_route("8084", "a.example", "A.EXAMPLE")

    def test_atomic_nonreplacement_and_listing(self):
        config.write_config(self.route)
        path = config.config_path(8084)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            config.write_config(config.RouteConfig(8084, "other.example", "relay.example.net", "b" * 64))
        self.assertEqual(config.read_config(path, 8084, managed=True), self.route)
        self.assertEqual(list(self.directory.iterdir()), [path])
        config.write_config(config.RouteConfig(10240, "b.example", "relay.example.net", "b" * 64))
        self.assertEqual([route.port for route in config.managed_routes()], [8084, 10240])
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            config.read_config(path, 8084, managed=True)

    def test_invalid_config_and_symlink(self):
        path = config.config_path(8084)
        data = asdict(self.route)
        for changes in ({"port": 8087}, {"port": True}, {"auth_token": "a" * 63},
                        {"connect_timeout_s": False}, {"read_idle_timeout_s": 0},
                        {"worker": "api.example.com"}, {"unexpected": "field"}):
            path.write_text(json.dumps(data | changes))
            with self.assertRaises(ValueError):
                config.read_config(path, 8084)
        path.write_text(json.dumps(data)[:-1] + ', "port": 8084}')
        with self.assertRaises(ValueError):
            config.read_config(path, 8084)
        path.unlink()
        path.symlink_to("/dev/null")
        with self.assertRaises(OSError):
            config.read_config(path, 8084)

    def test_occupied_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            with self.assertRaises(OSError):
                config.probe_bind(sock.getsockname()[1])


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_shape_and_deadline(self):
        failure = asyncio.Event()
        delivered = asyncio.Event()

        async def responder(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                if failure.is_set():
                    writer.write(b"HTTP/1.1 200 OK\r\n")
                    await writer.drain()
                    await reader.read()
                else:
                    port = writer.get_extra_info("sockname")[1]
                    body = json.dumps({"ready": True, "port": port}).encode()
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n"
                                 .encode("ascii") + body)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                delivered.set()

        async with await asyncio.start_server(responder, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            self.assertTrue(await config.wait_ready(port, 1))
            await asyncio.wait_for(delivered.wait(), 1)
            delivered.clear()
            failure.set()
            start = time.monotonic()
            self.assertFalse(await config.wait_ready(port, 0.15))
            self.assertLess(time.monotonic() - start, 0.5)
            await asyncio.wait_for(delivered.wait(), 1)
