#!/bin/sh
set -eu

# Schema changes run in a separate Job, not at process start.
# Prepare writable directories, then drop root.
if [ "$(id -u)" = "0" ]; then
  backup_root="${BACKUP_DIR:-/var/lib/baby-tracker/backups}"
  mkdir -p "$backup_root"
  chown -R app:app "$backup_root"
  exec runuser -u app -- /app/docker/entrypoint.sh "$@"
fi

exec "$@"
