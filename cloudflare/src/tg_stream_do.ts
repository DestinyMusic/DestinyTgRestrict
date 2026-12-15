import { DurableObject } from "cloudflare:workers";
import { Client, StorageMemory } from "@mtkruto/browser";

export interface Env {
  TG_STREAM_DO: DurableObjectNamespace<TgStreamDO>;
  STREAM_SECRET: string;
  TG_API_ID: string;
  TG_API_HASH: string;
  TG_BOT_TOKENS: string; // Comma-separated dedicated bot tokens (never reuse server bots)
  MAX_WINDOW_MB?: string;
}

export type TgPartTuple = [number, number]; // [messageId, partSizeBytes]

interface StreamRequestBody {
  botIndex: number;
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

const CHUNK_SIZE = 512 * 1024; // 512 KB aligned MTProto upload.getFile chunks
const FILE_CACHE_TTL_MS = 20 * 60 * 1000; // 20 min
const FILE_CACHE_MAX = 250;

export class TgStreamDO extends DurableObject<Env> {
  private client: Client | null = null;
  private botToken: string = "";
  private connecting: Promise<Client> | null = null;
  private fileCache = new Map<string, CachedMedia>();

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
  }

  private getBotToken(botIndex: number): string {
    const tokens = String(this.env.TG_BOT_TOKENS || "")
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);
    if (tokens.length === 0) {
      throw new Error("TG_BOT_TOKENS secret is not configured on this Worker.");
    }
    return tokens[botIndex % tokens.length];
  }

  private async getClient(botIndex: number): Promise<Client> {
    const token = this.getBotToken(botIndex);
    if (this.client && this.botToken === token && this.client.connected) {
      return this.client;
    }
    if (this.connecting) return this.connecting;

    this.connecting = (async () => {
      const apiId = Number(this.env.TG_API_ID);
      const apiHash = String(this.env.TG_API_HASH || "").trim();
      if (!apiId || !apiHash) {
        throw new Error("TG_API_ID and TG_API_HASH secrets are required.");
      }

      const storage = new StorageMemory();
      const c = new Client({
        storage,
        apiId,
        apiHash,
      });

      await c.start({ botToken: token });
      this.client = c;
      this.botToken = token;
      this.fileCache.clear();
      return c;
    })();

    try {
      return await this.connecting;
    } finally {
      this.connecting = null;
    }
  }

  private async resolveMedia(
    client: Client,
    chatId: string | number,
    messageId: number,
    forceRefresh = false
  ): Promise<CachedMedia> {
    const key = `${chatId}:${messageId}`;
    const now = Date.now();
    if (!forceRefresh) {
      const hit = this.fileCache.get(key);
      if (hit && now - hit.cachedAt < FILE_CACHE_TTL_MS) {
        return hit;
      }
    }

    const msg = await client.getMessage(chatId, messageId);
    if (!msg) {
      throw new Error(`Telegram message ${chatId}/${messageId} not found.`);
    }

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

  private async streamSegmentSlice(
    client: Client,
    chatId: string | number,
    msgId: number,
    partStart: number,
    partNeed: number,
    signal: AbortSignal,
    emit: (bytes: Uint8Array) => void
  ): Promise<void> {
    if (partNeed <= 0 || signal.aborted) return;

    const runDownload = async (forceRefresh: boolean) => {
      const media = await this.resolveMedia(client, chatId, msgId, forceRefresh);
      const alignedOffset = Math.floor(partStart / CHUNK_SIZE) * CHUNK_SIZE;
      let toSkip = partStart - alignedOffset;
      let remaining = partNeed;
      let emittedAny = false;

      try {
        for await (const chunk of client.download(media.fileId, {
          chunkSize: CHUNK_SIZE,
          offset: alignedOffset,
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
            emit(view.subarray(0, remaining));
            emittedAny = true;
            remaining = 0;
            break;
          } else {
            emit(view);
            emittedAny = true;
            remaining -= view.byteLength;
          }
        }
      } catch (err: any) {
        const msg = String(err?.message || err || "").toUpperCase();
        if (!forceRefresh && !emittedAny && !signal.aborted && msg.includes("FILE_REFERENCE")) {
          await runDownload(true);
          return;
        }
        throw err;
      }
    };

    await runDownload(false);
  }

  private async pumpPhysicalRange(
    client: Client,
    chatId: string | number,
    segments: PartSegment[],
    physStart: number,
    physLen: number,
    signal: AbortSignal,
    emit: (bytes: Uint8Array) => void
  ): Promise<void> {
    const physEndExcl = physStart + physLen;
    for (const seg of segments) {
      if (signal.aborted) break;
      if (seg.end <= physStart || seg.start >= physEndExcl) continue;
      const partStart = Math.max(physStart, seg.start) - seg.start;
      const partEndExcl = Math.min(physEndExcl, seg.end) - seg.start;
      const partNeed = partEndExcl - partStart;
      await this.streamSegmentSlice(client, chatId, seg.msgId, partStart, partNeed, signal, emit);
    }
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/ping") {
      return new Response(JSON.stringify({ ok: true, connected: Boolean(this.client?.connected) }), {
        headers: { "Content-Type": "application/json" },
      });
    }

    if (request.method !== "POST" || url.pathname !== "/stream") {
      return new Response("Not found", { status: 404 });
    }

    try {
      const body = (await request.json()) as StreamRequestBody;
      const client = await this.getClient(body.botIndex);

      const innerOffset = Math.max(0, Math.floor(Number(body.innerOffset || 0)));
      const compMethod = Number(body.compMethod || 0);
      const compSize = Math.max(0, Math.floor(Number(body.compSize || 0)));

      // Validate the anchor message up front so 404s return clean HTTP errors before streaming starts
      const anchorMedia = await this.resolveMedia(client, body.chatId, body.messageId, false);
      const fileSize = Number(body.totalSize || anchorMedia.fileSize || 0);
      if (fileSize <= 0) {
        return new Response("Unable to determine media file size.", { status: 400 });
      }

      const start = Math.max(0, body.start);
      const end = Math.min(fileSize - 1, body.end);
      const expectedLen = end - start + 1;
      const physicalNeededEnd = compMethod === 8 ? compSize : end + 1;
      const segments = this.buildSegments(body, innerOffset, physicalNeededEnd);

      const abortCtrl = new AbortController();
      let outputStream: ReadableStream<Uint8Array>;

      if (compMethod === 8 && compSize > 0) {
        // DEFLATE-compressed ZIP entry: stream compressed bytes -> DecompressionStream("deflate-raw") -> slice [start..end]
        const rawCompressed = new ReadableStream<Uint8Array>({
          start: async (rawCtrl) => {
            try {
              await this.pumpPhysicalRange(
                client,
                body.chatId,
                segments,
                innerOffset,
                compSize,
                abortCtrl.signal,
                (bytes) => {
                  if (!abortCtrl.signal.aborted) rawCtrl.enqueue(bytes);
                }
              );
              if (!abortCtrl.signal.aborted) rawCtrl.close();
            } catch (err) {
              if (!abortCtrl.signal.aborted) rawCtrl.error(err);
            }
          },
          cancel() {
            abortCtrl.abort();
          },
        });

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
                  controller.close();
                  return;
                }
                controller.enqueue(view);
                remaining -= view.byteLength;
                if (remaining <= 0) {
                  abortCtrl.abort();
                  reader.cancel().catch(() => {});
                  controller.close();
                  return;
                }
                return;
              }
              controller.close();
            } catch (err) {
              if (!abortCtrl.signal.aborted) controller.error(err);
            }
          },
          cancel() {
            abortCtrl.abort();
            reader.cancel().catch(() => {});
          },
        });
      } else {
        // Single file, raw .001 splits, or single/split STORED .zip (zero-copy instant byte-range seek)
        outputStream = new ReadableStream<Uint8Array>({
          start: async (controller) => {
            try {
              await this.pumpPhysicalRange(
                client,
                body.chatId,
                segments,
                innerOffset + start,
                expectedLen,
                abortCtrl.signal,
                (bytes) => {
                  if (!abortCtrl.signal.aborted) controller.enqueue(bytes);
                }
              );
              if (!abortCtrl.signal.aborted) controller.close();
            } catch (err) {
              if (!abortCtrl.signal.aborted) controller.error(err);
            }
          },
          cancel() {
            abortCtrl.abort();
          },
        });
      }

      const headers = new Headers({
        "Content-Type": body.mime || anchorMedia.mimeType || "application/octet-stream",
        "Accept-Ranges": "bytes",
        "Content-Length": String(expectedLen),
        "Cache-Control": "no-store",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers":
          "Content-Range, Content-Length, Accept-Ranges, Content-Type, Content-Disposition",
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

      return new Response(outputStream, { status: body.status, headers });
    } catch (err: any) {
      return new Response(`MTProto DO error: ${err?.message || String(err)}`, {
        status: 502,
        headers: { "Access-Control-Allow-Origin": "*" },
      });
    }
  }
}
