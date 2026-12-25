/**
 * broda-stream — a BitChord / Laya "addon" that fronts the FLAC nightly API.
 *
 * Speaks the addon protocol the two apps implement (see
 * data/sources/addon/AddonClient.kt in either repo):
 *
 *   GET  {base}/manifest.json     what this addon is and what it can do
 *   GET  {base}/search?q=         tracks for a query
 *   GET  {base}/stream/{id}       a playable URL for one track id
 *
 * Laya also asks with the key set: `{base}?id={id}` plus X-API-Key / Bearer.
 * Both forms are served here.
 *
 * The passphrase is the addon's apiKey. It is accepted three ways, so that
 * both apps can use it without a code change:
 *
 *   X-API-Key: <passphrase>            (Laya's apiKey field)
 *   Authorization: Bearer <passphrase> (Laya's apiKey field, other spelling)
 *   /<passphrase>/…                    (BitChord's add-on box takes a URL only)
 *
 * Nothing secret lives in this file. Everything comes from bindings:
 *
 *   ADDON_KEY        secret  the passphrase the app sends
 *   UPSTREAM_KEY     secret  the nightly API's apiKey header
 *   UPSTREAM_UA      secret  the nightly API's User-Agent (no default: it is half the credential)
 *   UPSTREAM_URL     var     https://data.kouzu.in/api/v1/stream/lossless
 *   INNERTUBE_KEY    secret  YouTube Music's public web client key (search)
 *   INNERTUBE_CLIENT var     WEB_REMIX
 *   INNERTUBE_VERSION var    clientVersion for the search request
 *   PROXY_AUDIO      var     "1" to hand the app a worker URL instead of the
 *                            upstream URL (for an upstream that wants the key
 *                            on the audio request itself)
 */

const MANIFEST = {
  id: "broda-stream",
  name: "Broda Stream",
  version: "1.0.0",
  resources: ["search", "stream"],
  settings: [],
  allowDownloads: true,
};

/** Routes that are not the passphrase, when the key travels in the path. */
const ROUTES = new Set(["manifest.json", "search", "stream", "audio", "health", "diag"]);

/** How long one outbound request may take before it is abandoned. */
const SEARCH_TIMEOUT_MS = 6000;

/** What the search requests present as. */
const SEARCH_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36";

/** Requests one IP may make a minute before the worker answers 429. Set high:
 *  the passphrase is the gate, and a low ceiling made the app fall back to
 *  YouTube after a few songs. Cloudflare's own platform limits are the real cap. */
const RATE_LIMIT = 10000;
const RATE_WINDOW_MS = 60_000;

/**
 * Per-isolate counters. Cloudflare runs many isolates, so this is a floor, not
 * a ceiling — a Cloudflare rate limiting rule in front of the worker is the
 * real one (see the README).
 */
const hits = new Map();

function rateLimited(ip) {
  const now = Date.now();
  let entry = hits.get(ip);
  if (!entry || entry.resetAt <= now) {
    entry = { count: 0, resetAt: now + RATE_WINDOW_MS };
    hits.set(ip, entry);
    if (hits.size > 10_000) {
      for (const [key, value] of hits) if (value.resetAt <= now) hits.delete(key);
    }
  }
  entry.count += 1;
  if (entry.count > RATE_LIMIT) return Math.ceil((entry.resetAt - now) / 1000);
  return 0;
}

function json(body, status = 200, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "access-control-allow-origin": "*",
      ...extra,
    },
  });
}

/** Constant-time-ish comparison, so a wrong key cannot be narrowed by timing. */
function sameKey(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !b) return false;
  const enc = new TextEncoder();
  const x = enc.encode(a);
  const y = enc.encode(b);
  if (x.length !== y.length) return false;
  let diff = 0;
  for (let i = 0; i < x.length; i += 1) diff |= x[i] ^ y[i];
  return diff === 0;
}

function headerKey(request) {
  const direct = request.headers.get("x-api-key");
  if (direct && direct.trim()) return direct.trim();
  const auth = request.headers.get("authorization");
  if (auth && /^bearer\s+/i.test(auth)) return auth.replace(/^bearer\s+/i, "").trim();
  return null;
}

/**
 * Splits the path into (key, rest). A leading segment that is not a route word
 * is the passphrase; everything after it is the route.
 */
function splitPath(pathname) {
  const parts = pathname.split("/").filter((p) => p.length > 0);
  if (parts.length === 0) return { pathKey: null, rest: [] };
  if (ROUTES.has(parts[0])) return { pathKey: null, rest: parts };
  return { pathKey: decodeURIComponent(parts[0]), rest: parts.slice(1) };
}

/**
 * The upstream's auth headers. Laya's addon client sends the apiKey both as
 * X-API-Key and as a bearer token (AddonClient.kt: buildMap { put("X-API-Key",
 * apiKey); put("Authorization", "Bearer $apiKey") }); the nightly API accepts
 * any of the three spellings, so all three go out.
 */
function upstreamHeaders(env) {
  const key = env.UPSTREAM_KEY || "";
  const headers = {
    "User-Agent": env.UPSTREAM_UA || "",
    accept: "application/json, */*",
  };
  if (key) {
    headers.apiKey = key;
    headers["X-API-Key"] = key;
    headers.Authorization = `Bearer ${key}`;
  }
  return headers;
}

async function upstreamStream(env, id) {
  const base = env.UPSTREAM_URL || "https://data.kouzu.in/api/v1/stream/lossless";
  const url = new URL(base);
  url.searchParams.set("id", id);
  let response;
  try {
    response = await fetch(url.toString(), {
      headers: upstreamHeaders(env),
      redirect: "manual",
      signal: AbortSignal.timeout(SEARCH_TIMEOUT_MS),
    });
  } catch (err) {
    return { error: `upstream fetch failed: ${err && err.message ? err.message : err}`, status: 502 };
  }

  if (response.status >= 300 && response.status < 400) {
    const location = response.headers.get("location");
    if (location) return { url: new URL(location, url).toString(), status: 200 };
    return { error: "upstream redirected without a location", status: 502 };
  }

  const text = await response.text();
  if (!response.ok) {
    return {
      error: `upstream answered ${response.status}`,
      detail: text.slice(0, 300),
      status: response.status === 401 || response.status === 403 ? 502 : response.status,
    };
  }

  let body = null;
  try {
    body = JSON.parse(text);
  } catch {
    // Not JSON: the body may be the URL itself.
    const trimmed = text.trim();
    if (/^https?:\/\//i.test(trimmed)) return { url: trimmed, status: 200 };
    return { error: "upstream answered with something that is not JSON", status: 502 };
  }

  const pick = (value, depth = 0) => {
    if (!value || depth > 3) return null;
    if (typeof value === "string") return /^https?:\/\//i.test(value) ? value : null;
    if (Array.isArray(value)) {
      for (const item of value) {
        const found = pick(item, depth + 1);
        if (found) return found;
      }
      return null;
    }
    if (typeof value === "object") {
      for (const name of ["url", "link", "stream", "streamUrl", "streamURL", "audio", "audioUrl", "download", "src", "file"]) {
        if (typeof value[name] === "string" && /^https?:\/\//i.test(value[name])) return value[name];
      }
      for (const name of ["data", "result", "track", "tracks", "urls", "sources", "links", "audio", "stream"]) {
        const found = pick(value[name], depth + 1);
        if (found) return found;
      }
      for (const item of Object.values(value)) {
        const found = pick(item, depth + 1);
        if (found) return found;
      }
    }
    return null;
  };

  const direct = pick(body);
  if (!direct) return { error: "upstream answered with no playable URL", status: 502 };

  const meta = (body && (body.data || body.result || body)) || {};
  const num = (...names) => {
    for (const name of names) {
      const value = meta[name];
      if (typeof value === "number" && value > 0) return value;
      if (typeof value === "string" && value.trim() !== "" && !Number.isNaN(Number(value))) return Number(value);
    }
    return null;
  };
  return {
    url: direct,
    status: 200,
    format: typeof meta.format === "string" ? meta.format : "flac",
    quality: typeof meta.quality === "string" ? meta.quality : "",
    codec: typeof meta.codec === "string" ? meta.codec : "flac",
    sampleRate: num("sampleRate", "sample_rate"),
    bitDepth: num("bitDepth", "bit_depth"),
    bitrate: num("bitrate", "bitRate"),
  };
}

function textRuns(column) {
  const renderer = column?.musicResponsiveListItemFlexColumnRenderer?.text;
  const runs = renderer?.runs;
  if (!Array.isArray(runs)) return [];
  return runs.map((r) => r.text || "");
}

/** Row kinds that name a track the nightly API can resolve. */
const PLAYABLE_KINDS = new Set(["song", "video"]);
const DURATION_RE = /^\d{1,2}(:\d{2}){1,2}$/;
/** "19M views", "2.2K plays", "94 songs", "1 subscriber" — noise, not the artist. */
const NOISE_RE = /^[\d.,]+\s*[KMB]?\s*(views?|plays?|songs?|subscribers?)$/i;

function parseDuration(text) {
  if (!DURATION_RE.test(text)) return null;
  return text.split(":").reduce((total, part) => total * 60 + Number(part), 0);
}

/**
 * One musicResponsiveListItemRenderer → one addon track, or null.
 *
 * The second flex column reads "Song • Artist • 3:45" (or "Video • Artist •
 * 19M views"). Music search today sends no duration at all, so it is optional
 * here: the addon protocol's `duration` is nullable and a row without one is
 * still playable.
 */
function searchRow(item) {
  const title = textRuns(item.flexColumns?.[0]).join("").trim();
  const runs = textRuns(item.flexColumns?.[1])
    .map((t) => t.trim())
    .filter(Boolean);
  const kind = (runs[0] || "").toLowerCase();
  let duration = null;
  const artistParts = [];
  for (const run of runs.slice(1)) {
    if (/^[•·]/.test(run)) continue;
    const seconds = parseDuration(run);
    if (seconds !== null) {
      duration = seconds;
      continue;
    }
    if (NOISE_RE.test(run) || /^(19|20)\d{2}$/.test(run)) continue;
    artistParts.push(run);
  }
  let artist = artistParts
    .join(" ")
    .replace(/\s+,/g, ",")
    .replace(/\s+/g, " ")
    .trim();
  // The search page's row reads "Song • 5:42" with no artist column: the name
  // is only in the play button's label, "Play <title> - <artist>".
  if (!artist) {
    const label =
      item.overlay?.musicItemThumbnailOverlayRenderer?.content?.musicPlayButtonRenderer?.accessibilityPlayData
        ?.accessibilityData?.label || "";
    const rest = label.replace(/^Play\s+/i, "").trim();
    if (rest.length > title.length + 3 && rest.startsWith(title)) {
      artist = rest.slice(title.length).replace(/^\s*[-–—]\s*/, "").trim();
    }
  }
  const videoId =
    item.playlistItemData?.videoId ||
    item.flexColumns?.[0]?.musicResponsiveListItemFlexColumnRenderer?.text?.runs?.[0]?.navigationEndpoint
      ?.watchEndpoint?.videoId ||
    item.overlay?.musicItemThumbnailOverlayRenderer?.content?.musicPlayButtonRenderer?.playNavigationEndpoint
      ?.watchEndpoint?.videoId ||
    null;
  if (!videoId || !title || !PLAYABLE_KINDS.has(kind)) return null;
  const thumbs = item.thumbnail?.musicThumbnailRenderer?.thumbnail?.thumbnails || [];
  const row = {
    id: videoId,
    title,
    artist,
    album: "",
    artworkURL: thumbs.length ? thumbs[thumbs.length - 1].url : null,
    format: "flac",
    audioQuality: "lossless",
  };
  if (duration !== null) row.duration = duration;
  return row;
}

/** Search rows out of an innertube search response, first occurrence of each id winning. */
function parseSearch(body) {
  const rows = [];
  const seen = new Set();
  const visit = (node) => {
    if (Array.isArray(node)) {
      node.forEach(visit);
      return;
    }
    if (!node || typeof node !== "object") return;
    const item = node.musicResponsiveListItemRenderer;
    if (item) {
      const row = searchRow(item);
      if (row && !seen.has(row.id)) {
        seen.add(row.id);
        rows.push(row);
      }
    }
    Object.values(node).forEach(visit);
  };
  visit(body);
  return rows;
}

/** The innertube client profile, from the environment. */
function searchClient(env) {
  return {
    clientName: env.INNERTUBE_CLIENT || "WEB_REMIX",
    clientVersion: env.INNERTUBE_VERSION || "1.20250101.01.00",
  };
}

/**
 * YouTube's innertube search API. Works from Cloudflare most of the time, and
 * answers 403 "Sorry…" when its bot check dislikes the egress IP — so it is one
 * of two sources here, not the only one.
 */
async function searchOnce(env, query, client, host = "music.youtube.com") {
  const key = env.INNERTUBE_KEY;
  if (!key) return { error: "INNERTUBE_KEY is not set", status: 500 };
  const endpoint = `https://${host}/youtubei/v1/search?prettyPrint=false&key=${encodeURIComponent(key)}`;
  let response;
  try {
    response = await fetch(endpoint, {
      method: "POST",
      signal: AbortSignal.timeout(SEARCH_TIMEOUT_MS),
      headers: {
        "content-type": "application/json",
        "user-agent": SEARCH_UA,
        "accept-language": "en-US,en;q=0.9",
        origin: "https://music.youtube.com",
        referer: "https://music.youtube.com/",
      },
      body: JSON.stringify({
        context: { client: { ...client, hl: "en", gl: "US" } },
        query,
      }),
    });
  } catch (err) {
    return { error: `search fetch failed: ${err && err.message ? err.message : err}`, status: 502 };
  }
  if (!response.ok) {
    const detail = (await response.text().catch(() => "")).slice(0, 200);
    return { error: `search upstream answered ${response.status}`, detail, status: 502 };
  }
  const body = await response.json().catch(() => null);
  if (!body) return { error: "search upstream answered with something that is not JSON", status: 502 };
  return { tracks: parseSearch(body), status: 200, source: "innertube" };
}

/** The escapes YouTube writes into the page's JS string literals: \x22 and friends. */
function decodeJsString(text) {
  return text.replace(/\\(x[0-9a-fA-F]{2}|.)/g, (match, group) => {
    if (group[0] === "x") return String.fromCharCode(parseInt(group.slice(1), 16));
    if (group === "n") return "\n";
    if (group === "t") return "\t";
    return group;
  });
}

/**
 * The search results out of the music.youtube.com search page.
 *
 * The page carries its data as JS string literals: `initialData.push({path:
 * '/search', data: '\x7b\x22responseContext\x22…'})`. The payload is the same
 * JSON the innertube API returns, so it is decoded and handed to the same
 * parser. Returns null when the page carries no such block.
 */
function searchDataFromHtml(html) {
  const marker = "musicResponsiveListItemRenderer";
  let from = 0;
  while (from < html.length) {
    const at = html.indexOf(marker, from);
    if (at === -1) return null;
    from = at + marker.length;
    const open = html.lastIndexOf("data: '", at);
    if (open === -1) continue;
    let end = open + "data: '".length;
    while (end < html.length) {
      if (html[end] === "\\") end += 2;
      else if (html[end] === "'") break;
      else end += 1;
    }
    try {
      return JSON.parse(decodeJsString(html.slice(open + "data: '".length, end)));
    } catch {
      // Not the block we want (or not parseable) — keep looking.
    }
  }
  return null;
}

/**
 * The plain search page. A GET, and not challenged the way the API POST is
 * when YouTube dislikes the egress IP.
 */
async function searchFromPage(env, query) {
  let response;
  try {
    response = await fetch(`https://music.youtube.com/search?q=${encodeURIComponent(query)}`, {
      headers: { "user-agent": SEARCH_UA, "accept-language": "en-US,en;q=0.9" },
      signal: AbortSignal.timeout(SEARCH_TIMEOUT_MS),
    });
  } catch (err) {
    return { error: `search page fetch failed: ${err && err.message ? err.message : err}`, status: 502 };
  }
  if (!response.ok) return { error: `search page answered ${response.status}`, status: 502 };
  const html = await response.text();
  const data = searchDataFromHtml(html);
  if (!data) return { error: "search page carried no results data", status: 502 };
  return { tracks: parseSearch(data), status: 200, source: "page" };
}

/** Resolves with the first attempt that found tracks, or null when all failed. */
function firstResult(attempts) {
  return new Promise((resolve) => {
    let pending = attempts.length;
    let settled = false;
    if (pending === 0) resolve(null);
    for (const attempt of attempts) {
      attempt
        .then((result) => {
          if (!settled && result && !result.error) {
            settled = true;
            resolve(result);
          }
        })
        .catch(() => {})
        .finally(() => {
          pending -= 1;
          if (pending === 0 && !settled) {
            settled = true;
            resolve(null);
          }
        });
    }
  });
}

/**
 * Both sources race; the first that answers wins, so a challenged innertube
 * call costs nothing when the page answers, and vice versa. Bounded by
 * SEARCH_TIMEOUT_MS either way.
 */
async function search(env, query, limit = 20) {
  const winner = await firstResult([searchFromPage(env, query), searchOnce(env, query, searchClient(env))]);
  if (!winner) return { error: "no search source answered", status: 502 };
  return { tracks: winner.tracks.slice(0, limit), status: 200, source: winner.source };
}

async function probe(label, run) {
  const started = Date.now();
  try {
    const result = await run();
    return { label, ms: Date.now() - started, ...result };
  } catch (err) {
    return { label, ms: Date.now() - started, error: String((err && err.message) || err) };
  }
}

/**
 * GET /diag — what this Worker's own egress actually gets back from the two
 * upstreams, so a deployment can be diagnosed from outside. Behind the
 * passphrase like everything else, and it never returns a credential: only
 * status codes, timings and short body samples.
 */
async function diagnose(env, url) {
  const id = url.searchParams.get("id") || "dQw4w9WgXcQ";
  const version = env.INNERTUBE_VERSION || "1.20250101.01.00";
  const asSearch = (label, run) =>
    probe(label, async () => {
      const r = await run();
      return { ok: !r.error, error: r.error || null, detail: r.detail || null, tracks: r.tracks ? r.tracks.length : 0 };
    });
  const searches = [
    asSearch("page music.youtube.com/search", () => searchFromPage(env, "test")),
    asSearch("innertube WEB_REMIX", () => searchOnce(env, "test", { clientName: "WEB_REMIX", clientVersion: version })),
    asSearch("innertube ANDROID_MUSIC", () =>
      searchOnce(env, "test", { clientName: "ANDROID_MUSIC", clientVersion: "7.01.53" }),
    ),
  ];

  const base = env.UPSTREAM_URL || "https://data.kouzu.in/api/v1/stream/lossless";
  const key = env.UPSTREAM_KEY || "";
  const streams = [
    ["apiKey only", { apiKey: key }],
    ["X-API-Key + Bearer", { "X-API-Key": key, Authorization: `Bearer ${key}` }],
    ["all three", upstreamHeaders(env)],
  ].map(([variant, extra]) =>
    probe(variant, async () => {
      const u = new URL(base);
      u.searchParams.set("id", id);
      const resp = await fetch(u.toString(), {
        headers: { "User-Agent": env.UPSTREAM_UA || "", accept: "application/json, */*", ...extra },
        redirect: "manual",
        signal: AbortSignal.timeout(SEARCH_TIMEOUT_MS),
      });
      return { status: resp.status, body: (await resp.text()).slice(0, 200) };
    }),
  );

  return { search: await Promise.all(searches), stream: await Promise.all(streams) };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "access-control-allow-origin": "*",
          "access-control-allow-headers": "x-api-key, authorization, content-type, range",
          "access-control-allow-methods": "GET, HEAD, OPTIONS",
        },
      });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return json({ error: "method not allowed" }, 405, { allow: "GET, HEAD" });
    }

    const ip = request.headers.get("cf-connecting-ip") || "unknown";
    const retryAfter = rateLimited(ip);
    if (retryAfter) {
      return json({ error: "too many requests" }, 429, { "retry-after": String(retryAfter) });
    }

    const { pathKey, rest } = splitPath(url.pathname);
    const route = rest[0] || "";
    const tail = rest.slice(1).join("/");

    // The manifest is public: BitChord reads it without credentials to learn
    // what the addon is, and the passphrase is checked on everything else.
    if (route === "manifest.json") return json(MANIFEST);

    const presented = headerKey(request) || pathKey || url.searchParams.get("key");
    if (!sameKey(presented, env.ADDON_KEY)) {
      return json({ error: "unauthorized" }, 401, { "www-authenticate": "Bearer" });
    }

    if (route === "health") return json({ ok: true });

    if (route === "search") {
      const query = (url.searchParams.get("q") || "").trim();
      if (!query) return json({ tracks: [] });
      const found = await search(env, query);
      if (found.error) {
        // The addon protocol has no error envelope: a 5xx here makes the app
        // mark the addon as broken. An empty list is a clean "no results".
        console.warn("search failed:", found.error, found.detail || "");
        return json({ tracks: [] });
      }
      return json({ tracks: found.tracks });
    }

    if (route === "diag") {
      return json(await diagnose(env, url));
    }

    // /stream/{id} (both apps), and the bare ?id= form Laya uses with an apiKey.
    let trackId = null;
    if ((route === "stream" || route === "audio") && tail) trackId = decodeURIComponent(tail);
    else if (url.searchParams.get("id")) trackId = url.searchParams.get("id").trim();
    if (!trackId) return json({ error: "not found" }, 404);

    if (route === "audio" || url.searchParams.get("proxy") === "1" || env.PROXY_AUDIO === "1") {
      const resolved = await upstreamStream(env, trackId);
      if (resolved.error) return json({ error: resolved.error, detail: resolved.detail }, resolved.status);
      const range = request.headers.get("range");
      const audio = await fetch(resolved.url, {
        headers: {
          ...(range ? { range } : {}),
          "user-agent": env.UPSTREAM_UA || "",
        },
      });
      const headers = new Headers();
      for (const name of ["content-type", "content-length", "content-range", "accept-ranges", "last-modified", "etag"]) {
        const value = audio.headers.get(name);
        if (value) headers.set(name, value);
      }
      headers.set("access-control-allow-origin", "*");
      headers.set("cache-control", "no-store");
      if (!headers.has("content-type")) headers.set("content-type", "audio/flac");
      return new Response(request.method === "HEAD" ? null : audio.body, { status: audio.status, headers });
    }

    const resolved = await upstreamStream(env, trackId);
    if (resolved.error) return json({ error: resolved.error, detail: resolved.detail }, resolved.status);
    const body = {
      url: resolved.url,
      format: resolved.format || "flac",
      quality: resolved.quality || "lossless",
      audioQuality: resolved.quality || "lossless",
      codec: resolved.codec || "flac",
      container: "flac",
      // What the URL points at: a plain file, not an HLS or DASH manifest, and
      // no DRM — the addon protocol asks for both to be stated up front.
      manifest: "none",
      encrypted: false,
      mimeType: "audio/flac",
    };
    if (resolved.sampleRate) body.sampleRate = resolved.sampleRate;
    if (resolved.bitDepth) body.bitDepth = resolved.bitDepth;
    if (resolved.bitrate) body.bitrate = resolved.bitrate;
    if (env.PROXY_AUDIO === "1") body.url = `${url.origin}${pathKey ? `/${encodeURIComponent(pathKey)}` : ""}/audio/${encodeURIComponent(trackId)}`;
    return json(body);
  },
};
