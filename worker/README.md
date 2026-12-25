# worker

A Cloudflare Worker that speaks the addon protocol BitChord and Laya both implement, and fronts the
FLAC nightly API behind a passphrase.

## What it serves

| Route | Answer |
|---|---|
| `GET {base}/manifest.json` | `{id, name, version, resources: ["search","stream"], settings: [], allowDownloads}` |
| `GET {base}/search?q=` | `{"tracks":[{id,title,artist,album,duration,artworkURL,format,audioQuality}]}` |
| `GET {base}/stream/{id}` | `{url, format, quality, codec, container, mimeType, …}` — the nightly API's stream URL |
| `GET {base}?id={id}` | the same, for Laya, which asks this way when the addon has an apiKey |
| `GET {base}/audio/{id}` | the audio itself, proxied (used when `PROXY_AUDIO = "1"`) |
| `GET {base}/diag` | what the worker's own egress got back: status, timing and a short body sample from each upstream call |

Search reads YouTube Music's public web search — the nightly API only answers for a track id, so
something has to turn a query into ids. Everything else is the nightly API.

Two sources race, and the first that answers wins: the `music.youtube.com/search?q=` page (a plain
GET, whose `initialData` block carries the same JSON the API returns) and the innertube
`/youtubei/v1/search` API with the `INNERTUBE_*` client. Both are needed: innertube is the cleaner
source but answers `403 "Sorry…"` to Cloudflare egress IPs when YouTube's bot check dislikes them,
while the page keeps answering. The race is bounded by `SEARCH_TIMEOUT_MS`, so a challenged source
costs nothing when the other one works. If neither answers, the route returns `{"tracks":[]}` with
`200` rather than a `5xx`: the addon protocol has no error envelope, so a 5xx there just makes the
app mark the addon as broken. A failed search is logged with `console.warn`.

The nightly API takes its key as `X-API-Key: <key>` or `Authorization: Bearer <key>` — an `apiKey`
header alone is answered `401 API key required`. The worker sends both (plus `apiKey`, for any
deployment that still wants it).

`/diag` is behind the passphrase like every other route and returns no credential — only status
codes, timings and the first bytes of each answer. It is the fastest way to tell "the upstream
said no" apart from "the worker never got an answer".

## The passphrase

The addon's `apiKey`. It is accepted three ways, so both apps work unchanged:

- `X-API-Key: <passphrase>` — Laya's apiKey field
- `Authorization: Bearer <passphrase>` — the same field, other spelling
- `/<passphrase>/…` in the path — BitChord's "Add an addon" box takes a URL only, and its client
  already keeps a token in the path (see `AddonClient.normalizeBase`)

Wrong or missing → `401`. Every route is behind it, including the manifest.

There is also a per-IP counter in the worker (60 requests a minute, `429` with `Retry-After`). That
is per isolate, so it is a floor rather than a ceiling: put a Cloudflare rate limiting rule on the
worker's route for the real one.

## Deploying

```bash
cd worker
npx wrangler deploy                     # uploads the script, keeps the secrets
npx wrangler secret put ADDON_KEY       # the passphrase the app sends
npx wrangler secret put UPSTREAM_KEY    # the nightly API's apiKey header
npx wrangler secret put UPSTREAM_UA     # the nightly API's User-Agent
npx wrangler secret put INNERTUBE_KEY   # YouTube Music's public web client key (search)
```

The worker is `stream`; the workers.dev subdomain is set once per account
(`PUT /accounts/{account_id}/workers/subdomain`). Nothing in this directory is a credential: the
secrets are above, and the vars in `wrangler.toml` are the upstream URL and the search client's
name and version.

## Adding it to the app

BitChord: Sources → Add an addon → `https://<worker host>/<passphrase>`.

Laya: the same URL in the base-URL field, and the passphrase in the apiKey field.

Either way the app fetches `{base}/manifest.json` first, then `{base}/search?q=` and
`{base}/stream/{id}`.
