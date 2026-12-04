"""Exercise scripts/bootstrap.sh for real in a fresh Debian arm64 container (the Pi's OS family).

Usage (repo root; needs Docker with arm64 emulation; takes a few minutes)::

    python tools/bootstrap_test.py

The script runs as a normal user with sudo, exactly as on the Pi. Only the
commands that need real hardware or a running system are replaced with logging
stubs: apt-get, systemctl, timedatectl, tailscale, usermod, docker, and curl.
Everything else is real: it writes /etc/docker/daemon.json, the apt sources
and auto-upgrade config, creates .env with fresh tokens and the Pi settings,
builds .venv with the host tooling, and verifies the voice models' checksums
(mounted read-only from data/voice-models, so nothing is downloaded).

Two runs: the first must stop and name the settings still missing (Discord
token etc.); the second, with placeholders filled in, must finish.
The repo copy lives in a temp folder; your .env and data are never touched.
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 - fixed commands, no shell on the host
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "debian:trixie"

STUB = """#!/bin/sh
# Logging stub for bootstrap tests: records the call and succeeds.
echo "$(basename "$0") $*" >> /tmp/stub-calls.log
# "Installing" docker-ce puts the docker stub on the PATH, like the real package would.
case "$(basename "$0") $*" in *"install"*"docker-ce"*) cp /stubs/.docker /stubs/docker;; esac
case "$(basename "$0") $*" in *"install -y tailscale"*) cp /stubs/.docker /stubs/tailscale;; esac
# curl -o FILE: create FILE, as a real download would.
if [ "$(basename "$0")" = curl ]; then
  prev=""; for a in "$@"; do [ "$prev" = "-o" ] && echo "stub download" > "$a"; prev="$a"; done
fi
case "$(basename "$0") $1 $2" in
  "docker compose version") echo "Docker Compose version v2 (stub)";;
  "docker --version"*) echo "Docker version 29 (stub)";;
  "tailscale status"*) exit 0;;
  "timedatectl show"*) echo "Etc/UTC";;
esac
exit 0
"""

INNER = r"""
set -e
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sudo python3 python3-venv ca-certificates >/dev/null
groupadd -f docker; groupadd -f audio
useradd -m -s /bin/bash -G docker,audio pi
echo 'pi ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/pi
echo 'Defaults secure_path="/stubs:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"' > /etc/sudoers.d/path
mkdir -p /stubs /etc/docker /etc/apt/apt.conf.d
touch /tmp/stub-calls.log && chmod 666 /tmp/stub-calls.log
for c in apt-get systemctl timedatectl usermod curl; do cp /stub.sh /stubs/$c; chmod +x /stubs/$c; done
cp /stub.sh /stubs/.docker; chmod +x /stubs/.docker    # becomes /stubs/docker when docker-ce is "installed"
cp -r /src /home/pi/alfred
mkdir -p /home/pi/alfred/data && ln -s /models /home/pi/alfred/data/voice-models
chown -R pi:pi /home/pi/alfred
cd /home/pi/alfred
echo "--- run 1 (fresh .env: must stop and name missing settings)"
set +e
sudo -u pi env PATH=/stubs:/usr/bin:/bin ./scripts/bootstrap.sh > /tmp/run1.log 2>&1; echo "exit=$?"
set -e
grep -E "WARNING|ERROR" /tmp/run1.log || true
[ -f .env ] || { echo "--- run 1 log tail"; tail -20 /tmp/run1.log; }
echo "--- .env after run 1 (values hidden)"
sed -E 's/=(.{4}).+/=\1…/' .env | grep -E '^(PROFILE|AUDIO_OUTPUT|COMPOSE_FILE|DOCKER_GID|AUDIO_GID|STATUS_PAGE_TOKEN|VOICE_API_TOKEN)='
stat -c 'mode %a owner %U' .env
echo "--- run 2 (settings filled in)"
grep -q "OWNER_DISCORD_ID" /tmp/run1.log && echo "placeholder OWNER_DISCORD_ID (all zeros) reported as missing"
sed -i -e 's/^DISCORD_BOT_TOKEN=.*/DISCORD_BOT_TOKEN=test-bot-token/' -e 's/^OWNER_DISCORD_ID=.*/OWNER_DISCORD_ID=123456789/' \
       -e 's/^ANTHROPIC_API_KEY=.*/ANTHROPIC_API_KEY=test-key/' .env
set +e
sudo -u pi env PATH=/stubs:/usr/bin:/bin ./scripts/bootstrap.sh > /tmp/run2.log 2>&1; rc=$?; echo "exit=$rc"
grep -E "^==>|WARNING|ERROR|All voice models|Daily backup|Status page|Alfred is up" /tmp/run2.log || true
[ "$rc" = 0 ] || { echo "--- run 2 log tail"; tail -25 /tmp/run2.log; }
echo "--- files written under /etc"
for f in /etc/docker/daemon.json /etc/apt/apt.conf.d/20auto-upgrades /etc/apt/sources.list.d/docker.list; do
  echo "[$f]"; cat "$f" 2>/dev/null || echo "(missing)"; done
echo "--- system commands the script asked for"
sort /tmp/stub-calls.log | uniq -c | sort -rn | head -25
echo "--- run 3 (re-run is idempotent)"
cp .env /tmp/env.before
sudo -u pi env PATH=/stubs:/usr/bin:/bin ./scripts/bootstrap.sh > /tmp/run3.log 2>&1; echo "exit=$?"
grep -cE "^\[|install -y" /tmp/run3.log | sed 's/^/install lines on re-run: /' || true
cmp -s .env /tmp/env.before && echo ".env unchanged by re-run" || echo ".env CHANGED by re-run"
"""


def main() -> int:
    """Copy the repo (tracked + new files, never .env or data) and run the scenario in the container."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src"
        files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,  # nosec B603 B607
                               capture_output=True, text=True, check=True).stdout.splitlines()
        for rel in files:
            if (ROOT / rel).is_file():
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, src / rel)
        assert not (src / ".env").exists(), "never copy the real .env"
        (Path(tmp) / "stub.sh").write_text(STUB, encoding="utf-8", newline="\n")
        (Path(tmp) / "inner.sh").write_text(INNER, encoding="utf-8", newline="\n")
        cmd = ["docker", "run", "--rm", "--platform", "linux/arm64",
               "-v", f"{src}:/src:ro", "-v", f"{Path(tmp) / 'stub.sh'}:/stub.sh:ro",
               "-v", f"{Path(tmp) / 'inner.sh'}:/inner.sh:ro",
               "-v", f"{ROOT / 'data' / 'voice-models'}:/models:ro", IMAGE, "bash", "/inner.sh"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)  # nosec B603
        print(proc.stdout)
        if proc.returncode != 0:
            print(proc.stderr[-2000:])
        return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
