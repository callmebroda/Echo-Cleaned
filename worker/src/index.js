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
const ROUTES = new Set(["manifest.json", "search", "stream", "audio", "health"]);

/** Requests one IP may make a minute before the worker answers 429. */
const RATE_LIMIT = 60;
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

async function upstreamStream(env, id) {
  const base = env.UPSTREAM_URL || "https://data.kouzu.in/api/v1/stream/lossless";
  const url = new URL(base);
  url.searchParams.set("id", id);
  const response = await fetch(url.toString(), {
    headers: {
      apiKey: env.UPSTREAM_KEY || "",
      "User-Agent": env.UPSTREAM_UA || "",
      accept: "application/json, */*",
    },
    redirect: "manual",
  });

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

/** Search rows out of an innertube search response. */
function parseSearch(body) {
  const rows = [];
  const visit = (node) => {
    if (Array.isArray(node)) {
      node.forEach(visit);
      return;
    }
    if (!node || typeof node !== "object") return;
    if (node.musicResponsiveListItemRenderer) {
      const item = node.musicResponsiveListItemRenderer;
      const title = textRuns(item.flexColumns?.[0]).join("");
      const second = textRuns(item.flexColumns?.[1]);
      const artist = (second[0] || "").trim();
      const durationText = second.find((t) => /^\d{1,2}(:\d{2}){1,2}$/.test(t.trim()));
      let duration = null;
      if (durationText) {
        duration = durationText
          .trim()
          .split(":")
          .reduce((total, part) => total * 60 + Number(part), 0);
      }
      const thumbs = item.thumbnail?.musicThumbnailRenderer?.thumbnail?.thumbnails || [];
      const artwork = thumbs.length ? thumbs[thumbs.length - 1].url.split("?")[0] : null;
      const videoId =
        item.overlay?.musicItemThumbnailOverlayRenderer?.content?.musicPlayButtonRenderer
          ?.playNavigationEndpoint?.watchEndpoint?.videoId ||
        item.flexColumns?.[0]?.musicResponsiveListItemFlexColumnRenderer?.text?.runs?.[0]
          ?.navigationEndpoint?.watchEndpoint?.videoId ||
        item.playlistItemData?.videoId ||
        null;
      const isSong =
        item.musicItemThumbnailOverlayRenderer !== undefined ||
        item.flexColumns?.length === 2;
      if (videoId && title && duration && isSong) {
        rows.push({
          id: videoId,
          title,
          artist,
          album: "",
          duration,
          artworkURL: artwork,
          format: "flac",
          audioQuality: "lossless",
        });
      }
    }
    Object.values(node).forEach(visit);
  };
  visit(body);
  return rows;
}

async function search(env, query, limit = 20) {
  const key = env.INNERTUBE_KEY;
  if (!key) return { error: "INNERTUBE_KEY is not set", status: 500 };
  const version = env.INNERTUBE_VERSION || "1.20240101.01.00";
  const endpoint = `https://music.youtube.com/youtubei/v1/search?prettyPrint=false&key=${encodeURIComponent(key)}`;
  const response = await fetch(endpoint, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "accept-language": "en-US,en;q=0.9",
      origin: "https://music.youtube.com",
      referer: "https://music.youtube.com/",
    },
    body: JSON.stringify({
      context: {
        client: {
          clientName: env.INNERTUBE_CLIENT || "WEB_REMIX",
          clientVersion: version,
          hl: "en",
          gl: "US",
        },
      },
      query,
    }),
  });
  if (!response.ok) return { error: `search upstream answered ${response.status}`, status: 502 };
  const body = await response.json().catch(() => null);
  if (!body) return { error: "search upstream answered with something that is not JSON", status: 502 };
  return { tracks: parseSearch(body).slice(0, limit), status: 200 };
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
    const presented = headerKey(request) || pathKey || url.searchParams.get("key");
    if (!sameKey(presented, env.ADDON_KEY)) {
      return json({ error: "unauthorized" }, 401, { "www-authenticate": "Bearer" });
    }

    const route = rest[0] || "";
    const tail = rest.slice(1).join("/");

    if (route === "health") return json({ ok: true });

    if (route === "manifest.json") return json(MANIFEST);

    if (route === "search") {
      const query = (url.searchParams.get("q") || "").trim();
      if (!query) return json({ tracks: [] });
      const found = await search(env, query);
      if (found.error) return json({ error: found.error, tracks: [] }, found.status);
      return json({ tracks: found.tracks });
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
      mimeType: "audio/flac",
    };
    if (resolved.sampleRate) body.sampleRate = resolved.sampleRate;
    if (resolved.bitDepth) body.bitDepth = resolved.bitDepth;
    if (resolved.bitrate) body.bitrate = resolved.bitrate;
    if (env.PROXY_AUDIO === "1") body.url = `${url.origin}${pathKey ? `/${encodeURIComponent(pathKey)}` : ""}/audio/${encodeURIComponent(trackId)}`;
    return json(body);
  },
};
