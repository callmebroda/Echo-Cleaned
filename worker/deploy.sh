#!/usr/bin/env bash
# Deploy the addon worker and set its secrets.
#
#   ADDON_KEY=... UPSTREAM_KEY=... UPSTREAM_UA=... INNERTUBE_KEY=... ./deploy.sh
#
# Nothing here is a credential: the four values come from the environment and
# go straight into Cloudflare secrets. Generate the passphrase with something
# like `openssl rand -base64 18 | tr -d '/+='`.
set -euo pipefail

cd "$(dirname "$0")"

: "${ADDON_KEY:?the passphrase the app will send}"
: "${UPSTREAM_KEY:?the nightly API's apiKey header}"
: "${UPSTREAM_UA:?the nightly API's User-Agent}"
: "${INNERTUBE_KEY:?YouTube Music's public web client key, for search}"

# The account needs a workers.dev subdomain once; a no-op if it already has one.
npx wrangler deploy

printf '%s' "$ADDON_KEY"     | npx wrangler secret put ADDON_KEY
printf '%s' "$UPSTREAM_KEY"  | npx wrangler secret put UPSTREAM_KEY
printf '%s' "$UPSTREAM_UA"   | npx wrangler secret put UPSTREAM_UA
printf '%s' "$INNERTUBE_KEY" | npx wrangler secret put INNERTUBE_KEY

echo
echo "Deployed. Add it in the app as <worker url>/<passphrase>, or in Laya with"
echo "the worker url as the base and the passphrase as the apiKey."
