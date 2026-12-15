import { TgStreamDO, Env } from "./tg_stream_do";

export { TgStreamDO };

const WORKER_VERSION = 2;
const DEFAULT_WINDOW_BYTES = 4 * 1024 * 1024; // 4 MB

let _isolateUtcDay = "";
let _isolateReqCount = 0;
let _cachedSecret = "";
let _cachedHmacKey: CryptoKey | null = null;

function utcDayNow(): string {
  return new Date().toISOString().slice(0, 10);
}

function bumpCounter() {
  const today = utcDayNow();
  if (_isolateUtcDay !== today) {
    _isolateUtcDay = today;
    _isolateReqCount = 0;
  }
  _isolateReqCount += 1;
}

function corsHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, If-Range, Content-Type, Accept, Origin",
    "Access-Control-Expose-Headers":
      "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition, X-Destiny-Worker",
    "Access-Control-Max-Age": "86400",
    "X-Destiny-Worker": `v${WORKER_VERSION}-mtproto-do`,
    ...extra,
  };
}

function b64urlToBytes(b64u: string): Uint8Array {
  const pad = "=".repeat((4 - (b64u.length % 4)) % 4);
  const b64 = b64u.replace(/-/g, "+").replace(/_/g, "/") + pad;
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function getHmacKey(secret: string): Promise<CryptoKey> {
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

async function verifyToken(token: string, secret: string, expectedKind: string): Promise<any> {
  if (!secret) throw { status: 500, msg: "Worker STREAM_SECRET is not configured." };
  if (!token) throw { status: 401, msg: "Missing stream token." };
  const dot = token.indexOf(".");
  if (dot <= 0 || dot !== token.lastIndexOf(".")) throw { status: 401, msg: "Malformed token." };

  const payloadB64 = token.slice(0, dot);
  const sigBytes = b64urlToBytes(token.slice(dot + 1));
  const key = await getHmacKey(secret);
  const ok = await crypto.subtle.verify("HMAC", key, sigBytes, new TextEncoder().encode(payloadB64));
  if (!ok) throw { status: 403, msg: "Invalid signature." };

  const payload = JSON.parse(new TextDecoder().decode(b64urlToBytes(payloadB64)));
  const nowSec = Math.floor(Date.now() / 1000);
  if (payload.exp && nowSec > Number(payload.exp)) throw { status: 403, msg: "Token expired." };
  if (expectedKind && payload.k !== expectedKind) throw { status: 403, msg: "Route mismatch." };
  return payload;
}

function clampWindowBytes(requested: any, env: Env): number {
  const maxMb = Math.max(1, Math.min(16, Number(env.MAX_WINDOW_MB || 4)));
  const maxBytes = maxMb * 1024 * 1024;
  const req = Number(requested || DEFAULT_WINDOW_BYTES);
  if (!Number.isFinite(req) || req <= 0) return DEFAULT_WINDOW_BYTES;
  return Math.max(512 * 1024, Math.min(maxBytes, Math.floor(req)));
}

function parseRange(rangeHeader: string, totalSize: number, windowBytes: number) {
  if (!rangeHeader || !rangeHeader.toLowerCase().startsWith("bytes=")) return null;
  const spec = rangeHeader.slice(6).split(",")[0].trim();
  const dash = spec.indexOf("-");
  if (dash === -1) throw { status: 416, msg: "Invalid Range." };

  const left = spec.slice(0, dash).trim();
  const right = spec.slice(dash + 1).trim();
  let start = 0;
  let end = totalSize - 1;

  if (left === "") {
    const suffix = Number(right);
    if (!Number.isInteger(suffix) || suffix <= 0) throw { status: 416, msg: "Invalid suffix Range." };
    start = Math.max(0, totalSize - suffix);
  } else {
    start = Number(left);
    if (!Number.isInteger(start) || start < 0 || start >= totalSize) {
      throw { status: 416, msg: "Range start out of bounds." };
    }
    if (right !== "") {
      end = Math.min(totalSize - 1, Number(right));
      if (!Number.isInteger(end) || end < start) throw { status: 416, msg: "Invalid Range end." };
    }
  }

  if (windowBytes > 0 && end - start + 1 > windowBytes) {
    end = Math.min(totalSize - 1, start + windowBytes - 1);
  }
  return { start, end, length: end - start + 1 };
}

async function handleTgMtproto(request: Request, payload: any, env: Env): Promise<Response> {
  const chatId = payload.cid;
  const messageId = Number(payload.mid || 0);
  const totalSize = Number(payload.s || 0);
  if (!chatId || !messageId || totalSize <= 0) {
    return new Response("Invalid MTProto token payload (need cid, mid, s).", {
      status: 400,
      headers: corsHeaders(),
    });
  }

  const windowBytes = clampWindowBytes(payload.w, env);
  const rangeHdr = request.headers.get("Range") || "";
  const parsed = rangeHdr ? parseRange(rangeHdr, totalSize, windowBytes) : null;

  const start = parsed ? parsed.start : 0;
  const end = parsed ? parsed.end : Math.min(totalSize - 1, windowBytes - 1);
  const status: 200 | 206 = parsed ? 206 : 200;

  if (request.method === "HEAD") {
    const h: Record<string, string> = {
      "Content-Type": payload.m || "application/octet-stream",
      "Accept-Ranges": "bytes",
      "Content-Length": String(parsed ? parsed.length : totalSize),
    };
    if (parsed) h["Content-Range"] = `bytes ${parsed.start}-${parsed.end}/${totalSize}`;
    return new Response(null, { status, headers: corsHeaders(h) });
  }

  // Pin each file's requests to a consistent bot Durable Object slot
  const botTokens = String(env.TG_BOT_TOKENS || "").split(",").map((s) => s.trim()).filter(Boolean);
  const slotCount = Math.max(1, botTokens.length);
  const botIndex = Math.abs(messageId) % slotCount;
  const doId = env.TG_STREAM_DO.idFromName(`tg-bot-slot-${botIndex}`);
  const stub = env.TG_STREAM_DO.get(doId);

  return await stub.fetch("https://do.internal/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      botIndex,
      chatId,
      messageId,
      start,
      end,
      totalSize,
      mime: payload.m || "",
      filename: payload.n || "",
      status,
    }),
  });
}

async function handleImg(request: Request, payload: any, ctx: ExecutionContext): Promise<Response> {
  const upstream = await fetch(String(payload.u), {
    method: request.method === "HEAD" ? "HEAD" : "GET",
    headers: { Referer: "https://www.themoviedb.org/" },
    cf: { cacheEverything: true, cacheTtl: 86400 },
  });
  return new Response(request.method === "HEAD" ? null : upstream.body, {
    status: upstream.status,
    headers: corsHeaders({
      "Content-Type": upstream.headers.get("Content-Type") || "image/jpeg",
      "Cache-Control": "public, max-age=86400, immutable",
    }),
  });
}

async function handleHttp(request: Request, payload: any, env: Env): Promise<Response> {
  const incomingRange = request.headers.get("Range") || "";
  const knownSize = Number(payload.s || 0);
  const windowBytes = clampWindowBytes(payload.w, env);
  let forwardRange = incomingRange;
  if (knownSize > 0 && incomingRange) {
    const p = parseRange(incomingRange, knownSize, windowBytes);
    if (p) forwardRange = `bytes=${p.start}-${p.end}`;
  }
  const headers = new Headers(payload.h || {});
  if (forwardRange) headers.set("Range", forwardRange);

  const up = await fetch(String(payload.u), {
    method: request.method === "HEAD" ? "HEAD" : "GET",
    headers,
    redirect: "follow",
  });
  const out = corsHeaders({
    "Accept-Ranges": "bytes",
    "Content-Type": payload.m || up.headers.get("Content-Type") || "application/octet-stream",
    "Cache-Control": "no-store",
  });
  for (const k of ["Content-Length", "Content-Range"]) {
    const v = up.headers.get(k);
    if (v) out[k] = v;
  }
  return new Response(request.method === "HEAD" ? null : up.body, { status: up.status, headers: out });
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed.", { status: 405, headers: corsHeaders() });
    }

    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (path === "/" || path === "/health") {
      const today = utcDayNow();
      if (_isolateUtcDay !== today) {
        _isolateUtcDay = today;
        _isolateReqCount = 0;
      }
      const botCount = String(env.TG_BOT_TOKENS || "").split(",").filter((s) => s.trim()).length;
      return new Response(
        JSON.stringify({
          ok: true,
          service: "destiny-edge-worker",
          mode: "mtproto-sqlite-do",
          version: WORKER_VERSION,
          utc_day: today,
          requests: _isolateReqCount,
          has_secret: Boolean(env.STREAM_SECRET),
          has_mtproto: Boolean(env.TG_API_ID && env.TG_API_HASH && botCount > 0),
          bot_slots: botCount,
          quota_exceeded: false,
        }),
        { status: 200, headers: corsHeaders({ "Content-Type": "application/json" }) }
      );
    }

    bumpCounter();
    const kindMap: Record<string, string> = {
      "/img": "img",
      "/http": "http",
      "/tg": "tg",
    };
    const kind = kindMap[path];
    if (!kind) return new Response("Not found.", { status: 404, headers: corsHeaders() });

    try {
      const token = url.searchParams.get("t") || "";
      const payload = await verifyToken(token, String(env.STREAM_SECRET || ""), kind);
      if (kind === "img") return await handleImg(request, payload, ctx);
      if (kind === "http") return await handleHttp(request, payload, env);
      if (kind === "tg") return await handleTgMtproto(request, payload, env);
      return new Response("Not found.", { status: 404, headers: corsHeaders() });
    } catch (err: any) {
      return new Response(err?.msg || "Worker error.", {
        status: Number(err?.status) || 500,
        headers: corsHeaders(),
      });
    }
  },
};
