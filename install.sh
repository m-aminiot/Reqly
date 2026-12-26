#!/bin/bash
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
unset PYTHONPATH PYTHONHOME
export PIP_CONFIG_FILE=/dev/null
export PIP_REQUIRE_VIRTUALENV=1

die() { printf 'Proxy V1: %s\n' "$*" >&2; exit 1; }
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
base=/opt/proxy
project=$base/project
marker=$base/.proxy-v1
pending=$base/.proxy-v1-pending
config=/etc/proxy
unit=/etc/systemd/system/proxy@.service
cli=/usr/local/bin/proxy
destination=$project/bin/proxy
manifest=(
  install.sh bin/proxy
  app/config.py app/listener.py requirements.txt requirements.lock
  systemd/proxy@.service worker/package.json worker/wrangler.toml worker/src/index.js
  tests/test_config.py tests/test_listener.py tests/worker.test.js tests/test_cli.py
  tests/integration-linux.sh tests/worker-runtime.test.js
)

[[ $EUID == 0 ]] || die 'Run sudo bash ./install.sh.'
[[ $(uname -s) == Linux && -r /etc/os-release ]] || die 'Ubuntu 24.04 or Debian 12 is required.'
# os-release is the local operating system metadata.
. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
  ubuntu:24.04|debian:12) ;;
  *) die 'Ubuntu 24.04 or Debian 12 is required.' ;;
esac
[[ $(cat /proc/1/comm) == systemd && -d /run/systemd/system ]] ||
  die 'A running systemd system as PID 1 is required.'
command -v apt-get >/dev/null || die 'apt-get is required.'
version=$(systemctl --version)
[[ $version =~ ^systemd\ ([0-9]+) && ${BASH_REMATCH[1]} -ge 252 ]] ||
  die 'systemd 252 or newer is required.'
systemctl show --property=Version --value >/dev/null || die 'Cannot contact systemd.'

for file in "${manifest[@]}"; do
  [[ -f $src/$file && ! -L $src/$file ]] || die "Missing or symlinked distribution file: $file"
  parent=$(dirname -- "$file")
  while [[ $parent != . ]]; do
    [[ ! -L $src/$parent ]] || die "Symlinked source directory: $parent"
    parent=$(dirname -- "$parent")
  done
done

probe_venv() (
  scratch=$(mktemp -d)
  trap 'rm -rf -- "$scratch"' EXIT
  python3 -I -m venv "$scratch/venv" && "$scratch/venv/bin/python" -I -m pip --version
) >/dev/null 2>&1

lock_acquired=0
if command -v flock >/dev/null; then
  exec 9>/run/proxy-admin.lock
  flock -x 9 || die 'Cannot lock administration.'
  lock_acquired=1
fi

apt_packages=()
if ! command -v python3 >/dev/null ||
   ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  apt_packages+=(python3 python3-venv)
elif ! probe_venv; then
  apt_packages+=(python3-venv)
fi
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || apt_packages+=(ca-certificates)
command -v flock >/dev/null || apt_packages+=(util-linux)
if (( ${#apt_packages[@]} )); then
  apt-get update && apt-get install -y -- "${apt_packages[@]}" ||
    die 'Installing OS prerequisites failed.'
fi
command -v flock >/dev/null || die 'flock unavailable after prerequisite installation.'
if (( ! lock_acquired )); then
  exec 9>/run/proxy-admin.lock
  flock -x 9 || die 'Cannot lock administration.'
fi
probe_venv || die 'python3 could not create a virtual environment containing pip.'
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || die 'CA certificates are unavailable.'
abi=$(python3 -I -c 'import os, sys, sysconfig; assert sys.version_info >= (3, 11); print(os.path.realpath(sys.executable), sys.implementation.cache_tag, sysconfig.get_config_var("SOABI"))') ||
  die 'Python 3.11 or newer is required.'
fingerprint=$(
  cd -- "$src"
  { printf '%s\n' "$abi"; sha256sum -- "${manifest[@]}"; } | sha256sum
)
fingerprint=${fingerprint%% *}

exists() { [[ -e $1 || -L $1 ]]; }
managed_marker() { [[ -f $1 && ! -L $1 && $(stat -c %u -- "$1") == 0 ]]; }
for path in "$base" "$project" "$base/venvs" "$base/bootstrap" "$base/wheels" "$config"; do
  [[ ! -L $path ]] || die "Unexpected symlink: $path"
  if exists "$path"; then
    [[ -d $path && $(stat -c %u -- "$path") == 0 ]] || die "Unexpected directory: $path"
  fi
done
if exists "$cli"; then
  [[ -L $cli && $(readlink -- "$cli") == "$destination" ]] ||
    die "An unrelated executable already exists at $cli."
fi
if exists "$unit"; then
  [[ -f $unit && ! -L $unit && $(stat -c %u -- "$unit") == 0 ]] ||
    die "An unrelated unit already exists at $unit."
  IFS= read -r unit_header < "$unit" || die "Cannot read unit at $unit."
  [[ $unit_header == '# Managed by Proxy V1' ]] || die "An unrelated unit already exists at $unit."
fi
for path in "$marker" "$pending"; do
  if exists "$path"; then
    managed_marker "$path" || die "Invalid installation marker: $path"
    [[ $(cat -- "$path") == "$fingerprint" ]] ||
      die 'Project files or Python ABI changed. An explicit upgrade is required. V1 does not perform upgrades.'
  fi
done

print_usage() {
  printf '%s\n' 'Create: sudo proxy --port PORT --domain API_HOST --worker WORKER_HOST'
  printf 'Worker source: %s\n' "$project/worker/src/index.js"
}

if managed_marker "$marker"; then
  for file in "${manifest[@]}"; do
    cmp -s -- "$src/$file" "$project/$file" ||
      die 'Installed project differs. An explicit upgrade or repair is required.'
  done
  [[ -L $cli ]] && cmp -s -- "$project/systemd/proxy@.service" "$unit" ||
    die 'Installed CLI or unit wiring needs explicit repair.'
  print_usage
  exit 0
fi

if ! managed_marker "$pending"; then
  if exists "$base" && [[ -n $(find "$base" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    die "Nonempty unmanaged directory: $base"
  fi
  if exists "$config" && [[ -n $(find "$config" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    die "Nonempty unmanaged directory: $config"
  fi
  if exists "$cli" || exists "$unit"; then
    die 'CLI or unit already exists without a Proxy V1 installation marker.'
  fi
  install -d -o root -m 0755 -- "$base"
  printf '%s\n' "$fingerprint" > "$pending"
fi

install -d -o root -m 0700 -- "$config"
install -d -o root -m 0755 -- "$project" "$base/venvs"
[[ -d /usr/local/bin ]] || install -d -o root -m 0755 -- /usr/local/bin
for file in "${manifest[@]}"; do
  mode=0644
  case "$file" in install.sh|bin/proxy|tests/integration-linux.sh) mode=0755 ;; esac
  if [[ $src != "$project" ]]; then
    install -d -o root -m 0755 -- "$project/$(dirname -- "$file")"
    install -o root -m "$mode" -- "$src/$file" "$project/$file"
  fi
done

staging=$(mktemp -d "$base/.wheels.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT
python3 -I -m venv --clear "$base/bootstrap" || die 'Bootstrap venv creation failed.'
py=$base/bootstrap/bin/python
lock=$project/requirements.lock
"$py" -I -m pip download --only-binary=:all: -r "$lock" -d "$staging" ||
  die 'Wheel download failed. Retry the identical installer after resolving the package index problem.'
"$py" -I -m pip install --no-index --find-links="$staging" -r "$lock" ||
  die 'Bootstrap dependency installation failed.'
"$py" -I -m pip check && "$py" -I -c 'import aiohttp, multidict, yarl' ||
  die 'Bootstrap dependency verification failed.'
rm -rf -- "$base/wheels"
chmod 0755 -- "$staging"
mv -- "$staging" "$base/wheels"

install -o root -m 0644 -- "$project/systemd/proxy@.service" "$unit"
[[ -L $cli ]] || ln -s -- "$destination" "$cli"
systemctl daemon-reload || die 'systemd daemon-reload failed.'
mv -- "$pending" "$marker"
print_usage
