import { DurableObject } from "cloudflare:workers";
import { Client, StorageMemory } from "@mtkruto/mtkruto";

export interface Env {
  TG_STREAM_DO: DurableObjectNamespace<TgStreamDO>;
  STREAM_SECRET: string;
  TG_API_ID: string;
  TG_API_HASH: string;
  TG_BOT_TOKENS: string; // Comma-separated dedicated bot tokens (never reuse Render's bots)
  MAX_WINDOW_MB?: string;
}

interface StreamRequestBody {
  botIndex: number;
  chatId: string | number;
  messageId: number;
  start: number;
  end: number;
  totalSize: number;
  mime: string;
  filename: string;
  status: 200 | 206;
}

export class TgStreamDO extends DurableObject<Env> {
  private client: Client | null = null;
  private botToken: string = "";
  private connecting: Promise<Client> | null = null;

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
      return c;
    })();

    try {
      return await this.connecting;
    } finally {
      this.connecting = null;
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

      const msg = await client.getMessage(body.chatId, body.messageId);
      if (!msg) {
        return new Response("Telegram message not found.", { status: 404 });
      }

      // Resolve file_id from audio, video, document, or voice attachment
      const media: any =
        (msg as any).video ||
        (msg as any).audio ||
        (msg as any).document ||
        (msg as any).voice ||
        (msg as any).animation;

      if (!media || !media.fileId) {
        return new Response("Message has no downloadable media.", { status: 404 });
      }

      const fileSize = Number(body.totalSize || media.fileSize || 0);
      if (fileSize <= 0) {
        return new Response("Unable to determine media file size.", { status: 400 });
      }

      const start = Math.max(0, body.start);
      const end = Math.min(fileSize - 1, body.end);
      const expectedLen = end - start + 1;

      // MTKruto downloads in 512 KB aligned chunks via upload.getFile
      const CHUNK_SIZE = 512 * 1024;
      const alignedOffset = Math.floor(start / CHUNK_SIZE) * CHUNK_SIZE;
      const skipFirst = start - alignedOffset;

      let remaining = expectedLen;
      let toSkip = skipFirst;

      const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
          try {
            for await (const chunk of client.download(media.fileId, {
              chunkSize: CHUNK_SIZE,
              offset: alignedOffset,
            })) {
              if (remaining <= 0) break;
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
                controller.enqueue(view.subarray(0, remaining));
                remaining = 0;
                break;
              } else {
                controller.enqueue(view);
                remaining -= view.byteLength;
              }
            }
            controller.close();
          } catch (err) {
            controller.error(err);
          }
        },
      });

      const headers = new Headers({
        "Content-Type": body.mime || media.mimeType || "application/octet-stream",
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

      return new Response(stream, { status: body.status, headers });
    } catch (err: any) {
      return new Response(`MTProto DO error: ${err?.message || String(err)}`, {
        status: 502,
        headers: { "Access-Control-Allow-Origin": "*" },
      });
    }
  }
}
