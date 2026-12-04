#!/usr/bin/env bash
# Daily Alfred backup for the Pi (run by the alfred-backup systemd timer that
# bootstrap.sh installs when BACKUP_DIR is set). Keeps the newest 14 backups.
# Secrets are NOT included: keep your .env files in your password manager.
set -euo pipefail
umask 077   # the backup folder and archives are owner-only: they hold your data
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
exec .venv/bin/python tools/backup.py create --dest "${BACKUP_DIR:-$ROOT/data/backups}" --keep "${BACKUP_KEEP:-14}"
