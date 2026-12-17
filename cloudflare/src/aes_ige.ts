// High-speed signed Int32Array + unrolled 14-round AES-256-IGE for V8 / Cloudflare Workers

const SBOX = new Uint8Array([
  0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
  0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
  0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
  0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
  0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
  0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
  0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
  0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
  0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
  0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
  0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
  0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
  0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
  0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
  0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
  0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
]);

const INV_SBOX = new Uint8Array(256);
const TE0 = new Int32Array(256);
const TE1 = new Int32Array(256);
const TE2 = new Int32Array(256);
const TE3 = new Int32Array(256);
const TD0 = new Int32Array(256);
const TD1 = new Int32Array(256);
const TD2 = new Int32Array(256);
const TD3 = new Int32Array(256);
const RCON = new Uint8Array([0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]);

function xtime(a: number): number {
  return ((a << 1) ^ (a & 0x80 ? 0x1b : 0)) & 0xff;
}

function gmul(a: number, b: number): number {
  let p = 0;
  let aa = a;
  let bb = b;
  for (let i = 0; i < 8; i++) {
    if (bb & 1) p ^= aa;
    aa = xtime(aa);
    bb >>>= 1;
  }
  return p;
}

(function initTables() {
  for (let i = 0; i < 256; i++) INV_SBOX[SBOX[i]] = i;
  for (let i = 0; i < 256; i++) {
    const s = SBOX[i];
    const s2 = xtime(s);
    const s3 = s2 ^ s;
    const te = (s2 << 24) | (s << 16) | (s << 8) | s3;
    TE0[i] = te;
    TE1[i] = (te >>> 8) | (te << 24);
    TE2[i] = (te >>> 16) | (te << 16);
    TE3[i] = (te >>> 24) | (te << 8);

    const is = INV_SBOX[i];
    const td = (gmul(is, 14) << 24) | (gmul(is, 9) << 16) | (gmul(is, 13) << 8) | gmul(is, 11);
    TD0[i] = td;
    TD1[i] = (td >>> 8) | (td << 24);
    TD2[i] = (td >>> 16) | (td << 16);
    TD3[i] = (td >>> 24) | (td << 8);
  }
})();

const _ek = new Int32Array(60);
const _dk = new Int32Array(60);

function expandEncryptKey256(key: Uint8Array): Int32Array {
  for (let i = 0; i < 8; i++) {
    const o = i * 4;
    _ek[i] = (key[o] << 24) | (key[o + 1] << 16) | (key[o + 2] << 8) | key[o + 3];
  }
  for (let i = 8; i < 60; i++) {
    let temp = _ek[i - 1];
    if ((i & 7) === 0) {
      temp = (
        (SBOX[(temp >>> 16) & 255] << 24) |
        (SBOX[(temp >>> 8) & 255] << 16) |
        (SBOX[temp & 255] << 8) |
        SBOX[temp >>> 24]
      ) ^ (RCON[i >>> 3] << 24);
    } else if ((i & 7) === 4) {
      temp =
        (SBOX[temp >>> 24] << 24) |
        (SBOX[(temp >>> 16) & 255] << 16) |
        (SBOX[(temp >>> 8) & 255] << 8) |
        SBOX[temp & 255];
    }
    _ek[i] = _ek[i - 8] ^ temp;
  }
  return _ek;
}

function expandDecryptKey256(key: Uint8Array): Int32Array {
  const ek = expandEncryptKey256(key);
  for (let r = 0; r <= 14; r++) {
    const src = (14 - r) * 4;
    const dst = r * 4;
    _dk[dst] = ek[src];
    _dk[dst + 1] = ek[src + 1];
    _dk[dst + 2] = ek[src + 2];
    _dk[dst + 3] = ek[src + 3];
  }
  for (let i = 4; i < 56; i++) {
    const x = _dk[i];
    _dk[i] =
      TD0[SBOX[x >>> 24]] ^
      TD1[SBOX[(x >>> 16) & 255]] ^
      TD2[SBOX[(x >>> 8) & 255]] ^
      TD3[SBOX[x & 255]];
  }
  return _dk;
}

export function aes256IgeEncrypt(
  input: Uint8Array,
  key: Uint8Array,
  iv: Uint8Array
): Uint8Array<ArrayBuffer> {
  const len = input.byteLength;
  const out = new Uint8Array(len);
  const w = expandEncryptKey256(key);
  const te0 = TE0, te1 = TE1, te2 = TE2, te3 = TE3, sb = SBOX;

  let c0 = (iv[0] << 24) | (iv[1] << 16) | (iv[2] << 8) | iv[3];
  let c1 = (iv[4] << 24) | (iv[5] << 16) | (iv[6] << 8) | iv[7];
  let c2 = (iv[8] << 24) | (iv[9] << 16) | (iv[10] << 8) | iv[11];
  let c3 = (iv[12] << 24) | (iv[13] << 16) | (iv[14] << 8) | iv[15];

  let p0 = (iv[16] << 24) | (iv[17] << 16) | (iv[18] << 8) | iv[19];
  let p1 = (iv[20] << 24) | (iv[21] << 16) | (iv[22] << 8) | iv[23];
  let p2 = (iv[24] << 24) | (iv[25] << 16) | (iv[26] << 8) | iv[27];
  let p3 = (iv[28] << 24) | (iv[29] << 16) | (iv[30] << 8) | iv[31];

  for (let off = 0; off < len; off += 16) {
    const in0 = (input[off] << 24) | (input[off + 1] << 16) | (input[off + 2] << 8) | input[off + 3];
    const in1 = (input[off + 4] << 24) | (input[off + 5] << 16) | (input[off + 6] << 8) | input[off + 7];
    const in2 = (input[off + 8] << 24) | (input[off + 9] << 16) | (input[off + 10] << 8) | input[off + 11];
    const in3 = (input[off + 12] << 24) | (input[off + 13] << 16) | (input[off + 14] << 8) | input[off + 15];

    let s0 = in0 ^ c0 ^ w[0];
    let s1 = in1 ^ c1 ^ w[1];
    let s2 = in2 ^ c2 ^ w[2];
    let s3 = in3 ^ c3 ^ w[3];
    let t0 = 0, t1 = 0, t2 = 0, t3 = 0;

    for (let r = 4; r < 56; r += 4) {
      t0 = te0[s0 >>> 24] ^ te1[(s1 >>> 16) & 255] ^ te2[(s2 >>> 8) & 255] ^ te3[s3 & 255] ^ w[r];
      t1 = te0[s1 >>> 24] ^ te1[(s2 >>> 16) & 255] ^ te2[(s3 >>> 8) & 255] ^ te3[s0 & 255] ^ w[r + 1];
      t2 = te0[s2 >>> 24] ^ te1[(s3 >>> 16) & 255] ^ te2[(s0 >>> 8) & 255] ^ te3[s1 & 255] ^ w[r + 2];
      t3 = te0[s3 >>> 24] ^ te1[(s0 >>> 16) & 255] ^ te2[(s1 >>> 8) & 255] ^ te3[s2 & 255] ^ w[r + 3];
      s0 = t0; s1 = t1; s2 = t2; s3 = t3;
    }

    t0 = ((sb[s0 >>> 24] << 24) | (sb[(s1 >>> 16) & 255] << 16) | (sb[(s2 >>> 8) & 255] << 8) | sb[s3 & 255]) ^ w[56] ^ p0;
    t1 = ((sb[s1 >>> 24] << 24) | (sb[(s2 >>> 16) & 255] << 16) | (sb[(s3 >>> 8) & 255] << 8) | sb[s0 & 255]) ^ w[57] ^ p1;
    t2 = ((sb[s2 >>> 24] << 24) | (sb[(s3 >>> 16) & 255] << 16) | (sb[(s0 >>> 8) & 255] << 8) | sb[s1 & 255]) ^ w[58] ^ p2;
    t3 = ((sb[s3 >>> 24] << 24) | (sb[(s0 >>> 16) & 255] << 16) | (sb[(s1 >>> 8) & 255] << 8) | sb[s2 & 255]) ^ w[59] ^ p3;

    out[off] = t0 >>> 24; out[off + 1] = (t0 >>> 16) & 255; out[off + 2] = (t0 >>> 8) & 255; out[off + 3] = t0 & 255;
    out[off + 4] = t1 >>> 24; out[off + 5] = (t1 >>> 16) & 255; out[off + 6] = (t1 >>> 8) & 255; out[off + 7] = t1 & 255;
    out[off + 8] = t2 >>> 24; out[off + 9] = (t2 >>> 16) & 255; out[off + 10] = (t2 >>> 8) & 255; out[off + 11] = t2 & 255;
    out[off + 12] = t3 >>> 24; out[off + 13] = (t3 >>> 16) & 255; out[off + 14] = (t3 >>> 8) & 255; out[off + 15] = t3 & 255;

    c0 = t0; c1 = t1; c2 = t2; c3 = t3;
    p0 = in0; p1 = in1; p2 = in2; p3 = in3;
  }
  return out;
}

export function aes256IgeDecrypt(
  input: Uint8Array,
  key: Uint8Array,
  iv: Uint8Array
): Uint8Array {
  const len = input.byteLength;
  const dk = expandDecryptKey256(key);
  const td0 = TD0, td1 = TD1, td2 = TD2, td3 = TD3, isb = INV_SBOX;

  // Hoist all 60 round keys into local 32-bit registers (zero array bounds checks per block)
  const k0 = dk[0], k1 = dk[1], k2 = dk[2], k3 = dk[3];
  const k4 = dk[4], k5 = dk[5], k6 = dk[6], k7 = dk[7];
  const k8 = dk[8], k9 = dk[9], k10 = dk[10], k11 = dk[11];
  const k12 = dk[12], k13 = dk[13], k14 = dk[14], k15 = dk[15];
  const k16 = dk[16], k17 = dk[17], k18 = dk[18], k19 = dk[19];
  const k20 = dk[20], k21 = dk[21], k22 = dk[22], k23 = dk[23];
  const k24 = dk[24], k25 = dk[25], k26 = dk[26], k27 = dk[27];
  const k28 = dk[28], k29 = dk[29], k30 = dk[30], k31 = dk[31];
  const k32 = dk[32], k33 = dk[33], k34 = dk[34], k35 = dk[35];
  const k36 = dk[36], k37 = dk[37], k38 = dk[38], k39 = dk[39];
  const k40 = dk[40], k41 = dk[41], k42 = dk[42], k43 = dk[43];
  const k44 = dk[44], k45 = dk[45], k46 = dk[46], k47 = dk[47];
  const k48 = dk[48], k49 = dk[49], k50 = dk[50], k51 = dk[51];
  const k52 = dk[52], k53 = dk[53], k54 = dk[54], k55 = dk[55];
  const k56 = dk[56], k57 = dk[57], k58 = dk[58], k59 = dk[59];

  let c0 = (iv[0] << 24) | (iv[1] << 16) | (iv[2] << 8) | iv[3];
  let c1 = (iv[4] << 24) | (iv[5] << 16) | (iv[6] << 8) | iv[7];
  let c2 = (iv[8] << 24) | (iv[9] << 16) | (iv[10] << 8) | iv[11];
  let c3 = (iv[12] << 24) | (iv[13] << 16) | (iv[14] << 8) | iv[15];

  let p0 = (iv[16] << 24) | (iv[17] << 16) | (iv[18] << 8) | iv[19];
  let p1 = (iv[20] << 24) | (iv[21] << 16) | (iv[22] << 8) | iv[23];
  let p2 = (iv[24] << 24) | (iv[25] << 16) | (iv[26] << 8) | iv[27];
  let p3 = (iv[28] << 24) | (iv[29] << 16) | (iv[30] << 8) | iv[31];

  let s0 = 0, s1 = 0, s2 = 0, s3 = 0;
  let t0 = 0, t1 = 0, t2 = 0, t3 = 0;

  for (let off = 0; off < len; off += 16) {
    const in0 = (input[off] << 24) | (input[off + 1] << 16) | (input[off + 2] << 8) | input[off + 3];
    const in1 = (input[off + 4] << 24) | (input[off + 5] << 16) | (input[off + 6] << 8) | input[off + 7];
    const in2 = (input[off + 8] << 24) | (input[off + 9] << 16) | (input[off + 10] << 8) | input[off + 11];
    const in3 = (input[off + 12] << 24) | (input[off + 13] << 16) | (input[off + 14] << 8) | input[off + 15];

    s0 = in0 ^ p0 ^ k0; s1 = in1 ^ p1 ^ k1; s2 = in2 ^ p2 ^ k2; s3 = in3 ^ p3 ^ k3;

    // 13 fully unrolled AES-256 inverse rounds (ping-pong s <-> t)
    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k4;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k5;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k6;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k7;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k8;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k9;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k10;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k11;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k12;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k13;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k14;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k15;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k16;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k17;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k18;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k19;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k20;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k21;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k22;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k23;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k24;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k25;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k26;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k27;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k28;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k29;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k30;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k31;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k32;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k33;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k34;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k35;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k36;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k37;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k38;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k39;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k40;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k41;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k42;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k43;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k44;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k45;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k46;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k47;

    s0 = td0[t0 >>> 24] ^ td1[(t3 >>> 16) & 255] ^ td2[(t2 >>> 8) & 255] ^ td3[t1 & 255] ^ k48;
    s1 = td0[t1 >>> 24] ^ td1[(t0 >>> 16) & 255] ^ td2[(t3 >>> 8) & 255] ^ td3[t2 & 255] ^ k49;
    s2 = td0[t2 >>> 24] ^ td1[(t1 >>> 16) & 255] ^ td2[(t0 >>> 8) & 255] ^ td3[t3 & 255] ^ k50;
    s3 = td0[t3 >>> 24] ^ td1[(t2 >>> 16) & 255] ^ td2[(t1 >>> 8) & 255] ^ td3[t0 & 255] ^ k51;

    t0 = td0[s0 >>> 24] ^ td1[(s3 >>> 16) & 255] ^ td2[(s2 >>> 8) & 255] ^ td3[s1 & 255] ^ k52;
    t1 = td0[s1 >>> 24] ^ td1[(s0 >>> 16) & 255] ^ td2[(s3 >>> 8) & 255] ^ td3[s2 & 255] ^ k53;
    t2 = td0[s2 >>> 24] ^ td1[(s1 >>> 16) & 255] ^ td2[(s0 >>> 8) & 255] ^ td3[s3 & 255] ^ k54;
    t3 = td0[s3 >>> 24] ^ td1[(s2 >>> 16) & 255] ^ td2[(s1 >>> 8) & 255] ^ td3[s0 & 255] ^ k55;

    // Final Round 14
    s0 = ((isb[t0 >>> 24] << 24) | (isb[(t3 >>> 16) & 255] << 16) | (isb[(t2 >>> 8) & 255] << 8) | isb[t1 & 255]) ^ k56 ^ c0;
    s1 = ((isb[t1 >>> 24] << 24) | (isb[(t0 >>> 16) & 255] << 16) | (isb[(t3 >>> 8) & 255] << 8) | isb[t2 & 255]) ^ k57 ^ c1;
    s2 = ((isb[t2 >>> 24] << 24) | (isb[(t1 >>> 16) & 255] << 16) | (isb[(t0 >>> 8) & 255] << 8) | isb[t3 & 255]) ^ k58 ^ c2;
    s3 = ((isb[t3 >>> 24] << 24) | (isb[(t2 >>> 16) & 255] << 16) | (isb[(t1 >>> 8) & 255] << 8) | isb[t0 & 255]) ^ k59 ^ c3;

    // In-place write back
    input[off] = s0 >>> 24; input[off + 1] = (s0 >>> 16) & 255; input[off + 2] = (s0 >>> 8) & 255; input[off + 3] = s0 & 255;
    input[off + 4] = s1 >>> 24; input[off + 5] = (s1 >>> 16) & 255; input[off + 6] = (s1 >>> 8) & 255; input[off + 7] = s1 & 255;
    input[off + 8] = s2 >>> 24; input[off + 9] = (s2 >>> 16) & 255; input[off + 10] = (s2 >>> 8) & 255; input[off + 11] = s2 & 255;
    input[off + 12] = s3 >>> 24; input[off + 13] = (s3 >>> 16) & 255; input[off + 14] = (s3 >>> 8) & 255; input[off + 15] = s3 & 255;

    c0 = in0; c1 = in1; c2 = in2; c3 = in3;
    p0 = s0; p1 = s1; p2 = s2; p3 = s3;
  }
  return input;
}
