#!/bin/sh
set -eu

fixture=/input/case.openmetrics
tsdb=/prometheus/tsdb
checksum=$(sha256sum "$fixture")
digest=${checksum%% *}

if [ -d "$tsdb" ]; then
  if [ -r "$tsdb/.fixture-sha256" ] && [ "$(cat "$tsdb/.fixture-sha256")" = "$digest" ]; then
    printf '%s\n' 'Prometheus is already seeded for this fixture.'
    exit 0
  fi
  printf '%s\n' 'Prometheus volume belongs to another fixture. Start it under a new Compose project name.' >&2
  exit 1
fi

staging=$(mktemp -d /prometheus/.import.XXXXXX)
trap 'rm -rf "$staging"' EXIT
if grep -q '^[^#]' "$fixture"; then
    /bin/promtool tsdb create-blocks-from openmetrics "$fixture" "$staging"
else
    printf '%s\n' 'No metric samples captured for this case.'
fi
printf '%s\n' "$digest" > "$staging/.fixture-sha256"
mv -T "$staging" "$tsdb"
