import { DurableObject } from "cloudflare:workers";
import { Client, StorageMemory } from "@mtkruto/browser";

export interface Env {
  TG_STREAM_DO: DurableObjectNamespace<TgStreamDO>;
  STREAM_SECRET: string;
  TG_API_ID?: string;
  TG_API_HASH?: string;
  TG_BOT_TOKENS?: string; // Optional fallback if not synced via Admin Panel
  PORTAL_URL?: string; // Optional private secret fallback (never put in wrangler.toml)
  MAX_WINDOW_MB?: string;
  DO_LOCATION_HINT?: string; // "apac" (DC5 India/SG) or "weur" (DC2/DC4 EU)
  TG_CHUNK_KB?: string; // "512" (recommended default) or "1024"
  PARALLEL_BOTS?: string; // "1" (Free-plan zero-CPU pass-through) or "2"-"4" (Paid)
}

export type TgPartTuple = [number, number]; // [messageId, partSizeBytes]

export interface SyncedBotConfig {
  apiId: number;
  apiHash: string;
  bots: string[];
  portalUrl?: string;
  updatedAt: number;
}

interface StreamRequestBody {
  botIndex: number;
  apiId?: number;
  apiHash?: string;
  botToken?: string;
  chatId: string | number;
  messageId: number;
  start: number;
  end: number;
  totalSize: number;
  innerOffset?: number;
  parts?: TgPartTuple[];
  compMethod?: number; // 0 = raw/STORED, 8 = DEFLATE
  compSize?: number;
  mime: string;
  filename: string;
  status: 200 | 206;
}

interface CachedMedia {
  fileId: string;
  fileSize: number;
  mimeType: string;
  cachedAt: number;
}

interface PartSegment {
  msgId: number;
  start: number;
  end: number;
  size: number;
}

const FILE_CACHE_TTL_MS = 20 * 60 * 1000; // 20 min
const FILE_CACHE_MAX = 400;
const PROBE_CACHE_MAX_BYTES = 512 * 1024; // 512 KB fast RAM cache inside DO (works on workers.dev)
const PROBE_CACHE_MAX_ENTRIES = 16;
const PROBE_CACHE_TTL_MS = 15 * 60 * 1000;
const CONNECT_TIMEOUT_MS = 12000;
const FIRST_CHUNK_TIMEOUT_MS = 11000;
const PREFETCH_CHUNKS = 2;
const IDLE_DISCONNECT_MS = 20_000; // Disconnect idle Telegram WebSocket after 20s so DO stops billing GB-s

export class TgStreamDO extends DurableObject<Env> {
  private client: Client | null = null;
  private botToken: string = "";
  private connecting: Promise<Client> | null = null;
  private fileCache = new Map<string, CachedMedia>();
  private probeCache = new Map<string, { data: Uint8Array; mime: string; cachedAt: number }>();
  private persistedChats = new Set<string>();
  private floodUntilByKey = new Map<string, number>();
  private mediaSnapSaved = false;
  private lastSnapCount = 0;
  private activeStreams = 0;
  private idleTimer: ReturnType<typeof setTimeout> | null = null;
  private sqlReady = false;

  private touchStreamStart() {
    this.activeStreams += 1;
    if (this.idleTimer !== null) {
      clearTimeout(this.idleTimer);
      this.idleTimer = null;
    }
  }

  private touchStreamEnd() {
    this.activeStreams = Math.max(0, this.activeStreams - 1);
    if (this.activeStreams === 0 && this.client) {
      if (this.idleTimer !== null) clearTimeout(this.idleTimer);
      this.idleTimer = setTimeout(() => {
        this.idleTimer = null;
        if (this.activeStreams === 0 && this.client) {
          // Close only the WebSocket; keep SQLite auth + Media-DC snapshot intact
          this.client.disconnect().catch(() => {});
        }
      }, IDLE_DISCONNECT_MS);
    }
  }

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
  }

  private ensureSql() {
    if (this.sqlReady) return;
    this.ctx.storage.sql.exec(`
      CREATE TABLE IF NOT EXISTS kv (
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS media_cache (
        k TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        mime_type TEXT NOT NULL,
        cached_at INTEGER NOT NULL
      );
    `);
    this.sqlReady = true;
  }

  private kvGet(key: string): string | null {
    this.ensureSql();
    const rows = this.ctx.storage.sql
      .exec<{ v: string }>("SELECT v FROM kv WHERE k = ?1", key)
      .toArray();
    return rows.length > 0 ? rows[0].v : null;
  }

  private kvSet(key: string, val: string) {
    this.ensureSql();
    this.ctx.storage.sql.exec(
      "INSERT OR REPLACE INTO kv (k, v) VALUES (?1, ?2)",
      key,
      val
    );
  }

  private kvDel(key: string) {
    this.ensureSql();
    this.ctx.storage.sql.exec("DELETE FROM kv WHERE k = ?1", key);
  }

  private withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeoutPromise = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label} (${ms}ms)`)), ms);
    });
    return Promise.race([promise, timeoutPromise]).finally(() => {
      if (timer !== undefined) clearTimeout(timer);
    });
  }

  private parseFloodWaitSeconds(err: any): number {
    if (!err) return 0;
    const direct = Number(err.seconds ?? err.value ?? 0);
    if (Number.isFinite(direct) && direct > 0 && String(err?.message || err?.name || "").toUpperCase().includes("FLOOD")) {
      return Math.ceil(direct);
    }
    const msg = String(err?.message || err || "");
    const m = msg.match(/(?:FLOOD(?:_PREMIUM)?|SLOWMODE)_WAIT[_ ](\d+)/i) || msg.match(/wait of (\d+) seconds/i);
    return m ? Math.max(1, Number(m[1])) : 0;
  }

  private getFloodRemainingSec(token: string): number {
    const key = `flood_${this.tokenFingerprint(token)}`;
    const now = Date.now();
    let until = this.floodUntilByKey.get(key) || 0;
    if (!until) {
      const saved = Number(this.kvGet(key) || 0);
      if (saved > now) {
        until = saved;
        this.floodUntilByKey.set(key, until);
      }
    }
    if (until > now) return Math.ceil((until - now) / 1000);
    if (until > 0) {
      this.floodUntilByKey.delete(key);
      this.kvDel(key);
    }
    return 0;
  }

  private markFloodWait(token: string, seconds: number) {
    const waitSec = Math.max(5, Math.min(3600, Math.ceil(seconds) + 3));
    const until = Date.now() + waitSec * 1000;
    const key = `flood_${this.tokenFingerprint(token)}`;
    this.floodUntilByKey.set(key, until);
    this.kvSet(key, String(until));
  }

  private getChunkSize(): number {
    const kb = Number(this.env.TG_CHUNK_KB || 512);
    return kb === 1024 ? 1024 * 1024 : 512 * 1024;
  }

  private normalizeChatId(chatId: string | number): string | number {
    if (typeof chatId === "string" && /^-?\d+$/.test(chatId.trim())) {
      return Number(chatId.trim());
    }
    return chatId;
  }

  private resolveCredentials(body: StreamRequestBody): { apiId: number; apiHash: string; token: string } {
    const apiId = Number(body.apiId || this.env.TG_API_ID || 0);
    const apiHash = String(body.apiHash || this.env.TG_API_HASH || "").trim();
    let token = String(body.botToken || "").trim();

    if (!token) {
      const tokens = String(this.env.TG_BOT_TOKENS || "")
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean);
      if (tokens.length > 0) {
        token = tokens[body.botIndex % tokens.length];
      }
    }

    if (!apiId || !apiHash) {
      throw new Error("TG_API_ID and TG_API_HASH are required (set secrets or Sync Bots).");
    }
    if (!token) {
      throw new Error("No Telegram bot token configured (set TG_BOT_TOKENS or Sync Bots).");
    }
    return { apiId, apiHash, token };
  }

  private tokenFingerprint(token: string): string {
    const botId = token.split(":")[0] || "0";
    const tail = token.slice(-6);
    return `auth_${botId}_${tail}`;
  }

  private peerSnapshotKey(token: string): string {
    return `peers_${this.tokenFingerprint(token)}`;
  }

  private encodeValue(val: unknown): string {
    return JSON.stringify(val, function (k, v) {
      const raw = this && typeof this === "object" ? (this as any)[k] : v;
      if (raw instanceof Uint8Array) return { __u8: Array.from(raw) };
      if (typeof raw === "bigint") return { __bi: raw.toString() };
      if (typeof v === "bigint") return { __bi: v.toString() };
      if (v instanceof Uint8Array) return { __u8: Array.from(v) };
      return v;
    });
  }

  private decodeValue(raw: string): any {
    return JSON.parse(raw, (_k, v) => {
      if (v && typeof v === "object") {
        if (typeof v.__bi === "string") return BigInt(v.__bi);
        if (Array.isArray(v.__u8)) return new Uint8Array(v.__u8);
      }
      return v;
    });
  }

  private async restorePeerSnapshot(storage: any, token: string): Promise<void> {
    if (!storage || typeof storage.set !== "function") return;
    const raw = this.kvGet(this.peerSnapshotKey(token));
    if (!raw) return;
    try {
      const entries = this.decodeValue(raw);
      if (!Array.isArray(entries)) return;
      for (const [k, v] of entries) {
        await storage.set(k, v);
      }
      this.lastSnapCount = entries.length;
    } catch {}
  }

  private async savePeerSnapshotOnce(
    client: Client,
    token: string,
    chatKey: string,
    force = false
  ): Promise<void> {
    if (!force && this.persistedChats.has(chatKey)) return;
    this.persistedChats.add(chatKey);
    const storage: any = (client as any).storage;
    if (!storage || typeof storage.getMany !== "function") return;
    try {
      const entries: Array<[any, any]> = [];
      for await (const [k, v] of storage.getMany({ prefix: [] })) {
        const head = String(Array.isArray(k) ? k[0] : "").toLowerCase();
        // Persist media-DC auth keys, DC config, and peers; only skip transient message/update caches
        if (head.includes("message") || head.includes("update") || head === "pts" || head === "qts") continue;
        entries.push([k, v]);
        if (entries.length >= 600) break;
      }
      if (entries.length > 0) {
        this.kvSet(this.peerSnapshotKey(token), this.encodeValue(entries));
        this.lastSnapCount = entries.length;
      }
    } catch {}
  }

  private async resetClient(dropAuth = false): Promise<void> {
    const prev = this.client;
    const prevTok = this.botToken;
    this.client = null;
    this.fileCache.clear();
    this.persistedChats.clear();
    this.mediaSnapSaved = false;
    if (dropAuth && prevTok) {
      this.kvDel(this.tokenFingerprint(prevTok));
      this.kvDel(this.peerSnapshotKey(prevTok));
    }
    if (prev) {
      try {
        await prev.disconnect();
      } catch {}
    }
  }

  private async getClient(body: StreamRequestBody): Promise<Client> {
    const { apiId, apiHash, token } = this.resolveCredentials(body);

    if (this.client && this.botToken === token && this.client.connected) {
      return this.client;
    }
    if (this.connecting) return this.connecting;

    this.connecting = (async () => {
      // Reconnect existing Client in-place so warm StorageMemory + media-DC auth keys stay intact
      if (this.client && this.botToken === token) {
        try {
          await this.client.connect();
          return this.client;
        } catch {
          await this.resetClient(false);
        }
      } else if (this.client && this.botToken !== token) {
        await this.resetClient(false);
      }

      const authKey = this.tokenFingerprint(token);
      const savedAuth = this.kvGet(authKey);

      if (savedAuth) {
        const storage = new StorageMemory();
        await this.restorePeerSnapshot(storage, token);
        const c = new Client({ storage, apiId, apiHash });
        try {
          await c.importAuthString(savedAuth);
          await c.start();
          this.client = c;
          this.botToken = token;
          return c;
        } catch {
          this.kvDel(authKey);
          try {
            await c.disconnect();
          } catch {}
        }
      }

      const storage = new StorageMemory();
      await this.restorePeerSnapshot(storage, token);
      const fresh = new Client({ storage, apiId, apiHash });
      await fresh.start({ botToken: token });
      try {
        const exported = await fresh.exportAuthString();
        if (exported) this.kvSet(authKey, exported);
      } catch {}

      this.client = fresh;
      this.botToken = token;
      this.fileCache.clear();
      return fresh;
    })();

    try {
      return await this.connecting;
    } finally {
      this.connecting = null;
    }
  }

  private async resolveMedia(
    client: Client,
    rawChatId: string | number,
    messageId: number,
    forceRefresh = false
  ): Promise<CachedMedia> {
    const chatId = this.normalizeChatId(rawChatId);
    const botId = this.botToken.split(":")[0] || "0";
    const key = `${botId}:${chatId}:${messageId}`;
    const now = Date.now();

    if (!forceRefresh) {
      const memHit = this.fileCache.get(key);
      if (memHit && now - memHit.cachedAt < FILE_CACHE_TTL_MS) {
        return memHit;
      }

      this.ensureSql();
      const rows = this.ctx.storage.sql
        .exec<{ file_id: string; file_size: number; mime_type: string; cached_at: number }>(
          "SELECT file_id, file_size, mime_type, cached_at FROM media_cache WHERE k = ?1",
          key
        )
        .toArray();
      if (rows.length > 0 && now - rows[0].cached_at < FILE_CACHE_TTL_MS) {
        const hit: CachedMedia = {
          fileId: rows[0].file_id,
          fileSize: rows[0].file_size,
          mimeType: rows[0].mime_type,
          cachedAt: rows[0].cached_at,
        };
        this.fileCache.set(key, hit);
        return hit;
      }
    }

    const msg = await client.getMessage(chatId, messageId);
    if (!msg) {
      throw new Error(`Telegram message ${chatId}/${messageId} not found.`);
    }
    this.savePeerSnapshotOnce(client, this.botToken, `${botId}:${chatId}`).catch(() => {});

    const media: any =
      (msg as any).video ||
      (msg as any).audio ||
      (msg as any).document ||
      (msg as any).voice ||
      (msg as any).animation;

    if (!media || !media.fileId) {
      throw new Error(`Message ${chatId}/${messageId} has no downloadable media.`);
    }

    const entry: CachedMedia = {
      fileId: String(media.fileId),
      fileSize: Number(media.fileSize || 0),
      mimeType: String(media.mimeType || "application/octet-stream"),
      cachedAt: now,
    };

    if (this.fileCache.size >= FILE_CACHE_MAX) {
      const oldestKey = this.fileCache.keys().next().value;
      if (oldestKey) this.fileCache.delete(oldestKey);
    }
    this.fileCache.set(key, entry);

    try {
      this.ensureSql();
      this.ctx.storage.sql.exec(
        "INSERT OR REPLACE INTO media_cache (k, file_id, file_size, mime_type, cached_at) VALUES (?1, ?2, ?3, ?4, ?5)",
        key,
        entry.fileId,
        entry.fileSize,
        entry.mimeType,
        entry.cachedAt
      );
    } catch {}

    return entry;
  }

  private buildSegments(
    body: StreamRequestBody,
    innerOffset: number,
    physicalNeededEnd: number
  ): PartSegment[] {
    if (Array.isArray(body.parts) && body.parts.length > 0) {
      let cursor = 0;
      return body.parts.map(([mid, sz]) => {
        const size = Math.floor(Number(sz));
        const seg: PartSegment = { msgId: Number(mid), start: cursor, end: cursor + size, size };
        cursor += size;
        return seg;
      });
    }
    const singleEnd = Math.max(Number(body.totalSize || 0), innerOffset + physicalNeededEnd);
    return [{ msgId: Number(body.messageId), start: 0, end: singleEnd, size: singleEnd }];
  }

  private async *iterateSegmentSlice(
    client: Client,
    chatId: string | number,
    msgId: number,
    partStart: number,
    partNeed: number,
    signal: AbortSignal,
    chunkSize: number,
    forceRefresh = false
  ): AsyncGenerator<Uint8Array> {
    if (partNeed <= 0 || signal.aborted) return;

    const media = await this.resolveMedia(client, chatId, msgId, forceRefresh);
    const alignedByteOffset = Math.floor(partStart / chunkSize) * chunkSize;
    let toSkip = partStart - alignedByteOffset;
    let remaining = partNeed;
    let emittedAny = false;

    try {
      for await (const chunk of client.download(media.fileId, {
        chunkSize,
        offset: alignedByteOffset,
        signal,
      })) {
        if (signal.aborted || remaining <= 0) break;
        let view = chunk;

        if (toSkip > 0) {
          if (view.byteLength <= toSkip) {
            toSkip -= view.byteLength;
            continue;
          }
          view = view.subarray(toSkip);
          toSkip = 0;
        }

        if (view.byteLength > remaining) {
          emittedAny = true;
          yield view.subarray(0, remaining);
          return;
        }

        emittedAny = true;
        remaining -= view.byteLength;
        yield view;
        if (remaining <= 0) return;
      }
    } catch (err: any) {
      const msg = String(err?.message || err || "").toUpperCase();
      if (!emittedAny && !signal.aborted) {
        if (!forceRefresh && (msg.includes("FILE_REFERENCE") || msg.includes("LOCATION_INVALID"))) {
          yield* this.iterateSegmentSlice(client, chatId, msgId, partStart, partNeed, signal, chunkSize, true);
          return;
        }
        if (chunkSize > 512 * 1024 && (msg.includes("LIMIT_INVALID") || msg.includes("OFFSET_INVALID"))) {
          yield* this.iterateSegmentSlice(client, chatId, msgId, partStart, partNeed, signal, 512 * 1024, forceRefresh);
          return;
        }
      }
      throw err;
    }
  }

  private async *iteratePhysicalRange(
    client: Client,
    chatId: string | number,
    segments: PartSegment[],
    physStart: number,
    physLen: number,
    signal: AbortSignal
  ): AsyncGenerator<Uint8Array> {
    const physEndExcl = physStart + physLen;
    const chunkSize = this.getChunkSize();
    for (const seg of segments) {
      if (signal.aborted) break;
      if (seg.end <= physStart || seg.start >= physEndExcl) continue;
      const partStart = Math.max(physStart, seg.start) - seg.start;
      const partEndExcl = Math.min(physEndExcl, seg.end) - seg.start;
      const partNeed = partEndExcl - partStart;
      yield* this.iterateSegmentSlice(client, chatId, seg.msgId, partStart, partNeed, signal, chunkSize, false);
    }
  }

  private generatorToPullStream(
    gen: AsyncGenerator<Uint8Array>,
    abortCtrl: AbortController
  ): ReadableStream<Uint8Array> {
    return new ReadableStream<Uint8Array>({
      async pull(controller) {
        try {
          if (abortCtrl.signal.aborted) {
            controller.close();
            return;
          }
          const { done, value } = await gen.next();
          if (done || !value) {
            controller.close();
            return;
          }
          controller.enqueue(value);
        } catch (err) {
          if (!abortCtrl.signal.aborted) controller.error(err);
        }
      },
      cancel() {
        abortCtrl.abort();
        gen.return(undefined).catch(() => {});
      },
    });
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);

    // Coordinator config routes (used by the single "tg-config-hub" DO instance)
    if (url.pathname === "/config/get" && request.method === "GET") {
      const raw = this.kvGet("synced_bot_config");
      return new Response(raw || "null", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    if (url.pathname === "/config/set" && request.method === "POST") {
      try {
        const body = (await request.json()) as Partial<SyncedBotConfig> & { portal_url?: string };
        const rawPortal = String(body.portalUrl ?? body.portal_url ?? "").trim().replace(/\/+$/, "");
        const cfg: SyncedBotConfig = {
          apiId: Number(body.apiId || 0),
          apiHash: String(body.apiHash || "").trim(),
          bots: Array.isArray(body.bots)
            ? Array.from(new Set(body.bots.map((t) => String(t || "").trim()).filter((t) => t.includes(":"))))
            : [],
          portalUrl: rawPortal.startsWith("http://") || rawPortal.startsWith("https://") ? rawPortal : "",
          updatedAt: Date.now(),
        };
        if (cfg.bots.length === 0 && !cfg.portalUrl) {
          this.kvDel("synced_bot_config");
        } else {
          this.kvSet("synced_bot_config", JSON.stringify(cfg));
        }
        return new Response(
          JSON.stringify({ ok: true, bot_slots: cfg.bots.length, has_portal_proxy: Boolean(cfg.portalUrl) }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      } catch (err: any) {
        return new Response(JSON.stringify({ ok: false, error: String(err?.message || err) }), {
          status: 400,
          headers: { "Content-Type": "application/json" },
        });
      }
    }

    if (url.pathname === "/ping") {
      return new Response(
        JSON.stringify({ ok: true, connected: Boolean(this.client?.connected) }),
        { headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method !== "POST" || url.pathname !== "/stream") {
      return new Response("Not found", { status: 404 });
    }

    let activeToken = "";
    let streamReleased = false;
    this.touchStreamStart();
    const releaseStream = () => {
      if (!streamReleased) {
        streamReleased = true;
        this.touchStreamEnd();
      }
    };
    try {
      const body = (await request.json()) as StreamRequestBody;
      const creds = this.resolveCredentials(body);
      activeToken = creds.token;

      // 1. Instant fast-fail if this bot slot is in FloodWait cooldown (0ms wait)
      const floodLeft = this.getFloodRemainingSec(activeToken);
      if (floodLeft > 0) {
        releaseStream();
        return new Response(`Bot slot ${body.botIndex} in FLOOD_WAIT (${floodLeft}s)`, {
          status: 429,
          headers: {
            "Retry-After": String(floodLeft),
            "Access-Control-Allow-Origin": "*",
          },
        });
      }

      const innerOffset = Math.max(0, Math.floor(Number(body.innerOffset || 0)));
      const compMethod = Number(body.compMethod || 0);
      const compSize = Math.max(0, Math.floor(Number(body.compSize || 0)));

      // 2. Fast in-DO RAM probe cache hit (works on *.workers.dev without Cache API)
      const knownFileSize = Number(body.totalSize || 0);
      const reqStart = Math.max(0, body.start);
      const reqEnd = knownFileSize > 0 ? Math.min(knownFileSize - 1, body.end) : body.end;
      const reqLen = reqEnd - reqStart + 1;
      const isSmallProbe = compMethod === 0 && knownFileSize > 0 && reqLen > 0 && reqLen <= PROBE_CACHE_MAX_BYTES;
      const probeKey = isSmallProbe ? `${body.chatId}:${body.messageId}:${innerOffset}:${reqStart}-${reqEnd}` : "";

      if (probeKey) {
        const hit = this.probeCache.get(probeKey);
        if (hit && Date.now() - hit.cachedAt < PROBE_CACHE_TTL_MS) {
          const hitHdrs = new Headers({
            "Content-Type": body.mime || hit.mime || "application/octet-stream",
            "Accept-Ranges": "bytes",
            "Content-Length": String(hit.data.byteLength),
            "Cache-Control": "public, max-age=3600",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers":
              "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition, X-Destiny-Worker, X-Destiny-Slot, X-Destiny-Cache",
            "X-Destiny-Worker": "v4-mtproto-do",
            "X-Destiny-Slot": String(body.botIndex),
            "X-Destiny-Cache": "DO-HIT",
          });
          if (body.status === 206) {
            hitHdrs.set("Content-Range", `bytes ${reqStart}-${reqEnd}/${knownFileSize}`);
          }
          if (body.filename) {
            const clean = body.filename.replace(/[\r\n"]/g, "_").trim();
            const ascii = clean.replace(/[^\x20-\x7E]/g, "_");
            hitHdrs.set("Content-Disposition", `inline; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(clean)}`);
          }
          releaseStream();
          return new Response(new Uint8Array(hit.data), { status: body.status, headers: hitHdrs });
        }
      }

      const hadClient = Boolean(this.client && this.botToken === activeToken);
      const wasWarm = Boolean(hadClient && this.client?.connected);
      const tConn0 = Date.now();
      const client = await this.withTimeout(this.getClient(body), CONNECT_TIMEOUT_MS, "MTProto connect timeout");
      const connMs = Date.now() - tConn0;

      let fileSize = knownFileSize;
      let fallbackMime = body.mime || "application/octet-stream";
      if (fileSize <= 0) {
        const anchorMedia = await this.withTimeout(
          this.resolveMedia(client, body.chatId, body.messageId, false),
          CONNECT_TIMEOUT_MS,
          "MTProto resolveMedia timeout"
        );
        fileSize = Number(anchorMedia.fileSize || 0);
        fallbackMime = body.mime || anchorMedia.mimeType || fallbackMime;
      }
      if (fileSize <= 0) {
        releaseStream();
        return new Response("Unable to determine media file size.", { status: 400 });
      }

      const start = Math.max(0, body.start);
      const end = Math.min(fileSize - 1, body.end);
      const expectedLen = end - start + 1;
      const physicalNeededEnd = compMethod === 8 ? compSize : end + 1;
      const segments = this.buildSegments(body, innerOffset, physicalNeededEnd);

      const headers = new Headers({
        "Content-Type": fallbackMime,
        "Accept-Ranges": "bytes",
        "Content-Length": String(expectedLen),
        "Cache-Control": "public, max-age=3600",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers":
          "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition, X-Destiny-Worker, X-Destiny-Slot, X-Destiny-Cache, X-Destiny-Timing",
        "X-Destiny-Worker": "v4-mtproto-do",
        "X-Destiny-Slot": String(body.botIndex),
        "X-Destiny-Cache": "MISS",
      });
      if (body.status === 206) {
        headers.set("Content-Range", `bytes ${start}-${end}/${fileSize}`);
      }
      if (body.filename) {
        const clean = body.filename.replace(/[\r\n"]/g, "_").trim();
        const ascii = clean.replace(/[^\x20-\x7E]/g, "_");
        headers.set(
          "Content-Disposition",
          `inline; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(clean)}`
        );
      }

      const abortCtrl = new AbortController();

      // 3. Small probe fast path (caches in DO RAM for instant repeat reads)
      if (probeKey) {
        const physGen = this.iteratePhysicalRange(
          client,
          body.chatId,
          segments,
          innerOffset + start,
          expectedLen,
          abortCtrl.signal
        );
        const chunks: Uint8Array[] = [];
        let collected = 0;
        while (collected < expectedLen) {
          const res = await this.withTimeout(physGen.next(), FIRST_CHUNK_TIMEOUT_MS, "MTProto probe timeout");
          if (res.done || !res.value) break;
          chunks.push(res.value);
          collected += res.value.byteLength;
        }
        physGen.return(undefined).catch(() => {});
        if (collected <= 0) throw new Error("Telegram returned empty probe.");
        const out = new Uint8Array(collected);
        let pos = 0;
        for (const c of chunks) {
          out.set(c, pos);
          pos += c.byteLength;
        }
        if (this.probeCache.size >= PROBE_CACHE_MAX_ENTRIES) {
          const oldest = this.probeCache.keys().next().value;
          if (oldest) this.probeCache.delete(oldest);
        }
        this.probeCache.set(probeKey, { data: out, mime: fallbackMime, cachedAt: Date.now() });
        releaseStream();
        return new Response(out, { status: body.status, headers });
      }

      let outputStream: ReadableStream<Uint8Array>;

      if (compMethod === 8 && compSize > 0) {
        const compGen = this.iteratePhysicalRange(
          client,
          body.chatId,
          segments,
          innerOffset,
          compSize,
          abortCtrl.signal
        );
        const firstComp = await this.withTimeout(
          compGen.next(),
          FIRST_CHUNK_TIMEOUT_MS,
          "MTProto DEFLATE first-chunk timeout"
        );
        if (firstComp.done || !firstComp.value) {
          throw new Error("Telegram returned empty stream on initial DEFLATE chunk.");
        }
        let pendingFirstComp: Uint8Array | null = firstComp.value;
        const primedCompGen = (async function* () {
          if (pendingFirstComp) {
            const c = pendingFirstComp;
            pendingFirstComp = null;
            yield c;
          }
          yield* compGen;
        })();

        const rawCompressed = this.generatorToPullStream(primedCompGen, abortCtrl);
        const inflated = rawCompressed.pipeThrough(
          new DecompressionStream("deflate-raw" as any) as any
        ) as ReadableStream<Uint8Array>;
        const reader = inflated.getReader();

        let toSkip = start;
        let remaining = expectedLen;

        outputStream = new ReadableStream<Uint8Array>({
          async pull(controller) {
            try {
              while (remaining > 0 && !abortCtrl.signal.aborted) {
                const { done, value } = await reader.read();
                if (done || !value) {
                  releaseStream();
                  controller.close();
                  return;
                }
                let view = value;
                if (toSkip > 0) {
                  if (view.byteLength <= toSkip) {
                    toSkip -= view.byteLength;
                    continue;
                  }
                  view = view.subarray(toSkip);
                  toSkip = 0;
                }
                if (view.byteLength > remaining) {
                  controller.enqueue(view.subarray(0, remaining));
                  remaining = 0;
                  abortCtrl.abort();
                  reader.cancel().catch(() => {});
                  releaseStream();
                  controller.close();
                  return;
                }
                controller.enqueue(view);
                remaining -= view.byteLength;
                if (remaining <= 0) {
                  abortCtrl.abort();
                  reader.cancel().catch(() => {});
                  releaseStream();
                  controller.close();
                  return;
                }
                return;
              }
              releaseStream();
              controller.close();
            } catch (err) {
              releaseStream();
              if (!abortCtrl.signal.aborted) controller.error(err);
            }
          },
          cancel() {
            abortCtrl.abort();
            releaseStream();
            reader.cancel().catch(() => {});
          },
        });
      } else {
        const physGen = this.iteratePhysicalRange(
          client,
          body.chatId,
          segments,
          innerOffset + start,
          expectedLen,
          abortCtrl.signal
        );
        const tChunk0 = Date.now();
        const first = await this.withTimeout(
          physGen.next(),
          FIRST_CHUNK_TIMEOUT_MS,
          "MTProto first-chunk timeout"
        );
        const chunk1Ms = Date.now() - tChunk0;
        if (!this.mediaSnapSaved) {
          this.mediaSnapSaved = true;
          this.savePeerSnapshotOnce(client, activeToken, `media:${activeToken.split(":")[0]}`, true).catch(() => {});
        }
        headers.set(
          "X-Destiny-Timing",
          `warm=${wasWarm ? 1 : 0},hasC=${hadClient ? 1 : 0},conn=${connMs}ms,chunk1=${chunk1Ms}ms,snap=${this.lastSnapCount}`
        );
        if (first.done || !first.value) {
          throw new Error("Telegram returned empty stream on initial chunk.");
        }

        // 2-chunk async read-ahead pipeline: keeps Telegram pipe saturated while client reads
        const queue: Uint8Array[] = [first.value];
        let pumpDone = false;
        let pumpError: any = null;
        let notifyPull: (() => void) | null = null;
        let notifyPump: (() => void) | null = null;
        const wakePull = () => { const fn = notifyPull; notifyPull = null; if (fn) fn(); };
        const wakePump = () => { const fn = notifyPump; notifyPump = null; if (fn) fn(); };

        (async () => {
          try {
            while (!abortCtrl.signal.aborted) {
              while (queue.length >= PREFETCH_CHUNKS && !abortCtrl.signal.aborted) {
                await new Promise<void>((r) => { notifyPump = r; });
              }
              if (abortCtrl.signal.aborted) break;
              const { done, value } = await physGen.next();
              if (done || !value) break;
              queue.push(value);
              wakePull();
            }
          } catch (err) {
            pumpError = err;
          } finally {
            pumpDone = true;
            wakePull();
          }
        })();

        outputStream = new ReadableStream<Uint8Array>({
          async pull(controller) {
            while (queue.length === 0 && !pumpDone && !abortCtrl.signal.aborted) {
              await new Promise<void>((r) => { notifyPull = r; });
            }
            if (queue.length > 0) {
              const chunk = queue.shift()!;
              wakePump();
              controller.enqueue(chunk);
              return;
            }
            releaseStream();
            if (pumpError && !abortCtrl.signal.aborted) {
              controller.error(pumpError);
              return;
            }
            controller.close();
          },
          cancel() {
            abortCtrl.abort();
            queue.length = 0;
            wakePump();
            wakePull();
            releaseStream();
            physGen.return(undefined).catch(() => {});
          },
        });
      }

      return new Response(outputStream, { status: body.status, headers });
    } catch (err: any) {
      releaseStream();
      const msg = String(err?.message || err || "");
      const upper = msg.toUpperCase();
      const fwSec = this.parseFloodWaitSeconds(err);
      if (fwSec > 0 && activeToken) {
        this.markFloodWait(activeToken, fwSec);
        return new Response(`FLOOD_WAIT_${fwSec}`, {
          status: 429,
          headers: {
            "Retry-After": String(fwSec),
            "Access-Control-Allow-Origin": "*",
          },
        });
      }
      const isAuthErr = upper.includes("AUTH_KEY") || upper.includes("SESSION_REVOKED") || upper.includes("UNAUTHORIZED");
      const isConnectTimeout = upper.includes("CONNECT TIMEOUT");
      const isTransportErr =
        isAuthErr ||
        isConnectTimeout ||
        upper.includes("DISCONNECT") ||
        upper.includes("SOCKET") ||
        upper.includes("CONNECTION") ||
        upper.includes("CLOSED");
      if (isTransportErr) {
        await this.resetClient(isAuthErr);
      }
      return new Response(`MTProto DO error: ${msg}`, {
        status: 502,
        headers: { "Access-Control-Allow-Origin": "*" },
      });
    }
  }
}
