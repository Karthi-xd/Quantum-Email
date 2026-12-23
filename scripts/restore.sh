#!/usr/bin/env sh
# Restore an encrypted Q-Mail backup: restores the root-pointer state and
# re-pins/re-uploads the IPFS blocks it records.
# Usage: scripts/restore.sh /secure/backups/qmail-2026-01-01.qmb
# Stop the backend first.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IN="${1:?usage: restore.sh BACKUP_FILE}"
cd "$ROOT/backend"
if [ -f .env ]; then set -a; . ./.env; set +a; fi
: "${QMAIL_BACKUP_PASSPHRASE:?set QMAIL_BACKUP_PASSPHRASE}"
PYTHON="${PYTHON:-python}"
"$PYTHON" -m app.backup restore --in "$IN" --passphrase "$QMAIL_BACKUP_PASSPHRASE"
