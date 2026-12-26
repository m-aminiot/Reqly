from pathlib import Path
import subprocess
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "bin" / "proxy"


class CliTests(unittest.TestCase):
    def test_help_and_rejected_arguments_from_unrelated_directory(self):
        invalid = [
            [], ["--port", "8084", "--domain", "api.example.com"],
            ["--list", "--status", "8084"], ["--help", "extra"], ["--status"],
            ["--logs", "--help"], ["--status", "08084"], ["--remove", "../../etc"],
            ["--restart", "65536"], ["--vague", "foo"],
            ["--port", "8084", "--port", "8087", "--domain", "api.example.com",
             "--worker", "relay.example.net"],
        ]
        for port, domain, worker in [
            ("0", "api.example.com", "relay.example.net"),
            ("8084", "http://api.example.com", "relay.example.net"),
            ("8084", "api.example.com", "api.example.COM"),
            ("8084", "api.example.com", "127.0.0.1"),
        ]:
            invalid.append(["--worker", worker, "--domain", domain, "--port", port])
        with tempfile.TemporaryDirectory() as cwd:
            help_result = subprocess.run([CLI, "--help"], capture_output=True, text=True, cwd=cwd)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("--worker", help_result.stdout)
            for args in invalid:
                with self.subTest(args=args):
                    result = subprocess.run([CLI, *args], capture_output=True, text=True, cwd=cwd)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("Usage:", result.stderr)
            result = subprocess.run(
                [CLI, "--worker", "RELAY.EXAMPLE.NET", "--domain", "api.example.com", "--port", "8084"],
                capture_output=True, text=True, cwd=cwd, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
