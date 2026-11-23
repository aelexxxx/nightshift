#!/bin/sh
# Start im Container: Projekte aus dem Repo beim ersten Mal auf das Volume übernehmen, dann der Nachtdienst.
# Vorhandene Projektordner auf dem Volume bleiben unberührt (dort schreibt Nightshift Zustand und Gedächtnis).
set -e
target="${NIGHTSHIFT_COMPANIES_DIR:-/data/companies}"
mkdir -p "$target"
for dir in /app/companies/*/; do
  name=$(basename "$dir")
  case "$name" in _*) continue ;; esac
  if [ ! -e "$target/$name" ]; then
    cp -r "$dir" "$target/$name"
    echo "Projekt übernommen: $name"
  fi
done
nightshift doctor || true
ls -1 "$target"
exec nightshift daemon
