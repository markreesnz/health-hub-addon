#!/usr/bin/env sh
set -e
# Persist state + backups on /share so they survive add-on rebuilds/updates.
mkdir -p /share/health/data /share/health/backups
ln -sfn /share/health/data /app/data
ln -sfn /share/health/backups /app/backups
exec python3 server.py serve
