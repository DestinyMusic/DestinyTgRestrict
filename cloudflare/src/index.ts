import { TgStreamDO, Env, TgPartTuple, SyncedBotConfig } from "./tg_stream_do";

export { TgStreamDO };

const WORKER_VERSION = 4;
const DEFAULT_WINDOW_BYTES = 16 * 1024 * 1024; // 16 MB default Range window
const EDGE_CACHE_MAX_BYTES = 1024 * 1024; // Edge-cache <= 1 MB header/tail probes
const MAX_PARALLEL_RANGE_BYTES = 128 * 1024 * 1024; // Free-tier safe: <= 32 slices (stays under 50 subrequest cap)
const MIN_SLICE_BYTES = 1 * 1024 * 1024; // 1 MB aligned with Telegram chunk size
const MAX_SLICE_BYTES = 4 * 1024 * 1024; // Caps prefetch RAM at <= 12 MB (3 x 4 MB)
const SYNC_MAX_AGE_SEC = 300;
const CFG_CACHE_TTL_MS = 5 * 60 * 1000; // 5 min isolate RAM cache for synced bot config

const DO_ATTEMPT_TIMEOUT_MS = 14000;
const SLOT_FAIL_COOLDOWN_MS = 20_000;

let _isolateUtcDay = "";
let _isolateReqCount = 0;
let _cachedSecret = "";
let _cachedHmacKey: CryptoKey | null = null;
let _cachedBotCfg: { cfg: ResolvedBotConfig; expiresAt: number } | null = null;
const _slotCooldownUntil = new Map<number, number>();
let _doQuotaExceededUntil = 0;

function checkDoQuotaError(errOrMsg: unknown): boolean {
  const txt = String((errOrMsg as any)?.message || errOrMsg || "");
  if (txt.includes("Exceeded allowed duration") || txt.includes("Durable Objects free tier")) {
    _doQuotaExceededUntil = Date.now() + 10 * 60 * 1000;
    return true;
  }
  return false;
}

interface ResolvedBotConfig {
  apiId: number;
  apiHash: string;
  bots: string[];
  portalUrl: string;
  source: "synced" | "env" | "none";
}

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
    "Access-Control-Allow-Methods": "GET, HEAD, POST, PROPFIND, OPTIONS",
    "Access-Control-Allow-Headers": "Range, If-Range, Authorization, Depth, Content-Type, Accept, Origin",
    "Access-Control-Expose-Headers":
      "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition, X-Destiny-Worker, X-Destiny-Parallel, X-Destiny-Cache",
    "Access-Control-Max-Age": "86400",
    "X-Destiny-Worker": `v${WORKER_VERSION}-mtproto-do`,
    ...extra,
  };
}

function contentDispositionHeader(filename: string): string | null {
  const clean = String(filename || "").replace(/[\r\n"]/g, "_").trim();
  if (!clean) return null;
  const ascii = clean.replace(/[^\x20-\x7E]/g, "_");
  return `inline; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(clean)}`;
}

function b64urlToBytes(b64u: string): Uint8Array<ArrayBuffer> {
  const pad = "=".repeat((4 - (b64u.length % 4)) % 4);
  const b64 = b64u.replace(/-/g, "+").replace(/_/g, "/") + pad;
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function hexToBytes(hex: string): Uint8Array<ArrayBuffer> | null {
  const clean = String(hex || "").trim().toLowerCase();
  if (!clean || clean.length % 2 !== 0 || !/^[0-9a-f]+$/.test(clean)) return null;
  const out = new Uint8Array(clean.length / 2);
  for (let i = 0; i < out.length; i++) {
    out[i] = parseInt(clean.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function bytesToHex(buf: ArrayBuffer): string {
  return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function getHmacKey(secret: string): Promise<CryptoKey> {
  if (_cachedHmacKey && _cachedSecret === secret) return _cachedHmacKey;
  _cachedSecret = secret;
  _cachedHmacKey = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify", "sign"]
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

async function verifySignedSyncRequest(
  secret: string,
  method: string,
  path: string,
  bodyStr: string,
  ts: string,
  sigHex: string
): Promise<boolean> {
  if (!secret || !ts || !sigHex) return false;
  const tsNum = Number(ts);
  if (!Number.isFinite(tsNum) || Math.abs(Math.floor(Date.now() / 1000) - tsNum) > SYNC_MAX_AGE_SEC) {
    return false;
  }
  const sigBytes = hexToBytes(sigHex);
  if (!sigBytes) return false;
  const key = await getHmacKey(secret);
  const msg = `${ts}\n${method.toUpperCase()} ${path}\n${bodyStr}`;
  return await crypto.subtle.verify("HMAC", key, sigBytes, new TextEncoder().encode(msg));
}

function getLocationHint(env: Env): DurableObjectLocationHint {
  return ((env.DO_LOCATION_HINT || "apac").trim() || "apac") as DurableObjectLocationHint;
}

function getConfigHubStub(env: Env): DurableObjectStub<TgStreamDO> {
  const id = env.TG_STREAM_DO.idFromName("tg-config-hub");
  return env.TG_STREAM_DO.get(id, { locationHint: getLocationHint(env) });
}

function envFallbackBotConfig(env: Env): ResolvedBotConfig {
  const apiId = Number(env.TG_API_ID || 0);
  const apiHash = String(env.TG_API_HASH || "").trim();
  const portalUrl = String(env.PORTAL_URL || "").trim().replace(/\/+$/, "");
  const bots = String(env.TG_BOT_TOKENS || "")
    .split(",")
    .map((s) => s.trim())
    .filter((t) => t.includes(":"));
  return {
    apiId,
    apiHash,
    bots,
    portalUrl,
    source: apiId && apiHash && bots.length > 0 ? "env" : "none",
  };
}

async function resolveBotConfig(env: Env, forceRefresh = false): Promise<ResolvedBotConfig> {
  const now = Date.now();
  if (!forceRefresh && _cachedBotCfg && now < _cachedBotCfg.expiresAt) {
    return _cachedBotCfg.cfg;
  }

  const fallback = envFallbackBotConfig(env);
  let portalUrl = fallback.portalUrl;

  try {
    const hub = getConfigHubStub(env);
    const resp = await hub.fetch("https://do.internal/config/get");
    if (resp.ok) {
      const synced = (await resp.json()) as SyncedBotConfig | null;
      if (synced) {
        if (synced.portalUrl) {
          portalUrl = String(synced.portalUrl).trim().replace(/\/+$/, "");
        }
        if (Array.isArray(synced.bots) && synced.bots.length > 0) {
          const apiId = Number(synced.apiId || fallback.apiId || 0);
          const apiHash = String(synced.apiHash || fallback.apiHash || "").trim();
          if (apiId && apiHash) {
            const cfg: ResolvedBotConfig = { apiId, apiHash, bots: synced.bots, portalUrl, source: "synced" };
            _cachedBotCfg = { cfg, expiresAt: now + CFG_CACHE_TTL_MS };
            return cfg;
          }
        }
      }
    }
  } catch (err) {
    checkDoQuotaError(err);
  }

  // Optional auto-pull from portal /api/cf/config if portalUrl is known and no bots are loaded yet
  if (fallback.source === "none" && portalUrl && env.STREAM_SECRET) {
    try {
      const ts = String(Math.floor(now / 1000));
      const key = await getHmacKey(env.STREAM_SECRET);
      const sigBuf = await crypto.subtle.sign(
        "HMAC",
        key,
        new TextEncoder().encode(`${ts}\nGET /api/cf/config\n`)
      );
      const r = await fetch(`${portalUrl}/api/cf/config`, {
        headers: { "X-CF-Time": ts, "X-CF-Sig": bytesToHex(sigBuf) },
      });
      if (r.ok) {
        const data = (await r.json()) as any;
        const bots = Array.isArray(data?.bots)
          ? data.bots.map((t: any) => String(t || "").trim()).filter((t: string) => t.includes(":"))
          : [];
        const apiId = Number(data?.api_id || fallback.apiId || 0);
        const apiHash = String(data?.api_hash || fallback.apiHash || "").trim();
        if (apiId && apiHash && bots.length > 0) {
          const hub = getConfigHubStub(env);
          await hub.fetch("https://do.internal/config/set", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ apiId, apiHash, bots, portalUrl }),
          });
          const cfg: ResolvedBotConfig = { apiId, apiHash, bots, portalUrl, source: "synced" };
          _cachedBotCfg = { cfg, expiresAt: now + CFG_CACHE_TTL_MS };
          return cfg;
        }
      }
    } catch {}
  }

  const resolvedFallback: ResolvedBotConfig = { ...fallback, portalUrl };
  _cachedBotCfg = { cfg: resolvedFallback, expiresAt: now + CFG_CACHE_TTL_MS };
  return resolvedFallback;
}

async function handleApiSync(request: Request, env: Env): Promise<Response> {
  const secret = String(env.STREAM_SECRET || "");
  if (!secret) {
    return new Response(JSON.stringify({ ok: false, error: "STREAM_SECRET missing" }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    });
  }

  const bodyStr = await request.text();
  const ts = request.headers.get("X-CF-Time") || "";
  const sig = request.headers.get("X-CF-Sig") || "";
  const valid = await verifySignedSyncRequest(secret, "POST", "/api/sync", bodyStr, ts, sig);
  if (!valid) {
    return new Response(JSON.stringify({ ok: false, error: "Invalid signature" }), {
      status: 401,
      headers: { "Content-Type": "application/json" },
    });
  }

  try {
    const parsed = JSON.parse(bodyStr || "{}");
    const apiId = Number(parsed.api_id || env.TG_API_ID || 0);
    const apiHash = String(parsed.api_hash || env.TG_API_HASH || "").trim();
    const portalUrl = String(parsed.portal_url ?? parsed.portalUrl ?? env.PORTAL_URL ?? "").trim().replace(/\/+$/, "");
    const bots = Array.isArray(parsed.bots)
      ? Array.from(new Set(parsed.bots.map((t: any) => String(t || "").trim()).filter((t: string) => t.includes(":"))))
      : [];

    const hub = getConfigHubStub(env);
    const saveResp = await hub.fetch("https://do.internal/config/set", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ apiId, apiHash, bots, portalUrl }),
    });
    if (!saveResp.ok) {
      return new Response(await saveResp.text(), { status: 500 });
    }

    _cachedBotCfg = null;
    const active = await resolveBotConfig(env, true);
    return new Response(
      JSON.stringify({
        ok: true,
        source: active.source,
        bot_slots: active.bots.length,
        has_mtproto: Boolean(active.apiId && active.apiHash && active.bots.length > 0),
        has_portal_proxy: Boolean(active.portalUrl),
      }),
      { status: 200, headers: { "Content-Type": "application/json" } }
    );
  } catch (err: any) {
    return new Response(JSON.stringify({ ok: false, error: String(err?.message || err) }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }
}

function clampWindowBytes(requested: any, env: Env): number {
  const maxMb = Math.max(1, Math.min(64, Number(env.MAX_WINDOW_MB || 16)));
  const maxBytes = maxMb * 1024 * 1024;
  const req = Number(requested || DEFAULT_WINDOW_BYTES);
  if (!Number.isFinite(req) || req <= 0) return maxBytes;
  return Math.max(1024 * 1024, Math.min(maxBytes, Math.floor(req)));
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

function parseTgParts(rawParts: any): TgPartTuple[] | undefined {
  if (!Array.isArray(rawParts) || rawParts.length === 0) return undefined;
  const out: TgPartTuple[] = [];
  for (const item of rawParts) {
    if (Array.isArray(item) && item.length >= 2) {
      const mid = Number(item[0]);
      const sz = Number(item[1]);
      if (!Number.isInteger(mid) || mid <= 0 || !Number.isFinite(sz) || sz <= 0) {
        throw { status: 400, msg: "Invalid parts tuple in token." };
      }
      out.push([mid, Math.floor(sz)]);
    } else if (item && typeof item === "object") {
      const mid = Number(item.mid ?? item.msg_id ?? item.m);
      const sz = Number(item.s ?? item.size ?? item.l);
      if (!Number.isInteger(mid) || mid <= 0 || !Number.isFinite(sz) || sz <= 0) {
        throw { status: 400, msg: "Invalid parts entry in token." };
      }
      out.push([mid, Math.floor(sz)]);
    } else {
      throw { status: 400, msg: "Malformed parts list." };
    }
  }
  return out;
}

async function fetchDoSliceWithFailover(
  env: Env,
  botCfg: ResolvedBotConfig,
  baseBody: Record<string, any>,
  sliceStart: number,
  sliceEnd: number,
  primaryBotIdx: number,
  locationHint: DurableObjectLocationHint,
  signal?: AbortSignal,
  responseStatus: 200 | 206 = 206
): Promise<Response> {
  const slotCount = botCfg.bots.length;
  const now = Date.now();

  // Order slots: healthy (non-cooled-down) starting from primaryBotIdx first, then cooled-down by earliest expiry
  const healthy: number[] = [];
  const cooled: Array<{ idx: number; until: number }> = [];
  for (let a = 0; a < slotCount; a++) {
    const idx = (primaryBotIdx + a) % slotCount;
    const until = _slotCooldownUntil.get(idx) || 0;
    if (until <= now) {
      healthy.push(idx);
    } else {
      cooled.push({ idx, until });
    }
  }
  cooled.sort((a, b) => a.until - b.until);
  const order = [...healthy, ...cooled.map((c) => c.idx)].slice(0, Math.min(6, slotCount));

  let lastErr: any = null;

  for (const botIndex of order) {
    if (signal?.aborted) throw new Error("Client disconnected.");
    const doId = env.TG_STREAM_DO.idFromName(`tg-bot-v2-${botIndex}`);
    const stub = env.TG_STREAM_DO.get(doId, { locationHint });

    const attemptCtrl = new AbortController();
    const onClientAbort = () => attemptCtrl.abort();
    if (signal) signal.addEventListener("abort", onClientAbort, { once: true });
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      attemptCtrl.abort();
    }, DO_ATTEMPT_TIMEOUT_MS);

    try {
      const resp = await stub.fetch("https://do.internal/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: attemptCtrl.signal,
        body: JSON.stringify({
          ...baseBody,
          botIndex,
          apiId: botCfg.apiId,
          apiHash: botCfg.apiHash,
          botToken: botCfg.bots[botIndex],
          start: sliceStart,
          end: sliceEnd,
          status: responseStatus,
        }),
      });
      clearTimeout(timer);

      if (resp.status === 200 || resp.status === 206) {
        _slotCooldownUntil.delete(botIndex);
        return resp;
      }

      if (signal) signal.removeEventListener("abort", onClientAbort);
      const retryAfter = Number(resp.headers.get("Retry-After") || 0);
      if (resp.status === 429) {
        const cdMs = Math.max(15, Math.min(3600, retryAfter || 60)) * 1000;
        _slotCooldownUntil.set(botIndex, Date.now() + cdMs);
      } else {
        _slotCooldownUntil.set(botIndex, Date.now() + SLOT_FAIL_COOLDOWN_MS);
      }
      const errTxt = await resp.text().catch(() => "");
      lastErr = new Error(`DO slot ${botIndex} HTTP ${resp.status}: ${errTxt.slice(0, 120)}`);
    } catch (err) {
      clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onClientAbort);
      checkDoQuotaError(err);
      if (signal?.aborted) throw err;
      _slotCooldownUntil.set(botIndex, Date.now() + SLOT_FAIL_COOLDOWN_MS);
      lastErr = timedOut ? new Error(`DO slot ${botIndex} timed out (${DO_ATTEMPT_TIMEOUT_MS}ms)`) : err;
    }
  }
  throw lastErr || new Error("All parallel bot DO slots failed.");
}

function buildParallelTgResponse(
  env: Env,
  botCfg: ResolvedBotConfig,
  baseBody: Record<string, any>,
  start: number,
  end: number,
  totalSize: number,
  locationHint: DurableObjectLocationHint,
  status: 200 | 206,
  windowIdx: number
): Response {
  const slotCount = botCfg.bots.length;
  const expectedLen = end - start + 1;
  const maxBots = Math.max(1, Math.min(4, Number(env.PARALLEL_BOTS || 4)));
  const concurrency = Math.min(maxBots, slotCount);

  const rawSlice = Math.ceil(expectedLen / concurrency);
  const alignedSlice = Math.ceil(rawSlice / MIN_SLICE_BYTES) * MIN_SLICE_BYTES;
  const sliceBytes = Math.max(MIN_SLICE_BYTES, Math.min(MAX_SLICE_BYTES, alignedSlice));

  const slices: Array<{ start: number; end: number; expected: number }> = [];
  for (let pos = start; pos <= end; pos += sliceBytes) {
    const sEnd = Math.min(end, pos + sliceBytes - 1);
    slices.push({ start: pos, end: sEnd, expected: sEnd - pos + 1 });
  }

  const abortCtrl = new AbortController();
  const baseBotOffset = (Math.abs(Number(baseBody.messageId || 0)) + windowIdx * concurrency) % slotCount;

  const inFlight = new Map<number, Promise<Response | Uint8Array>>();
  let nextToLaunch = 0;
  let currentIdx = 0;
  let currentReader: ReadableStreamDefaultReader<Uint8Array> | null = null;

  const launchAhead = () => {
    while (
      !abortCtrl.signal.aborted &&
      nextToLaunch < slices.length &&
      nextToLaunch < currentIdx + concurrency
    ) {
      const idx = nextToLaunch++;
      const sl = slices[idx];
      const botIdx = (baseBotOffset + idx) % slotCount;

      const p: Promise<Response | Uint8Array> = (async () => {
        const resp = await fetchDoSliceWithFailover(
          env,
          botCfg,
          baseBody,
          sl.start,
          sl.end,
          botIdx,
          locationHint,
          abortCtrl.signal
        );
        if (idx === 0) return resp;
        const buf = new Uint8Array(await resp.arrayBuffer());
        if (buf.byteLength !== sl.expected) {
          throw new Error(`Short slice ${idx}: got ${buf.byteLength}, expected ${sl.expected}`);
        }
        return buf;
      })();

      p.catch(() => {});
      inFlight.set(idx, p);
    }
  };

  const bodyStream = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        launchAhead();

        while (!abortCtrl.signal.aborted) {
          if (currentReader) {
            const { done, value } = await currentReader.read();
            if (!done && value) {
              controller.enqueue(value);
              return;
            }
            currentReader.releaseLock();
            currentReader = null;
            inFlight.delete(currentIdx);
            currentIdx += 1;
            launchAhead();
            continue;
          }

          if (currentIdx >= slices.length) {
            controller.close();
            return;
          }

          const ready = await inFlight.get(currentIdx)!;
          if (abortCtrl.signal.aborted) {
            if (ready instanceof Response) ready.body?.cancel().catch(() => {});
            controller.close();
            return;
          }

          if (ready instanceof Response) {
            if (!ready.body) throw new Error("Empty DO stream body.");
            currentReader = ready.body.getReader();
            continue;
          }

          inFlight.delete(currentIdx);
          currentIdx += 1;
          launchAhead();
          controller.enqueue(ready);
          return;
        }
      } catch (err) {
        abortCtrl.abort();
        if (currentReader) {
          currentReader.cancel().catch(() => {});
          currentReader = null;
        }
        controller.error(err);
      }
    },
    cancel() {
      abortCtrl.abort();
      if (currentReader) {
        currentReader.cancel().catch(() => {});
        currentReader = null;
      }
      for (const p of inFlight.values()) {
        p.then((r) => {
          if (r instanceof Response) r.body?.cancel().catch(() => {});
        }).catch(() => {});
      }
      inFlight.clear();
    },
  });

  const headers: Record<string, string> = {
    "Content-Type": baseBody.mime || "application/octet-stream",
    "Accept-Ranges": "bytes",
    "Content-Length": String(expectedLen),
    "Cache-Control": "private, max-age=3600",
    "X-Destiny-Parallel": `${concurrency}x${Math.round(sliceBytes / (1024 * 1024))}MB`,
  };
  if (status === 206) {
    headers["Content-Range"] = `bytes ${start}-${end}/${totalSize}`;
  }
  const cd = contentDispositionHeader(baseBody.filename || "");
  if (cd) headers["Content-Disposition"] = cd;

  return new Response(bodyStream, { status, headers: corsHeaders(headers) });
}

async function handleTgMtproto(
  request: Request,
  payload: any,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  const chatId = payload.cid;
  const messageId = Number(payload.mid || 0);
  const totalSize = Number(payload.s || 0);
  const innerOffset = Math.max(0, Math.floor(Number(payload.o || 0)));
  const compMethod = Number(payload.z || 0);
  const compSize = Math.max(0, Math.floor(Number(payload.cs || 0)));
  const parts = parseTgParts(payload.p);

  if (!chatId || !messageId || totalSize <= 0) {
    return new Response("Invalid MTProto token payload (need cid, mid, s).", {
      status: 400,
      headers: corsHeaders(),
    });
  }
  if (compMethod !== 0 && compMethod !== 8) {
    return new Response("Unsupported ZIP compression method.", { status: 400, headers: corsHeaders() });
  }
  if (compMethod === 8 && compSize <= 0) {
    return new Response("Missing compressed size for DEFLATE entry.", { status: 400, headers: corsHeaders() });
  }

  const windowBytes = compMethod === 8 ? 0 : clampWindowBytes(payload.w, env);
  const rangeHdr = request.headers.get("Range") || "";
  const parsed = rangeHdr ? parseRange(rangeHdr, totalSize, windowBytes) : null;

  const start = parsed ? parsed.start : 0;
  const end = parsed ? parsed.end : totalSize - 1;
  const expectedLen = end - start + 1;
  const status: 200 | 206 = parsed ? 206 : 200;

  if (request.method === "HEAD") {
    const h: Record<string, string> = {
      "Content-Type": payload.m || "application/octet-stream",
      "Accept-Ranges": "bytes",
      "Content-Length": String(expectedLen),
    };
    if (parsed) h["Content-Range"] = `bytes ${parsed.start}-${parsed.end}/${totalSize}`;
    const cd = contentDispositionHeader(payload.n || "");
    if (cd) h["Content-Disposition"] = cd;
    return new Response(null, { status, headers: corsHeaders(h) });
  }

  // 1. Cloudflare Edge Cache for small probes (MKV header / MP4 moov / tail Cues <= 1 MB)
  const isCacheableProbe = compMethod === 0 && expectedLen <= EDGE_CACHE_MAX_BYTES;
  const cache = (caches as any).default as Cache | undefined;
  let cacheKey: Request | null = null;
  if (isCacheableProbe && cache) {
    const keyUrl = `https://edge-cache.destiny.internal/tg/${encodeURIComponent(String(chatId))}/${messageId}/${innerOffset}/${start}-${end}`;
    cacheKey = new Request(keyUrl, { method: "GET" });
    const hit = await cache.match(cacheKey);
    if (hit) {
      const hitHeaders = new Headers(hit.headers);
      hitHeaders.set("X-Destiny-Cache", "HIT");
      return new Response(hit.body, { status, headers: hitHeaders });
    }
  }

  const botCfg = await resolveBotConfig(env);
  if (!botCfg.apiId || !botCfg.apiHash || botCfg.bots.length === 0) {
    return new Response("Worker MTProto bots not configured (set secrets or click Sync Bots).", {
      status: 503,
      headers: corsHeaders(),
    });
  }

  const slotCount = botCfg.bots.length;
  const maxParallelBots = Math.max(1, Math.min(4, Number(env.PARALLEL_BOTS || 1)));
  const windowIdx = windowBytes > 0 ? Math.floor(start / windowBytes) : 0;
  const locationHint = getLocationHint(env);
  const streamBaseBody = {
    chatId,
    messageId,
    totalSize,
    innerOffset,
    parts,
    compMethod,
    compSize,
    mime: payload.m || "",
    filename: payload.n || "",
  };

  // 2. Parallel multi-bot slicing (only when PARALLEL_BOTS > 1 AND multiple bots exist)
  if (
    compMethod === 0 &&
    maxParallelBots > 1 &&
    slotCount > 1 &&
    expectedLen >= 2 * 1024 * 1024 &&
    expectedLen <= MAX_PARALLEL_RANGE_BYTES
  ) {
    return buildParallelTgResponse(
      env,
      botCfg,
      streamBaseBody,
      start,
      end,
      totalSize,
      locationHint,
      status,
      windowIdx
    );
  }

  // 3. Single-DO pass-through: deterministic window->slot spread prevents concurrent ranges colliding on one bot
  const botIndex = isCacheableProbe
    ? Math.abs(messageId) % slotCount
    : (Math.abs(messageId) + windowIdx) % slotCount;
  const doResp = await fetchDoSliceWithFailover(
    env,
    botCfg,
    streamBaseBody,
    start,
    end,
    botIndex,
    locationHint,
    request.signal,
    status
  );

  if (isCacheableProbe && cache && cacheKey && (doResp.status === 200 || doResp.status === 206)) {
    const [forClient, forCache] = doResp.body ? doResp.body.tee() : [null, null];
    if (forCache) {
      const cacheHeaders = new Headers(doResp.headers);
      cacheHeaders.set("Cache-Control", "public, max-age=86400");
      ctx.waitUntil(cache.put(cacheKey, new Response(forCache, { status: 200, headers: cacheHeaders })));
    }
    const clientHeaders = new Headers(doResp.headers);
    clientHeaders.set("X-Destiny-Cache", "MISS");
    return new Response(forClient, { status: doResp.status, headers: clientHeaders });
  }

  return doResp;
}

async function handleImg(request: Request, payload: any, _ctx: ExecutionContext): Promise<Response> {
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
  const cd = contentDispositionHeader(payload.n || "");
  if (cd) out["Content-Disposition"] = cd;
  return new Response(request.method === "HEAD" ? null : up.body, { status: up.status, headers: out });
}

async function handleVmap(request: Request, payload: any, env: Env): Promise<Response> {
  const totalSize = Number(payload.s || 0);
  const innerOffset = Math.max(0, Math.floor(Number(payload.o || 0)));
  const rawParts = Array.isArray(payload.p) ? payload.p : [];
  if (totalSize <= 0 || rawParts.length === 0) {
    return new Response("Invalid vmap payload.", { status: 400, headers: corsHeaders() });
  }

  let cursor = 0;
  const segments = rawParts.map((p: any) => {
    const len = Number(p.l || 0);
    const seg = { url: String(p.u), headers: p.h || {}, start: cursor, end: cursor + len, size: len };
    cursor += len;
    return seg;
  });
  if (cursor < innerOffset + totalSize) {
    return new Response("vmap parts smaller than requested range.", { status: 400, headers: corsHeaders() });
  }

  const windowBytes = clampWindowBytes(payload.w, env);
  const rangeHdr = request.headers.get("Range") || "";
  const parsed = rangeHdr ? parseRange(rangeHdr, totalSize, windowBytes) : null;
  const start = parsed ? parsed.start : 0;
  const end = parsed ? parsed.end : totalSize - 1;
  const expectedLen = end - start + 1;
  const status: 200 | 206 = parsed ? 206 : 200;

  const outHeaders = corsHeaders({
    "Content-Type": payload.m || "application/octet-stream",
    "Accept-Ranges": "bytes",
    "Content-Length": String(expectedLen),
    "Cache-Control": "no-store",
  });
  if (status === 206) outHeaders["Content-Range"] = `bytes ${start}-${end}/${totalSize}`;
  const cd = contentDispositionHeader(payload.n || "");
  if (cd) outHeaders["Content-Disposition"] = cd;

  if (request.method === "HEAD") {
    return new Response(null, { status, headers: outHeaders });
  }

  const physStart = innerOffset + start;
  const physEndExcl = innerOffset + end + 1;
  const abortCtrl = new AbortController();

  const stream = new ReadableStream<Uint8Array>({
    async start(controller) {
      try {
        for (const seg of segments) {
          if (abortCtrl.signal.aborted) break;
          if (seg.end <= physStart || seg.start >= physEndExcl) continue;
          const pStart = Math.max(physStart, seg.start) - seg.start;
          const pEndIncl = Math.min(physEndExcl, seg.end) - seg.start - 1;
          const hdrs = new Headers(seg.headers);
          hdrs.set("Range", `bytes=${pStart}-${pEndIncl}`);

          const up = await fetch(seg.url, { headers: hdrs, redirect: "follow", signal: abortCtrl.signal });
          if (!up.ok && up.status !== 206) {
            throw new Error(`Upstream HTTP ${up.status}`);
          }
          if (!up.body) continue;
          const reader = up.body.getReader();
          try {
            while (true) {
              const { done, value } = await reader.read();
              if (done || abortCtrl.signal.aborted) break;
              if (value && value.byteLength > 0) controller.enqueue(value);
            }
          } finally {
            reader.releaseLock();
          }
        }
        if (!abortCtrl.signal.aborted) controller.close();
      } catch (err) {
        if (!abortCtrl.signal.aborted) controller.error(err);
      }
    },
    cancel() {
      abortCtrl.abort();
    },
  });

  return new Response(stream, { status, headers: outHeaders });
}

async function proxyPortalAddon(
  request: Request,
  env: Env,
  ctx: ExecutionContext,
  portalUrl: string
): Promise<Response> {
  let cleanOrigin = String(portalUrl || "").trim().replace(/\/+$/, "");
  if (!cleanOrigin) {
    return new Response("Portal Origin URL not configured on Worker.", { status: 503, headers: corsHeaders() });
  }
  // Cloudflare Workers fetch() blocks literal IPv4 URLs with Error 1003; resolve via sslip.io FQDN
  try {
    const originUrl = new URL(cleanOrigin);
    if (/^\d{1,3}(\.\d{1,3}){3}$/.test(originUrl.hostname)) {
      originUrl.hostname = `${originUrl.hostname.replace(/\./g, "-")}.sslip.io`;
      cleanOrigin = originUrl.toString().replace(/\/+$/, "");
    }
  } catch (err) {
    checkDoQuotaError(err);
  }
  const inUrl = new URL(request.url);
  const targetUrl = `${cleanOrigin}${inUrl.pathname}${inUrl.search}`;
  const fwdHeaders = new Headers(request.headers);
  fwdHeaders.set("X-Forwarded-Proto", inUrl.protocol.replace(":", ""));
  fwdHeaders.set("X-Forwarded-Host", inUrl.host);
  fwdHeaders.delete("host");

  const init: RequestInit = {
    method: request.method,
    headers: fwdHeaders,
    redirect: "manual",
  };
  if (request.method !== "GET" && request.method !== "HEAD") {
    init.body = request.body;
  }
  const up = await fetch(targetUrl, init);

  // Zero-hop inline dispatch: intercept 302 -> this Worker's /tg|/http|/vmap|/img so
  // WebDAV, OpenSubsonic, M3U & Stremio players get direct 200/206 HTTPS with 0 redirects & 0 VPS media egress
  if (
    (up.status === 301 || up.status === 302 || up.status === 307 || up.status === 308) &&
    (request.method === "GET" || request.method === "HEAD")
  ) {
    const loc = up.headers.get("Location");
    if (loc) {
      try {
        const locUrl = new URL(loc, inUrl.origin);
        const locPath = locUrl.pathname.replace(/\/+$/, "") || "/";
        const kindMap: Record<string, string> = { "/tg": "tg", "/http": "http", "/vmap": "vmap", "/img": "img" };
        const kind = kindMap[locPath];
        if (locUrl.origin === inUrl.origin && kind) {
          const token = locUrl.searchParams.get("t") || "";
          const payload = await verifyToken(token, String(env.STREAM_SECRET || ""), kind);
          if (kind === "tg") return await handleTgMtproto(request, payload, env, ctx);
          if (kind === "http") return await handleHttp(request, payload, env);
          if (kind === "vmap") return await handleVmap(request, payload, env);
          if (kind === "img") return await handleImg(request, payload, ctx);
        }
      } catch {}
    }
  }

  const outHeaders = new Headers(up.headers);
  outHeaders.set("Access-Control-Allow-Origin", "*");
  return new Response(request.method === "HEAD" ? null : up.body, {
    status: up.status,
    headers: outHeaders,
  });
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "OPTIONS") {
      const extra = path.includes("/dav")
        ? { DAV: "1, 2", "MS-Author-Via": "DAV", Allow: "OPTIONS, GET, HEAD, PROPFIND" }
        : {};
      return new Response(null, { status: 204, headers: corsHeaders(extra) });
    }

    // HTTPS front-end proxy for /music/* and /stremio/* (Manifest, WebDAV, Subsonic, M3U)
    if (path.startsWith("/music/") || path === "/music" || path.startsWith("/stremio/") || path === "/stremio") {
      bumpCounter();
      let botCfg = await resolveBotConfig(env);
      if (!botCfg.portalUrl) {
        botCfg = await resolveBotConfig(env, true);
      }
      if (!botCfg.portalUrl) {
        return new Response(
          "Portal Origin URL is not synced yet. Set it in Admin Panel -> Multi-Worker Pool (or config.env PORTAL_URL) and click Sync Bots.",
          { status: 503, headers: corsHeaders() }
        );
      }
      return await proxyPortalAddon(request, env, ctx, botCfg.portalUrl);
    }

    // Signed Admin Panel bot sync endpoint (matches worker_pool.py sync_workers)
    if (path === "/api/sync" && request.method === "POST") {
      return await handleApiSync(request, env);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed.", { status: 405, headers: corsHeaders() });
    }

    if (path === "/" || path === "/health") {
      const today = utcDayNow();
      if (_isolateUtcDay !== today) {
        _isolateUtcDay = today;
        _isolateReqCount = 0;
      }
      let botCfg = await resolveBotConfig(env);
      if (!botCfg.portalUrl || botCfg.bots.length === 0) {
        botCfg = await resolveBotConfig(env, true);
      }
      const botCount = botCfg.bots.length;
      const maxParallel = Math.max(1, Math.min(4, Number(env.PARALLEL_BOTS || 1)));
      return new Response(
        JSON.stringify({
          ok: true,
          service: "destiny-edge-worker",
          mode: "mtproto-sqlite-do",
          version: WORKER_VERSION,
          config_source: botCfg.source,
          supports_zip_split: true,
          parallel_bots: botCount > 0 ? Math.min(maxParallel, botCount) : 0,
          max_window_mb: Math.max(1, Math.min(64, Number(env.MAX_WINDOW_MB || 16))),
          utc_day: today,
          requests: _isolateReqCount,
          has_secret: Boolean(env.STREAM_SECRET),
          has_mtproto: Boolean(botCfg.apiId && botCfg.apiHash && botCount > 0),
          has_portal_proxy: Boolean(botCfg.portalUrl),
          bot_slots: botCount,
          quota_exceeded: Date.now() < _doQuotaExceededUntil,
        }),
        { status: 200, headers: corsHeaders({ "Content-Type": "application/json" }) }
      );
    }

    bumpCounter();
    const kindMap: Record<string, string> = {
      "/img": "img",
      "/http": "http",
      "/vmap": "vmap",
      "/tg": "tg",
    };
    const kind = kindMap[path];
    if (!kind) return new Response("Not found.", { status: 404, headers: corsHeaders() });

    try {
      const token = url.searchParams.get("t") || "";
      const payload = await verifyToken(token, String(env.STREAM_SECRET || ""), kind);
      if (kind === "img") return await handleImg(request, payload, ctx);
      if (kind === "http") return await handleHttp(request, payload, env);
      if (kind === "vmap") return await handleVmap(request, payload, env);
      if (kind === "tg") return await handleTgMtproto(request, payload, env, ctx);
      return new Response("Not found.", { status: 404, headers: corsHeaders() });
    } catch (err: any) {
      const msg = err?.msg || err?.message || "Worker error.";
      const status = Number(err?.status) || (String(msg).includes("DO slot") ? 502 : 500);
      return new Response(msg, {
        status,
        headers: corsHeaders(),
      });
    }
  },
};
