#!/usr/bin/env bash
# Install the episode-scoped RoboScript tools into a dedicated Steward Ego profile.
set -euo pipefail
plugin="$(cd "$(dirname "$0")/.." && pwd)"
steward="$(cd "$plugin/../.." && pwd)"
: "${DSH_HOME:?set DSH_HOME to a dedicated robot profile directory}"
if [[ ! -f "$steward/dsh/packages/dsh-robot-safety/lib/index.js" ]]; then
  echo "Build DSH first: (cd dsh && pnpm install --frozen-lockfile && pnpm run build)" >&2
  exit 1
fi
pnpm --dir "$plugin/dsh-bundle" install --frozen-lockfile --prod=false
cli="$steward/dsh/node_modules/.bin/dsh"
if [[ ! -f "$DSH_HOME/profiles/roboscript/package.json" ]]; then
  "$cli" --profile roboscript --from-default-profile headless --dump-default-config >/dev/null
fi
"$cli" plugin --profile roboscript add "$steward/dsh/packages/dsh-bundle-ego"
"$cli" plugin --profile roboscript add "$plugin/dsh-bundle"
