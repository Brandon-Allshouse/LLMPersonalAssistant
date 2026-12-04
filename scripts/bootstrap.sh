#!/usr/bin/env bash
# Set up and start Alfred on a Raspberry Pi 5 with Raspberry Pi OS (64-bit). PROFILE=pi.
#
# Usage (from the repo root, as your normal user with sudo rights):
#   ./scripts/bootstrap.sh                # set up everything and start
#   DRY_RUN=1 ./scripts/bootstrap.sh      # print the system changes instead of making them
#
# Idempotent: safe to re-run after a failure or an update. It:
#   1. checks it's on 64-bit Linux (arm64 or amd64) with sudo;
#   2. installs Docker Engine + the Compose plugin from Docker's signed apt repo,
#      caps container logs (SD cards wear out), adds you to the docker group;
#   3. sets the timezone from .env (TZ) and turns on unattended security updates;
#   4. installs Tailscale from its signed apt repo (you log in once, below);
#   5. creates .venv with the host tooling;
#   6. creates .env from .env.example if missing (random STATUS_PAGE_TOKEN and
#      VOICE_API_TOKEN) and sets the Pi values: PROFILE=pi, AUDIO_OUTPUT=discord,
#      COMPOSE_FILE (adds compose.pi.yml: the USB-mic listener), DOCKER_GID,
#      AUDIO_GID; makes .env and agents/*/.env owner-only (600) on every run;
#      creates config/owner.yaml from the example if missing;
#   7. downloads and checksums the voice models, generates compose, builds, starts;
#   8. publishes the status page to your tailnet only (tailscale serve), never the internet;
#   9. installs a daily backup timer (scripts/backup.sh) if BACKUP_DIR is set.
# It never prints secret values.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
DRY_RUN="${DRY_RUN:-0}"
BACKUP_DIR="${BACKUP_DIR:-}"
USER="${USER:-$(id -un)}"   # unset in some sudo/cron contexts, and set -u would abort on it

step() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
# Run a command that changes the system (printed instead in DRY_RUN mode).
run() { if [ "$DRY_RUN" = 1 ]; then printf '[dry-run] %s\n' "$*"; else "$@"; fi; }
sudo_run() { if [ "$DRY_RUN" = 1 ]; then printf '[dry-run] sudo %s\n' "$*"; else sudo "$@"; fi; }
# Write stdin to a root-owned file (printed instead in DRY_RUN mode).
sudo_write() { if [ "$DRY_RUN" = 1 ]; then printf '[dry-run] write %s:\n' "$1"; sed 's/^/    /'; else sudo tee "$1" >/dev/null; fi; }

# Read KEY from .env (no expansion, quotes stripped). Never echoed.
env_get() { [ -f .env ] && sed -n "s/^$1=//p" .env | tail -n 1 | sed 's/^["'\'']//; s/["'\'']$//' || true; }
# Set KEY=VALUE in .env, replacing an existing line or appending one. A dry run changes nothing, .env included.
env_set() {
  if [ "$DRY_RUN" = 1 ]; then printf '[dry-run] .env: %s=...\n' "$1"; return; fi
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else printf '%s=%s\n' "$1" "$2" >> .env; fi
}
random_token() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

# ---- 1. Checks ----------------------------------------------------------------
step "Checking the system"
[ "$(uname -s)" = Linux ] || fail "this script is for the Pi (Linux); on Windows use scripts/bootstrap.ps1"
ARCH="$(dpkg --print-architecture 2>/dev/null || uname -m)"
case "$ARCH" in arm64|aarch64|amd64|x86_64) ;; *) fail "64-bit OS required (found $ARCH); flash Raspberry Pi OS (64-bit)";; esac
[ "$(id -u)" -ne 0 ] || fail "run as your normal user (it uses sudo where needed), not as root"
command -v sudo >/dev/null || fail "sudo is required"
# shellcheck source=/dev/null
. /etc/os-release
CODENAME="${VERSION_CODENAME:-bookworm}"
DISTRO="debian"   # Raspberry Pi OS is Debian-based; Docker and Tailscale publish Debian repos
echo "OS: ${PRETTY_NAME:-unknown} ($ARCH, $CODENAME)"

# ---- 2. Docker -----------------------------------------------------------------
step "Docker Engine + Compose plugin"
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "already installed: $(docker --version)"
else
  sudo_run apt-get update
  sudo_run apt-get install -y ca-certificates curl gnupg
  sudo_run install -m 0755 -d /etc/apt/keyrings
  sudo_run curl -fsSL "https://download.docker.com/linux/$DISTRO/gpg" -o /etc/apt/keyrings/docker.asc
  sudo_run chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture 2>/dev/null || echo arm64) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$DISTRO $CODENAME stable" \
    | sudo_write /etc/apt/sources.list.d/docker.list
  sudo_run apt-get update
  sudo_run apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
if [ ! -f /etc/docker/daemon.json ]; then
  # Small, rotated logs everywhere: the SD card is the weak point.
  printf '{\n  "log-driver": "json-file",\n  "log-opts": { "max-size": "10m", "max-file": "3" }\n}\n' \
    | sudo_write /etc/docker/daemon.json
  sudo_run systemctl restart docker
fi
if ! grep -qw docker <<< "$(id -nG "$USER")"; then
  sudo_run usermod -aG docker "$USER"
  warn "added $USER to the docker group: log out and back in, then re-run this script"
  [ "$DRY_RUN" = 1 ] || exit 0
fi

# ---- 3. Timezone + unattended security updates ----------------------------------
step "Timezone and automatic security updates"
TZ_WANTED="$(env_get TZ)"; TZ_WANTED="${TZ_WANTED:-America/New_York}"
if [ "$(timedatectl show -p Timezone --value 2>/dev/null || true)" != "$TZ_WANTED" ]; then
  sudo_run timedatectl set-timezone "$TZ_WANTED"
fi
if ! dpkg -s unattended-upgrades >/dev/null 2>&1; then
  sudo_run apt-get install -y unattended-upgrades
fi
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
  | sudo_write /etc/apt/apt.conf.d/20auto-upgrades

# ---- 4. Tailscale ---------------------------------------------------------------
step "Tailscale (private remote access to the status page)"
if command -v tailscale >/dev/null; then
  echo "already installed"
else
  sudo_run curl -fsSL "https://pkgs.tailscale.com/stable/$DISTRO/$CODENAME.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  sudo_run curl -fsSL "https://pkgs.tailscale.com/stable/$DISTRO/$CODENAME.tailscale-keyring.list" \
    -o /etc/apt/sources.list.d/tailscale.list
  sudo_run apt-get update
  sudo_run apt-get install -y tailscale
fi

# ---- 5. Host tooling --------------------------------------------------------------
step "Python tooling (.venv)"
if ! python3 -c 'import venv' 2>/dev/null || ! dpkg -s python3-venv >/dev/null 2>&1; then
  sudo_run apt-get install -y python3-venv
fi
[ -d .venv ] || run python3 -m venv .venv
run .venv/bin/pip install --quiet --disable-pip-version-check -r tools/requirements.txt

# ---- 6. .env and owner profile ------------------------------------------------------
step "Settings (.env and config/owner.yaml)"
if [ ! -f .env ]; then
  if [ "$DRY_RUN" = 1 ]; then echo "[dry-run] create .env from .env.example with two random tokens"; else
    sed -e "s|^STATUS_PAGE_TOKEN=.*|STATUS_PAGE_TOKEN=$(random_token)|" \
        -e "s|^VOICE_API_TOKEN=.*|VOICE_API_TOKEN=$(random_token)|" .env.example > .env
    chmod 600 .env
  fi
fi
env_set PROFILE pi
env_set AUDIO_OUTPUT discord
env_set COMPOSE_FILE "docker-compose.yml:compose.pi.yml"
DOCKER_GID_FOUND="$(stat -c %g /var/run/docker.sock 2>/dev/null || echo 0)"
env_set DOCKER_GID "$DOCKER_GID_FOUND"
AUDIO_GID_FOUND="$(getent group audio | cut -d: -f3 || true)"
env_set AUDIO_GID "${AUDIO_GID_FOUND:-29}"
[ -f config/owner.yaml ] || run cp config/owner.example.yaml config/owner.yaml
# Secrets are owner-only on every run, not only when this script created the file.
for f in .env agents/*/.env; do if [ -f "$f" ]; then run chmod 600 "$f"; fi; done
PORT="$(env_get ORCHESTRATOR_PORT)"; PORT="${PORT:-8100}"

MISSING=""
for key in DISCORD_BOT_TOKEN OWNER_DISCORD_ID ANTHROPIC_API_KEY STATUS_PAGE_TOKEN VOICE_API_TOKEN; do
  value="$(env_get "$key")"
  # Empty, a "replace-with..." placeholder, or all zeros (the OWNER_DISCORD_ID placeholder) all mean "not set".
  if [ -z "$value" ] || [[ "$value" == replace-with* ]] || [[ "$value" =~ ^0+$ ]]; then MISSING="$MISSING $key"; fi
done
if [ -n "$MISSING" ]; then
  warn "fill these in .env (README 'Owner setup checklist'), then re-run:$MISSING"
  [ "$DRY_RUN" = 1 ] || exit 1
fi
[ -f agents/email/.env ] || warn "agents/email/.env missing: email stays off until you add it (see agents/email/.env.example)"

# ---- 7. Models, compose, start ------------------------------------------------------
step "Voice models (checksummed), compose, build and start"
run mkdir -p data/voice-bench data/backups
run .venv/bin/python tools/voice_models.py --whisper base.en --voices en_GB-vctk-medium
run .venv/bin/python tools/gen_compose.py
run docker compose up -d --build
if [ "$DRY_RUN" != 1 ]; then
  for _ in $(seq 1 60); do
    if curl -fs "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then break; fi
    sleep 3
  done
  curl -fs "http://127.0.0.1:$PORT/health" >/dev/null || fail "Alfred did not become healthy: docker compose logs orchestrator"
  echo "Alfred is up."
  docker compose exec -T voice-listener python -m voice.main --selftest || warn "voice listener selftest failed (is the USB mic plugged in?)"
fi

# ---- 8. Status page over Tailscale only ------------------------------------------
step "Status page on your tailnet"
if [ "$DRY_RUN" = 1 ] || tailscale status >/dev/null 2>&1; then
  # Alfred stays bound to 127.0.0.1; Tailscale serves it over HTTPS to your own devices only.
  sudo_run tailscale serve --bg --https=443 "http://127.0.0.1:$PORT"
  echo "Status page: https://<this-pi>.<your-tailnet>.ts.net/status (only your tailnet devices can reach it)"
else
  warn "Tailscale isn't logged in. Run: sudo tailscale up   then re-run this script"
fi

# ---- 9. Daily backup ----------------------------------------------------------------
step "Daily backup"
if [ -n "$BACKUP_DIR" ]; then
  sudo_write /etc/systemd/system/alfred-backup.service <<EOF
[Unit]
Description=Alfred backup
[Service]
Type=oneshot
User=$USER
WorkingDirectory=$ROOT
Environment=BACKUP_DIR=$BACKUP_DIR
ExecStart=$ROOT/scripts/backup.sh
EOF
  printf '[Unit]\nDescription=Daily Alfred backup\n[Timer]\nOnCalendar=*-*-* 03:30\nPersistent=true\n[Install]\nWantedBy=timers.target\n' \
    | sudo_write /etc/systemd/system/alfred-backup.timer
  sudo_run systemctl daemon-reload
  sudo_run systemctl enable --now alfred-backup.timer
  echo "Daily backup at 03:30 to $BACKUP_DIR (keep it off the SD card: a USB drive or a network share)"
else
  echo "Skipped. To enable: BACKUP_DIR=/mnt/usb/alfred-backups ./scripts/bootstrap.sh"
fi

step "Done"
echo "Talk to Alfred in your Discord DMs, or say \"Alfred\" near the USB mic."
