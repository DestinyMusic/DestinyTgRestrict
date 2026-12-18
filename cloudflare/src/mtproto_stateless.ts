import { connect } from "cloudflare:sockets";
import { aes256IgeEncrypt, aes256IgeDecrypt } from "./aes_ige";

export interface ResolvedPart {
  mid: number;
  dc: number;
  id: string;        // int64 as string
  ah: string;        // access_hash int64 as string
  ref: string;       // base64 file_reference
  size: number;
  mime?: string;
}

export interface ResolvedMediaBundle {
  botId: string;
  apiId: number;
  dcKeys: Record<string, string>; // dc_id -> base64 256-byte auth_key
  parts: Record<string, ResolvedPart>; // msg_id -> ResolvedPart
}

const DC_IPS: Record<number, string> = {
  1: "149.154.175.53",
  2: "149.154.167.51",
  3: "149.154.175.100",
  4: "149.154.167.91",
  5: "91.108.56.130",
};

const TL_LAYER = 233;
const INTERMEDIATE_INIT = new Uint8Array([0xee, 0xee, 0xee, 0xee]);

// TL Constructor IDs (uint32 LE)
const CID_INVOKE_WITH_LAYER = 0xda9b0d0d;
const CID_INIT_CONNECTION = 0xc1cd5ea9;
const CID_UPLOAD_GET_FILE = 0xbe5335be;
const CID_INPUT_DOC_LOC = 0xbad07584;
const CID_UPLOAD_FILE = 0x096a18d5;
const CID_UPLOAD_FILE_CDN = 0xf18cda44;
const CID_MSG_CONTAINER = 0x73f1f8dc;
const CID_GZIP_PACKED = 0x3072cfa1;
const CID_RPC_RESULT = 0xf35c6d01;
const CID_RPC_ERROR = 0x2144ca19;
const CID_BAD_SERVER_SALT = 0xedab447b;
const CID_BAD_MSG_NOTIF = 0xa7eff811;
const CID_NEW_SESSION = 0x9ec20908;

// Isolate-level caches (zero DO cost, survives across requests in warm isolate)
const _saltCache = new Map<string, bigint>();
const _authKeyIdCache = new Map<string, Uint8Array<ArrayBuffer>>();
let _clockOffsetSec = 0;

export class MtprotoRpcError extends Error {
  code: number;
  rpcMessage: string;
  constructor(code: number, rpcMessage: string) {
    super(`RPC_ERROR ${code}: ${rpcMessage}`);
    this.code = code;
    this.rpcMessage = rpcMessage;
  }
}

function concatBytes(...arrs: Uint8Array[]): Uint8Array<ArrayBuffer> {
  let total = 0;
  for (const a of arrs) total += a.byteLength;
  const out = new Uint8Array(total);
  let off = 0;
  for (const a of arrs) {
    out.set(a, off);
    off += a.byteLength;
  }
  return out;
}

export function b64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function sha256(data: Uint8Array): Promise<Uint8Array<ArrayBuffer>> {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", data as BufferSource));
}

async function getAuthKeyId(cacheTag: string, authKey: Uint8Array): Promise<Uint8Array<ArrayBuffer>> {
  const hit = _authKeyIdCache.get(cacheTag);
  if (hit) return hit;
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-1", authKey as BufferSource));
  const id = new Uint8Array(8);
  id.set(digest.subarray(12, 20));
  if (_authKeyIdCache.size > 128) _authKeyIdCache.clear();
  _authKeyIdCache.set(cacheTag, id);
  return id;
}

async function mtprotoKdf2(
  authKey: Uint8Array,
  msgKey: Uint8Array,
  fromServer: boolean
): Promise<{ aesKey: Uint8Array<ArrayBuffer>; aesIv: Uint8Array<ArrayBuffer> }> {
  const x = fromServer ? 8 : 0;
  const aIn = new Uint8Array(52);
  aIn.set(msgKey, 0);
  aIn.set(authKey.subarray(x, x + 36), 16);

  const bIn = new Uint8Array(52);
  bIn.set(authKey.subarray(40 + x, 76 + x), 0);
  bIn.set(msgKey, 36);

  const [shaA, shaB] = await Promise.all([sha256(aIn), sha256(bIn)]);

  const aesKey = new Uint8Array(32);
  aesKey.set(shaA.subarray(0, 8), 0);
  aesKey.set(shaB.subarray(8, 24), 8);
  aesKey.set(shaA.subarray(24, 32), 24);

  const aesIv = new Uint8Array(32);
  aesIv.set(shaB.subarray(0, 8), 0);
  aesIv.set(shaA.subarray(8, 24), 8);
  aesIv.set(shaB.subarray(24, 32), 24);

  return { aesKey, aesIv };
}

function encodeTlBytes(bytes: Uint8Array): Uint8Array<ArrayBuffer> {
  const len = bytes.byteLength;
  if (len < 254) {
    const pad = (4 - ((1 + len) & 3)) & 3;
    const out = new Uint8Array(1 + len + pad);
    out[0] = len;
    out.set(bytes, 1);
    return out;
  }
  const pad = (4 - ((4 + len) & 3)) & 3;
  const out = new Uint8Array(4 + len + pad);
  out[0] = 254;
  out[1] = len & 0xff;
  out[2] = (len >>> 8) & 0xff;
  out[3] = (len >>> 16) & 0xff;
  out.set(bytes, 4);
  return out;
}

function encodeTlString(s: string): Uint8Array<ArrayBuffer> {
  return encodeTlBytes(new TextEncoder().encode(s));
}

function decodeTlBytes(buf: Uint8Array, offset: number): { bytes: Uint8Array; next: number } {
  const first = buf[offset];
  let len: number;
  let start: number;
  let hdr: number;
  if (first < 254) {
    len = first;
    hdr = 1;
    start = offset + 1;
  } else {
    len = buf[offset + 1] | (buf[offset + 2] << 8) | (buf[offset + 3] << 16);
    hdr = 4;
    start = offset + 4;
  }
  const pad = (4 - ((hdr + len) & 3)) & 3;
  return { bytes: buf.subarray(start, start + len), next: start + len + pad };
}

function u32le(val: number): Uint8Array<ArrayBuffer> {
  const b = new Uint8Array(4);
  new DataView(b.buffer).setUint32(0, val >>> 0, true);
  return b;
}

function i64le(val: bigint): Uint8Array<ArrayBuffer> {
  const b = new Uint8Array(8);
  new DataView(b.buffer).setBigInt64(0, val, true);
  return b;
}

function buildUploadGetFileTl(part: ResolvedPart, offset: number, limit: number): Uint8Array<ArrayBuffer> {
  const fileRef = b64ToBytes(part.ref);
  return concatBytes(
    u32le(CID_UPLOAD_GET_FILE),
    u32le(1), // flags: bit 0 = precise
    u32le(CID_INPUT_DOC_LOC),
    i64le(BigInt(part.id)),
    i64le(BigInt(part.ah)),
    encodeTlBytes(fileRef),
    encodeTlString(""), // thumb_size
    i64le(BigInt(offset)),
    u32le(limit)
  );
}

function wrapInitConnection(apiId: number, query: Uint8Array): Uint8Array<ArrayBuffer> {
  return concatBytes(
    u32le(CID_INVOKE_WITH_LAYER),
    u32le(TL_LAYER),
    u32le(CID_INIT_CONNECTION),
    u32le(0), // flags
    u32le(apiId),
    encodeTlString("DestinyEdge"),
    encodeTlString("Cloudflare"),
    encodeTlString("5.0"),
    encodeTlString("en"),
    encodeTlString(""),
    encodeTlString("en"),
    query
  );
}

async function gunzip(data: Uint8Array): Promise<Uint8Array<ArrayBuffer>> {
  const ds = new DecompressionStream("gzip");
  const writer = ds.writable.getWriter();
  writer.write(data as BufferSource);
  writer.close();
  const ab = await new Response(ds.readable).arrayBuffer();
  return new Uint8Array(ab);
}

class FramedTcpReader {
  private reader: ReadableStreamDefaultReader<Uint8Array>;
  private chunks: Uint8Array[] = [];
  private headIdx = 0;
  private headOff = 0;
  private buffered = 0;

  constructor(readable: ReadableStream<Uint8Array>) {
    this.reader = readable.getReader();
  }

  private async readExact(n: number): Promise<Uint8Array<ArrayBuffer>> {
    while (this.buffered < n) {
      const { done, value } = await this.reader.read();
      if (done || !value) throw new Error("Telegram TCP connection closed.");
      if (value.byteLength > 0) {
        this.chunks.push(value);
        this.buffered += value.byteLength;
      }
    }

    const first = this.chunks[this.headIdx];
    if (this.headOff === 0 && first.byteLength === n) {
      this.headIdx += 1;
      this.buffered -= n;
      if (this.headIdx >= this.chunks.length) {
        this.chunks.length = 0;
        this.headIdx = 0;
      }
      return first as Uint8Array<ArrayBuffer>;
    }

    const out = new Uint8Array(n);
    let written = 0;
    while (written < n) {
      const head = this.chunks[this.headIdx];
      const avail = head.byteLength - this.headOff;
      const take = Math.min(avail, n - written);
      out.set(head.subarray(this.headOff, this.headOff + take), written);
      written += take;
      this.buffered -= take;
      this.headOff += take;
      if (this.headOff >= head.byteLength) {
        this.headIdx += 1;
        this.headOff = 0;
      }
    }
    if (this.headIdx >= this.chunks.length) {
      this.chunks.length = 0;
      this.headIdx = 0;
    } else if (this.headIdx > 16) {
      this.chunks = this.chunks.slice(this.headIdx);
      this.headIdx = 0;
    }
    return out;
  }

  async readPacket(): Promise<Uint8Array<ArrayBuffer>> {
    const lenBuf = await this.readExact(4);
    const rawLen = new DataView(lenBuf.buffer, lenBuf.byteOffset, 4).getUint32(0, true);
    const len = rawLen & 0x7fffffff;
    if (len === 0 || len > 16 * 1024 * 1024) {
      throw new Error(`Invalid MTProto frame length: ${len}`);
    }
    return await this.readExact(len);
  }

  close() {
    this.chunks.length = 0;
    this.headIdx = 0;
    this.buffered = 0;
    this.headOff = 0;
    this.reader.cancel().catch(() => {});
  }
}

class EphemeralDcSession {
  private dc: number;
  private saltKey: string;
  private apiId: number;
  private authKey: Uint8Array;
  private authKeyId!: Uint8Array<ArrayBuffer>;
  private sessionId: bigint;
  private salt: bigint;
  private seqCounter = 0;
  private lastMsgId = 0n;
  private initialized = false;

  private socket: ReturnType<typeof connect> | null = null;
  private writer: WritableStreamDefaultWriter<Uint8Array> | null = null;
  private reader: FramedTcpReader | null = null;
  private pendingResults = new Map<bigint, Uint8Array | MtprotoRpcError>();
  private saltRejected = new Set<bigint>();

  hasSalt(): boolean {
    return this.salt !== 0n;
  }

  constructor(dc: number, botId: string, apiId: number, authKey: Uint8Array) {
    this.dc = dc;
    this.saltKey = `${botId}:${dc}`;
    this.apiId = apiId;
    this.authKey = authKey;
    const rnd = new Uint8Array(8);
    crypto.getRandomValues(rnd);
    this.sessionId = new DataView(rnd.buffer).getBigInt64(0, true);
    this.salt = _saltCache.get(this.saltKey) ?? 0n;
  }

  private nextMsgId(): bigint {
    const nowMs = Date.now() + _clockOffsetSec * 1000;
    const sec = BigInt(Math.floor(nowMs / 1000));
    const frac = BigInt(Math.floor((nowMs % 1000) * 4_294_967)) & 0xfffffffcn;
    let id = (sec << 32n) | frac;
    if (id <= this.lastMsgId) {
      id = this.lastMsgId + 4n;
    }
    this.lastMsgId = id;
    return id;
  }

  private nextSeqNo(): number {
    const seq = this.seqCounter * 2 + 1;
    this.seqCounter += 1;
    return seq;
  }

  async open(): Promise<void> {
    const host = DC_IPS[this.dc];
    if (!host) throw new Error(`Unsupported Telegram DC: ${this.dc}`);
    this.authKeyId = await getAuthKeyId(this.saltKey, this.authKey);
    this.socket = connect({ hostname: host, port: 443 }, { secureTransport: "off" });
    this.writer = this.socket.writable.getWriter();
    this.reader = new FramedTcpReader(this.socket.readable);
    await this.writer.write(INTERMEDIATE_INIT);
  }

  close(): void {
    this.reader?.close();
    this.writer?.close().catch(() => {});
    this.socket?.close().catch(() => {});
    this.reader = null;
    this.writer = null;
    this.socket = null;
  }

  private async sendEncrypted(body: Uint8Array): Promise<bigint> {
    if (!this.writer) throw new Error("Socket not open.");
    const msgId = this.nextMsgId();
    const seqNo = this.nextSeqNo();

    const baseLen = 32 + body.byteLength;
    const padLen = 12 + ((16 - ((baseLen + 12) & 15)) & 15);
    const plain = new Uint8Array(baseLen + padLen);
    const dv = new DataView(plain.buffer);
    dv.setBigInt64(0, this.salt, true);
    dv.setBigInt64(8, this.sessionId, true);
    dv.setBigInt64(16, msgId, true);
    dv.setInt32(24, seqNo, true);
    dv.setInt32(28, body.byteLength, true);
    plain.set(body, 32);
    crypto.getRandomValues(plain.subarray(baseLen));

    const mkIn = new Uint8Array(32 + plain.byteLength);
    mkIn.set(this.authKey.subarray(88, 120), 0);
    mkIn.set(plain, 32);
    const mkLarge = await sha256(mkIn);
    const msgKey = mkLarge.subarray(8, 24);

    const { aesKey, aesIv } = await mtprotoKdf2(this.authKey, msgKey, false);
    const enc = aes256IgeEncrypt(plain, aesKey, aesIv);

    const packetLen = 8 + 16 + enc.byteLength;
    const frame = new Uint8Array(4 + packetLen);
    new DataView(frame.buffer).setUint32(0, packetLen, true);
    frame.set(this.authKeyId, 4);
    frame.set(msgKey, 12);
    frame.set(enc, 28);

    await this.writer.write(frame);
    return msgId;
  }

  private async processMessage(body: Uint8Array, serverMsgId: bigint): Promise<{ retrySalt?: bigint; retryTime?: boolean }> {
    if (body.byteLength < 4) return {};
    const dv = new DataView(body.buffer, body.byteOffset, body.byteLength);
    const cid = dv.getUint32(0, true);

    if (cid === CID_GZIP_PACKED) {
      const { bytes } = decodeTlBytes(body, 4);
      const inflated = await gunzip(bytes);
      return await this.processMessage(inflated, serverMsgId);
    }

    if (cid === CID_MSG_CONTAINER) {
      const count = dv.getInt32(4, true);
      let off = 8;
      let res: { retrySalt?: bigint; retryTime?: boolean } = {};
      for (let i = 0; i < count && off + 16 <= body.byteLength; i++) {
        const innerMsgId = dv.getBigInt64(off, true);
        const innerLen = dv.getInt32(off + 12, true);
        off += 16;
        const innerBody = body.subarray(off, off + innerLen);
        off += innerLen;
        const r = await this.processMessage(innerBody, innerMsgId);
        if (r.retrySalt !== undefined) res.retrySalt = r.retrySalt;
        if (r.retryTime) res.retryTime = true;
      }
      return res;
    }

    if (cid === CID_BAD_SERVER_SALT) {
      const badMsgId = dv.getBigInt64(4, true);
      const newSalt = dv.getBigInt64(20, true);
      this.salt = newSalt;
      _saltCache.set(this.saltKey, newSalt);
      this.saltRejected.add(badMsgId);
      return { retrySalt: badMsgId };
    }

    if (cid === CID_BAD_MSG_NOTIF) {
      const errCode = dv.getInt32(16, true);
      if (errCode === 16 || errCode === 17) {
        const srvSec = Number(serverMsgId >> 32n);
        _clockOffsetSec = srvSec - Math.floor(Date.now() / 1000);
        this.lastMsgId = 0n;
        return { retryTime: true };
      }
      throw new Error(`MTProto bad_msg_notification code=${errCode}`);
    }

    if (cid === CID_NEW_SESSION) {
      const srvSalt = dv.getBigInt64(20, true);
      this.salt = srvSalt;
      _saltCache.set(this.saltKey, srvSalt);
      return {};
    }

    if (cid === CID_RPC_RESULT) {
      const reqMsgId = dv.getBigInt64(4, true);
      let resBody = body.subarray(12);
      if (resBody.byteLength >= 4) {
        const resCid = new DataView(resBody.buffer, resBody.byteOffset, 4).getUint32(0, true);
        if (resCid === CID_GZIP_PACKED) {
          const { bytes } = decodeTlBytes(resBody, 4);
          resBody = await gunzip(bytes);
        }
      }
      const finalCid = new DataView(resBody.buffer, resBody.byteOffset, 4).getUint32(0, true);
      if (finalCid === CID_RPC_ERROR) {
        const errDv = new DataView(resBody.buffer, resBody.byteOffset, resBody.byteLength);
        const code = errDv.getInt32(4, true);
        const { bytes: msgBytes } = decodeTlBytes(resBody, 8);
        const msg = new TextDecoder().decode(msgBytes);
        this.pendingResults.set(reqMsgId, new MtprotoRpcError(code, msg));
      } else {
        this.pendingResults.set(reqMsgId, resBody);
      }
    }
    return {};
  }

  private async readOneEnvelope(): Promise<{ retrySalt?: bigint; retryTime?: boolean }> {
    if (!this.reader) throw new Error("Reader closed.");
    const pkt = await this.reader.readPacket();
    if (pkt.byteLength === 4) {
      const code = new DataView(pkt.buffer, pkt.byteOffset, 4).getInt32(0, true);
      throw new MtprotoRpcError(Math.abs(code), `TRANSPORT_ERROR_${code}`);
    }
    if (pkt.byteLength < 40) {
      throw new Error(`Short MTProto packet (${pkt.byteLength} bytes)`);
    }
    const msgKey = pkt.subarray(8, 24);
    const enc = pkt.subarray(24);
    const { aesKey, aesIv } = await mtprotoKdf2(this.authKey, msgKey, true);
    const plain = aes256IgeDecrypt(enc, aesKey, aesIv);
    const dv = new DataView(plain.buffer, plain.byteOffset, plain.byteLength);
    const serverMsgId = dv.getBigInt64(16, true);
    const msgLen = dv.getInt32(28, true);
    if (msgLen < 0 || 32 + msgLen > plain.byteLength) {
      throw new Error(`Corrupt MTProto inner length (${msgLen})`);
    }
    const body = plain.subarray(32, 32 + msgLen);
    return await this.processMessage(body, serverMsgId);
  }

  async sendGetFile(part: ResolvedPart, offset: number, limit: number): Promise<bigint> {
    let tl: Uint8Array = buildUploadGetFileTl(part, offset, limit);
    if (!this.initialized) {
      tl = wrapInitConnection(this.apiId, tl);
      this.initialized = true;
    }
    return await this.sendEncrypted(tl);
  }

  async awaitResult(
    reqMsgId: bigint,
    resendFn?: () => Promise<bigint>
  ): Promise<Uint8Array> {
    let targetId = reqMsgId;
    let retries = 0;

    while (true) {
      const hit = this.pendingResults.get(targetId);
      if (hit !== undefined) {
        this.pendingResults.delete(targetId);
        if (hit instanceof MtprotoRpcError) throw hit;
        return hit;
      }
      if (this.saltRejected.delete(targetId) && resendFn && retries < 2) {
        retries += 1;
        this.initialized = false;
        targetId = await resendFn();
        continue;
      }

      const ev = await this.readOneEnvelope();
      if (ev.retryTime && resendFn && retries < 2) {
        retries += 1;
        this.initialized = false;
        targetId = await resendFn();
      }
    }
  }
}

function parseUploadFileBytes(resBody: Uint8Array): Uint8Array {
  const cid = new DataView(resBody.buffer, resBody.byteOffset, 4).getUint32(0, true);
  if (cid === CID_UPLOAD_FILE_CDN) {
    throw new MtprotoRpcError(502, "CDN_REDIRECT_UNSUPPORTED");
  }
  if (cid !== CID_UPLOAD_FILE) {
    throw new Error(`Unexpected upload.getFile constructor: 0x${cid.toString(16)}`);
  }
  // 4 (cid) + 4 (storage.FileType) + 4 (mtime) = 12
  return decodeTlBytes(resBody, 12).bytes;
}

export interface PhysicalSegment {
  msgId: number;
  start: number;
  end: number;
  size: number;
}

/**
 * Pure stateless async generator streaming [physStart, physStart + physLen) across
 * one or more Telegram parts (single files, .001 splits, ZIP64 STORED entries).
 */
export async function* streamTelegramStateless(
  bundle: ResolvedMediaBundle,
  segments: PhysicalSegment[],
  physStart: number,
  physLen: number,
  chunkSize: number,
  signal?: AbortSignal
): AsyncGenerator<Uint8Array> {
  const physEndExcl = physStart + physLen;
  const openSessions = new Map<number, EphemeralDcSession>();

  const getSession = async (dc: number): Promise<EphemeralDcSession> => {
    let sess = openSessions.get(dc);
    if (sess) return sess;
    const keyB64 = bundle.dcKeys[String(dc)];
    if (!keyB64) throw new Error(`Missing MTProto auth_key for DC ${dc}`);
    sess = new EphemeralDcSession(dc, bundle.botId, bundle.apiId, b64ToBytes(keyB64));
    await sess.open();
    openSessions.set(dc, sess);
    return sess;
  };

  try {
    for (const seg of segments) {
      if (signal?.aborted) break;
      if (seg.end <= physStart || seg.start >= physEndExcl) continue;

      const part = bundle.parts[String(seg.msgId)];
      if (!part) throw new Error(`Missing resolved metadata for msg ${seg.msgId}`);

      const partStart = Math.max(physStart, seg.start) - seg.start;
      const partEndExcl = Math.min(physEndExcl, seg.end) - seg.start;
      let remaining = partEndExcl - partStart;
      if (remaining <= 0) continue;

      const alignedStart = Math.floor(partStart / chunkSize) * chunkSize;
      let toSkip = partStart - alignedStart;
      const totalToRead = toSkip + remaining;
      const numChunks = Math.ceil(totalToRead / chunkSize);

      const sess = await getSession(part.dc);

      const sendChunk = (idx: number) => sess.sendGetFile(part, alignedStart + idx * chunkSize, chunkSize);
      const inflight: Array<{ idx: number; msgId: bigint }> = [];
      let nextToSend = 0;
      const PIPELINE = 4;

      const fillPipeline = async (cap = PIPELINE) => {
        while (nextToSend < numChunks && inflight.length < cap && !signal?.aborted) {
          const idx = nextToSend++;
          const mid = await sendChunk(idx);
          inflight.push({ idx, msgId: mid });
        }
      };

      // If salt is warm, fire all 4 chunks immediately in 1 parallel burst; if cold, confirm chunk 0 first
      await fillPipeline(sess.hasSalt() ? PIPELINE : 1);

      while (inflight.length > 0 && remaining > 0 && !signal?.aborted) {
        const cur = inflight.shift()!;
        const body = await sess.awaitResult(cur.msgId, () => sendChunk(cur.idx));
        await fillPipeline(PIPELINE);
        let bytes = parseUploadFileBytes(body);
        if (bytes.byteLength === 0) break;
        if (toSkip > 0) {
          if (bytes.byteLength <= toSkip) {
            toSkip -= bytes.byteLength;
            continue;
          }
          bytes = bytes.subarray(toSkip);
          toSkip = 0;
        }
        const take = Math.min(remaining, bytes.byteLength);
        remaining -= take;
        yield bytes.subarray(0, take);
      }
    }
  } finally {
    for (const s of openSessions.values()) {
      s.close();
    }
    openSessions.clear();
  }
}
