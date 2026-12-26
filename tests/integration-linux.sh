#!/bin/bash
# Run only from the console of a disposable Debian 12 or Ubuntu 24.04 systemd VM.
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
state=/var/tmp/proxy-v1-integration.boot-id
base=/opt/proxy
cli=/usr/local/bin/proxy
unit=/etc/systemd/system/proxy@.service
dropin=/etc/systemd/system/proxy@8090.service.d/90-integration-test.conf
ca=/usr/local/share/ca-certificates/proxy-v1-integration.crt
nft_table="proxy_test_$$"

die() { printf 'Integration test: %s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && $(cat /proc/1/comm 2>/dev/null) == systemd ]] ||
  die 'Use a disposable Linux VM with systemd PID 1 and run as root.'
[[ $# == 1 && ( $1 == --disposable-vm || $1 == --after-reboot ) ]] ||
  die 'Usage: integration-linux.sh --disposable-vm | --after-reboot'
systemd-detect-virt --vm --quiet || die 'The test requires a detected virtual machine.'
for tool in curl script openssl nft; do
  command -v "$tool" >/dev/null || die "Missing test prerequisite: $tool"
done
[[ ! -e $ca && ! -e $dropin && ! -L $dropin ]] || die 'Integration fixture files already exist.'
scratch=$(mktemp -d)
firewall=0
certificate=0
hosts=0
dropin_created=0
fixture_pid=
occupier_pid=
capture_pid=
saved_wheel=

cleanup() {
  set +e
  [[ -z $capture_pid ]] || kill "$capture_pid" 2>/dev/null
  [[ -z $occupier_pid ]] || kill "$occupier_pid" 2>/dev/null
  [[ -z $fixture_pid ]] || kill "$fixture_pid" 2>/dev/null
  (( ! firewall )) || nft delete table inet "$nft_table"
  if (( dropin_created )); then
    rm -f -- "$dropin"
    rmdir -- "$(dirname -- "$dropin")" 2>/dev/null
    systemctl daemon-reload
  fi
  if (( hosts )); then cat "$scratch/hosts" > /etc/hosts; fi
  if (( certificate )); then
    rm -f -- "$ca"
    update-ca-certificates >/dev/null
  fi
  if [[ -n $saved_wheel && -f $scratch/wheel && -n $base ]]; then
    mv -- "$scratch/wheel" "$saved_wheel"
  fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

must_fail() {
  if "$@"; then die 'Expected a command to fail.'; fi
}
usage_error() {
  local status=0
  "$cli" "$@" > "$scratch/usage" 2>&1 || status=$?
  [[ $status == 2 ]] || die "Expected usage error, got $status."
}
terminal_create() {
  # Only literal, test-defined fixture values are supplied by callers.
  script -q -e -c "$cli --port $1 --domain $2 --worker $3" /dev/null \
    > "$scratch/create-$1" 2>&1
}
health() {
  "$base/bootstrap/bin/python" -I -B "$base/project/app/config.py" probe "$1"
}
absent() {
  [[ ! -e /etc/proxy/$1.json && ! -e $base/venvs/$1 ]] || die "Orphaned files for port $1."
  if systemctl is-active --quiet "proxy@$1.service" ||
     systemctl is-enabled --quiet "proxy@$1.service"; then
    die "Orphaned active or enabled instance for port $1."
  fi
}
instance_checks() {
  local port=$1 pid cmd
  systemctl show -p ExecStart --value "proxy@$port.service" |
    grep -F "/opt/proxy/venvs/$port/bin/python" >/dev/null
  pid=$(systemctl show -p MainPID --value "proxy@$port.service")
  [[ $pid =~ ^[1-9][0-9]*$ ]]
  cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline")
  [[ $cmd == "/opt/proxy/venvs/$port/bin/python "* ]]
  journalctl -q --no-pager -u "proxy@$port.service" -o cat |
    grep -F "startup port=$port python_prefix=/opt/proxy/venvs/$port" >/dev/null
  [[ $(stat -c '%u:%a' -- "/etc/proxy/$port.json") == 0:600 ]]
  health "$port"
}

start_tls_fixture() {
  cp -- /etc/hosts "$scratch/hosts"
  hosts=1
  printf '\n127.0.0.1 relay-a.example.net relay-b.example.net\n' >> /etc/hosts
  openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=Proxy V1 integration fixture' \
    -keyout "$scratch/ca.key" -out "$scratch/ca.crt" >/dev/null 2>&1
  openssl req -new -newkey rsa:2048 -nodes -subj '/CN=relay-b.example.net' \
    -keyout "$scratch/host.key" -out "$scratch/host.csr" >/dev/null 2>&1
  printf 'subjectAltName=DNS:relay-a.example.net,DNS:relay-b.example.net\n' > "$scratch/extensions"
  openssl x509 -req -days 1 -in "$scratch/host.csr" -CA "$scratch/ca.crt" -CAkey "$scratch/ca.key" \
    -CAcreateserial -extfile "$scratch/extensions" -out "$scratch/host.crt" >/dev/null 2>&1
  certificate=1
  install -m 0644 "$scratch/ca.crt" "$ca"
  update-ca-certificates >/dev/null
  python3 - "$scratch" > "$scratch/fixture-output" 2>&1 <<'PY' &
import http.server
import json
from pathlib import Path
import ssl
import sys
import time

directory = Path(sys.argv[1])

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        host = self.headers.get("Host")
        route_ports = {"relay-a.example.net": 8084, "relay-b.example.net": 8087}
        port = route_ports.get(host)
        if not port:
            self.send_error(421)
            return
        with open(f"/etc/proxy/{port}.json", encoding="utf-8") as file:
            route = json.load(file)
        if (self.headers.get("X-Auth-Key") != route["auth_token"]
                or self.headers.get("X-Target-Domain") != route["domain"]):
            self.send_error(401)
            return
        if self.path != "/events":
            self.send_response(200)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in ("one", "two", "three"):
            self.wfile.write(f"data: {event}\n\n".encode())
            self.wfile.flush()
            if event != "three":
                time.sleep(2)

server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(directory / "host.crt", directory / "host.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
(directory / "tls-ready").touch()
server.serve_forever()
PY
  fixture_pid=$!
  for _ in {1..50}; do
    [[ ! -f $scratch/tls-ready ]] || return 0
    kill -0 "$fixture_pid" 2>/dev/null || break
    sleep 0.1
  done
  die 'TLS mock did not bind to 127.0.0.1:443.'
}

stream_during() {
  rm -f -- "$scratch/sse"
  curl --noproxy '*' --fail --silent --show-error --max-time 15 --no-buffer \
    http://127.0.0.1:8087/events > "$scratch/sse" &
  capture_pid=$!
  for _ in {1..30}; do
    if grep -q 'data: one' "$scratch/sse"; then break; fi
    sleep 0.1
  done
  grep -q 'data: one' "$scratch/sse" && ! grep -q 'data: three' "$scratch/sse"
  "$cli" "$1" 8084
  wait "$capture_pid"
  capture_pid=
  [[ $(grep -c '^data:' "$scratch/sse") == 3 ]]
  health 8087
}

if [[ $1 == --after-reboot ]]; then
  [[ -f $state && $(cat "$state") != "$(cat /proc/sys/kernel/random/boot_id)" ]] ||
    die 'Run the first stage and reboot the test VM.'
  instance_checks 8084
  instance_checks 8087
  start_tls_fixture
  stream_during --restart
  stream_during --remove
  absent 8084
  "$cli" --remove 8087
  absent 8087
  rm -- "$state"
  printf '%s\n' 'PASS: services returned after reboot; restart and removal preserved the other SSE stream.'
  exit 0
fi

[[ ! -e $base && ! -e /etc/proxy && ! -e $cli && ! -L $cli && ! -e $unit && ! -L $unit &&
   ! -e $state ]] || die 'A fresh disposable VM without Proxy V1 is required.'
# Exercise the prerequisite path even if this test image shipped python3-venv.
if python3 -c 'import ensurepip' >/dev/null 2>&1; then
  minor=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
  apt-get remove -y python3-venv "python$minor-venv" > "$scratch/apt-remove"
fi

printf '#!/bin/sh\nexit 99\n' > "$scratch/unrelated"
install -m 0755 "$scratch/unrelated" "$cli"
must_fail bash "$src/install.sh" > "$scratch/collision" 2>&1
cmp -s "$scratch/unrelated" "$cli"
rm -- "$cli"

python3 -m pip list --format=json > "$scratch/pip-before" 2>/dev/null || true
must_fail env -u PIP_FIND_LINKS -u PIP_TARGET -u PIP_PREFIX PIP_NO_INDEX=1 \
  bash "$src/install.sh" > "$scratch/no-index" 2>&1
grep -q 'Wheel download failed' "$scratch/no-index"
[[ ! -e $cli && ! -e $unit ]]
bash "$src/install.sh"
bash "$src/install.sh"
python3 -m pip list --format=json > "$scratch/pip-after" 2>/dev/null || true
cmp -s "$scratch/pip-before" "$scratch/pip-after"
[[ -z $(find /etc/proxy "$base/venvs" -mindepth 1 -maxdepth 1 -print -quit) ]]
(cd / && proxy --list)

usage_error --port 8084 --domain api.example.com
for port in 0 08084 65536; do
  usage_error --port "$port" --domain api.example.com --worker relay-a.example.net
done
usage_error --port 8084 --domain http://api.example.com --worker relay-a.example.net
usage_error --port 8084 --port 8087 --domain api.example.com --worker relay-a.example.net
absent 8084
must_fail "$cli" --port 8084 --domain api.example.com --worker relay-a.example.net </dev/null
absent 8084

terminal_create 8084 api.example.com relay-a.example.net
cp -- /etc/proxy/8084.json "$scratch/original-8084"
nft add table inet "$nft_table"
firewall=1
nft "add chain inet $nft_table output { type filter hook output priority 0; policy accept; }"
nft "add rule inet $nft_table output oifname != lo reject"
terminal_create 8087 api.example.org relay-b.example.net
nft delete table inet "$nft_table"
firewall=0
instance_checks 8084
instance_checks 8087
"$cli" --status 8084
"$cli" --logs 8084 > "$scratch/service-log"
must_fail terminal_create 8084 api.example.com relay-a.example.net
must_fail terminal_create 8088 api.example.com relay-a.example.net
absent 8088
bash "$src/install.sh"
cmp -s "$scratch/original-8084" /etc/proxy/8084.json

python3 - <<'PY'
import json
from pathlib import Path
import subprocess

tokens = set()
for port in (8084, 8087):
    data = json.loads(Path(f"/etc/proxy/{port}.json").read_text())
    token = data["auth_token"]
    logs = subprocess.check_output(["journalctl", "-q", "--no-pager", "-u", f"proxy@{port}.service"])
    pid = subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value",
                                   f"proxy@{port}.service"], text=True).strip()
    assert token.encode() not in logs
    assert token.encode() not in Path(f"/proc/{pid}/cmdline").read_bytes()
    assert token not in tokens
    tokens.add(token)
PY

python3 - "$scratch/occupied" <<'PY' &
from pathlib import Path
import socket
import sys
import time

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 8088))
    sock.listen()
    Path(sys.argv[1]).touch()
    time.sleep(60)
PY
occupier_pid=$!
for _ in {1..50}; do
  [[ ! -f $scratch/occupied ]] || break
  sleep 0.1
done
[[ -f $scratch/occupied ]]
must_fail terminal_create 8088 occupied.example.com relay-a.example.net
kill -0 "$occupier_pid"
absent 8088
kill "$occupier_pid"
wait "$occupier_pid" || true
occupier_pid=

shopt -s nullglob
wheels=("$base"/wheels/aiohttp-*.whl)
[[ ${#wheels[@]} == 1 ]]
saved_wheel=${wheels[0]}
mv -- "$saved_wheel" "$scratch/wheel"
touch -- "$saved_wheel"
must_fail terminal_create 8089 wheel.example.com relay-a.example.net
mv -f -- "$scratch/wheel" "$saved_wheel"
saved_wheel=
absent 8089

install -d -m 0755 -- "$(dirname -- "$dropin")"
dropin_created=1
printf '[Service]\nExecStartPre=/bin/false\n' > "$dropin"
systemctl daemon-reload
must_fail terminal_create 8090 readiness.example.com relay-a.example.net
absent 8090
instance_checks 8084
instance_checks 8087
cat /proc/sys/kernel/random/boot_id > "$state"
printf '%s\n' 'PASS: clean and repeat install, prerequisite recovery, A1–A5 and service isolation.' \
  'Reboot this disposable VM and rerun with --after-reboot to complete A6.'
