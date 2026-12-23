#!/usr/bin/env bash
# RAD-246: retry only a failed SQLDelight marker or implementation lookup.
set -eo pipefail
log=$(mktemp)
trap 'rm -f "$log"' EXIT
./gradlew "$@" 2>&1 | tee "$log" || {
  status=$?
  grep -Fq \
    -e "could not resolve plugin artifact 'app.cash.sqldelight:app.cash.sqldelight.gradle.plugin:" \
    -e "could not resolve plugin artifact 'app.cash.sqldelight:gradle-plugin:" "$log" || exit "$status"
  echo "::warning::SQLDelight plugin resolution failed. Retrying once with the Maven Central mirror in 15 seconds."
  sleep 15
  ./gradlew --init-script "$(dirname "$0")/sqldelight-retry.init.gradle" "$@"
}
