/**
 * Destiny TG Portal — Unified Edge Media Worker (Phase 3)
 *
 * Required Worker Secret / Env Var:
 *   STREAM_SECRET   -> Must match the Worker's `signing_secret` in Destiny Worker Pool
 *
 * Optional Worker Secrets / Env Vars:
 *   TG_BOT_TOKEN    -> Dedicated Bot Token for /tg route (Telegram files <= 20 MB)
 *   MAX_WINDOW_MB   -> Hard upper cap for HTTP 206 slice window (default: 8)
 */

const WORKER_VERSION = 1;
const DEFAULT_WINDOW_BYTES = 4 * 1024 * 1024; // 4 MB
const TG_PATH_CACHE_TTL_SEC = 2700; // 45 min (TG file_path lasts ~1 hr)

let _isolateUtcDay = "";
let _isolateReqCount = 0;
let _cachedSecret = "";
let _cachedHmacKey = null;

function utcDayNow() {
  return new Date().toISOString().slice(0, 10);
}

function bumpIsolateCounter() {
  const today = utcDayNow();
  if (_isolateUtcDay !== today) {
    _isolateUtcDay = today;
    _isolateReqCount = 0;
  }
  _isolateReqCount += 1;
}

function corsHeaders(extra = {}) {
  return {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, If-Range, Content-Type, Accept, Origin",
    "Access-Control-Expose-Headers":
      "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition, X-Destiny-Worker",
    "Access-Control-Max-Age": "86400",
    "X-Destiny-Worker": `v${WORKER_VERSION}`,
    ...extra,
  };
}

function jsonResp(obj, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: corsHeaders({
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    }),
  });
}

function textError(msg, status = 400, extraHeaders = {}) {
  return new Response(msg, {
    status,
    headers: corsHeaders({
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    }),
  });
}

// ---------------------------------------------------------------------------
// HMAC-SHA256 Token Verification (Matches worker_pool.py sign_worker_token)
// ---------------------------------------------------------------------------
function b64urlToBytes(b64u) {
  const pad = "=".repeat((4 - (b64u.length % 4)) % 4);
  const b64 = b64u.replace(/-/g, "+").replace(/_/g, "/") + pad;
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function getHmacKey(secret) {
  if (_cachedHmacKey && _cachedSecret === secret) return _cachedHmacKey;
  _cachedSecret = secret;
  _cachedHmacKey = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"]
  );
  return _cachedHmacKey;
}

async function verifyToken(token, secret, expectedKind) {
  if (!secret) throw { status: 500, msg: "Worker STREAM_SECRET is not configured." };
  if (!token || typeof token !== "string") throw { status: 401, msg: "Missing stream token." };

  const dot = token.indexOf(".");
  if (dot <= 0 || dot !== token.lastIndexOf(".")) {
    throw { status: 401, msg: "Malformed stream token." };
  }

  const payloadB64 = token.slice(0, dot);
  const sigB64 = token.slice(dot + 1);

  let sigBytes;
  try {
    sigBytes = b64urlToBytes(sigB64);
  } catch {
    throw { status: 401, msg: "Invalid signature encoding." };
  }

  const key = await getHmacKey(secret);
  const valid = await crypto.subtle.verify(
    "HMAC",
    key,
    sigBytes,
    new TextEncoder().encode(payloadB64)
  );
  if (!valid) throw { status: 403, msg: "Invalid stream signature." };

  let payload;
  try {
    const raw = b64urlToBytes(payloadB64);
    payload = JSON.parse(new TextDecoder().decode(raw));
  } catch {
    throw { status: 400, msg: "Corrupt token payload." };
  }

  const nowSec = Math.floor(Date.now() / 1000);
  if (!payload || typeof payload !== "object") {
    throw { status: 400, msg: "Invalid token payload." };
  }
  if (payload.exp && nowSec > Number(payload.exp)) {
    throw { status: 403, msg: "Stream token expired." };
  }
  if (expectedKind && payload.k !== expectedKind) {
    throw { status: 403, msg: "Token route mismatch." };
  }
  return payload;
}

// ---------------------------------------------------------------------------
// URL / Header / Range Utilities
// ---------------------------------------------------------------------------
function assertSafePublicUrl(rawUrl) {
  let u;
  try {
    u = new URL(rawUrl);
  } catch {
    throw { status: 400, msg: "Invalid upstream URL." };
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") {
    throw { status: 400, msg: "Unsupported upstream scheme." };
  }
  const host = u.hostname.toLowerCase();
  if (
    host === "localhost" ||
    host === "0.0.0.0" ||
    host === "::1" ||
    host === "[::1]" ||
    host.endsWith(".local") ||
    host.endsWith(".internal") ||
    /^127\./.test(host) ||
    /^10\./.test(host) ||
    /^192\.168\./.test(host) ||
    /^169\.254\./.test(host) ||
    /^172\.(1[6-9]|2\d|3[0-1])\./.test(host)
  ) {
    throw { status: 403, msg: "Private/loopback upstream blocked." };
  }
  return u.toString();
}

function buildUpstreamHeaders(extraHeaders = {}, rangeStr = "") {
  const h = new Headers();
  const allowed = ["Cookie", "Referer", "Authorization", "User-Agent"];
  if (extraHeaders && typeof extraHeaders === "object") {
    for (const k of allowed) {
      if (extraHeaders[k]) h.set(k, String(extraHeaders[k]));
    }
  }
  if (!h.has("User-Agent")) {
    h.set(
      "User-Agent",
      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    );
  }
  if (rangeStr) h.set("Range", rangeStr);
  return h;
}

function makeContentDisposition(filename) {
  if (!filename) return "";
  const clean = String(filename).replace(/[\r\n"]/g, "_").trim();
  if (!clean) return "";
  const ascii = clean.replace(/[^\x20-\x7E]/g, "_");
  return `inline; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(clean)}`;
}

function clampWindowBytes(requestedWindow, env) {
  const maxMb = Math.max(1, Math.min(16, Number(env.MAX_WINDOW_MB || 8)));
  const maxBytes = maxMb * 1024 * 1024;
  const req = Number(requestedWindow || DEFAULT_WINDOW_BYTES);
  if (!Number.isFinite(req) || req <= 0) return DEFAULT_WINDOW_BYTES;
  return Math.max(512 * 1024, Math.min(maxBytes, Math.floor(req)));
}

/**
 * Parses HTTP Range header against a known totalSize.
 * Returns null if no Range header was sent, or { start, end, partial: true }.
 * Throws { status: 416 } on unsatisfiable ranges.
 */
function parseRangeHeader(rangeHeader, totalSize, windowBytes) {
  if (!rangeHeader || !rangeHeader.toLowerCase().startsWith("bytes=")) {
    return null;
  }
  const firstSpec = rangeHeader.slice(6).split(",")[0].trim();
  const dash = firstSpec.indexOf("-");
  if (dash === -1) throw { status: 416, msg: "Invalid Range syntax." };

  const left = firstSpec.slice(0, dash).trim();
  const right = firstSpec.slice(dash + 1).trim();

  let start;
  let end;

  if (left === "") {
    const suffix = Number(right);
    if (!Number.isInteger(suffix) || suffix <= 0) {
      throw { status: 416, msg: "Invalid suffix Range." };
    }
    start = Math.max(0, totalSize - suffix);
    end = totalSize - 1;
  } else {
    start = Number(left);
    if (!Number.isInteger(start) || start < 0 || start >= totalSize) {
      throw { status: 416, msg: "Range start out of bounds." };
    }
    if (right === "") {
      end = totalSize - 1;
    } else {
      end = Number(right);
      if (!Number.isInteger(end) || end < start) {
        throw { status: 416, msg: "Invalid Range end." };
      }
      end = Math.min(end, totalSize - 1);
    }
  }

  // Clamp response window to protect free-tier 10ms CPU & 50-subrequest budgets
  if (windowBytes > 0 && end - start + 1 > windowBytes) {
    end = Math.min(totalSize - 1, start + windowBytes - 1);
  }

  return { start, end, length: end - start + 1 };
}

// ---------------------------------------------------------------------------
// Route 1: /img — Edge-Cached Wallpaper / Poster Proxy (/api/bg)
// ---------------------------------------------------------------------------
async function handleImg(request, payload, ctx) {
  const targetUrl = assertSafePublicUrl(payload.u);
  const cacheKey = new Request(`https://destiny-img-cache.local/${encodeURIComponent(targetUrl)}`, {
    method: "GET",
  });

  try {
    const cached = await caches.default.match(cacheKey);
    if (cached) {
      const h = new Headers(cached.headers);
      h.set("X-Destiny-Cache", "HIT");
      return new Response(request.method === "HEAD" ? null : cached.body, {
        status: cached.status,
        headers: h,
      });
    }
  } catch {
    // Ignore Cache API errors on local/preview runtimes
  }

  const upstream = await fetch(targetUrl, {
    method: "GET",
    headers: buildUpstreamHeaders({ Referer: "https://www.themoviedb.org/" }),
    cf: { cacheEverything: true, cacheTtl: 86400 },
  });

  if (!upstream.ok) {
    return textError(`Upstream image returned HTTP ${upstream.status}`, upstream.status);
  }

  const respHeaders = corsHeaders({
    "Content-Type": upstream.headers.get("Content-Type") || "image/jpeg",
    "Cache-Control": "public, max-age=86400, immutable",
    "X-Destiny-Cache": "MISS",
  });
  const cl = upstream.headers.get("Content-Length");
  if (cl) respHeaders["Content-Length"] = cl;

  const fullResp = new Response(upstream.body, { status: 200, headers: respHeaders });

  try {
    ctx.waitUntil(caches.default.put(cacheKey, fullResp.clone()));
  } catch {
    // Non-fatal
  }

  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers: respHeaders });
  }
  return fullResp;
}

// ---------------------------------------------------------------------------
// Route 2: /http — Signed Direct HTTP Range Stream (/api/direct_stream)
// ---------------------------------------------------------------------------
async function handleHttp(request, payload, env) {
  const targetUrl = assertSafePublicUrl(payload.u);
  const knownSize = Number(payload.s || 0);
  const windowBytes = clampWindowBytes(payload.w, env);
  const incomingRange = request.headers.get("Range") || "";

  let forwardRange = incomingRange;
  if (knownSize > 0 && incomingRange) {
    const parsed = parseRangeHeader(incomingRange, knownSize, windowBytes);
    if (parsed) {
      forwardRange = `bytes=${parsed.start}-${parsed.end}`;
    }
  }

  const upstream = await fetch(targetUrl, {
    method: request.method === "HEAD" ? "HEAD" : "GET",
    headers: buildUpstreamHeaders(payload.h, forwardRange),
    redirect: "follow",
  });

  const outHeaders = corsHeaders({
    "Accept-Ranges": "bytes",
    "Cache-Control": "no-store",
  });

  const upType = upstream.headers.get("Content-Type") || "";
  if (payload.m && (!upType || upType.includes("octet-stream"))) {
    outHeaders["Content-Type"] = payload.m;
  } else if (upType) {
    outHeaders["Content-Type"] = upType;
  } else {
    outHeaders["Content-Type"] = "application/octet-stream";
  }

  for (const hName of ["Content-Length", "Content-Range", "ETag", "Last-Modified"]) {
    const val = upstream.headers.get(hName);
    if (val) outHeaders[hName] = val;
  }

  const disp = makeContentDisposition(payload.n);
  if (disp) outHeaders["Content-Disposition"] = disp;

  return new Response(request.method === "HEAD" ? null : upstream.body, {
    status: upstream.status,
    headers: outHeaders,
  });
}

// ---------------------------------------------------------------------------
// Route 3: /vmap — Virtual Byte-Map Streamer (Single, .001 Splits, Stored ZIP)
// ---------------------------------------------------------------------------
function mapVirtualRangeToSegments(parts, innerOffset, vStart, vEnd) {
  const absStart = innerOffset + vStart;
  const absEnd = innerOffset + vEnd;
  const segments = [];
  let cursor = 0;

  for (let i = 0; i < parts.length; i++) {
    const p = parts[i];
    const partLen = Number(p.l || 0);
    if (partLen <= 0) continue;

    const partStart = cursor;
    const partEnd = cursor + partLen - 1;
    cursor += partLen;

    if (partEnd < absStart) continue;
    if (partStart > absEnd) break;

    const localStart = Math.max(absStart, partStart) - partStart;
    const localEnd = Math.min(absEnd, partEnd) - partStart;
    segments.push({
      url: assertSafePublicUrl(p.u),
      headers: p.h || {},
      partLen,
      localStart,
      localEnd,
      expectedLen: localEnd - localStart + 1,
    });
  }

  return segments;
}

async function handleVmap(request, payload, env) {
  const totalSize = Number(payload.s || 0);
  const innerOffset = Number(payload.o || 0);
  const parts = Array.isArray(payload.p) ? payload.p : [];

  if (totalSize <= 0 || innerOffset < 0 || parts.length === 0 || parts.length > 40) {
    return textError("Invalid virtual byte-map payload.", 400);
  }

  const windowBytes = clampWindowBytes(payload.w, env);
  const incomingRange = request.headers.get("Range") || "";

  const baseHeaders = corsHeaders({
    "Accept-Ranges": "bytes",
    "Content-Type": payload.m || "application/octet-stream",
    "Cache-Control": "no-store",
  });
  const disp = makeContentDisposition(payload.n);
  if (disp) baseHeaders["Content-Disposition"] = disp;

  // HEAD request: answer instantly with 0 upstream subrequests
  if (request.method === "HEAD") {
    if (incomingRange) {
      const parsed = parseRangeHeader(incomingRange, totalSize, windowBytes);
      return new Response(null, {
        status: 206,
        headers: {
          ...baseHeaders,
          "Content-Range": `bytes ${parsed.start}-${parsed.end}/${totalSize}`,
          "Content-Length": String(parsed.length),
        },
      });
    }
    return new Response(null, {
      status: 200,
      headers: {
        ...baseHeaders,
        "Content-Length": String(totalSize),
      },
    });
  }

  let vStart = 0;
  let vEnd = totalSize - 1;
  let status = 200;

  if (incomingRange) {
    const parsed = parseRangeHeader(incomingRange, totalSize, windowBytes);
    vStart = parsed.start;
    vEnd = parsed.end;
    status = 206;
  }

  const expectedTotal = vEnd - vStart + 1;
  const segments = mapVirtualRangeToSegments(parts, innerOffset, vStart, vEnd);
  const mappedTotal = segments.reduce((acc, seg) => acc + seg.expectedLen, 0);

  if (segments.length === 0 || mappedTotal !== expectedTotal) {
    return textError("Virtual byte-map range exceeds available parts.", 416, {
      "Content-Range": `bytes */${totalSize}`,
    });
  }

  const respHeaders = {
    ...baseHeaders,
    "Content-Length": String(expectedTotal),
  };
  if (status === 206) {
    respHeaders["Content-Range"] = `bytes ${vStart}-${vEnd}/${totalSize}`;
  }

  // Fast path: single segment -> direct zero-copy stream pass-through
  if (segments.length === 1) {
    const seg = segments[0];
    const upResp = await fetch(seg.url, {
      method: "GET",
      headers: buildUpstreamHeaders(seg.headers, `bytes=${seg.localStart}-${seg.localEnd}`),
      redirect: "follow",
    });

    if (upResp.status === 206 || (upResp.status === 200 && seg.localStart === 0 && seg.expectedLen === seg.partLen)) {
      return new Response(upResp.body, { status, headers: respHeaders });
    }
    if (upResp.status === 200 && seg.localStart === 0 && upResp.body) {
      // Upstream ignored Range on byte 0; cap exact byte count so Content-Length matches
      return new Response(sliceReadableStream(upResp.body, seg.expectedLen), {
        status,
        headers: respHeaders,
      });
    }
    return textError(`Upstream part failed with HTTP ${upResp.status}`, 502);
  }

  // Multi-part path: stream segments sequentially with ~64 KB peak RAM
  let activeReader = null;
  let cancelled = false;

  const stitchedStream = new ReadableStream({
    async start(controller) {
      try {
        for (const seg of segments) {
          if (cancelled) break;

          const upResp = await fetch(seg.url, {
            method: "GET",
            headers: buildUpstreamHeaders(seg.headers, `bytes=${seg.localStart}-${seg.localEnd}`),
            redirect: "follow",
          });

          const okRange =
            upResp.status === 206 ||
            (upResp.status === 200 && seg.localStart === 0);

          if (!okRange || !upResp.body) {
            throw new Error(`Part returned HTTP ${upResp.status}`);
          }

          let remaining = seg.expectedLen;
          activeReader = upResp.body.getReader();

          while (remaining > 0 && !cancelled) {
            const { done, value } = await activeReader.read();
            if (done) break;
            if (!value || value.byteLength === 0) continue;

            if (value.byteLength <= remaining) {
              controller.enqueue(value);
              remaining -= value.byteLength;
            } else {
              controller.enqueue(value.subarray(0, remaining));
              remaining = 0;
              await activeReader.cancel().catch(() => {});
              break;
            }
          }

          activeReader = null;
          if (remaining > 0 && !cancelled) {
            throw new Error("Upstream part ended prematurely.");
          }
        }
        if (!cancelled) controller.close();
      } catch (err) {
        if (activeReader) {
          try {
            await activeReader.cancel();
          } catch {}
          activeReader = null;
        }
        if (!cancelled) controller.error(err);
      }
    },
    async cancel() {
      cancelled = true;
      if (activeReader) {
        try {
          await activeReader.cancel();
        } catch {}
        activeReader = null;
      }
    },
  });

  return new Response(stitchedStream, { status, headers: respHeaders });
}

function sliceReadableStream(sourceStream, maxBytes) {
  let remaining = maxBytes;
  let reader = null;
  return new ReadableStream({
    async start(controller) {
      reader = sourceStream.getReader();
      try {
        while (remaining > 0) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value || value.byteLength === 0) continue;
          if (value.byteLength <= remaining) {
            controller.enqueue(value);
            remaining -= value.byteLength;
          } else {
            controller.enqueue(value.subarray(0, remaining));
            remaining = 0;
            await reader.cancel().catch(() => {});
            break;
          }
        }
        controller.close();
      } catch (err) {
        controller.error(err);
      }
    },
    async cancel() {
      if (reader) await reader.cancel().catch(() => {});
    },
  });
}

// ---------------------------------------------------------------------------
// Route 4: /tg — Signed Telegram Bot API Stream (<= 20 MB, Cached file_path)
// ---------------------------------------------------------------------------
async function resolveTelegramFilePath(fileId, botToken, ctx) {
  const cacheKey = new Request(
    `https://destiny-tg-path.local/${encodeURIComponent(fileId)}`,
    { method: "GET" }
  );

  try {
    const cached = await caches.default.match(cacheKey);
    if (cached) {
      const data = await cached.json();
      if (data && data.file_path) return data;
    }
  } catch {
    // Cache miss or unavailable
  }

  const apiUrl = `https://api.telegram.org/bot${botToken}/getFile?file_id=${encodeURIComponent(fileId)}`;
  const res = await fetch(apiUrl, { method: "GET" });
  if (!res.ok) {
    throw { status: 502, msg: `Telegram getFile HTTP ${res.status}` };
  }
  const data = await res.json();
  if (!data || !data.ok || !data.result || !data.result.file_path) {
    throw { status: 404, msg: "Telegram file_path unavailable (file may exceed 20 MB)." };
  }

  const info = {
    file_path: data.result.file_path,
    file_size: Number(data.result.file_size || 0),
  };

  try {
    ctx.waitUntil(
      caches.default.put(
        cacheKey,
        new Response(JSON.stringify(info), {
          headers: {
            "Content-Type": "application/json",
            "Cache-Control": `public, max-age=${TG_PATH_CACHE_TTL_SEC}`,
          },
        })
      )
    );
  } catch {
    // Non-fatal
  }

  return info;
}

async function handleTg(request, payload, env, ctx) {
  const botToken = String(env.TG_BOT_TOKEN || "").trim();
  if (!botToken) {
    return textError("Worker TG_BOT_TOKEN is not configured.", 503);
  }
  const fid = String(payload.fid || "").trim();
  if (!fid) return textError("Missing Telegram file_id.", 400);

  const info = await resolveTelegramFilePath(fid, botToken, ctx);
  const totalSize = Number(payload.s || info.file_size || 0);
  const windowBytes = clampWindowBytes(payload.w, env);
  const incomingRange = request.headers.get("Range") || "";

  let forwardRange = incomingRange;
  if (totalSize > 0 && incomingRange) {
    const parsed = parseRangeHeader(incomingRange, totalSize, windowBytes);
    if (parsed) forwardRange = `bytes=${parsed.start}-${parsed.end}`;
  }

  const fileUrl = `https://api.telegram.org/file/bot${botToken}/${info.file_path}`;
  const upResp = await fetch(fileUrl, {
    method: request.method === "HEAD" ? "HEAD" : "GET",
    headers: forwardRange ? { Range: forwardRange } : undefined,
  });

  if (!upResp.ok && upResp.status !== 206) {
    return textError(`Telegram file stream returned HTTP ${upResp.status}`, 502);
  }

  const outHeaders = corsHeaders({
    "Accept-Ranges": "bytes",
    "Content-Type": payload.m || upResp.headers.get("Content-Type") || "application/octet-stream",
    "Cache-Control": "no-store",
  });
  for (const hName of ["Content-Length", "Content-Range"]) {
    const val = upResp.headers.get(hName);
    if (val) outHeaders[hName] = val;
  }
  const disp = makeContentDisposition(payload.n);
  if (disp) outHeaders["Content-Disposition"] = disp;

  return new Response(request.method === "HEAD" ? null : upResp.body, {
    status: upResp.status,
    headers: outHeaders,
  });
}

// ---------------------------------------------------------------------------
// Main Worker Entrypoint
// ---------------------------------------------------------------------------
export default {
  async fetch(request, env, ctx) {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return textError("Method not allowed.", 405);
    }

    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    // Health check (does not bump request usage counter)
    if (path === "/" || path === "/health") {
      const today = utcDayNow();
      if (_isolateUtcDay !== today) {
        _isolateUtcDay = today;
        _isolateReqCount = 0;
      }
      return jsonResp({
        ok: true,
        service: "destiny-edge-worker",
        version: WORKER_VERSION,
        utc_day: today,
        requests: _isolateReqCount,
        has_secret: Boolean(env.STREAM_SECRET),
        has_tg_bot: Boolean(env.TG_BOT_TOKEN),
        quota_exceeded: false,
      });
    }

    bumpIsolateCounter();

    const routeKindMap = {
      "/img": "img",
      "/http": "http",
      "/vmap": "vmap",
      "/tg": "tg",
    };
    const kind = routeKindMap[path];
    if (!kind) {
      return textError("Not found.", 404);
    }

    try {
      const token = url.searchParams.get("t") || "";
      const payload = await verifyToken(token, String(env.STREAM_SECRET || ""), kind);

      if (kind === "img") return await handleImg(request, payload, ctx);
      if (kind === "http") return await handleHttp(request, payload, env);
      if (kind === "vmap") return await handleVmap(request, payload, env);
      if (kind === "tg") return await handleTg(request, payload, env, ctx);
      return textError("Not found.", 404);
    } catch (err) {
      const status = Number(err && err.status) || 500;
      const msg = (err && err.msg) || "Edge worker internal error.";
      const extra =
        status === 416 && err && err.totalSize
          ? { "Content-Range": `bytes */${err.totalSize}` }
          : {};
      return textError(msg, status, extra);
    }
  },
};
