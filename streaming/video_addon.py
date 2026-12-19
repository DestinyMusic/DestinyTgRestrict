# ==============================================================================
# --- MULTI-SOURCE STREMIO, WEBDAV & M3U CINEMA ENGINE (MOVIES/SERIES/ANIME) ---
# ==============================================================================
import asyncio
import base64
import ctypes
import gc
import gzip
import hashlib
import hmac
import html as _html
import io
import json
import os
import random
import re
import secrets
import sys
import time
from collections import OrderedDict
from datetime import datetime as _v_dt, timezone as _v_tz
from urllib.parse import quote, unquote, parse_qs

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw
from pyrogram import filters, raw
from pyrogram.errors import FloodWait, AuthKeyUnregistered, UserDeactivated
from pyrogram.handlers import MessageHandler

VIDEO_ADDON_VERSION = "1.0.0"
VIDEO_FAST_START_BYTES = 2 * 1024 * 1024 if ("_total_ram_gb" in globals() and _total_ram_gb <= 1.5) else 4 * 1024 * 1024
VIDEO_HEAD_SLICE_BYTES = 256 * 1024        # 256 KB header probe cache
VIDEO_TAIL_SLICE_BYTES = 512 * 1024        # 512 KB tail cache (MP4 moov / MKV Cues)

VIDEO_FILE_EXTS = {
    "mkv", "mp4", "m4v", "avi", "mov", "webm", "ts", "m2ts", "mts",
    "flv", "wmv", "3gp", "3g2", "mpg", "mpeg", "ogv", "vob", "divx",
}
VIDEO_AUDIO_ONLY_EXTS = {
    "flac", "alac", "wav", "aiff", "aif", "dsf", "dff", "wv", "ape",
    "mp3", "m4a", "aac", "ogg", "opus", "wma", "ac3", "eac3", "ec3", "ac4", "dts",
}
VIDEO_EXT_TO_MIME = {
    "mkv": "video/x-matroska", "mp4": "video/mp4", "m4v": "video/mp4",
    "webm": "video/webm", "mov": "video/quicktime", "avi": "video/x-msvideo",
    "ts": "video/mp2t", "m2ts": "video/mp2t", "mts": "video/mp2t",
    "flv": "video/x-flv", "wmv": "video/x-ms-wmv", "mpg": "video/mpeg",
    "mpeg": "video/mpeg", "3gp": "video/3gpp", "ogv": "video/ogg",
}

_V_LOW_RAM = ("_total_ram_gb" in globals() and _total_ram_gb <= 0.8)


class _VideoLRU:
    def __init__(self, max_size=4):
        self.max_size = max_size
        self._data = OrderedDict()

    def get(self, key):
        k = str(key)
        if k not in self._data:
            return None
        self._data.move_to_end(k)
        return self._data[k]

    def set(self, key, value):
        k = str(key)
        if k in self._data:
            self._data.move_to_end(k)
        self._data[k] = value
        while len(self._data) > self.max_size:
            self._data.popitem(last=False)

    def has(self, key):
        return str(key) in self._data

    def delete(self, key):
        self._data.pop(str(key), None)

    def clear(self):
        self._data.clear()

    def __len__(self):
        return len(self._data)


VIDEO_STATE = {
    "config": {},
    "ready": False,
    "scanning": False,
    "stop_requested": False,
    "scan_task": None,
    "active_source_key": "",
    "active_source_title": "",
    "current_item": "",
    "flood_wait_until": 0.0,
    "recent_errors": [],
    "owner_user_id": 0,
    "handlers_bound": set(),
}
VIDEO_SOURCE_CHAT_IDS = set()
VIDEO_INDEX = []                # list[dict]
VIDEO_BY_ID = {}                # dict[item_id, dict]
VIDEO_BY_CANONICAL = {}         # dict[canonical_id, list[dict]]
VIDEO_INDEXED_ZIP_MSGS = set()    # set[(chat_id, msg_id)]
VIDEO_INDEXED_SPLIT_MSGS = set()  # set[(chat_id, msg_id)] for all parts of stitched splits
VIDEO_SUBTITLES = []              # list[dict]
VIDEO_SUB_BY_ID = {}              # dict[sub_id, dict]
VIDEO_SUBS_BY_CANONICAL = {}      # dict[canonical_id, list[dict]]
VIDEO_SUB_BYTES_CACHE = _VideoLRU(12 if _V_LOW_RAM else 30)
VIDEO_META_CACHE = _VideoLRU(200 if _V_LOW_RAM else 500)

VIDEO_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub")
_V_SPLIT_EXTS_RX = r"mkv|mp4|avi|ts|m4v|mov|wmv|webm|flv|m2ts|mts|mpg|mpeg|zip"
_V_TRAILING_SPLIT_RE = re.compile(rf"(?i)\.({_V_SPLIT_EXTS_RX})\.(\d{{2,3}})(?=$|\D)")
# Only stitch pre-extension part001 for ZIPs; standalone part001.mkv / part002.mkv stay separate Part 1 / Part 2
_V_PART_BEFORE_EXT_RE = re.compile(r"(?i)[._\-\s]part(\d{2,3})\.(zip)$")
_V_NORM_SPLIT_RE = re.compile(r"[\.\-_ ]+")
_V_SEGMENT_PART_RE = re.compile(
    r"(?:^|[\s._-])(?:part|cd|disc|disk)[\s._-]*0*(\d{1,3})(?=[\s._-]|\.\w+$|$)", re.I
)
_V_COMBINED_EP_RE = re.compile(
    r"E(?:P|PISODE)?[\s._-]*0*(\d{1,4})[\s._-]*(?:-|–|~|\+|&|,|to)+[\s._-]*(?:E(?:P|PISODE)?[\s._-]*)?0*(\d{1,4})(?=\D|$)",
    re.I,
)
_V_COMBINED_SEASON_RE = re.compile(r"S(?:EASON)?[\s._-]*0*(\d{1,3})", re.I)
_V_SPLIT_SCAN_WINDOW = 20
VIDEO_WEBDAV_MAP = {}           # dict[lower_path, item_id]
VIDEO_WEBDAV_TREE = {}          # nested dict for 4/5-level WebDAV tree
VIDEO_WEBDAV_DIR_LOOKUP = {}    # dict[lower_path, tuple[str, ...]]
VIDEO_FAST_START_CACHE = _VideoLRU(1 if _V_LOW_RAM else 2)
VIDEO_HEAD_CACHE = _VideoLRU(10 if _V_LOW_RAM else 24)
VIDEO_TAIL_CACHE = _VideoLRU(8 if _V_LOW_RAM else 16)
VIDEO_PREWARM_TASKS = {}

_VIDEO_CFG_LOCK = asyncio.Lock()
_VIDEO_LIVE_INFLIGHT = set()
_VIDEO_LIVE_SEM = asyncio.Semaphore(1 if _V_LOW_RAM else 2)
_VIDEO_DEFAULT_ICON_BYTES = None
_VIDEO_HTTP_SESSION = None
_VIDEO_META_INFLIGHT = {}


async def _video_http():
    global _VIDEO_HTTP_SESSION
    if _VIDEO_HTTP_SESSION is None or _VIDEO_HTTP_SESSION.closed:
        _VIDEO_HTTP_SESSION = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12),
            headers={"User-Agent": "DestinyTG-Cinema/1.0"},
        )
    return _VIDEO_HTTP_SESSION


async def _video_save_config_safe(cfg=None):
    async with _VIDEO_CFG_LOCK:
        target = cfg if cfg is not None else VIDEO_STATE.get("config") or {}
        await db.set_video_addon_config(target)


async def _video_interruptible_sleep(seconds: float):
    end_at = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < end_at:
        if VIDEO_STATE["stop_requested"]:
            return
        await asyncio.sleep(min(0.5, end_at - time.monotonic()))


_V_FLOOD_RX = re.compile(r"(?:FLOOD(?:_PREMIUM)?|SLOWMODE)_WAIT[_ ](\d+)", re.I)
try:
    _V_LIBC_TRIM = ctypes.CDLL("libc.so.6")
except Exception:
    _V_LIBC_TRIM = None


def _v_extract_flood_seconds(exc) -> int:
    if "_tg_extract_flood_seconds" in globals():
        return _tg_extract_flood_seconds(exc)
    if exc is None:
        return 0
    cls_name = type(exc).__name__.lower()
    if any(k in cls_name for k in ("flood", "slowmode")):
        for attr in ("value", "x", "seconds"):
            v = getattr(exc, attr, None)
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
    m = _V_FLOOD_RX.search(str(exc))
    return int(m.group(1)) if m else 0


async def _v_pace_client(client, base_gap: float = 0.75):
    if "_tg_pace_client" in globals():
        await _tg_pace_client(client, base_gap=base_gap, stop_check=lambda: VIDEO_STATE["stop_requested"])
    else:
        await asyncio.sleep(base_gap * random.uniform(0.85, 1.18))


def _v_trim_ram(aggressive: bool = False):
    try:
        high_mem = aggressive
        if not high_mem and "psutil" in globals():
            high_mem = psutil.virtual_memory().percent >= 76.0
        if high_mem:
            VIDEO_FAST_START_CACHE.clear()
            VIDEO_HEAD_CACHE.clear()
            VIDEO_TAIL_CACHE.clear()
            VIDEO_SUB_BYTES_CACHE.clear()
        gc.collect()
        if _V_LIBC_TRIM is not None:
            _V_LIBC_TRIM.malloc_trim(0)
    except Exception:
        pass


async def _video_sleep_floodwait(wait_sec: int, owner_id: int = 0, client=None):
    wait_sec = max(1, int(wait_sec))
    pad = random.randint(2, 5)
    total_wait = wait_sec + pad
    unlock_ts = time.time() + total_wait
    if client is not None and "_tg_mark_client_flood" in globals():
        _tg_mark_client_flood(client, wait_sec)
    VIDEO_STATE["flood_wait_until"] = max(VIDEO_STATE.get("flood_wait_until", 0.0), unlock_ts)
    if owner_id and "USER_FLOOD_LOCKS" in globals():
        USER_FLOOD_LOCKS[owner_id].set_lock(total_wait)
    if total_wait >= 60:
        _v_trim_ram(aggressive=True)
    logger.warning(f"⏳ [VideoAddon] FloodWait cooldown for {total_wait}s (base {wait_sec}s + {pad}s jitter)...")
    await _video_interruptible_sleep(total_wait)
    if time.time() >= VIDEO_STATE.get("flood_wait_until", 0.0):
        VIDEO_STATE["flood_wait_until"] = 0.0


async def _video_wait_user_flood_lock(owner_id: int):
    if owner_id and "USER_FLOOD_LOCKS" in globals():
        rem = USER_FLOOD_LOCKS[owner_id].locked_until - time.time()
        if rem > 0:
            VIDEO_STATE["flood_wait_until"] = max(VIDEO_STATE.get("flood_wait_until", 0.0), USER_FLOOD_LOCKS[owner_id].locked_until)
            await _video_interruptible_sleep(rem)
            if time.time() >= VIDEO_STATE.get("flood_wait_until", 0.0):
                VIDEO_STATE["flood_wait_until"] = 0.0


def _v_make_item_id(chat_id: int, msg_id: int, zip_idx=None) -> str:
    base = f"v{str(int(chat_id)).replace('-', 'n')}_{int(msg_id)}"
    return f"{base}_z{int(zip_idx)}" if zip_idx is not None else base


def _v_make_source_key(chat_id: int, topic_id=None) -> str:
    return f"{int(chat_id)}/{int(topic_id)}" if topic_id is not None else str(int(chat_id))


_V_PCT_RE = re.compile(r"%[0-9A-Fa-f]{2}")


def _v_decode_percent(text):
    if not text:
        return text
    s = str(text)
    for _ in range(2):
        if not _V_PCT_RE.search(s):
            break
        decoded = unquote(s)
        if decoded == s:
            break
        s = decoded
    return s


def _v_parse_split_info(filename: str, caption: str = ""):
    """
    Returns (norm_group_key, part_num, stripped_name, is_zip) for:
      - trailing splits: .mkv.001, .mkv.01, .zip.001, .zip.01 (in filename OR caption)
      - bot-renamed splits: _part001.mkv, .part001.mkv, _part001.zip, .part01.zip
    """
    def _match_line(text: str):
        s = re.sub(r"^[^\w\[(\"]+", "", _v_decode_percent(text or "").strip())
        if not s:
            return None
        m = _V_TRAILING_SPLIT_RE.search(s)
        if m:
            ext, pnum = m.group(1).lower(), int(m.group(2))
            if pnum > 0:
                stripped = s[:m.start()] + "." + ext
                norm_key = _V_NORM_SPLIT_RE.sub(".", stripped).strip(".").lower()
                return norm_key, pnum, stripped, (ext == "zip")
        m2 = _V_PART_BEFORE_EXT_RE.search(s)
        if m2:
            pnum, ext = int(m2.group(1)), m2.group(2).lower()
            if pnum > 0:
                stripped = s[:m2.start()] + "." + ext
                norm_key = _V_NORM_SPLIT_RE.sub(".", stripped).strip(".").lower()
                return norm_key, pnum, stripped, (ext == "zip")
        return None

    # 1. Prefer caption if it holds the original .mkv.001 / .zip.001 name
    if caption:
        for line in str(caption).splitlines():
            hit = _match_line(line)
            if hit:
                return hit
    # 2. Fall back to media file_name (.mkv.001, .zip.001, _part001.mkv, _part001.zip)
    if filename:
        return _match_line(filename)
    return None


def _v_is_zip_filename(fname: str, caption: str = "") -> bool:
    sp = _v_parse_split_info(fname, caption)
    if sp:
        return bool(sp[3])
    low = str(fname or "").lower().strip()
    return low.endswith(".zip")


def _v_is_split_video_any(fname: str, caption: str = "") -> bool:
    sp = _v_parse_split_info(fname, caption)
    return bool(sp and not sp[3])

def _v_parse_combined_episodes(filename: str):
    """Detects E01-E04 / S01E01-E03 multi-episode packs."""
    if not filename:
        return None
    m = _V_COMBINED_EP_RE.search(filename)
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    if 1 <= start < end <= 2000 and (end - start) <= 200:
        sm = _V_COMBINED_SEASON_RE.search(filename)
        return {"season": int(sm.group(1)) if sm else 1, "start": start, "end": end}
    return None


def _v_is_subtitle_filename(fname: str) -> bool:
    return bool(fname) and str(fname).lower().strip().endswith(VIDEO_SUBTITLE_EXTS)


def _v_subtitle_ext(fname: str) -> str:
    low = str(fname or "").lower()
    for ext in VIDEO_SUBTITLE_EXTS:
        if low.endswith(ext):
            return ext
    return ".srt"


_V_SUB_LANGS = [
    ("eng", "English", ("english", "eng", "en")), ("hin", "Hindi", ("hindi", "hin", "hi")),
    ("tel", "Telugu", ("telugu", "tel", "te")), ("tam", "Tamil", ("tamil", "tam", "ta")),
    ("kan", "Kannada", ("kannada", "kan", "kn")), ("mal", "Malayalam", ("malayalam", "mal", "ml")),
    ("ben", "Bengali", ("bengali", "bangla", "ben", "bn")), ("mar", "Marathi", ("marathi", "mar", "mr")),
    ("guj", "Gujarati", ("gujarati", "guj", "gu")), ("pan", "Punjabi", ("punjabi", "panjabi", "pan", "pa")),
    ("urd", "Urdu", ("urdu", "urd", "ur")), ("ori", "Odia", ("odia", "oriya", "ori", "or")),
    ("asm", "Assamese", ("assamese", "asm", "as")), ("bho", "Bhojpuri", ("bhojpuri", "bho")),
    ("jpn", "Japanese", ("japanese", "jpn", "ja")), ("kor", "Korean", ("korean", "kor", "ko")),
    ("chi", "Chinese", ("chinese", "mandarin", "cantonese", "chi", "zho", "zh")),
    ("spa", "Spanish", ("spanish", "espanol", "spa", "es")), ("fre", "French", ("french", "francais", "fre", "fra", "fr")),
    ("ger", "German", ("german", "deutsch", "ger", "deu", "de")), ("ita", "Italian", ("italian", "italiano", "ita", "it")),
    ("por", "Portuguese", ("portuguese", "portugues", "por", "pt")), ("rus", "Russian", ("russian", "rus", "ru")),
    ("ara", "Arabic", ("arabic", "ara", "ar")), ("tha", "Thai", ("thai", "tha", "th")),
    ("vie", "Vietnamese", ("vietnamese", "vie", "vi")), ("ind", "Indonesian", ("indonesian", "bahasa", "ind", "id")),
    ("tur", "Turkish", ("turkish", "turkce", "tur", "tr")), ("pol", "Polish", ("polish", "polski", "pol", "pl")),
    ("dut", "Dutch", ("dutch", "nederlands", "dut", "nld", "nl")), ("ukr", "Ukrainian", ("ukrainian", "ukr", "uk")),
    ("heb", "Hebrew", ("hebrew", "heb", "he")), ("per", "Persian", ("persian", "farsi", "per", "fas", "fa")),
]
_V_SUB_LANG_MAP = {a: (c, lbl) for c, lbl, aliases in _V_SUB_LANGS for a in aliases}
_V_SUB_IGNORE_TOKS = {"forced", "sdh", "cc", "full", "default", "hearing", "impaired", "dubbed", "dub", "sub", "subs", "subtitle", "subtitles"}
_V_SUB_EXT_TOKS = {e.lstrip(".") for e in VIDEO_SUBTITLE_EXTS}


def _v_detect_subtitle_lang(fname: str):
    toks = [t for t in re.split(r"[^a-z0-9]+", (fname or "").lower()) if t and t not in _V_SUB_EXT_TOKS]
    while toks and toks[-1] in _V_SUB_IGNORE_TOKS:
        toks.pop()
    for t in reversed(toks):
        if len(t) >= 4 and t in _V_SUB_LANG_MAP:
            return _V_SUB_LANG_MAP[t]
    for t in reversed(toks):
        if len(t) == 3 and t in _V_SUB_LANG_MAP:
            return _V_SUB_LANG_MAP[t]
    if toks and len(toks[-1]) == 2 and toks[-1] in _V_SUB_LANG_MAP:
        return _V_SUB_LANG_MAP[toks[-1]]
    return "und", "Unknown"


def _v_format_duration(seconds) -> str:
    sec = int(seconds or 0)
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return f"{h}h {m:02d}m" if h > 0 else f"{m}m"

def _v_cors_headers(extra=None):
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS, PROPFIND",
        "Access-Control-Allow-Headers": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag",
    }
    if extra:
        headers.update(extra)
    return headers


def _v_sanitize_dav(name: str) -> str:
    cleaned = _v_decode_percent(name or "")
    return re.sub(r"\s+", " ", re.sub(r'[/\\?%*:|"<>]', "_", cleaned)).strip()

def _v_pretty_size(n: int) -> str:
    n = int(n or 0)
    if n <= 0:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.2f} {unit}" if unit in ("GB", "TB") else f"{n:.1f} {unit}"
        n /= 1024.0
    return "?"


def _v_strip_internal(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_") and v is not None}


# ------------------------------------------------------------------------------
# Smart Movie / Series / Anime Release Parser
# ------------------------------------------------------------------------------

_RE_SE_PATTERNS = [
    re.compile(r"\bS(\d{1,2})[\s._-]*E(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.I),
    re.compile(r"\bSeason[\s._-]*(\d{1,2})[\s._-]*(?:Episode|Ep)[\s._-]*(\d{1,3})\b", re.I),
]
_RE_EP_ONLY_PATTERNS = [
    re.compile(r"\b(?:Episode|Ep)[\s._-]*(\d{1,4})\b", re.I),
    re.compile(r"\bE(\d{2,3})\b"),
    re.compile(r"(?:^|\s)-\s*(\d{2,4})(?:\s|\[|\(|v\d|\.)", re.I),
]
_RE_SEASON_ONLY = re.compile(r"\b(?:Season|S)[\s._-]*(\d{1,2})\b", re.I)
_RE_YEAR = re.compile(r"(?:^|[\s.(_\[-])((?:19[3-9]\d|20[0-3]\d))(?=$|[\s.)_\]-])")
_RE_ANIME_HINT = re.compile(
    r"\b(subsplease|erai[-\s]?raws|horriblesubs|judas|ember|asw|nyaa|dkb|varyg|mtbb|commie|anime|hi10p|ova|ona|donghua)\b",
    re.I,
)
_RE_ASIAN_DRAMA_HINT = re.compile(
    r"\b(k[-\s]?drama|c[-\s]?drama|j[-\s]?drama|tw[-\s]?drama|thai[-\s]?drama|asian[-\s]?drama|lakorn|viki|iqiyi|wetv|youku|tvn|jtbc|sbs|mbc|kbs)\b",
    re.I,
)
_RE_TECH_CUT = re.compile(
    r"\b(2160p|1440p|1080p|720p|576p|480p|360p|4k|uhd|"
    r"web[-\s]?dl|webrip|bluray|blu[-\s]?ray|bdrip|brrip|remux|hdrip|dvdrip|hdtv|hdcam|telesync|"
    r"x265|h\.?265|hevc|x264|h\.?264|avc|av1|vp9|10bit|8bit|hi10p)\b",
    re.I,
)
_RE_NOISE_CUT = re.compile(
    r"\b(2160p|1440p|1080p|720p|576p|480p|360p|4k|uhd|hdr10\+?|hdr|dv|dovi|dolby\s*vision|hlg|"
    r"web[-\s]?dl|webrip|bluray|blu[-\s]?ray|bdrip|brrip|remux|hdrip|dvdrip|hdtv|cam|hdcam|ts|telesync|"
    r"x265|h\.?265|hevc|x264|h\.?264|avc|av1|vp9|10bit|8bit|hi10p|"
    r"atmos|truehd|dts[-\s]?hd|dts|ddp|dd\+|eac3|ec3|ac3|aac|flac|opus|mp3|5\.1|7\.1|2\.0|"
    r"dual\s*audio|multi\s*audio|esub|msub|hcsub|uncut|unrated|extended|director'?s\s*cut|imax|proper|repack|"
    r"telugu|hindi|tamil|malayalam|kannada|english|japanese|korean|bengali|marathi|punjabi)\b",
    re.I,
)

def _v_tag_rx(pat: str):
    return re.compile(r"(?<![^\s\[(_\-.,])(" + pat + r")(?=[\s\[()\]_.\-,]|$)", re.I)


_V_LANG_DEFS = [
    ("Telugu", "🇮🇳", r"telugu|tel"), ("Hindi", "🇮🇳", r"hindi|hin"),
    ("Tamil", "🇮🇳", r"tamil|tam"), ("Malayalam", "🇮🇳", r"malayalam|mal"),
    ("Kannada", "🇮🇳", r"kannada|kan"), ("Bengali", "🇧🇩", r"bengali|ben(?![ .\-_]?the[ .\-_]?men)"),
    ("Marathi", "🇮🇳", r"marathi|mar"), ("Gujarati", "🇮🇳", r"gujarati|guj"),
    ("Punjabi", "🇵🇰", r"punjabi|pan"), ("English", "🇬🇧", r"english|eng"),
    ("Japanese", "🇯🇵", r"japanese|jap|jpn"), ("Korean", "🇰🇷", r"korean|kor"),
    ("Chinese", "🇨🇳", r"chinese|chi"), ("Spanish", "🇪🇸", r"spanish|spa|esp"),
    ("French", "🇫🇷", r"french|fra|truefrench"), ("German", "🇩🇪", r"german|ger|deu"),
    ("Italian", "🇮🇹", r"italian|ita"), ("Russian", "🇷🇺", r"russian|rus"),
    ("Portuguese", "🇵🇹", r"portuguese|por"), ("Arabic", "🇸🇦", r"arabic|ara"),
    ("Thai", "🇹🇭", r"thai|tha"), ("Indonesian", "🇮🇩", r"indonesian|ind"),
    ("Turkish", "🇹🇷", r"turkish|tur"), ("Dual Audio", "🔊", r"dual[ .\-_]?(?:audio|lang)"),
    ("Multi", "🌎", r"multi(?:[ .\-_]?audio)?"),
]
_V_LANG_RX = [(name, emo, _v_tag_rx(pat + r"(?![ .\-_]?sub(?:title)?s?)")) for name, emo, pat in _V_LANG_DEFS]
_V_LANG_EMOJI_MAP = {name: emo for name, emo, _ in _V_LANG_DEFS}

_V_VISUAL_TAGS = [
    ("DV", _v_tag_rx(r"do?(?:lby)?[ .\-_]?vi?(?:sion)?|dv")),
    ("HDR10+", _v_tag_rx(r"hdr[ .\-_]?10[ .\-_]?(?:p(?:lus)?|[+])")),
    ("HDR10", _v_tag_rx(r"hdr[ .\-_]?10(?![ .\-_]?(?:\+|p(?:lus)?|bit|hi))")),
    ("HDR", _v_tag_rx(r"hdr(?![ .\-_]?(?:10(?![ .\-_]?(?:bit|hi))|\+|p(?:lus)?))")),
    ("HLG", _v_tag_rx(r"hlg")),
    ("10bit", _v_tag_rx(r"10[ .\-_]?bit|hi10p?")),
    ("IMAX", _v_tag_rx(r"imax")),
    ("3D", _v_tag_rx(r"(?:bd)?(?:3|three)[ .\-_]?(?:d(?:imension)?(?:al)?)")),
    ("H-SBS", _v_tag_rx(r"h?(?:alf)?[ .\-_]?(?:sbs|side[ .\-_]?by[ .\-_]?side)")),
    ("H-OU", _v_tag_rx(r"h?(?:alf)?[ .\-_]?(?:ou|over[ .\-_]?under)")),
]
_V_AUDIO_TAGS = [
    ("Atmos", _v_tag_rx(r"atmos|ddpa\d?")),
    ("TrueHD", _v_tag_rx(r"true[ .\-_]?hd")),
    ("DTS:X", _v_tag_rx(r"dts[ .\-:_]?x")),
    ("DTS-HD MA", _v_tag_rx(r"dts[ .\-_]?hd[ .\-_]?ma")),
    ("DTS-HD", _v_tag_rx(r"dts[ .\-_]?hd(?![ .\-_]?ma)")),
    ("DTS", _v_tag_rx(r"dts(?![ .\-:_]?(?:x|hd))")),
    ("DD+", _v_tag_rx(r"dd\+|ddp(?:a?\d?)?|e[ .\-_]?ac[ .\-_]?3|dolby[ .\-_]?digital[ .\-_]?plus")),
    ("DD", _v_tag_rx(r"(?<!e)(?<!e[ .\-_])ac[ .\-_]?3|dd[ .\-_]?(?:5\.1|2\.0)")),
    ("FLAC", _v_tag_rx(r"flac")),
    ("Opus", _v_tag_rx(r"opus")),
    ("AAC", _v_tag_rx(r"q?aac(?:[ .\-_]?2)?")),
    ("PCM", _v_tag_rx(r"l?pcm")),
]
_V_CHANNELS_TAGS = [
    ("7.1", _v_tag_rx(r"(?:ddp?|ac3)?7[ .\-_]?1(?:ch)?")),
    ("6.1", _v_tag_rx(r"(?:ddp?|ac3)?6[ .\-_]?1(?:ch)?")),
    ("5.1", _v_tag_rx(r"(?:ddp?|ac3)?5[ .\-_]?1(?:ch)?")),
    ("2.0", _v_tag_rx(r"(?:ddp?|ac3)?2[ .\-_]?0(?:ch)?")),
]
_V_EDITIONS_TAGS = [
    ("Extended", _v_tag_rx(r"extended(?:[ .\-_]?(?:cut|edition))?")),
    ("Director's Cut", _v_tag_rx(r"director'?s?[ .\-_]?cut")),
    ("IMAX", _v_tag_rx(r"imax(?:[ .\-_]?edition)?")),
    ("Remastered", _v_tag_rx(r"remaster(?:ed)?")),
    ("Uncut", _v_tag_rx(r"uncut")),
    ("Unrated", _v_tag_rx(r"unrated")),
]
_V_NETWORK_TAGS = [
    ("Netflix", _v_tag_rx(r"nf|netflix")), ("Prime Video", _v_tag_rx(r"amzn|amazon|prime[ .\-_]?video")),
    ("Hotstar", _v_tag_rx(r"jhs|hs|hotstar|jiohotstar|dsnp|disney\+?")),
    ("Apple TV", _v_tag_rx(r"atvp|aptv|apple[ .\-_]?tv\+?")), ("HBO", _v_tag_rx(r"hmax|hbo")),
    ("JioCinema", _v_tag_rx(r"jc|jiocinema")), ("ZEE5", _v_tag_rx(r"zee5")),
    ("SonyLIV", _v_tag_rx(r"sonyliv|sliv")), ("Crunchyroll", _v_tag_rx(r"cr|crunchyroll")),
]


def _video_parse_release_info(file_name: str, caption: str = "", source_category: str = "auto", width: int = 0, height: int = 0):
    raw_name = _v_decode_percent(file_name or "").strip()
    sp_info = _v_parse_split_info(raw_name, caption)
    if sp_info:
        raw_name = sp_info[2]
    stem = re.sub(r"\.[^.]+$", "", raw_name)
    combined = f"{stem} {caption or ''}"

    # Detect standalone segmented parts (.part001.mkv, CD1.mkv) — NEVER byte-stitched!
    seg_m = _V_SEGMENT_PART_RE.search(raw_name)
    segment_part = int(seg_m.group(1)) if seg_m else None

    # Strip @handles, website domains, leading [Group], and standalone part001 markers from title
    clean = re.sub(r"@\w+", " ", stem)
    clean = re.sub(r"\b(?:www\.)?[a-z0-9-]+\.(?:com|org|net|in|cc|to|me|info|xyz|mkv|site|pro)\b", " ", clean, flags=re.I)
    clean = re.sub(r"^\[[^\]]{2,35}\][\s._-]*", "", clean)
    clean = _V_SEGMENT_PART_RE.sub(" ", clean)
    clean = re.sub(r"[_]+", " ", clean)
    clean = re.sub(r"\.(?!\d)", " ", clean)

    # Combined multi-episode range (E01-E04) or single S/E detection
    season, episode, episode_end = None, None, None
    cut_pos = len(clean)
    comb = _v_parse_combined_episodes(clean)
    if comb:
        season, episode, episode_end = comb["season"], comb["start"], comb["end"]
        cm = _V_COMBINED_EP_RE.search(clean)
        if cm:
            cut_pos = min(cut_pos, cm.start())
        sm = _V_COMBINED_SEASON_RE.search(clean[:cut_pos])
        if sm:
            cut_pos = min(cut_pos, sm.start())
    else:
        for pat in _RE_SE_PATTERNS:
            m = pat.search(clean)
            if m:
                season, episode = int(m.group(1)), int(m.group(2))
                cut_pos = min(cut_pos, m.start())
                break
        if episode is None:
            for pat in _RE_EP_ONLY_PATTERNS:
                m = pat.search(clean)
                if m:
                    ep_num = int(m.group(1))
                    if not (1930 <= ep_num <= 2035):
                        episode = ep_num
                        sm = _RE_SEASON_ONLY.search(clean[:m.start()])
                        season = int(sm.group(1)) if sm else 1
                        cut_pos = min(cut_pos, m.start())
                        break

    year = None
    year_matches = [m for m in _RE_YEAR.finditer(clean) if m.start() > 0]
    if year_matches:
        ym = year_matches[-1]
        year = int(ym.group(1))
        cut_pos = min(cut_pos, ym.start())

    noise_rx = _RE_NOISE_CUT if cut_pos == len(clean) else _RE_TECH_CUT
    nm = noise_rx.search(clean[:cut_pos])
    if nm and nm.start() > 1:
        cut_pos = min(cut_pos, nm.start())

    title_part = clean[:cut_pos]
    title_part = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", title_part)
    title_part = re.sub(r"[\s._-]+$", "", title_part)
    title_part = re.sub(r"^[\s._-]+", "", title_part)
    title_part = re.sub(r"\s+", " ", title_part).strip()
    if not title_part:
        title_part = re.sub(r"[._]+", " ", stem).strip()[:80] or "Untitled"

    cat = (source_category or "auto").lower()
    if cat in ("movie", "series", "anime", "asian_drama"):
        media_type = cat
    elif _RE_ANIME_HINT.search(combined) and (episode is not None or "[" in raw_name):
        media_type = "anime"
    elif _RE_ASIAN_DRAMA_HINT.search(combined) and (episode is not None or season is not None):
        media_type = "asian_drama"
    elif episode is not None or season is not None:
        media_type = "series"
    else:
        media_type = "movie"

    is_anime_movie = (media_type == "anime" and episode is None and season is None)
    if media_type in ("series", "anime", "asian_drama") and not is_anime_movie:
        season = season if season is not None else 1
        episode = episode if episode is not None else 1

    low_c = combined.lower()
    if re.search(r"\b(2160p|4k|uhd)\b", low_c) or height >= 1800 or width >= 3400:
        resolution = "2160p"
    elif re.search(r"\b(1440p|2k)\b", low_c) or height >= 1300:
        resolution = "1440p"
    elif re.search(r"\b1080p\b", low_c) or height >= 900 or width >= 1700:
        resolution = "1080p"
    elif re.search(r"\b720p\b", low_c) or height >= 600 or width >= 1100:
        resolution = "720p"
    elif re.search(r"\b(480p|576p)\b", low_c) or height >= 400:
        resolution = "480p"
    else:
        resolution = "SD"

    visual_tags = [tag for tag, rx in _V_VISUAL_TAGS if rx.search(combined)]
    if "HDR10+" in visual_tags and "HDR10" in visual_tags:
        visual_tags.remove("HDR10")
    if ("HDR10+" in visual_tags or "HDR10" in visual_tags) and "HDR" in visual_tags:
        visual_tags.remove("HDR")
    hdr = " + ".join([t for t in visual_tags if t in ("DV", "HDR10+", "HDR10", "HDR", "HLG")]) or None

    if re.search(r"\bav1\b", low_c):
        vcodec = "AV1"
    elif re.search(r"\b(hevc|x265|h\.?265)\b", low_c):
        vcodec = "HEVC (x265)"
    elif re.search(r"\b(x264|h\.?264|avc)\b", low_c):
        vcodec = "AVC (x264)"
    elif re.search(r"\bvp9\b", low_c):
        vcodec = "VP9"
    else:
        vcodec = None

    audio_tags = [tag for tag, rx in _V_AUDIO_TAGS if rx.search(combined)]
    channels = [tag for tag, rx in _V_CHANNELS_TAGS if rx.search(combined)]
    audio = " ".join(audio_tags[:2] + channels[:1]) if audio_tags else (channels[0] if channels else None)

    if re.search(r"\bremux\b", low_c):
        rip = "BluRay REMUX"
    elif re.search(r"\b(bluray|blu[-\s]?ray|bdrip|brrip)\b", low_c):
        rip = "BluRay"
    elif re.search(r"\bweb[-\s]?dl\b", low_c):
        rip = "WEB-DL"
    elif re.search(r"\bwebrip\b", low_c):
        rip = "WEBRip"
    elif re.search(r"\bhdrip\b", low_c):
        rip = "HDRip"
    elif re.search(r"\bhdtv\b", low_c):
        rip = "HDTV"
    else:
        rip = None

    editions = [tag for tag, rx in _V_EDITIONS_TAGS if rx.search(combined)]
    network = next((tag for tag, rx in _V_NETWORK_TAGS if rx.search(combined)), None)
    langs = [name for name, _, rx in _V_LANG_RX if rx.search(combined)]
    subbed = bool(re.search(r"\b(esubs?|msubs?|hcsubs?|subbed)\b", low_c))

    return {
        "clean_title": title_part,
        "year": year,
        "media_type": media_type,
        "is_anime_movie": is_anime_movie,
        "season": season,
        "episode": episode,
        "episode_end": episode_end,
        "segment_part": segment_part,
        "resolution": resolution,
        "hdr": hdr,
        "visual_tags": visual_tags,
        "vcodec": vcodec,
        "audio": audio,
        "audio_tags": audio_tags,
        "audio_channels": channels,
        "rip": rip,
        "editions": editions,
        "network": network,
        "subbed": subbed,
        "languages": langs,
    }

def _video_quality_rank(item: dict) -> int:
    res_score = {"2160p": 5000, "1440p": 4000, "1080p": 3000, "720p": 2000, "480p": 1000, "SD": 500}.get(item.get("resolution") or "SD", 500)
    rip_score = {"BluRay REMUX": 400, "REMUX": 400, "BluRay": 300, "WEB-DL": 250, "WEBRip": 200, "HDRip": 150}.get(item.get("rip") or "", 0)
    hdr_score = 120 if item.get("hdr") else 0
    return res_score + rip_score + hdr_score


def _v_refine_media_type(item: dict, source_category: str = "auto") -> dict:
    """Auto-separates Anime (series + movies) and Asian Dramas on Auto-Detect sources."""
    cat = (source_category or "auto").lower()
    if cat in ("movie", "series", "anime", "asian_drama"):
        return item

    mtype = (item.get("media_type") or "movie").lower()
    olang = (item.get("original_language") or "").lower()
    langs = {str(l).lower() for l in (item.get("languages") or [])}
    genres = {str(g).lower() for g in (item.get("genres") or [])}
    fname = str(item.get("fileName") or "")
    has_ep = bool(item.get("episode") or item.get("season"))
    is_animation = ("animation" in genres) or ("anime" in genres)

    # 1. Promote East Asian Animation (or AniList/Kitsu hits) to Anime / Anime Movies
    if mtype != "anime" and (
        item.get("anilist_id")
        or item.get("kitsu_id")
        or (is_animation and (olang in ("ja", "zh", "cn", "ko") or bool(langs & {"japanese", "chinese", "korean"})))
    ):
        item["media_type"] = "anime"
        if not has_ep:
            item["is_anime_movie"] = True
        else:
            item.pop("is_anime_movie", None)
        return item

    # 2. Promote live-action Asian series (K/C/J/Thai/etc.) to Asian Dramas
    if mtype == "series" and not is_animation and (
        olang in ("ko", "zh", "cn", "ja", "th", "vi", "tl")
        or bool(langs & {"korean", "chinese", "japanese", "thai"})
        or bool(_RE_ASIAN_DRAMA_HINT.search(fname))
    ):
        item["media_type"] = "asian_drama"
    return item

# ------------------------------------------------------------------------------
# TMDB + AniList Metadata Resolver (MongoDB + RAM Cached)
# ------------------------------------------------------------------------------

async def _tmdb_get(path: str, params: dict = None):
    cfg = VIDEO_STATE.get("config") or {}
    key = (cfg.get("tmdb_api_key") or os.environ.get("TMDB_API_KEY") or "").strip()
    if not key:
        return None
    sess = await _video_http()
    q = dict(params or {})
    headers = {"Accept": "application/json"}
    if len(key) > 45 or key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        q["api_key"] = key
    url = f"https://api.themoviedb.org/3{path}"
    for attempt in range(2):
        try:
            async with sess.get(url, params=q, headers=headers) as resp:
                if resp.status == 429:
                    await asyncio.sleep(1.5)
                    continue
                if resp.status == 200:
                    return await resp.json()
                return None
        except Exception:
            if attempt == 0:
                await asyncio.sleep(0.5)
    return None


async def _anilist_search(title: str, year=None, is_movie: bool = False):
    sess = await _video_http()
    gql = """
    query ($search: String, $formatIn: [MediaFormat]) {
      Media(search: $search, type: ANIME, format_in: $formatIn, sort: [SEARCH_MATCH, POPULARITY_DESC]) {
        id
        idMal
        title { romaji english native }
        description(asHtml: false)
        seasonYear
        averageScore
        genres
        episodes
        format
        coverImage { extraLarge large }
        bannerImage
      }
    }
    """
    formats = ["MOVIE"] if is_movie else ["TV", "TV_SHORT", "OVA", "ONA", "SPECIAL", "MOVIE"]
    try:
        async with sess.post(
            "https://graphql.anilist.co",
            json={"query": gql, "variables": {"search": title, "formatIn": formats}},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            media = (data.get("data") or {}).get("Media")
            if not media:
                return None
            titles = media.get("title") or {}
            best_title = titles.get("english") or titles.get("romaji") or titles.get("native") or title
            desc = re.sub(r"<[^>]+>", "", str(media.get("description") or "")).strip()[:600]
            score = media.get("averageScore")
            return {
                "anilist_id": media.get("id"),
                "mal_id": media.get("idMal"),
                "title": best_title,
                "alt_title": titles.get("romaji"),
                "year": media.get("seasonYear") or year,
                "poster": (media.get("coverImage") or {}).get("extraLarge") or (media.get("coverImage") or {}).get("large"),
                "background": media.get("bannerImage"),
                "description": desc,
                "genres": list(media.get("genres") or [])[:6],
                "rating": f"{score / 10:.1f}" if score else None,
            }
    except Exception:
        return None


async def _cinemeta_search(title: str, year=None, is_movie: bool = True):
    """Public Stremio Cinemeta search (zero API key required, returns IMDb tt... IDs)."""
    sess = await _video_http()
    ctype = "movie" if is_movie else "series"
    url = f"https://v3-cinemeta.strem.io/catalog/{ctype}/top/search={quote(title, safe='')}.json"
    try:
        async with sess.get(url) as resp:
            if resp.status != 200:
                return None
            metas = (await resp.json()).get("metas") or []
            if not metas:
                return None
            chosen = metas[0]
            if year:
                for m in metas[:6]:
                    ri = str(m.get("releaseInfo") or m.get("year") or "")
                    if str(year) in ri:
                        chosen = m
                        break
            imdb_id = str(chosen.get("imdb_id") or chosen.get("id") or "")
            if not imdb_id.startswith("tt"):
                return None
            yr_m = re.search(r"(19\d\d|20\d\d)", str(chosen.get("releaseInfo") or chosen.get("year") or ""))
            return {
                "imdb_id": imdb_id,
                "title": chosen.get("name") or title,
                "year": int(yr_m.group(1)) if yr_m else year,
                "poster": chosen.get("poster"),
                "background": chosen.get("background"),
                "description": str(chosen.get("description") or "")[:600] or None,
                "genres": list(chosen.get("genres") or [])[:6] or None,
                "rating": str(chosen.get("imdbRating")) if chosen.get("imdbRating") else None,
            }
    except Exception:
        return None


async def _imdb_suggest_search(title: str, year=None, is_movie: bool = True):
    """Public IMDb autocomplete endpoint (zero API key required, strong regional/Indian movie coverage)."""
    sess = await _video_http()
    q = f"{title} {year}".strip() if year else title
    url = f"https://v3.sg.media-imdb.com/suggestion/x/{quote(q, safe='')}.json"
    try:
        async with sess.get(url) as resp:
            if resp.status != 200:
                return None
            items = [d for d in ((await resp.json()).get("d") or []) if str(d.get("id", "")).startswith("tt")]
            if not items:
                return None
            want_tv = not is_movie
            chosen = items[0]
            for d in items[:6]:
                qid = str(d.get("qid") or "").lower()
                is_tv = qid in ("tvseries", "tvminiseries")
                if is_tv == want_tv and (not year or d.get("y") == year):
                    chosen = d
                    break
            return {
                "imdb_id": str(chosen["id"]),
                "title": chosen.get("l") or title,
                "year": chosen.get("y") or year,
                "poster": (chosen.get("i") or {}).get("imageUrl"),
            }
    except Exception:
        return None


async def _omdb_search(title: str, year=None, is_movie: bool = True):
    """Optional OMDb API lookup when user supplies their own OMDb key."""
    cfg = VIDEO_STATE.get("config") or {}
    key = (cfg.get("omdb_api_key") or os.environ.get("OMDB_API_KEY") or "").strip()
    if not key:
        return None
    sess = await _video_http()
    params = {"apikey": key, "t": title, "type": "movie" if is_movie else "series"}
    if year:
        params["y"] = str(year)
    try:
        async with sess.get("https://www.omdbapi.com/", params=params) as resp:
            if resp.status != 200:
                return None
            d = await resp.json()
            if d.get("Response") != "True" or not str(d.get("imdbID", "")).startswith("tt"):
                return None
            yr_m = re.search(r"(19\d\d|20\d\d)", str(d.get("Year") or ""))
            poster = d.get("Poster") if d.get("Poster") and d.get("Poster") != "N/A" else None
            genres = [g.strip() for g in str(d.get("Genre") or "").split(",") if g.strip() and g.strip() != "N/A"]
            return {
                "imdb_id": str(d["imdbID"]),
                "title": d.get("Title") or title,
                "year": int(yr_m.group(1)) if yr_m else year,
                "poster": poster,
                "description": d.get("Plot") if d.get("Plot") != "N/A" else None,
                "genres": genres[:6] or None,
                "rating": d.get("imdbRating") if d.get("imdbRating") != "N/A" else None,
            }
    except Exception:
        return None


async def _kitsu_search(title: str):
    """Public Kitsu JSON:API lookup (zero API key required, returns kitsu:<id> for Stremio anime addons)."""
    sess = await _video_http()
    url = "https://kitsu.io/api/edge/anime"
    try:
        async with sess.get(
            url,
            params={"filter[text]": title, "page[limit]": "3"},
            headers={"Accept": "application/vnd.api+json"},
        ) as resp:
            if resp.status != 200:
                return None
            data = (await resp.json()).get("data") or []
            if not data:
                return None
            top = data[0]
            attr = top.get("attributes") or {}
            titles = attr.get("titles") or {}
            best_t = titles.get("en") or titles.get("en_jp") or attr.get("canonicalTitle") or title
            start_d = str(attr.get("startDate") or "")
            yr = int(start_d[:4]) if len(start_d) >= 4 and start_d[:4].isdigit() else None
            rating = attr.get("averageRating")
            return {
                "kitsu_id": str(top.get("id")),
                "title": best_t,
                "year": yr,
                "poster": (attr.get("posterImage") or {}).get("large") or (attr.get("posterImage") or {}).get("original"),
                "background": (attr.get("coverImage") or {}).get("large") or (attr.get("coverImage") or {}).get("original"),
                "description": str(attr.get("synopsis") or "")[:600] or None,
                "rating": f"{float(rating) / 10:.1f}" if rating else None,
            }
    except Exception:
        return None


async def _jikan_mal_search(title: str):
    """Public Jikan v4 (MyAnimeList) lookup, or official MAL v2 if user provides a MAL Client ID."""
    sess = await _video_http()
    cfg = VIDEO_STATE.get("config") or {}
    mal_cid = (cfg.get("mal_client_id") or "").strip()
    try:
        if mal_cid:
            async with sess.get(
                "https://api.myanimelist.net/v2/anime",
                params={"q": title[:64], "limit": "3", "fields": "id,title,main_picture,synopsis,mean,start_date,genres"},
                headers={"X-MAL-CLIENT-ID": mal_cid},
            ) as resp:
                if resp.status == 200:
                    nodes = (await resp.json()).get("data") or []
                    if nodes:
                        n = nodes[0].get("node") or {}
                        sd = str(n.get("start_date") or "")
                        return {
                            "mal_id": n.get("id"),
                            "title": n.get("title") or title,
                            "year": int(sd[:4]) if len(sd) >= 4 and sd[:4].isdigit() else None,
                            "poster": (n.get("main_picture") or {}).get("large") or (n.get("main_picture") or {}).get("medium"),
                            "description": str(n.get("synopsis") or "")[:600] or None,
                            "genres": [g.get("name") for g in (n.get("genres") or []) if g.get("name")][:6] or None,
                            "rating": f"{float(n['mean']):.1f}" if n.get("mean") else None,
                        }
        async with sess.get("https://api.jikan.moe/v4/anime", params={"q": title, "limit": "3"}) as resp:
            if resp.status != 200:
                return None
            items = (await resp.json()).get("data") or []
            if not items:
                return None
            top = items[0]
            imgs = (top.get("images") or {}).get("jpg") or {}
            return {
                "mal_id": top.get("mal_id"),
                "title": top.get("title_english") or top.get("title") or title,
                "year": top.get("year"),
                "poster": imgs.get("large_image_url") or imgs.get("image_url"),
                "description": str(top.get("synopsis") or "")[:600] or None,
                "genres": [g.get("name") for g in (top.get("genres") or []) if g.get("name")][:6] or None,
                "rating": f"{float(top['score']):.1f}" if top.get("score") else None,
            }
    except Exception:
        return None


async def _mdl_kuryana_search(title: str):
    """Public MyDramaList lookup via Kuryana v2 (zero API key, enriches romanized Asian Dramas)."""
    sess = await _video_http()
    try:
        async with sess.get(
            "https://kuryana.tbdh.app/v2/search",
            params={"q": title, "page": "1"},
            timeout=aiohttp.ClientTimeout(total=6),
        ) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            res = (data.get("results") if isinstance(data, dict) else None) or (payload.get("results") if isinstance(payload, dict) else None) or {}
            dramas = res.get("dramas") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            if not dramas or not isinstance(dramas[0], dict):
                return None
            top = dramas[0]
            yr_val = str(top.get("year") or "")
            return {
                "mdl_slug": top.get("slug") or None,
                "title": top.get("title") or title,
                "year": int(yr_val) if yr_val.isdigit() else None,
                "poster": top.get("thumb") or top.get("poster") or None,
            }
    except Exception:
        return None


def _v_merge_meta(dest: dict, src: dict, overwrite_title: bool = False):
    if not src:
        return
    for k, v in src.items():
        if v is None or v == "" or v == []:
            continue
        if k == "title" and overwrite_title:
            dest[k] = v
        elif not dest.get(k):
            dest[k] = v


async def _resolve_video_metadata(clean_title: str, year=None, media_type: str = "movie", is_anime_movie: bool = False):
    norm_t = re.sub(r"[^a-z0-9]+", " ", str(clean_title or "").lower()).strip()
    if not norm_t:
        return {}
    cache_key = f"{media_type}::{int(bool(is_anime_movie))}::{norm_t}::{year or ''}"

    cached = VIDEO_META_CACHE.get(cache_key)
    if cached is not None:
        return cached
    db_cached = await db.get_video_meta_cache(cache_key)
    if db_cached is not None:
        VIDEO_META_CACHE.set(cache_key, db_cached)
        return db_cached
    if cache_key in _VIDEO_META_INFLIGHT:
        return await _VIDEO_META_INFLIGHT[cache_key]

    async def _fetch():
        meta = {}
        sources_hit = []
        cfg = VIDEO_STATE.get("config") or {}
        use_cinemeta = bool(cfg.get("cinemeta_enabled", True))
        use_anilist = bool(cfg.get("anilist_enabled", True))
        use_kitsu = bool(cfg.get("kitsu_enabled", True))
        use_jikan = bool(cfg.get("jikan_enabled", True))
        tmdb_is_movie = (media_type == "movie") or is_anime_movie
        tmdb_endpoint = "movie" if tmdb_is_movie else "tv"
        query_title = clean_title

        # 1. Anime APIs (AniList + Kitsu + Jikan/MAL — all public zero-key!)
        if media_type == "anime":
            if use_anilist:
                ani = await _anilist_search(clean_title, year=year, is_movie=is_anime_movie)
                if ani:
                    _v_merge_meta(meta, ani, overwrite_title=True)
                    query_title = ani.get("title") or clean_title
                    sources_hit.append("anilist")
            if use_kitsu:
                kit = await _kitsu_search(query_title)
                if kit:
                    _v_merge_meta(meta, kit)
                    sources_hit.append("kitsu")
            if use_jikan and (not meta.get("mal_id") or not meta.get("poster")):
                mal = await _jikan_mal_search(query_title)
                if mal:
                    _v_merge_meta(meta, mal)
                    sources_hit.append("mal")
        elif media_type == "asian_drama" and bool(cfg.get("mdl_enabled", True)):
            mdl = await _mdl_kuryana_search(clean_title)
            if mdl:
                _v_merge_meta(meta, mdl)
                if mdl.get("title"):
                    query_title = mdl["title"]
                sources_hit.append("mdl")

        # 2. Custom TMDB API (if user added a key)
        if (cfg.get("tmdb_api_key") or os.environ.get("TMDB_API_KEY") or "").strip():
            params = {"query": query_title, "include_adult": "false"}
            if year:
                params["year" if tmdb_is_movie else "first_air_date_year"] = int(year)
            res = await _tmdb_get(f"/search/{tmdb_endpoint}", params)
            results = (res or {}).get("results") or []
            if not results and year:
                params.pop("year", None)
                params.pop("first_air_date_year", None)
                results = ((await _tmdb_get(f"/search/{tmdb_endpoint}", params)) or {}).get("results") or []
            if results:
                top = results[0]
                tmdb_id = top.get("id")
                ext_ids = await _tmdb_get(f"/{tmdb_endpoint}/{tmdb_id}/external_ids") or {}
                detail = await _tmdb_get(f"/{tmdb_endpoint}/{tmdb_id}") or {}
                rel_date = top.get("release_date") or top.get("first_air_date") or ""
                tmdb_meta = {
                    "title": top.get("title") or top.get("name"),
                    "tmdb_id": tmdb_id,
                    "imdb_id": str(ext_ids["imdb_id"]) if str(ext_ids.get("imdb_id", "")).startswith("tt") else None,
                    "year": int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else year,
                    "original_language": top.get("original_language") or detail.get("original_language"),
                    "poster": f"https://image.tmdb.org/t/p/w500{top['poster_path']}" if top.get("poster_path") else None,
                    "background": f"https://image.tmdb.org/t/p/w1280{top['backdrop_path']}" if top.get("backdrop_path") else None,
                    "description": str(top.get("overview") or "")[:600] or None,
                    "genres": [g.get("name") for g in (detail.get("genres") or []) if g.get("name")][:6] or None,
                    "rating": f"{float(top['vote_average']):.1f}" if top.get("vote_average") else None,
                }
                _v_merge_meta(meta, tmdb_meta, overwrite_title=(media_type != "anime"))
                sources_hit.append("tmdb")

        # 3. Public Cinemeta + IMDb Suggest (zero-key fallback whenever IMDb ID is still missing)
        if use_cinemeta and not meta.get("imdb_id"):
            cm = await _cinemeta_search(query_title, year=year, is_movie=tmdb_is_movie)
            if cm:
                _v_merge_meta(meta, cm, overwrite_title=(media_type != "anime" and not meta.get("title")))
                sources_hit.append("cinemeta")
        if use_cinemeta and not meta.get("imdb_id"):
            im = await _imdb_suggest_search(query_title, year=year, is_movie=tmdb_is_movie)
            if im:
                _v_merge_meta(meta, im)
                sources_hit.append("imdb")

        # 4. Optional OMDb API (if user added an OMDb key)
        if not meta.get("imdb_id") or not meta.get("poster"):
            om = await _omdb_search(query_title, year=year, is_movie=tmdb_is_movie)
            if om:
                _v_merge_meta(meta, om)
                sources_hit.append("omdb")

        # 5. Auto-Detect Anime Backfill: if TMDB/Cinemeta revealed East Asian Animation, pull AniList/Kitsu/MAL IDs too
        g_low = {str(g).lower() for g in (meta.get("genres") or [])}
        olang = str(meta.get("original_language") or "").lower()
        if media_type != "anime" and ("animation" in g_low or "anime" in g_low) and olang in ("ja", "zh", "cn", "ko"):
            ani_q = meta.get("title") or query_title
            if use_anilist and not meta.get("anilist_id"):
                ani = await _anilist_search(ani_q, year=meta.get("year") or year, is_movie=tmdb_is_movie)
                if ani:
                    _v_merge_meta(meta, ani)
                    sources_hit.append("anilist")
            if use_kitsu and not meta.get("kitsu_id"):
                kit = await _kitsu_search(ani_q)
                if kit:
                    _v_merge_meta(meta, kit)
                    sources_hit.append("kitsu")
            if use_jikan and not meta.get("mal_id"):
                mal = await _jikan_mal_search(ani_q)
                if mal:
                    _v_merge_meta(meta, mal)
                    sources_hit.append("mal")

        if sources_hit:
            meta["meta_source"] = "+".join(dict.fromkeys(sources_hit))

        if meta.get("imdb_id"):
            meta["canonical_id"] = meta["imdb_id"]
        elif meta.get("kitsu_id"):
            meta["canonical_id"] = f"kitsu:{meta['kitsu_id']}"
        elif meta.get("anilist_id"):
            meta["canonical_id"] = f"anilist:{meta['anilist_id']}"
        else:
            slug = hashlib.md5(f"{media_type}:{norm_t}:{year or ''}".encode()).hexdigest()[:12]
            meta["canonical_id"] = f"destiny_{'m' if tmdb_is_movie else 's'}_{slug}"

        VIDEO_META_CACHE.set(cache_key, meta)
        try:
            await db.set_video_meta_cache(cache_key, meta)
        except Exception:
            pass
        return meta

    task = asyncio.create_task(_fetch())
    _VIDEO_META_INFLIGHT[cache_key] = task
    try:
        return await task
    finally:
        _VIDEO_META_INFLIGHT.pop(cache_key, None)


# ------------------------------------------------------------------------------
# WebDAV Virtual Folder Tree & Memory Sync
# ------------------------------------------------------------------------------

def _v_get_source_folder(source_key=None, chat_id=None, fallback=None):
    sources = (VIDEO_STATE.get("config") or {}).get("sources", [])
    skey = str(source_key or "")
    cid_s = str(chat_id or "")
    for s in sources:
        if skey and str(s.get("key") or "") == skey:
            return _v_sanitize_dav(s.get("title") or skey) or "Cinema"
    for s in sources:
        if cid_s and str(s.get("chat_id") or "") == cid_s:
            return _v_sanitize_dav(s.get("title") or cid_s) or "Cinema"
    return _v_sanitize_dav(fallback or (f"Chat {cid_s}" if cid_s else "Cinema"))


def _v_quality_bucket(item: dict) -> str:
    res = item.get("resolution") or "SD"
    if res == "2160p":
        return "01 - 4K UHD (2160p)"
    if res in ("1440p", "1080p"):
        return "02 - Full HD (1080p)"
    if res == "720p":
        return "03 - HD (720p)"
    return "04 - SD & Other"


def _v_refresh_source_chat_set():
    VIDEO_SOURCE_CHAT_IDS.clear()
    cfg = VIDEO_STATE.get("config") or {}
    for s in cfg.get("sources", []):
        if s.get("enabled", True) and s.get("chat_id"):
            VIDEO_SOURCE_CHAT_IDS.add(int(s["chat_id"]))


def _v_rebuild_webdav_tree():
    VIDEO_WEBDAV_MAP.clear()
    VIDEO_WEBDAV_TREE.clear()
    VIDEO_WEBDAV_DIR_LOOKUP.clear()

    seen_names = {}
    for item in VIDEO_INDEX:
        src_dir = _v_get_source_folder(item.get("source_key"), item.get("chat_id"), item.get("sourceFolder"))
        mtype = (item.get("media_type") or "movie").lower()
        is_ani_mov = bool(item.get("is_anime_movie"))
        title = _v_sanitize_dav(item.get("title") or item.get("clean_title") or "Untitled")
        yr = item.get("year")
        title_dir = f"{title} ({yr})" if yr else title

        raw_fname = _v_sanitize_dav(item.get("fileName") or f"{title}.mkv")
        seg_p = int(item["segment_part"]) if item.get("segment_part") else 0
        if seg_p:
            if "." in raw_fname:
                _stem, _ext = raw_fname.rsplit(".", 1)
                _stem_clean = re.sub(r"(?i)[\s._-]*(?:part|cd|disc|disk)[\s._-]*0*\d{1,3}$", "", _stem).strip(" .-_")
                if _stem_clean != _stem or not re.search(rf"(?i)\b(?:part|cd|disc|disk)[\s._-]*0*{seg_p}\b", _stem):
                    raw_fname = f"{_stem_clean or _stem} - Part {seg_p}.{_ext}"
            elif not re.search(rf"(?i)\b(?:part|cd|disc|disk)[\s._-]*0*{seg_p}\b", raw_fname):
                raw_fname = f"{raw_fname} - Part {seg_p}"
        if mtype == "movie" or is_ani_mov:
            cat_dir = "03 - Anime Movies" if is_ani_mov else "01 - Movies"
            sub_dir = _v_quality_bucket(item)
            path_parts = (src_dir, cat_dir, sub_dir, title_dir)
        else:
            if mtype == "anime":
                cat_dir = "03 - Anime"
            elif mtype == "asian_drama":
                cat_dir = "04 - Asian Dramas"
            else:
                cat_dir = "02 - Series"
            s_num = int(item.get("season") or 1)
            sub_dir = f"Season {s_num:02d}"
            path_parts = (src_dir, cat_dir, title_dir, sub_dir)

        base_k = "/".join(p.lower() for p in path_parts) + "/" + raw_fname.lower()
        cnt = seen_names.get(base_k, 0) + 1
        seen_names[base_k] = cnt
        if cnt > 1 and "." in raw_fname:
            stem, ext = raw_fname.rsplit(".", 1)
            final_fname = f"{stem} ({cnt}).{ext}"
        elif cnt > 1:
            final_fname = f"{raw_fname} ({cnt})"
        else:
            final_fname = raw_fname

        item["_dav_parts"] = path_parts
        item["_dav_filename"] = final_fname

        # Populate nested tree (dict of dicts -> list at leaf)
        node = VIDEO_WEBDAV_TREE
        acc = []
        for idx, seg in enumerate(path_parts):
            acc.append(seg)
            VIDEO_WEBDAV_DIR_LOOKUP["/".join(x.lower() for x in acc)] = tuple(acc)
            if idx == len(path_parts) - 1:
                node = node.setdefault(seg, [])
            else:
                node = node.setdefault(seg, {})
        node.append(item)

        tid = str(item["id"])
        full_norm = "/".join(p.lower() for p in path_parts) + "/" + final_fname.lower()
        VIDEO_WEBDAV_MAP[full_norm] = tid
        VIDEO_WEBDAV_MAP.setdefault(final_fname.lower(), tid)


def _v_normalize_lookup_id(raw_id: str) -> str:
    s = str(raw_id or "").strip()
    if not s:
        return s
    parts = s.split(":")
    p0 = parts[0].lower()
    if p0.startswith("tt") and p0[2:].isdigit():
        parts[0] = p0
        return ":".join(parts)
    if p0 in ("tmdb", "kitsu", "anilist"):
        parts[0] = p0
        if p0 == "tmdb" and len(parts) >= 3 and parts[1].lower() in ("movie", "tv", "series"):
            return ":".join(["tmdb", *parts[2:]])
        return ":".join(parts)
    return s


def _v_sync_memory_structures():
    VIDEO_BY_ID.clear()
    VIDEO_BY_CANONICAL.clear()
    VIDEO_INDEXED_ZIP_MSGS.clear()
    VIDEO_INDEXED_SPLIT_MSGS.clear()
    src_cats = {str(s.get("key") or ""): (s.get("category") or "auto") for s in (VIDEO_STATE.get("config") or {}).get("sources", [])}
    for item in VIDEO_INDEX:
        iid = str(item["id"])
        item["id"] = iid
        for _fld in ("title", "clean_title", "fileName", "sourceFolder"):
            if item.get(_fld) and _V_PCT_RE.search(str(item[_fld])):
                item[_fld] = _v_decode_percent(item[_fld])
        _v_refine_media_type(item, src_cats.get(str(item.get("source_key") or ""), "auto"))
        chat_i = int(item.get("chat_id") or 0)
        if item.get("is_zip_entry") and chat_i and item.get("msg_id"):
            VIDEO_INDEXED_ZIP_MSGS.add((chat_i, int(item["msg_id"])))
        for p in (item.get("zip_parts") or []):
            if chat_i and p.get("msg_id"):
                VIDEO_INDEXED_SPLIT_MSGS.add((chat_i, int(p["msg_id"])))

        cid = _v_normalize_lookup_id(item.get("canonical_id") or f"destiny_m_{iid}")
        item["canonical_id"] = cid
        VIDEO_BY_ID[iid] = item
        for key_id in dict.fromkeys([
            cid,
            _v_normalize_lookup_id(item["imdb_id"]) if item.get("imdb_id") else None,
            f"tmdb:{item['tmdb_id']}" if item.get("tmdb_id") else None,
            f"kitsu:{item['kitsu_id']}" if item.get("kitsu_id") else None,
            f"anilist:{item['anilist_id']}" if item.get("anilist_id") else None,
        ]):
            if key_id:
                VIDEO_BY_CANONICAL.setdefault(key_id, []).append(item)
    VIDEO_SUB_BY_ID.clear()
    VIDEO_SUBS_BY_CANONICAL.clear()
    for sub in VIDEO_SUBTITLES:
        sid = str(sub["id"])
        sub["id"] = sid
        if sub.get("fileName") and _V_PCT_RE.search(str(sub["fileName"])):
            sub["fileName"] = _v_decode_percent(sub["fileName"])
        VIDEO_SUB_BY_ID[sid] = sub
        for k in dict.fromkeys([
            _v_normalize_lookup_id(sub["canonical_id"]) if sub.get("canonical_id") else None,
            _v_normalize_lookup_id(sub["imdb_id"]) if sub.get("imdb_id") else None,
            f"tmdb:{sub['tmdb_id']}" if sub.get("tmdb_id") else None,
            f"kitsu:{sub['kitsu_id']}" if sub.get("kitsu_id") else None,
            f"anilist:{sub['anilist_id']}" if sub.get("anilist_id") else None,
        ]):
            if k:
                VIDEO_SUBS_BY_CANONICAL.setdefault(str(k), []).append(sub)
    _v_rebuild_webdav_tree()

# ------------------------------------------------------------------------------
# Message Inspection, History Scanner & Live Listener
# ------------------------------------------------------------------------------

def _v_is_zip_message(msg) -> bool:
    if not msg or getattr(msg, "empty", False):
        return False
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    fname = getattr(doc, "file_name", None) or ""
    cap = getattr(msg, "caption", None) or getattr(msg, "text", None) or ""
    return _v_is_zip_filename(fname, cap) and int(getattr(doc, "file_size", 0) or 0) >= 64

def _v_is_subtitle_message(msg) -> bool:
    if not msg or getattr(msg, "empty", False):
        return False
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    fname = getattr(doc, "file_name", None) or ""
    sz = int(getattr(doc, "file_size", 0) or 0)
    return _v_is_subtitle_filename(fname) and 0 < sz <= 10_000_000


def _v_is_video_message(msg) -> bool:
    if not msg or getattr(msg, "empty", False):
        return False
    vid = getattr(msg, "video", None)
    if vid:
        return int(getattr(vid, "file_size", 0) or 0) > 0
    doc = getattr(msg, "document", None)
    if not doc:
        return False
    mime = (getattr(doc, "mime_type", None) or "").lower()
    fname = getattr(doc, "file_name", None) or ""
    cap = getattr(msg, "caption", None) or getattr(msg, "text", None) or ""
    if _v_is_split_video_any(fname, cap):
        return int(getattr(doc, "file_size", 0) or 0) > 0
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    if ext in VIDEO_AUDIO_ONLY_EXTS:
        return False
    if ext in VIDEO_FILE_EXTS or mime.startswith("video/"):
        return int(getattr(doc, "file_size", 0) or 0) > 0
    return False


def _v_raw_msg_is_candidate(rm) -> bool:
    media = getattr(rm, "media", None)
    doc = getattr(media, "document", None)
    if not doc:
        return False
    mime = (getattr(doc, "mime_type", None) or "").lower()
    cap = getattr(rm, "message", None) or ""
    attrs = getattr(doc, "attributes", None) or []
    fname = ""
    has_video_attr = False
    for a in attrs:
        if isinstance(a, raw.types.DocumentAttributeFilename):
            fname = getattr(a, "file_name", "") or ""
        elif isinstance(a, raw.types.DocumentAttributeVideo):
            if not getattr(a, "round_message", False):
                has_video_attr = True
    if _v_is_subtitle_filename(fname):
        return True
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    if ext in VIDEO_AUDIO_ONLY_EXTS:
        return False
    return (
        has_video_attr
        or mime.startswith("video/")
        or ext in VIDEO_FILE_EXTS
        or _v_is_split_video_any(fname, cap)
        or _v_is_zip_filename(fname, cap)
    )

async def _v_get_history_client():
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
    if owner_id:
        uclient = await ensure_user_client(owner_id)
        if uclient and getattr(uclient, "is_connected", False):
            await _v_bind_listeners()
            return uclient
    for uid in (ADMINS or []):
        uclient = await ensure_user_client(int(uid))
        if uclient and getattr(uclient, "is_connected", False):
            VIDEO_STATE["owner_user_id"] = int(uid)
            await _v_bind_listeners()
            return uclient
    return None

async def _v_gather_split_parts_window(client, chat_id: int, seed_msg, seed_fname: str, seed_caption: str = ""):
    """
    Batched ±20 message split gatherer supporting .mkv.001/.zip.001 AND _part001.mkv/_part001.zip
    (from either filename or caption), extending both backward and forward up to 100 parts.
    """
    sp = _v_parse_split_info(seed_fname, seed_caption)
    if not sp or client is None:
        return None, 0, seed_fname, False
    norm_key, _, stripped_name, is_zip = sp
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
    parts_by_num = {}

    async def _scan_ids(id_list):
        if not id_list:
            return
        for attempt in range(3):
            if VIDEO_STATE["stop_requested"]:
                return
            try:
                await _v_pace_client(client, base_gap=0.75)
                if VIDEO_STATE["stop_requested"]:
                    return
                msgs = await client.get_messages(chat_id, id_list)
                if "_tg_mark_client_ok" in globals():
                    _tg_mark_client_ok(client, base_gap=0.75)
                if not isinstance(msgs, list):
                    msgs = [msgs]
                for m in msgs:
                    if not m or getattr(m, "empty", False):
                        continue
                    med = getattr(m, "document", None) or getattr(m, "video", None)
                    if not med:
                        continue
                    fn = getattr(med, "file_name", None) or ""
                    cap = getattr(m, "caption", None) or getattr(m, "text", None) or ""
                    inf = _v_parse_split_info(fn, cap)
                    if inf and inf[0] == norm_key:
                        sz = int(getattr(med, "file_size", 0) or 0)
                        if sz > 0:
                            parts_by_num[inf[1]] = {"msg_id": int(m.id), "size": sz}
                return
            except Exception as exc:
                fw_s = _v_extract_flood_seconds(exc)
                if fw_s > 0:
                    await _video_sleep_floodwait(fw_s, owner_id=owner_id, client=client)
                    continue
                logger.warning(f"[VideoAddon] Split gather failed for {chat_id} near #{seed_msg.id}: {exc}")
                return

    seed_id = int(seed_msg.id)
    win_start = max(1, seed_id - _V_SPLIT_SCAN_WINDOW)
    win_end = seed_id + _V_SPLIT_SCAN_WINDOW
    await _scan_ids(list(range(win_start, win_end + 1)))

    # Extend backward if seed landed deep inside a multi-part upload
    for _ in range(4):
        if not parts_by_num or min(parts_by_num.keys()) == 1 or win_start <= 1 or VIDEO_STATE["stop_requested"]:
            break
        prev_end = win_start - 1
        win_start = max(1, prev_end - _V_SPLIT_SCAN_WINDOW + 1)
        await _scan_ids(list(range(win_start, prev_end + 1)))

    # Extend forward for large 4K / multi-part splits
    for _ in range(8):
        if not parts_by_num or VIDEO_STATE["stop_requested"]:
            break
        max_mid = max(p["msg_id"] for p in parts_by_num.values())
        if max_mid < win_end - 2 or len(parts_by_num) >= 100:
            break
        nxt_start = win_end + 1
        win_end = nxt_start + _V_SPLIT_SCAN_WINDOW - 1
        await _scan_ids(list(range(nxt_start, win_end + 1)))

    if len(parts_by_num) < 2:
        logger.debug(f"[VideoAddon] Split '{stripped_name}' has only {len(parts_by_num)} part(s) so far.")
        return None, 0, stripped_name, is_zip
    nums = sorted(parts_by_num.keys())
    if nums != list(range(1, len(nums) + 1)):
        logger.warning(f"[VideoAddon] Incomplete split '{stripped_name}' in {chat_id}: found parts {nums}")
        return None, 0, stripped_name, is_zip

    parts_map = []
    cum = 0
    for n in nums:
        p = parts_by_num[n]
        sz = p["size"]
        parts_map.append({"msg_id": p["msg_id"], "start": cum, "end": cum + sz, "size": sz})
        VIDEO_INDEXED_SPLIT_MSGS.add((int(chat_id), p["msg_id"]))
        cum += sz
    return parts_map, cum, stripped_name, is_zip


# --- Zip64-Aware STORED Entry Resolver ---
def _v_u16(b, o): return int.from_bytes(b[o:o + 2], "little")
def _v_u32(b, o): return int.from_bytes(b[o:o + 4], "little")
def _v_u64(b, o): return int.from_bytes(b[o:o + 8], "little")


def _v_zip64_extra(extra, uncomp, comp, need_offset=False, offset=0):
    i = 0
    while i + 4 <= len(extra):
        hid, hsz = _v_u16(extra, i), _v_u16(extra, i + 2)
        body = extra[i + 4:i + 4 + hsz]
        if hid == 0x0001:
            vals = [_v_u64(body, j) for j in range(0, (len(body) // 8) * 8, 8)]
            k = 0
            if uncomp == 0xFFFFFFFF and k < len(vals):
                uncomp = vals[k]; k += 1
            if comp == 0xFFFFFFFF and k < len(vals):
                comp = vals[k]; k += 1
            if need_offset and offset == 0xFFFFFFFF and k < len(vals):
                offset = vals[k]; k += 1
            break
        i += 4 + hsz
    return uncomp, comp, offset


def _v_parse_local_zip_hdr(buf):
    if len(buf) < 30 or buf[:4] != b"PK\x03\x04":
        return None
    flag, method = _v_u16(buf, 6), _v_u16(buf, 8)
    comp, uncomp = _v_u32(buf, 18), _v_u32(buf, 22)
    nlen, elen = _v_u16(buf, 26), _v_u16(buf, 28)
    name = buf[30:30 + nlen].decode("utf-8", "ignore")
    extra = buf[30 + nlen:30 + nlen + elen]
    if uncomp == 0xFFFFFFFF or comp == 0xFFFFFFFF:
        uncomp, comp, _ = _v_zip64_extra(extra, uncomp, comp)
    return {"method": method, "name": name, "data_offset": 30 + nlen + elen, "size": uncomp, "has_descriptor": bool(flag & 0x08)}


async def _v_resolve_zip64_entries(zip_read, zip_size: int):
    entries = []
    tail_len = min(262144, zip_size)
    tail_base = zip_size - tail_len
    tail = await zip_read(tail_base, tail_len)
    if tail:
        eocd = tail.rfind(b"PK\x05\x06")
        if eocd >= 0 and eocd + 22 <= len(tail):
            cd_size = _v_u32(tail, eocd + 12)
            cd_offset = _v_u32(tail, eocd + 16)
            z64loc = tail.rfind(b"PK\x06\x07")
            if (cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF) and z64loc >= 0 and z64loc + 20 <= len(tail):
                z64_off = _v_u64(tail, z64loc + 8)
                rel = z64_off - tail_base
                if 0 <= rel and rel + 56 <= len(tail) and tail[rel:rel + 4] == b"PK\x06\x06":
                    cd_size = _v_u64(tail, rel + 40)
                    cd_offset = _v_u64(tail, rel + 48)
            rel_cd = cd_offset - tail_base
            cd_buf = tail[rel_cd:rel_cd + cd_size] if (0 <= rel_cd < len(tail)) else (
                await zip_read(cd_offset, min(cd_size, 1024 * 1024)) if cd_size > 0 else b""
            )
            pos = 0
            while pos + 46 <= len(cd_buf) and cd_buf[pos:pos + 4] == b"PK\x01\x02":
                method = _v_u16(cd_buf, pos + 10)
                comp, uncomp = _v_u32(cd_buf, pos + 20), _v_u32(cd_buf, pos + 24)
                nlen, elen, clen = _v_u16(cd_buf, pos + 28), _v_u16(cd_buf, pos + 30), _v_u16(cd_buf, pos + 32)
                loc_off = _v_u32(cd_buf, pos + 42)
                name = cd_buf[pos + 46:pos + 46 + nlen].decode("utf-8", "ignore")
                extra = cd_buf[pos + 46 + nlen:pos + 46 + nlen + elen]
                if uncomp == 0xFFFFFFFF or comp == 0xFFFFFFFF or loc_off == 0xFFFFFFFF:
                    uncomp, comp, loc_off = _v_zip64_extra(extra, uncomp, comp, need_offset=True, offset=loc_off)
                pos += 46 + nlen + elen + clen
                if method == 0 and uncomp > 0 and not name.endswith("/") and "__MACOSX/" not in name:
                    base_f = name.split("/")[-1].split("\\")[-1]
                    ext = base_f.rsplit(".", 1)[-1].lower() if "." in base_f else ""
                    if ext in VIDEO_FILE_EXTS and not base_f.startswith("._"):
                        lh_buf = await zip_read(loc_off, min(4096, zip_size - loc_off))
                        lh = _v_parse_local_zip_hdr(lh_buf)
                        if lh:
                            d_off = loc_off + lh["data_offset"]
                            if d_off + uncomp <= zip_size:
                                entries.append({"name": name, "base": base_f, "ext": ext, "data_offset": d_off, "size": uncomp})

    if not entries:
        head = await zip_read(0, min(65536, zip_size))
        lh = _v_parse_local_zip_hdr(head)
        if lh and lh["method"] == 0 and lh["size"] > 0 and not lh["has_descriptor"] and lh["data_offset"] + lh["size"] <= zip_size:
            base_f = lh["name"].split("/")[-1].split("\\")[-1]
            ext = base_f.rsplit(".", 1)[-1].lower() if "." in base_f else ""
            if ext in VIDEO_FILE_EXTS:
                entries.append({"name": lh["name"], "base": base_f, "ext": ext, "data_offset": lh["data_offset"], "size": lh["size"]})
    return entries


async def _v_parse_subtitle_message(msg, chat_id: int, topic_id=None, source_key: str = "", source_category: str = "auto"):
    if not _v_is_subtitle_message(msg):
        return None
    doc = msg.document
    fname = _v_decode_percent(getattr(doc, "file_name", None) or f"sub_{msg.id}.srt")
    code, label = _v_detect_subtitle_lang(fname)
    parsed = _video_parse_release_info(fname, caption=(msg.caption or ""), source_category=source_category)
    meta = await _resolve_video_metadata(
        parsed["clean_title"], year=parsed["year"],
        media_type=parsed["media_type"], is_anime_movie=parsed["is_anime_movie"],
    )
    if not meta.get("canonical_id"):
        return None
    return {
        "id": f"sub_{str(int(chat_id)).replace('-', 'n')}_{int(msg.id)}",
        "chat_id": int(chat_id),
        "msg_id": int(msg.id),
        "source_key": source_key or _v_make_source_key(chat_id, topic_id),
        "canonical_id": meta["canonical_id"],
        "imdb_id": meta.get("imdb_id"),
        "tmdb_id": meta.get("tmdb_id"),
        "kitsu_id": meta.get("kitsu_id"),
        "anilist_id": meta.get("anilist_id"),
        "media_type": parsed["media_type"],
        "season": parsed["season"],
        "episode": parsed["episode"],
        "lang_code": code,
        "lang_label": label,
        "fileName": fname,
        "ext": _v_subtitle_ext(fname),
        "added_at": int(time.time()),
    }


async def _v_parse_video_message(msg, chat_id: int, topic_id=None, source_key: str = "", source_category: str = "auto", client=None):
    if not _v_is_video_message(msg):
        return None
    vid = getattr(msg, "video", None)
    doc = getattr(msg, "document", None)
    media = vid or doc

    orig_fname = _v_decode_percent(getattr(media, "file_name", None) or "").strip()
    raw_fname = orig_fname or f"video_{msg.id}.mkv"
    caption = msg.caption or msg.text or ""
    size_bytes = int(getattr(media, "file_size", 0) or 0)
    parts_map = None
    is_split_video = False
    anchor_msg_id = int(msg.id)

    sp = _v_parse_split_info(raw_fname, caption)
    if sp and not sp[3]:
        if client is None:
            return None
        stitched, stitched_sz, stripped_fn, _ = await _v_gather_split_parts_window(client, chat_id, msg, raw_fname, caption)
        if not stitched:
            return None
        parts_map = stitched
        size_bytes = stitched_sz
        is_split_video = True
        anchor_msg_id = int(stitched[0]["msg_id"])
        file_name = stripped_fn
    else:
        file_name = raw_fname

    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "mkv"
    width = int(getattr(vid, "width", 0) or 0)
    height = int(getattr(vid, "height", 0) or 0)
    duration = int(getattr(vid, "duration", 0) or 0) or None

    parse_source = file_name
    if not is_split_video and not orig_fname and caption.strip():
        cap_line = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")
        if cap_line:
            parse_source = cap_line if re.search(r"\.(?:mkv|mp4|m4v|avi|mov|webm|ts|m2ts|flv|wmv|mpg|mpeg)$", cap_line, re.I) else f"{cap_line}.{ext}"

    parsed = _video_parse_release_info(parse_source, caption=caption, source_category=source_category, width=width, height=height)
    meta = await _resolve_video_metadata(
        parsed["clean_title"], year=parsed["year"],
        media_type=parsed["media_type"], is_anime_movie=parsed["is_anime_movie"],
    )

    skey = source_key or _v_make_source_key(chat_id, topic_id)
    item = {
        "id": _v_make_item_id(chat_id, anchor_msg_id),
        "chat_id": int(chat_id),
        "msg_id": anchor_msg_id,
        "topic_id": int(topic_id) if topic_id is not None else None,
        "source_key": skey,
        "sourceFolder": _v_get_source_folder(skey, chat_id),
        "is_split_video": True if is_split_video else None,
        "split_parts_count": len(parts_map) if parts_map else None,
        "zip_parts": parts_map,
        "media_type": parsed["media_type"],
        "is_anime_movie": True if parsed["is_anime_movie"] else None,
        "clean_title": parsed["clean_title"],
        "title": meta.get("title") or parsed["clean_title"],
        "year": meta.get("year") or parsed["year"],
        "original_language": meta.get("original_language"),
        "season": parsed["season"],
        "episode": parsed["episode"],
        "episode_end": parsed["episode_end"],
        "segment_part": None if is_split_video else parsed["segment_part"],
        "canonical_id": meta.get("canonical_id"),
        "imdb_id": meta.get("imdb_id"),
        "tmdb_id": meta.get("tmdb_id"),
        "kitsu_id": meta.get("kitsu_id"),
        "anilist_id": meta.get("anilist_id"),
        "mal_id": meta.get("mal_id"),
        "poster": meta.get("poster"),
        "background": meta.get("background"),
        "description": meta.get("description"),
        "genres": meta.get("genres"),
        "rating": meta.get("rating"),
        "meta_source": meta.get("meta_source"),
        "matched": bool(meta.get("imdb_id") or meta.get("tmdb_id") or meta.get("kitsu_id") or meta.get("anilist_id")),
        "resolution": parsed["resolution"],
        "hdr": parsed["hdr"],
        "visual_tags": parsed["visual_tags"] or None,
        "vcodec": parsed["vcodec"],
        "audio": parsed["audio"],
        "audio_tags": parsed["audio_tags"] or None,
        "audio_channels": parsed["audio_channels"] or None,
        "rip": parsed["rip"],
        "editions": parsed["editions"] or None,
        "network": parsed["network"],
        "subbed": True if parsed["subbed"] else None,
        "languages": parsed["languages"] or None,
        "duration": duration,
        "sizeBytes": size_bytes,
        "fileName": file_name,
        "mimeType": VIDEO_EXT_TO_MIME.get(ext, getattr(media, "mime_type", None) or "video/x-matroska"),
        "added_at": int(time.time()),
    }
    _v_refine_media_type(item, source_category)
    return {k: v for k, v in item.items() if v is not None}

async def _v_read_parts_range(owner_id, chat_id, parts_map, off, length, fallback_client):
    if length <= 0 or off < 0 or not parts_map:
        return b""
    total_sz = int(parts_map[-1]["end"])
    if off >= total_sz:
        return b""
    end = min(total_sz, off + length)
    buf = bytearray()
    pool, _ = await _get_working_tg_pool(owner_id, chat_id, int(parts_map[0]["msg_id"]))
    primary = pool[0] if pool else fallback_client
    async for chunk in parallel_stream_generator(primary, chat_id, parts_map, off, end - off, valid_pool=pool):
        buf.extend(chunk)
        if len(buf) >= length:
            break
    return bytes(buf[:length])


async def _v_parse_zip_message(msg, fallback_client, chat_id: int, topic_id=None, source_key: str = "", source_category: str = "auto"):
    if not _v_is_zip_message(msg):
        return []
    doc = msg.document
    zip_name = _v_decode_percent(getattr(doc, "file_name", None) or f"archive_{msg.id}.zip")
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
    first_size = int(getattr(doc, "file_size", 0) or 0)

    zip_cap = msg.caption or msg.text or ""
    sp = _v_parse_split_info(zip_name, zip_cap)
    if sp and sp[3]:
        parts_map, total_zip_size, zip_name, _ = await _v_gather_split_parts_window(fallback_client, chat_id, msg, zip_name, zip_cap)
        if not parts_map:
            return []
        anchor_msg_id = int(parts_map[0]["msg_id"])
    else:
        anchor_msg_id = int(msg.id)
        parts_map = [{"msg_id": anchor_msg_id, "start": 0, "end": first_size, "size": first_size}]
        total_zip_size = first_size

    async def zip_read(off, length):
        return await _v_read_parts_range(owner_id, chat_id, parts_map, off, length, fallback_client)

    magic = await zip_read(0, 4)
    if not magic.startswith(b"PK"):
        logger.warning(f"⚠️ [VideoAddon] ZIP skipped ({zip_name}, {len(parts_map)} part(s)): bad magic={magic!r}")
        return []

    entries = await _v_resolve_zip64_entries(zip_read, total_zip_size)
    if not entries:
        head_dbg = await zip_read(0, 64)
        lh_dbg = _v_parse_local_zip_hdr(head_dbg)
        logger.warning(
            f"⚠️ [VideoAddon] ZIP skipped ({zip_name}, {len(parts_map)} part(s), total={_v_pretty_size(total_zip_size)}): "
            f"no streamable STORED video entry (local_hdr={lh_dbg})"
        )
        return []

    caption = msg.caption or msg.text or ""
    skey = source_key or _v_make_source_key(chat_id, topic_id)
    is_split = len(parts_map) > 1
    results = []

    for idx, e in enumerate(entries):
        if VIDEO_STATE["stop_requested"]:
            break
        iid = _v_make_item_id(chat_id, anchor_msg_id, zip_idx=idx)
        prev = VIDEO_BY_ID.get(iid)
        if prev and int(prev.get("split_parts_count") or 1) >= len(parts_map):
            continue
        base_file, ext = _v_decode_percent(e["base"]), e["ext"]
        VIDEO_STATE["current_item"] = f"#{anchor_msg_id} [ZIP] • {base_file[:50]}"
        parsed = _video_parse_release_info(base_file, caption=f"{zip_name} {caption}", source_category=source_category)
        meta = await _resolve_video_metadata(
            parsed["clean_title"], year=parsed["year"],
            media_type=parsed["media_type"], is_anime_movie=parsed["is_anime_movie"],
        )
        item = {
            "id": iid,
            "chat_id": int(chat_id),
            "msg_id": anchor_msg_id,
            "topic_id": int(topic_id) if topic_id is not None else None,
            "source_key": skey,
            "sourceFolder": _v_get_source_folder(skey, chat_id),
            "is_zip_entry": True,
            "is_split_video": True if is_split else None,
            "split_parts_count": len(parts_map) if is_split else None,
            "zip_idx": int(idx),
            "zip_data_offset": int(e["data_offset"]),
            "zip_parts": parts_map if is_split else None,
            "media_type": parsed["media_type"],
            "is_anime_movie": True if parsed["is_anime_movie"] else None,
            "clean_title": parsed["clean_title"],
            "title": meta.get("title") or parsed["clean_title"],
            "year": meta.get("year") or parsed["year"],
            "original_language": meta.get("original_language"),
            "season": parsed["season"],
            "episode": parsed["episode"],
            "episode_end": parsed["episode_end"],
            "segment_part": None if is_split else parsed["segment_part"],
            "canonical_id": meta.get("canonical_id"),
            "imdb_id": meta.get("imdb_id"),
            "tmdb_id": meta.get("tmdb_id"),
            "kitsu_id": meta.get("kitsu_id"),
            "anilist_id": meta.get("anilist_id"),
            "mal_id": meta.get("mal_id"),
            "poster": meta.get("poster"),
            "background": meta.get("background"),
            "description": meta.get("description"),
            "genres": meta.get("genres"),
            "rating": meta.get("rating"),
            "meta_source": meta.get("meta_source"),
            "matched": bool(meta.get("imdb_id") or meta.get("tmdb_id") or meta.get("kitsu_id") or meta.get("anilist_id")),
            "resolution": parsed["resolution"],
            "hdr": parsed["hdr"],
            "visual_tags": parsed["visual_tags"] or None,
            "vcodec": parsed["vcodec"],
            "audio": parsed["audio"],
            "audio_tags": parsed["audio_tags"] or None,
            "audio_channels": parsed["audio_channels"] or None,
            "rip": parsed["rip"],
            "editions": parsed["editions"] or None,
            "network": parsed["network"],
            "subbed": True if parsed["subbed"] else None,
            "languages": parsed["languages"] or None,
            "sizeBytes": int(e["size"]),
            "fileName": base_file,
            "mimeType": VIDEO_EXT_TO_MIME.get(ext, "video/x-matroska"),
            "added_at": int(time.time()),
        }
        _v_refine_media_type(item, source_category)
        results.append({k: v for k, v in item.items() if v is not None})
    return results

async def _v_iter_source_messages(client, chat_id, topic_id=None, start_after_id=0, owner_id=0, rescan_unmatched=False):
    peer = await client.resolve_peer(chat_id)
    floor_id = int(start_after_id or 0)
    use_topic_replies = topic_id is not None and int(topic_id) != 1

    async def _ensure_connected():
        if not getattr(client, "is_connected", False):
            await client.connect()

    async def _invoke_page(offset_id: int, limit: int = 100):
        nonlocal use_topic_replies
        for attempt in range(5):
            if VIDEO_STATE["stop_requested"]:
                return []
            await _video_wait_user_flood_lock(owner_id)
            try:
                await _ensure_connected()
                await _v_pace_client(client, base_gap=0.75)
                if VIDEO_STATE["stop_requested"]:
                    return []
                if use_topic_replies:
                    res = await client.invoke(raw.functions.messages.GetReplies(
                        peer=peer, msg_id=int(topic_id), offset_id=int(offset_id),
                        offset_date=0, add_offset=0, limit=int(limit), max_id=0, min_id=0, hash=0,
                    ))
                else:
                    res = await client.invoke(raw.functions.messages.GetHistory(
                        peer=peer, offset_id=int(offset_id), offset_date=0,
                        add_offset=0, limit=int(limit), max_id=0, min_id=0, hash=0,
                    ))
                if "_tg_mark_client_ok" in globals():
                    _tg_mark_client_ok(client, base_gap=0.75)
                return list(getattr(res, "messages", None) or [])
            except (AuthKeyUnregistered, UserDeactivated):
                raise
            except Exception as exc:
                fw_s = _v_extract_flood_seconds(exc)
                if fw_s > 0:
                    await _video_sleep_floodwait(fw_s, owner_id=owner_id, client=client)
                    continue
                err_u = str(exc).upper()
                if use_topic_replies and any(k in err_u for k in ("MSG_ID_INVALID", "TOPIC", "PEER_ID_INVALID")):
                    use_topic_replies = False
                    continue
                if attempt == 4:
                    raise
                await _video_interruptible_sleep(min(30, 2 ** (attempt + 1)))
        return []

    async def _fetch_batch(msg_ids):
        for attempt in range(5):
            if VIDEO_STATE["stop_requested"]:
                return []
            await _video_wait_user_flood_lock(owner_id)
            try:
                await _ensure_connected()
                await _v_pace_client(client, base_gap=0.75)
                if VIDEO_STATE["stop_requested"]:
                    return []
                fetched = await client.get_messages(chat_id, msg_ids)
                if "_tg_mark_client_ok" in globals():
                    _tg_mark_client_ok(client, base_gap=0.75)
                if not isinstance(fetched, list):
                    fetched = [fetched]
                return sorted([m for m in fetched if m and not getattr(m, "empty", False)], key=lambda x: x.id)
            except (AuthKeyUnregistered, UserDeactivated):
                raise
            except Exception as exc:
                fw_s = _v_extract_flood_seconds(exc)
                if fw_s > 0:
                    await _video_sleep_floodwait(fw_s, owner_id=owner_id, client=client)
                    continue
                if attempt == 4:
                    raise
                await _video_interruptible_sleep(min(30, 2 ** (attempt + 1)))
        return []

    # 1. Probe actual latest message ID in this channel/topic
    top_msgs = await _invoke_page(offset_id=0, limit=1)
    top_id = max((int(getattr(m, "id", 0) or 0) for m in top_msgs), default=0)
    logger.info(f"🔎 [VideoAddon] Probe {chat_id} (topic={topic_id}): checkpoint=#{floor_id}, latest=#{top_id}")
    if top_id <= floor_id:
        return

    # 2. Stream forward in bounded 1,000-ID windows using pure top-down pagination
    window_size = 1000
    cur_floor = floor_id
    while cur_floor < top_id:
        if VIDEO_STATE["stop_requested"]:
            return
        win_end = min(top_id, cur_floor + window_size)
        is_final_win = (win_end >= top_id)
        back_offset = 0 if is_final_win else (win_end + 1)
        win_raw = {}

        while True:
            if VIDEO_STATE["stop_requested"]:
                return
            raw_msgs = await _invoke_page(offset_id=back_offset, limit=100)
            if not raw_msgs:
                break
            reached_floor = False
            oldest = None
            for rm in raw_msgs:
                mid = int(getattr(rm, "id", 0) or 0)
                if mid <= 0:
                    continue
                if oldest is None or mid < oldest:
                    oldest = mid
                if mid <= cur_floor:
                    reached_floor = True
                elif is_final_win or mid <= win_end:
                    win_raw[mid] = rm
            if reached_floor or oldest is None or oldest <= 1 or oldest == back_offset:
                break
            back_offset = oldest
            await _video_interruptible_sleep(0.2)

        if win_raw:
            ordered = [win_raw[k] for k in sorted(win_raw.keys())]
            for chunk_start in range(0, len(ordered), 100):
                if VIDEO_STATE["stop_requested"]:
                    return
                chunk = ordered[chunk_start:chunk_start + 100]
                plan, fetch_ids = [], []
                for rm in chunk:
                    if VIDEO_STATE["stop_requested"]:
                        return
                    if not use_topic_replies and "_raw_msg_matches_topic" in globals() and not _raw_msg_matches_topic(rm, topic_id):
                        continue
                    rm_id = int(rm.id)
                    if not _v_raw_msg_is_candidate(rm):
                        plan.append(("non_video", rm_id))
                        continue
                    iid = _v_make_item_id(chat_id, rm_id)
                    sub_id = f"sub_{str(int(chat_id)).replace('-', 'n')}_{rm_id}"
                    existing = VIDEO_BY_ID.get(iid)
                    rm_cap = getattr(rm, "message", None) or ""
                    unstitched_split = bool(
                        rescan_unmatched
                        and existing
                        and not existing.get("is_split_video")
                        and _v_parse_split_info(existing.get("fileName") or "", rm_cap)
                    )
                    if (
                        (existing and not unstitched_split and (not rescan_unmatched or existing.get("matched")))
                        or sub_id in VIDEO_SUB_BY_ID
                        or (int(chat_id), rm_id) in VIDEO_INDEXED_ZIP_MSGS
                        or (int(chat_id), rm_id) in VIDEO_INDEXED_SPLIT_MSGS
                    ):
                        plan.append(("existing", rm_id))
                        continue
                    plan.append(("fetch", rm_id))
                    fetch_ids.append(rm_id)

                fetched_by_id = {}
                if fetch_ids:
                    for m in await _fetch_batch(fetch_ids):
                        fetched_by_id[int(m.id)] = m

                for kind, rm_id in plan:
                    if VIDEO_STATE["stop_requested"]:
                        return
                    if kind in ("non_video", "existing"):
                        yield (kind, rm_id)
                    else:
                        m = fetched_by_id.get(rm_id)
                        if not m:
                            yield ("non_video", rm_id)
                        elif use_topic_replies or ("_msg_matches_topic" not in globals()) or _msg_matches_topic(m, topic_id):
                            yield ("message", m)
                        else:
                            yield ("non_video", rm_id)

                await _video_interruptible_sleep(0.25)

        cur_floor = win_end

def _v_recalc_source_counts(src: dict):
    skey = src["key"]
    items = [v for v in VIDEO_INDEX if v.get("source_key") == skey]
    src["indexed_count"] = len(items)
    src["matched_count"] = sum(1 for v in items if v.get("matched"))
    src["unmatched_count"] = src["indexed_count"] - src["matched_count"]

async def _v_purge_stale_split_docs(chat_id: int, anchor_msg_id: int, parts_map: list):
    if not parts_map or len(parts_map) < 2:
        return
    stale_ids = [
        _v_make_item_id(chat_id, int(p["msg_id"]))
        for p in parts_map
        if int(p["msg_id"]) != int(anchor_msg_id)
    ]
    found = [sid for sid in stale_ids if sid in VIDEO_BY_ID]
    if found:
        found_set = set(found)
        VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] not in found_set]
        for sid in found:
            VIDEO_BY_ID.pop(sid, None)
        await db.delete_video_items(found)

async def _v_consolidate_existing_splits():
    """Auto-stitches unstitched consecutive split video parts already stored in MongoDB."""
    groups = {}
    for item in VIDEO_INDEX:
        if item.get("is_split_video") or item.get("is_zip_entry"):
            continue
        sp = _v_parse_split_info(item.get("fileName") or "")
        if not sp or sp[3]:
            continue
        norm_key, part_num, stripped_name, _ = sp
        chat_id = int(item.get("chat_id") or 0)
        if not chat_id:
            continue
        groups.setdefault((chat_id, norm_key), []).append((part_num, stripped_name, item))

    updated_anchors = []
    delete_ids = []
    for (chat_id, _norm_key), entries in groups.items():
        by_num = {}
        for part_num, stripped_name, item in sorted(entries, key=lambda x: int(x[2].get("msg_id") or 0)):
            by_num.setdefault(part_num, (stripped_name, item))
        if len(by_num) < 2:
            continue
        nums = sorted(by_num.keys())
        if nums != list(range(1, len(nums) + 1)):
            continue
        msg_ids = [int(by_num[n][1].get("msg_id") or 0) for n in nums]
        if max(msg_ids) - min(msg_ids) > 100:
            continue

        stripped_name, anchor = by_num[1]
        parts_map = []
        cum = 0
        for n in nums:
            it = by_num[n][1]
            sz = int(it.get("sizeBytes") or 0)
            if sz <= 0:
                parts_map = []
                break
            parts_map.append({"msg_id": int(it["msg_id"]), "start": cum, "end": cum + sz, "size": sz})
            cum += sz
        if len(parts_map) < 2:
            continue

        anchor["is_split_video"] = True
        anchor["split_parts_count"] = len(parts_map)
        anchor["zip_parts"] = parts_map
        anchor["sizeBytes"] = cum
        anchor["fileName"] = stripped_name
        anchor.pop("segment_part", None)
        updated_anchors.append(_v_strip_internal(anchor))

        for n in nums[1:]:
            delete_ids.append(str(by_num[n][1]["id"]))
        logger.info(f"🧩 [VideoAddon] Auto-stitched {len(parts_map)} part(s) -> {stripped_name} ({_v_pretty_size(cum)})")

    if not updated_anchors and not delete_ids:
        return 0

    if delete_ids:
        del_set = set(delete_ids)
        VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] not in del_set]
        await db.delete_video_items(delete_ids)
    if updated_anchors:
        await db.bulk_upsert_video_items(updated_anchors)

    _v_sync_memory_structures()
    cfg = VIDEO_STATE.get("config") or {}
    for s in cfg.get("sources", []):
        _v_recalc_source_counts(s)
    await _video_save_config_safe(cfg)
    return len(updated_anchors)

_V_STANDALONE_PART_VIDEO_RE = re.compile(
    r"(?i)[._\-\s](?:part|cd|disc|disk)[\s._-]*0*(\d{1,3})\.(?:mkv|mp4|avi|ts|m4v|mov|wmv|webm|flv|m2ts|mts|mpg|mpeg)$"
)


async def _v_repair_existing_part_videos():
    """
    One-time startup repair for already-indexed items in MongoDB:
      1. Un-stitches previously stitched standalone part001.mkv / part002.mkv items
         back into separate Part 1 / Part 2 docs (keeping all TMDB/IMDb posters & metadata).
      2. Marks genuine .mkv.001 raw byte-splits as split_verified=True so future boots skip them.
      3. Backfills segment_part on standalone TG/GDrive part001.mkv / CD1.mkv files.
    """
    await asyncio.sleep(3)
    try:
        # 1. Inspect only unverified stitched non-ZIP video items
        candidates = [
            v for v in list(VIDEO_INDEX)
            if v.get("is_split_video")
            and not v.get("is_zip_entry")
            and not v.get("split_verified")
            and isinstance(v.get("zip_parts"), list)
            and len(v["zip_parts"]) >= 2
            and int(v.get("chat_id") or 0) != 0
        ]

        to_delete_ids = []
        to_upsert = []
        new_in_mem = []
        unpacked_count = 0

        if candidates:
            owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
            uclient = await _v_get_history_client()

            by_chat = {}
            for item in candidates:
                by_chat.setdefault(int(item["chat_id"]), []).append(item)

            for chat_id, items in by_chat.items():
                all_mids = sorted({
                    int(p["msg_id"])
                    for it in items
                    for p in it["zip_parts"]
                    if p.get("msg_id")
                })
                client = uclient
                if client is None and all_mids:
                    pool, _ = await _get_working_tg_pool(owner_id, chat_id, all_mids[0])
                    client = pool[0] if pool else None
                if client is None:
                    continue

                msg_map = {}
                for off in range(0, len(all_mids), 100):
                    batch_ids = all_mids[off:off + 100]
                    try:
                        msgs = await client.get_messages(chat_id, batch_ids)
                        if not isinstance(msgs, list):
                            msgs = [msgs]
                        for m in msgs:
                            if m and getattr(m, "id", None) and not getattr(m, "empty", False):
                                msg_map[int(m.id)] = m
                    except Exception as exc:
                        logger.warning(f"[VideoAddon] Split-repair lookup failed for {chat_id}: {exc}")

                for anchor in items:
                    parts = anchor["zip_parts"]
                    has_trailing_raw = False
                    has_pre_ext_video = False
                    part_infos = []

                    for idx, p in enumerate(parts):
                        pmid = int(p.get("msg_id") or 0)
                        m = msg_map.get(pmid)
                        media = (getattr(m, "document", None) or getattr(m, "video", None)) if m else None
                        orig_fn = (getattr(media, "file_name", None) or "").strip() if media else ""
                        cap = (getattr(m, "caption", None) or "").strip() if m else ""
                        dur = int(getattr(media, "duration", 0) or 0) or None if media else None
                        sz = int(p.get("size") or (getattr(media, "file_size", 0) if media else 0) or 0)

                        texts = [orig_fn, *cap.splitlines()]
                        for t in texts:
                            if not t:
                                continue
                            if _V_TRAILING_SPLIT_RE.search(t):
                                has_trailing_raw = True
                            pm = _V_STANDALONE_PART_VIDEO_RE.search(t.strip())
                            if pm:
                                has_pre_ext_video = True

                        seg_num = None
                        for t in texts:
                            pm = _V_STANDALONE_PART_VIDEO_RE.search((t or "").strip())
                            if pm and int(pm.group(1)) > 0:
                                seg_num = int(pm.group(1))
                                break

                        part_infos.append({
                            "msg_id": pmid,
                            "size": sz,
                            "file_name": orig_fn,
                            "duration": dur,
                            "seg_num": seg_num or (idx + 1),
                        })

                    if has_trailing_raw or not has_pre_ext_video:
                        # Real raw binary split (.mkv.001) — keep stitched and skip on future boots
                        if any(msg_map.get(int(p.get("msg_id") or 0)) for p in parts):
                            anchor["split_verified"] = True
                            to_upsert.append(_v_strip_internal(anchor))
                        continue

                    # Standalone part001.mkv / part002.mkv — un-stitch into separate Part 1 / Part 2 docs
                    to_delete_ids.append(str(anchor["id"]))
                    base_fn = anchor.get("fileName") or f"{anchor.get('title') or 'video'}.mkv"
                    stem, ext = base_fn.rsplit(".", 1) if "." in base_fn else (base_fn, "mkv")

                    for info in part_infos:
                        if not info["msg_id"] or info["size"] <= 0:
                            continue
                        doc = dict(_v_strip_internal(anchor))
                        doc.pop("is_split_video", None)
                        doc.pop("split_parts_count", None)
                        doc.pop("zip_parts", None)
                        doc.pop("split_verified", None)
                        doc["id"] = _v_make_item_id(chat_id, info["msg_id"])
                        doc["msg_id"] = info["msg_id"]
                        doc["sizeBytes"] = info["size"]
                        doc["fileName"] = info["file_name"] or f"{stem}.part{info['seg_num']:03d}.{ext}"
                        doc["segment_part"] = info["seg_num"]
                        if info["duration"]:
                            doc["duration"] = info["duration"]
                        to_upsert.append(doc)
                        new_in_mem.append(doc)

                    unpacked_count += 1
                    logger.info(f"✂️ [VideoAddon] Un-stitched {len(part_infos)} standalone parts -> {base_fn} (Part 1..{len(part_infos)})")

        # 2. Backfill segment_part on already-indexed standalone files (TG + GDrive)
        backfilled = 0
        for item in VIDEO_INDEX:
            if item.get("is_split_video") or item.get("segment_part"):
                continue
            fn = item.get("fileName") or ""
            m = _V_STANDALONE_PART_VIDEO_RE.search(fn)
            if m and int(m.group(1)) > 0:
                item["segment_part"] = int(m.group(1))
                to_upsert.append(_v_strip_internal(item))
                backfilled += 1

        if to_delete_ids or to_upsert:
            if to_delete_ids:
                del_set = set(to_delete_ids)
                # Delete old stitched docs first so MongoDB drops is_split_video / zip_parts cleanly
                await db.delete_video_items(list(del_set))
                VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] not in del_set]
            if new_in_mem:
                existing_ids = {v["id"] for v in VIDEO_INDEX}
                for doc in new_in_mem:
                    if doc["id"] not in existing_ids:
                        VIDEO_INDEX.append(doc)
                        existing_ids.add(doc["id"])
            if to_upsert:
                # Deduplicate by id before bulk upsert
                dedup = {d["id"]: d for d in to_upsert}
                await db.bulk_upsert_video_items(list(dedup.values()))
            _v_sync_memory_structures()
            cfg = VIDEO_STATE.get("config") or {}
            for s in cfg.get("sources", []):
                _v_recalc_source_counts(s)
            if unpacked_count or backfilled:
                logger.info(f"✅ [VideoAddon] Part-file repair complete: un-stitched {unpacked_count} movie(s), backfilled {backfilled} standalone item(s).")
    except Exception as exc:
        logger.warning(f"[VideoAddon] Part-file repair skipped/error: {exc}")

async def _v_scan_single_source(client, src: dict, mode: str = "resume"):
    chat_id = int(src["chat_id"])
    topic_id = src.get("topic_id")
    source_key = src["key"]
    source_cat = src.get("category") or "auto"
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)

    if mode == "full":
        src["resume_offset_id"] = 0
        src["completed"] = False
        src["scanned_count"] = 0
        src["skipped_non_video"] = 0
        src["skipped_existing"] = 0
        src["error_count"] = 0
        VIDEO_INDEXED_SPLIT_MSGS.difference_update({x for x in VIDEO_INDEXED_SPLIT_MSGS if x[0] == chat_id})
        VIDEO_INDEXED_ZIP_MSGS.difference_update({x for x in VIDEO_INDEXED_ZIP_MSGS if x[0] == chat_id})

    src["status"] = "scanning"
    src["last_error"] = ""
    VIDEO_STATE["active_source_key"] = source_key
    VIDEO_STATE["active_source_title"] = src.get("title", source_key)
    await _video_save_config_safe()

    try:
        await client.get_chat(chat_id)
    except Exception:
        if "_music_warm_peer_from_dialogs" in globals():
            await _music_warm_peer_from_dialogs(client, chat_id)

    start_after_id = int(src.get("resume_offset_id") or 0)
    last_seen = start_after_id
    batch_upsert = []
    processed = 0

    try:
        async for kind, item in _v_iter_source_messages(
            client, chat_id, topic_id=topic_id, start_after_id=start_after_id,
            owner_id=owner_id, rescan_unmatched=(mode == "full"),
        ):
            if VIDEO_STATE["stop_requested"]:
                break

            msg_id = item if kind in ("non_video", "existing") else int(item.id)
            src["scanned_count"] = int(src.get("scanned_count") or 0) + 1
            if msg_id > last_seen:
                last_seen = int(msg_id)
            if msg_id > int(src.get("highest_msg_id") or 0):
                src["highest_msg_id"] = int(msg_id)

            if kind == "non_video":
                src["skipped_non_video"] = int(src.get("skipped_non_video") or 0) + 1
            elif kind == "existing":
                src["skipped_existing"] = int(src.get("skipped_existing") or 0) + 1
            else:
                msg = item
                if (int(chat_id), int(msg.id)) in VIDEO_INDEXED_SPLIT_MSGS or (int(chat_id), int(msg.id)) in VIDEO_INDEXED_ZIP_MSGS:
                    src["skipped_existing"] = int(src.get("skipped_existing") or 0) + 1
                    continue
                iid = _v_make_item_id(chat_id, msg.id)
                if _v_is_zip_message(msg):
                    zname = getattr(msg.document, "file_name", None) or f"zip_{msg.id}.zip"
                    VIDEO_STATE["current_item"] = f"#{msg.id} [ZIP] • {zname[:50]}"
                    try:
                        z_items = await _v_parse_zip_message(msg, client, chat_id, topic_id=topic_id, source_key=source_key, source_category=source_cat)
                        if not z_items:
                            src["skipped_non_video"] = int(src.get("skipped_non_video") or 0) + 1
                        else:
                            VIDEO_INDEXED_ZIP_MSGS.add((int(chat_id), int(msg.id)))
                            for zi in z_items:
                                if zi.get("zip_parts"):
                                    await _v_purge_stale_split_docs(chat_id, zi["msg_id"], zi["zip_parts"])
                                if zi["id"] in VIDEO_BY_ID:
                                    VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] != zi["id"]]
                                VIDEO_INDEX.append(zi)
                                VIDEO_BY_ID[zi["id"]] = zi
                                batch_upsert.append(_v_strip_internal(zi))
                    except Exception as e:
                        src["error_count"] = int(src.get("error_count") or 0) + 1
                        src["last_error"] = str(e)[:180]
                        logger.warning(f"⚠️ [VideoAddon] Parse failed on #{msg.id} in {source_key}: {e}")
                elif _v_is_subtitle_message(msg):
                    try:
                        sub_doc = await _v_parse_subtitle_message(msg, chat_id, topic_id=topic_id, source_key=source_key, source_category=source_cat)
                        if sub_doc:
                            VIDEO_SUBTITLES[:] = [s for s in VIDEO_SUBTITLES if s["id"] != sub_doc["id"]]
                            VIDEO_SUBTITLES.append(sub_doc)
                            await db.upsert_video_subtitle(sub_doc)
                    except Exception:
                        pass
                elif _v_is_video_message(msg):
                    media = getattr(msg, "video", None) or getattr(msg, "document", None)
                    fname = getattr(media, "file_name", None) or f"video_{msg.id}"
                    VIDEO_STATE["current_item"] = f"#{msg.id} • {fname[:55]}"
                    try:
                        parsed = await _v_parse_video_message(msg, chat_id, topic_id=topic_id, source_key=source_key, source_category=source_cat, client=client)
                        if parsed:
                            if parsed.get("zip_parts"):
                                await _v_purge_stale_split_docs(chat_id, parsed["msg_id"], parsed["zip_parts"])
                            pid = parsed["id"]
                            if pid in VIDEO_BY_ID:
                                VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] != pid]
                            VIDEO_INDEX.append(parsed)
                            VIDEO_BY_ID[pid] = parsed
                            batch_upsert.append(_v_strip_internal(parsed))
                    except Exception as e:
                        src["error_count"] = int(src.get("error_count") or 0) + 1
                        src["last_error"] = str(e)[:180]
                        logger.warning(f"⚠️ [VideoAddon] Parse failed on #{msg.id} in {source_key}: {e}")
                else:
                    src["skipped_non_video"] = int(src.get("skipped_non_video") or 0) + 1

            processed += 1
            if processed >= 25 or len(batch_upsert) >= 20:
                had_new = bool(batch_upsert)
                if batch_upsert:
                    await db.bulk_upsert_video_items(batch_upsert)
                    batch_upsert.clear()
                src["resume_offset_id"] = last_seen
                _v_recalc_source_counts(src)
                await _video_save_config_safe()
                if had_new:
                    _v_sync_memory_structures()
                    _v_trim_ram()
                processed = 0
                await asyncio.sleep(0.05)

        if batch_upsert:
            await db.bulk_upsert_video_items(batch_upsert)
            batch_upsert.clear()
        src["resume_offset_id"] = last_seen
        _v_recalc_source_counts(src)
        VIDEO_STATE["current_item"] = ""
        src["completed"] = not VIDEO_STATE["stop_requested"]
        src["status"] = "paused" if VIDEO_STATE["stop_requested"] else "completed"
        await _video_save_config_safe()
        _v_sync_memory_structures()
        await _v_consolidate_existing_splits()
    except asyncio.CancelledError:
        if batch_upsert:
            await db.bulk_upsert_video_items(batch_upsert)
        src["resume_offset_id"] = last_seen
        _v_recalc_source_counts(src)
        VIDEO_STATE["current_item"] = ""
        src["completed"] = False
        src["status"] = "paused"
        await _video_save_config_safe()
        _v_sync_memory_structures()
        raise
    except Exception as exc:
        if batch_upsert:
            await db.bulk_upsert_video_items(batch_upsert)
        src["resume_offset_id"] = last_seen
        _v_recalc_source_counts(src)
        VIDEO_STATE["current_item"] = ""
        src["status"] = "error"
        src["last_error"] = str(exc)[:200]
        await _video_save_config_safe()
        logger.error(f"[VideoAddon] Scan error on {source_key}: {exc}", exc_info=True)


async def run_video_scan_queue(mode: str = "resume", target_source_key=None):
    if VIDEO_STATE["scanning"]:
        return {"status": "already_scanning", "message": "A cinema scan is already running."}
    uclient = await _v_get_history_client()
    if not uclient:
        return {"status": "error", "message": "Connect your Telegram User Session in Settings first."}

    cfg = VIDEO_STATE.get("config") or {}
    sources = cfg.get("sources", [])
    queue = [s for s in sources if s.get("enabled", True) and (not target_source_key or s.get("key") == target_source_key)]
    if not queue:
        return {"status": "error", "message": "No enabled cinema sources to scan."}

    if not VIDEO_INDEX:
        stored = await db.get_all_video_items()
        if stored:
            VIDEO_INDEX[:] = stored
            _v_sync_memory_structures()

    cfg["scan_wanted"] = True
    if target_source_key:
        cfg["scan_target_key"] = target_source_key
    else:
        cfg.pop("scan_target_key", None)
    await _video_save_config_safe(cfg)

    VIDEO_STATE["scanning"] = True
    VIDEO_STATE["stop_requested"] = False

    async def _runner():
        import gc
        nonlocal uclient
        my_task = asyncio.current_task()
        try:
            for src in queue:
                if VIDEO_STATE["stop_requested"]:
                    break
                cur_mode = mode
                for attempt in range(3):
                    if VIDEO_STATE["stop_requested"]:
                        break
                    if not uclient or not getattr(uclient, "is_connected", False):
                        uclient = await _v_get_history_client()
                        if not uclient:
                            await _video_interruptible_sleep(15)
                            continue
                    await _v_scan_single_source(uclient, src, mode=cur_mode)
                    if src.get("status") != "error" or VIDEO_STATE["stop_requested"]:
                        break
                    cur_mode = "resume"
                    backoff = 15 * (attempt + 1)
                    logger.warning(f"🔁 [VideoAddon] Retrying {src['key']} in {backoff}s (attempt {attempt + 2}/3)...")
                    await _video_interruptible_sleep(backoff)
                gc.collect()

            if not VIDEO_STATE["stop_requested"]:
                cfg_now = VIDEO_STATE.get("config") or {}
                cfg_now["scan_wanted"] = False
                cfg_now.pop("scan_target_key", None)
                await _video_save_config_safe(cfg_now)
        except asyncio.CancelledError:
            pass
        finally:
            if VIDEO_STATE.get("scan_task") is my_task:
                VIDEO_STATE["scanning"] = False
                VIDEO_STATE["active_source_key"] = ""
                VIDEO_STATE["active_source_title"] = ""
                VIDEO_STATE["current_item"] = ""
                VIDEO_STATE["scan_task"] = None

    VIDEO_STATE["scan_task"] = asyncio.create_task(_runner())
    return {"status": "success", "message": f"Cinema scan started ({mode}) for {len(queue)} source(s)."}


async def stop_video_scan(preserve_resume=False):
    VIDEO_STATE["stop_requested"] = True
    task = VIDEO_STATE.get("scan_task")
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
        except Exception:
            pass
    cfg = VIDEO_STATE.get("config") or {}
    if not preserve_resume:
        cfg["scan_wanted"] = False
        cfg.pop("scan_target_key", None)
    for s in cfg.get("sources", []):
        if s.get("status") == "scanning":
            s["status"] = "paused"
            s["completed"] = False
    await _video_save_config_safe(cfg)
    VIDEO_STATE["scanning"] = False
    VIDEO_STATE["active_source_key"] = ""
    VIDEO_STATE["active_source_title"] = ""
    VIDEO_STATE["current_item"] = ""
    VIDEO_STATE["flood_wait_until"] = 0.0
    VIDEO_STATE["scan_task"] = None
    return {"status": "success", "message": "Cinema scan paused and checkpoint saved."}

async def _video_re_enrich_unmatched():
    """Re-runs TMDB/AniList lookups on all currently unmatched videos (after adding a TMDB key)."""
    if VIDEO_STATE["scanning"]:
        return {"status": "error", "message": "Pause the active scan first."}
    VIDEO_META_CACHE.clear()
    await db.clear_video_meta_cache()
    VIDEO_STATE["scanning"] = True
    VIDEO_STATE["stop_requested"] = False

    async def _worker():
        my_task = asyncio.current_task()
        try:
            batch = []
            targets = [v for v in VIDEO_INDEX if not v.get("matched")]
            for idx, item in enumerate(targets, start=1):
                if VIDEO_STATE["stop_requested"]:
                    break
                VIDEO_STATE["current_item"] = f"TMDB/AniList {idx}/{len(targets)} • {item.get('clean_title', '')[:45]}"
                meta = await _resolve_video_metadata(
                    item.get("clean_title") or item.get("title") or "",
                    year=item.get("year"),
                    media_type=item.get("media_type") or "movie",
                    is_anime_movie=bool(item.get("is_anime_movie")),
                )
                if meta:
                    for k in ("title", "year", "original_language", "canonical_id", "imdb_id", "tmdb_id", "kitsu_id", "anilist_id", "mal_id", "poster", "background", "description", "genres", "rating", "meta_source"):
                        if meta.get(k) is not None:
                            item[k] = meta[k]
                    item["matched"] = bool(meta.get("imdb_id") or meta.get("tmdb_id") or meta.get("kitsu_id") or meta.get("anilist_id"))
                    src_cat = next((s.get("category") or "auto" for s in (VIDEO_STATE.get("config") or {}).get("sources", []) if s.get("key") == item.get("source_key")), "auto")
                    _v_refine_media_type(item, src_cat)
                    batch.append(_v_strip_internal(item))
                if len(batch) >= 25:
                    await db.bulk_upsert_video_items(batch)
                    batch.clear()
            if batch:
                await db.bulk_upsert_video_items(batch)
            for s in (VIDEO_STATE.get("config") or {}).get("sources", []):
                _v_recalc_source_counts(s)
            await _video_save_config_safe()
            _v_sync_memory_structures()
        finally:
            if VIDEO_STATE.get("scan_task") is my_task:
                VIDEO_STATE["scanning"] = False
                VIDEO_STATE["current_item"] = ""
                VIDEO_STATE["scan_task"] = None

    VIDEO_STATE["scan_task"] = asyncio.create_task(_worker())
    return {"status": "success", "message": "Refreshing TMDB/AniList metadata for unmatched items..."}


async def _v_is_monitored_chat(_, __, message):
    cfg = VIDEO_STATE.get("config") or {}
    if not cfg.get("enabled") or not cfg.get("auto_scan_new", True):
        return False
    return bool(message.chat and message.chat.id in VIDEO_SOURCE_CHAT_IDS)


_is_video_source_filter = filters.create(_v_is_monitored_chat)


async def _video_realtime_handler(client, message):
    iid = None
    try:
        cfg = VIDEO_STATE.get("config") or {}
        if not cfg.get("enabled") or not cfg.get("auto_scan_new", True):
            return
        is_zip = _v_is_zip_message(message)
        is_sub = _v_is_subtitle_message(message)
        if not message.chat or (not is_zip and not is_sub and not _v_is_video_message(message)):
            return
        chat_id = int(message.chat.id)
        matched_src = None
        for src in cfg.get("sources", []):
            if not src.get("enabled", True) or int(src.get("chat_id", 0)) != chat_id:
                continue
            if ("_msg_matches_topic" not in globals()) or _msg_matches_topic(message, src.get("topic_id")):
                matched_src = src
                break
        if not matched_src:
            return

        iid = _v_make_item_id(chat_id, message.id)
        if iid in VIDEO_BY_ID or iid in _VIDEO_LIVE_INFLIGHT:
            iid = None
            return
        _VIDEO_LIVE_INFLIGHT.add(iid)

        async with _VIDEO_LIVE_SEM:
            if is_sub:
                sub_doc = await _v_parse_subtitle_message(
                    message, chat_id, topic_id=matched_src.get("topic_id"),
                    source_key=matched_src["key"], source_category=matched_src.get("category") or "auto",
                )
                if sub_doc:
                    VIDEO_SUBTITLES[:] = [s for s in VIDEO_SUBTITLES if s["id"] != sub_doc["id"]]
                    VIDEO_SUBTITLES.append(sub_doc)
                    _v_sync_memory_structures()
                    await db.upsert_video_subtitle(sub_doc)
                return

            if is_zip:
                if (chat_id, int(message.id)) in VIDEO_INDEXED_ZIP_MSGS or (chat_id, int(message.id)) in VIDEO_INDEXED_SPLIT_MSGS:
                    return
                z_items = await _v_parse_zip_message(
                    message, client, chat_id, topic_id=matched_src.get("topic_id"),
                    source_key=matched_src["key"], source_category=matched_src.get("category") or "auto",
                )
                if not z_items:
                    return
                VIDEO_INDEXED_ZIP_MSGS.add((chat_id, int(message.id)))
                for zi in z_items:
                    if zi.get("zip_parts"):
                        await _v_purge_stale_split_docs(chat_id, zi["msg_id"], zi["zip_parts"])
                    if zi["id"] in VIDEO_BY_ID:
                        VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] != zi["id"]]
                    VIDEO_INDEX.insert(0, zi)
                if message.id > int(matched_src.get("highest_msg_id") or 0):
                    matched_src["highest_msg_id"] = int(message.id)
                _v_recalc_source_counts(matched_src)
                _v_sync_memory_structures()
                await db.bulk_upsert_video_items([_v_strip_internal(z) for z in z_items])
                await _video_save_config_safe(cfg)
                logger.info(f"🎬 [VideoAddon] Live-indexed {len(z_items)} video(s) from ZIP in {matched_src['title']}")
                return

            item = await _v_parse_video_message(
                message, chat_id, topic_id=matched_src.get("topic_id"),
                source_key=matched_src["key"], source_category=matched_src.get("category") or "auto", client=client,
            )
            if not item:
                return
            if item.get("zip_parts"):
                await _v_purge_stale_split_docs(chat_id, item["msg_id"], item["zip_parts"])
            VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] != item["id"]]
            VIDEO_INDEX.insert(0, item)
            if message.id > int(matched_src.get("highest_msg_id") or 0):
                matched_src["highest_msg_id"] = int(message.id)
            _v_recalc_source_counts(matched_src)
            _v_sync_memory_structures()
            await db.upsert_video_item(_v_strip_internal(item))
            await _video_save_config_safe(cfg)
            logger.info(f"🎬 [VideoAddon] Live-indexed from {matched_src['title']}: {item.get('title')}")
    except Exception as e:
        logger.warning(f"[VideoAddon] Live handler error: {e}")
    finally:
        if iid:
            _VIDEO_LIVE_INFLIGHT.discard(iid)


async def _v_bind_listeners():
    clients = [app]
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
    if owner_id and owner_id in USER_CLIENTS:
        clients.append(USER_CLIENTS[owner_id])
    for c in clients:
        key = id(c)
        if key not in VIDEO_STATE["handlers_bound"]:
            c.add_handler(MessageHandler(_video_realtime_handler, _is_video_source_filter), group=3)
            VIDEO_STATE["handlers_bound"].add(key)


async def _auto_resume_video_scan(target_source_key=None):
    for attempt in range(6):
        await asyncio.sleep(8 if attempt == 0 else 10)
        cfg = VIDEO_STATE.get("config") or {}
        if not cfg.get("enabled") or not cfg.get("scan_wanted") or VIDEO_STATE.get("scanning"):
            return
        uclient = await _v_get_history_client()
        if uclient:
            logger.info("🔄 [VideoAddon] Auto-resuming interrupted background scan...")
            await run_video_scan_queue(mode="resume", target_source_key=target_source_key)
            return
    logger.warning("⚠️ [VideoAddon] Auto-resume skipped: Telegram User Session not ready.")


async def init_video_addon_service():
    cfg = await db.get_video_addon_config()
    changed = False
    was_interrupted = False
    if not cfg.get("url_secret"):
        cfg["url_secret"] = os.environ.get("VIDEO_URL_SECRET", "").strip() or secrets.token_hex(6)
        changed = True
    if "sources" not in cfg or not isinstance(cfg["sources"], list):
        cfg["sources"] = []
        changed = True
    if "auto_scan_new" not in cfg:
        cfg["auto_scan_new"] = True
        changed = True
    if "anilist_enabled" not in cfg:
        cfg["anilist_enabled"] = True
        changed = True
    for s in cfg.get("sources", []):
        if s.get("status") == "scanning":
            s["status"] = "paused"
            was_interrupted = True
            changed = True
    if was_interrupted and not cfg.get("scan_wanted"):
        cfg["scan_wanted"] = True
        changed = True
    if changed:
        await _video_save_config_safe(cfg)

    VIDEO_STATE["config"] = cfg
    VIDEO_STATE["owner_user_id"] = int(cfg.get("owner_user_id") or (ADMINS[0] if ADMINS else 0))

    if not cfg.get("enabled"):
        VIDEO_STATE["ready"] = False
        VIDEO_SOURCE_CHAT_IDS.clear()
        return

    stored = await db.get_all_video_items()
    stored_subs = await db.get_all_video_subtitles()
    if stored_subs:
        VIDEO_SUBTITLES[:] = stored_subs
    if stored or stored_subs:
        VIDEO_INDEX[:] = stored
        _v_sync_memory_structures()
        await _v_consolidate_existing_splits()
        for s in cfg.get("sources", []):
            _v_recalc_source_counts(s)
        logger.info(f"🎬 [VideoAddon] Loaded {len(VIDEO_INDEX)} video(s) & {len(VIDEO_SUBTITLES)} subtitle(s) from MongoDB.")

    _v_refresh_source_chat_set()
    VIDEO_STATE["ready"] = True
    await _v_bind_listeners()
    gd_init = globals().get("init_gdrive_addon_service")
    if gd_init:
        await gd_init()
    asyncio.create_task(_v_repair_existing_part_videos())
    logger.info(f"🎬 [VideoAddon] Ready ({len(cfg['sources'])} source(s)) | /stremio/{cfg['url_secret']}/manifest.json")
    if cfg.get("scan_wanted"):
        asyncio.create_task(_auto_resume_video_scan(cfg.get("scan_target_key")))

# ------------------------------------------------------------------------------
# Secret Verification, Username/Password Auth & Base URL Helpers
# ------------------------------------------------------------------------------

_VIDEO_AUTH_FAILS = {}
_VIDEO_AUTH_MAX_FAILS = 15
_VIDEO_AUTH_WINDOW_SEC = 60


def _video_client_ip(request) -> str:
    fwd = (request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote or "unknown")


def _video_is_rate_limited(request) -> bool:
    ip = _video_client_ip(request)
    now = time.monotonic()
    hits = [ts for ts in _VIDEO_AUTH_FAILS.get(ip, []) if now - ts < _VIDEO_AUTH_WINDOW_SEC]
    if hits:
        _VIDEO_AUTH_FAILS[ip] = hits
    else:
        _VIDEO_AUTH_FAILS.pop(ip, None)
    return len(hits) >= _VIDEO_AUTH_MAX_FAILS


def _video_note_auth_result(request, ok: bool):
    ip = _video_client_ip(request)
    if ok:
        _VIDEO_AUTH_FAILS.pop(ip, None)
        return
    now = time.monotonic()
    hits = [ts for ts in _VIDEO_AUTH_FAILS.get(ip, []) if now - ts < _VIDEO_AUTH_WINDOW_SEC]
    hits.append(now)
    _VIDEO_AUTH_FAILS[ip] = hits
    if len(_VIDEO_AUTH_FAILS) > 500:
        _VIDEO_AUTH_FAILS.clear()


def _video_parse_basic_auth(request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return None, None
    try:
        raw_creds = base64.b64decode(auth[6:].strip()).decode("utf-8", errors="ignore")
        if ":" not in raw_creds:
            return None, None
        user, _, pwd = raw_creds.partition(":")
        return user, pwd
    except Exception:
        return None, None


def _video_has_custom_login(cfg=None) -> bool:
    c = cfg if cfg is not None else (VIDEO_STATE.get("config") or {})
    return bool((c.get("auth_username") or "").strip() and (c.get("auth_password") or "").strip())


def _video_check_secret(request):
    cfg = VIDEO_STATE.get("config") or {}
    expected = (cfg.get("url_secret") or "").strip()
    if not expected:
        return True
    provided = (
        request.match_info.get("secret")
        or request.query.get("secret")
        or request.headers.get("X-Secret-Token", "")
    )
    if provided and hmac.compare_digest(str(provided), expected):
        return True
    auth = request.headers.get("Authorization", "")
    if auth == f"Bearer {expected}":
        return True
    user, pwd = _video_parse_basic_auth(request)
    if user is not None:
        if _video_has_custom_login(cfg):
            if hmac.compare_digest(user, cfg["auth_username"].strip()) and hmac.compare_digest(pwd, cfg["auth_password"].strip()):
                return True
        elif hmac.compare_digest(user, expected) or hmac.compare_digest(pwd, expected):
            return True
    return False


def _video_check_webdav_auth(request) -> bool:
    cfg = VIDEO_STATE.get("config") or {}
    if _video_has_custom_login(cfg):
        user, pwd = _video_parse_basic_auth(request)
        if user is None:
            return False
        return (
            hmac.compare_digest(user, cfg["auth_username"].strip())
            and hmac.compare_digest(pwd, cfg["auth_password"].strip())
        )
    return _video_check_secret(request)


def _video_root_url(request):
    cfg = VIDEO_STATE.get("config") or {}
    pub = (cfg.get("public_url") or os.environ.get("VIDEO_PUBLIC_URL") or "").strip().rstrip("/")
    if not pub:
        proto = request.headers.get("X-Forwarded-Proto", request.scheme or "http").split(",")[0].strip()
        host = request.headers.get("X-Forwarded-Host") or request.host
        pub = f"{proto}://{host}"
    return f"{pub}/stremio"

def _video_base_url(request):
    cfg = VIDEO_STATE.get("config") or {}
    secret = (cfg.get("url_secret") or "").strip()
    root = _video_root_url(request)
    return f"{root}/{secret}" if secret else root

# ------------------------------------------------------------------------------
# Stremio Addon Protocol (/stremio/{secret}/...)
# ------------------------------------------------------------------------------

async def _v_cors_preflight(request):
    extra = {"DAV": "1, 2", "MS-Author-Via": "DAV", "Allow": "OPTIONS, GET, HEAD, PROPFIND"} if "/dav" in request.path else {}
    return web.Response(status=200, headers=_v_cors_headers(extra))


async def _v_logo_handler(request):
    global _VIDEO_DEFAULT_ICON_BYTES
    if _VIDEO_DEFAULT_ICON_BYTES is None:
        size = 512
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Deep slate rounded background matching dashboard portal logo
        draw.rounded_rectangle((8, 8, size - 8, size - 8), radius=112, fill=(15, 23, 42, 255))
        # Subtle glowing cyan-to-violet gradient border ring
        for i in range(14):
            t = i / 13.0
            r = int(56 + (129 - 56) * t)
            g = int(189 + (140 - 189) * t)
            b = int(248 + (248 - 248) * t)
            draw.rounded_rectangle(
                (16 + i, 16 + i, size - 16 - i, size - 16 - i),
                radius=max(10, 102 - i),
                outline=(r, g, b, 230),
                width=2,
            )
        # Inner glow halo
        draw.ellipse((116, 116, size - 116, size - 116), fill=(56, 189, 248, 38))
        draw.ellipse((146, 146, size - 146, size - 146), fill=(129, 140, 248, 45))
        # Crisp white Telegram/Portal paper-plane emblem
        plane_outer = [(132, 254), (376, 152), (336, 362), (242, 312), (200, 352), (186, 286)]
        draw.polygon(plane_outer, fill=(255, 255, 255, 255))
        draw.polygon([(186, 286), (318, 194), (242, 312)], fill=(186, 230, 253, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        _VIDEO_DEFAULT_ICON_BYTES = buf.getvalue()
    return web.Response(
        body=_VIDEO_DEFAULT_ICON_BYTES,
        content_type="image/png",
        headers=_v_cors_headers({"Cache-Control": "public, max-age=86400"}),
    )

_V_AUTO_CAT_DEFS = [
    ("auto_latest", "Latest Releases"),
    ("auto_top_rated", "Top Rated"),
    ("auto_telugu", "Telugu"),
    ("auto_tamil", "Tamil"),
    ("auto_malayalam", "Malayalam"),
    ("auto_kannada", "Kannada"),
    ("auto_south_indian", "South Indian"),
    ("auto_bollywood", "Bollywood"),
    ("auto_hollywood", "Hollywood"),
    ("auto_kdrama", "K-Drama"),
    ("auto_cdrama", "C-Drama"),
    ("auto_jdrama", "J-Drama"),
    ("auto_thai_drama", "Thai Drama"),
    ("auto_netflix", "Netflix"),
    ("auto_prime", "Prime Video"),
    ("auto_hotstar", "Hotstar"),
    ("auto_crunchyroll", "Crunchyroll"),
]


def _v_item_auto_tags(item: dict) -> set:
    tags = set()
    olang = (item.get("original_language") or "").lower()
    langs = {l.lower() for l in (item.get("languages") or [])}
    net = (item.get("network") or "").lower()
    mtype = (item.get("media_type") or "movie").lower()

    is_foreign_show = mtype in ("anime", "asian_drama")
    if olang == "te" or ("telugu" in langs and not is_foreign_show):
        tags.update({"auto_telugu", "auto_south_indian"})
    if olang == "ta" or ("tamil" in langs and not is_foreign_show):
        tags.update({"auto_tamil", "auto_south_indian"})
    if olang == "ml" or ("malayalam" in langs and not is_foreign_show):
        tags.update({"auto_malayalam", "auto_south_indian"})
    if olang == "kn" or ("kannada" in langs and not is_foreign_show):
        tags.update({"auto_kannada", "auto_south_indian"})
    if olang == "hi" or ("hindi" in langs and not is_foreign_show and olang not in ("en", "ja", "ko", "zh", "cn", "th")):
        tags.add("auto_bollywood")
    if olang == "en":
        tags.add("auto_hollywood")
    if mtype in ("series", "asian_drama"):
        if olang == "ko" or "korean" in langs:
            tags.add("auto_kdrama")
        if olang in ("zh", "cn") or "chinese" in langs:
            tags.add("auto_cdrama")
        if olang == "ja" or "japanese" in langs:
            tags.add("auto_jdrama")
        if olang == "th" or "thai" in langs:
            tags.add("auto_thai_drama")

    try:
        if float(item.get("rating") or 0) >= 7.5:
            tags.add("auto_top_rated")
    except Exception:
        pass
    try:
        if int(item.get("year") or 0) >= _v_dt.now(_v_tz.utc).year - 1:
            tags.add("auto_latest")
    except Exception:
        pass

    if "netflix" in net:
        tags.add("auto_netflix")
    if "prime" in net or "amazon" in net:
        tags.add("auto_prime")
    if "hotstar" in net or "disney" in net:
        tags.add("auto_hotstar")
    if "crunchyroll" in net:
        tags.add("auto_crunchyroll")
    return tags


def _v_build_catalogs_list():
    cfg = VIDEO_STATE.get("config") or {}
    addon_name = (cfg.get("addon_name") or "Destiny TG").strip()
    genres = sorted({g for v in VIDEO_INDEX for g in (v.get("genres") or []) if g})[:30]
    base_extra = [{"name": "search", "isRequired": False}, {"name": "skip", "isRequired": False}]
    extra_g = base_extra + ([{"name": "genre", "isRequired": False, "options": genres}] if genres else [])

    gd_cfg = (globals().get("GDRIVE_STATE") or {}).get("config") or {}
    gd_enabled = bool(gd_cfg.get("enabled", True))
    gd_sep = gd_enabled and bool(gd_cfg.get("show_separate_catalogs", True))
    gd_prefix = (gd_cfg.get("catalog_prefix") or "GDrive").strip()

    tg_items = [v for v in VIDEO_INDEX if v.get("provider") != "gdrive"] if gd_sep else list(VIDEO_INDEX)
    gd_items = [v for v in VIDEO_INDEX if v.get("provider") == "gdrive"] if gd_sep else []

    has_movies = any(v.get("media_type") == "movie" for v in tg_items)
    has_series = any(v.get("media_type") == "series" for v in tg_items)
    has_anime = any(v.get("media_type") == "anime" and not v.get("is_anime_movie") for v in tg_items)
    has_anime_mov = any(v.get("media_type") == "anime" and v.get("is_anime_movie") for v in tg_items)
    has_asian = any(v.get("media_type") == "asian_drama" for v in tg_items)

    tg_label = f"{addon_name} Telegram"
    gd_label = f"{addon_name} {gd_prefix}"

    catalogs = []
    if has_movies or not VIDEO_INDEX:
        catalogs.append({"type": "movie", "id": "destiny_movies", "name": f"{tg_label} Movies", "extra": extra_g})
    if has_series or not VIDEO_INDEX:
        catalogs.append({"type": "series", "id": "destiny_series", "name": f"{tg_label} Series", "extra": extra_g})
    if has_anime:
        catalogs.append({"type": "series", "id": "destiny_anime", "name": f"{tg_label} Anime", "extra": extra_g})
    if has_anime_mov:
        catalogs.append({"type": "movie", "id": "destiny_anime_movies", "name": f"{tg_label} Anime Movies", "extra": base_extra})
    if has_asian:
        catalogs.append({"type": "series", "id": "destiny_asian_dramas", "name": f"{tg_label} Asian Dramas", "extra": extra_g})

    if gd_items:
        gd_genres = sorted({g for v in gd_items for g in (v.get("genres") or []) if g})[:30]
        gd_extra_g = base_extra + ([{"name": "genre", "isRequired": False, "options": gd_genres}] if gd_genres else [])
        if any(v.get("media_type") == "movie" for v in gd_items):
            catalogs.append({"type": "movie", "id": "gdrive_movies", "name": f"{gd_label} Movies", "extra": gd_extra_g})
        if any(v.get("media_type") == "series" for v in gd_items):
            catalogs.append({"type": "series", "id": "gdrive_series", "name": f"{gd_label} Series", "extra": gd_extra_g})
        if any(v.get("media_type") == "anime" and not v.get("is_anime_movie") for v in gd_items):
            catalogs.append({"type": "series", "id": "gdrive_anime", "name": f"{gd_label} Anime", "extra": gd_extra_g})
        if any(v.get("media_type") == "anime" and v.get("is_anime_movie") for v in gd_items):
            catalogs.append({"type": "movie", "id": "gdrive_anime_movies", "name": f"{gd_label} Anime Movies", "extra": base_extra})
        if any(v.get("media_type") == "asian_drama" for v in gd_items):
            catalogs.append({"type": "series", "id": "gdrive_asian_dramas", "name": f"{gd_label} Asian Dramas", "extra": gd_extra_g})

    if cfg.get("auto_catalogs_enabled", True) and VIDEO_INDEX:
        populated_m, populated_s = set(), set()
        for it in VIDEO_INDEX:
            is_mov = (it.get("media_type") == "movie") or bool(it.get("is_anime_movie"))
            for t in _v_item_auto_tags(it):
                (populated_m if is_mov else populated_s).add(t)
        for cid, label in _V_AUTO_CAT_DEFS:
            if cid in populated_m:
                catalogs.append({"type": "movie", "id": f"{cid}_m", "name": f"{label} Movies", "extra": base_extra})
            if cid in populated_s:
                catalogs.append({"type": "series", "id": f"{cid}_s", "name": f"{label} Series", "extra": base_extra})
    return catalogs

async def _v_manifest_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"error": "Unauthorized"}, status=401, headers=_v_cors_headers())
    base = _video_base_url(request)
    addon_name = ((VIDEO_STATE.get("config") or {}).get("addon_name") or "Destiny TG").strip()

    logo_url = f"{base}/logo.png"
    try:
        branding = await db.get_app_branding()
        custom_logo = (branding.get("logo_url") or "").strip()
        if custom_logo.startswith(("http://", "https://")):
            logo_url = custom_logo
    except Exception:
        pass

    tg_cnt = sum(1 for v in VIDEO_INDEX if v.get("provider") != "gdrive")
    gd_cnt = len(VIDEO_INDEX) - tg_cnt
    desc_parts = [f"{tg_cnt} Telegram"]
    if gd_cnt > 0:
        desc_parts.append(f"{gd_cnt} Google Drive")

    manifest = {
        "id": "com.destiny.tgcinema",
        "version": VIDEO_ADDON_VERSION,
        "name": addon_name,
        "description": f"{addon_name} • {' & '.join(desc_parts)} Movies, Series, Anime & Dramas",
        "logo": logo_url,
        "resources": [
            "catalog",
            {"name": "meta", "types": ["movie", "series"], "idPrefixes": ["destiny_", "anilist:", "kitsu:", "tmdb:", "tt"]},
            {"name": "stream", "types": ["movie", "series"], "idPrefixes": ["tt", "tmdb:", "kitsu:", "destiny_", "anilist:"]},
            {"name": "subtitles", "types": ["movie", "series"], "idPrefixes": ["tt", "tmdb:", "kitsu:", "destiny_", "anilist:"]},
        ],
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb:", "kitsu:", "destiny_", "anilist:"],
        "catalogs": _v_build_catalogs_list(),
        "behaviorHints": {"configurable": False, "configurationRequired": False},
    }
    return web.json_response(manifest, headers=_v_cors_headers({"Cache-Control": "public, max-age=300"}))


async def _v_nuvio_collection_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"error": "Unauthorized"}, status=401, headers=_v_cors_headers())
    base = _video_base_url(request)
    addon_name = ((VIDEO_STATE.get("config") or {}).get("addon_name") or "Destiny TG").strip()
    manifest_url = f"{base}/manifest.json"
    rows = [
        {"title": c["name"], "type": c["type"], "catalogId": c["id"], "addonManifestUrl": manifest_url}
        for c in _v_build_catalogs_list()
    ]
    return web.json_response(
        {"name": f"{addon_name} Collection", "description": "Auto-generated Destiny TG catalogs for Nuvio", "rows": rows},
        headers=_v_cors_headers({"Cache-Control": "public, max-age=300"}),
    )

def _v_group_catalog_entries(cat_id: str):
    gd_cfg = (globals().get("GDRIVE_STATE") or {}).get("config") or {}
    gd_sep = bool(gd_cfg.get("enabled", True)) and bool(gd_cfg.get("show_separate_catalogs", True))
    groups = OrderedDict()
    for item in VIDEO_INDEX:
        is_gd = item.get("provider") == "gdrive"
        if is_gd and not gd_cfg.get("enabled", True):
            continue
        mtype = (item.get("media_type") or "movie").lower()
        is_ani_mov = bool(item.get("is_anime_movie"))
        is_mov = (mtype == "movie") or is_ani_mov

        if cat_id.startswith("gdrive_"):
            if not is_gd:
                continue
            if cat_id == "gdrive_movies" and mtype != "movie":
                continue
            elif cat_id == "gdrive_series" and mtype != "series":
                continue
            elif cat_id == "gdrive_anime" and not (mtype == "anime" and not is_ani_mov):
                continue
            elif cat_id == "gdrive_anime_movies" and not (mtype == "anime" and is_ani_mov):
                continue
            elif cat_id == "gdrive_asian_dramas" and mtype != "asian_drama":
                continue
        elif cat_id.startswith("destiny_"):
            if gd_sep and is_gd:
                continue
            if cat_id == "destiny_movies" and mtype != "movie":
                continue
            elif cat_id == "destiny_series" and mtype != "series":
                continue
            elif cat_id == "destiny_anime" and not (mtype == "anime" and not is_ani_mov):
                continue
            elif cat_id == "destiny_anime_movies" and not (mtype == "anime" and is_ani_mov):
                continue
            elif cat_id == "destiny_asian_dramas" and mtype != "asian_drama":
                continue
        elif cat_id.startswith("auto_"):
            want_mov = cat_id.endswith("_m")
            tag_key = cat_id[:-2] if cat_id.endswith(("_m", "_s")) else cat_id
            if is_mov != want_mov or tag_key not in _v_item_auto_tags(item):
                continue

        cid = item.get("canonical_id") or item["id"]
        if cid not in groups:
            stremio_type = "movie" if (mtype == "movie" or is_ani_mov) else "series"
            prov_lbl = "Google Drive" if is_gd else "Telegram"
            groups[cid] = {
                "id": cid,
                "type": stremio_type,
                "name": item.get("title") or item.get("clean_title") or "Untitled",
                "poster": item.get("poster") or None,
                "background": item.get("background") or None,
                "description": item.get("description") or f"{prov_lbl} {mtype.title()} • {item.get('sourceFolder', '')}",
                "releaseInfo": str(item["year"]) if item.get("year") else None,
                "imdbRating": item.get("rating") or None,
                "genres": item.get("genres") or [],
                "_added": int(item.get("added_at") or item.get("msg_id") or 0),
                "_search": f"{item.get('title', '')} {item.get('clean_title', '')} {item.get('fileName', '')} {item.get('gdrive_folder_path', '')}".lower(),
            }
        else:
            g = groups[cid]
            if not g.get("poster") and item.get("poster"):
                g["poster"] = item["poster"]
            if not g.get("background") and item.get("background"):
                g["background"] = item["background"]
    return list(groups.values())


async def _v_catalog_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"metas": []}, status=401, headers=_v_cors_headers())
    cat_id = request.match_info.get("id", "").replace(".json", "")
    extra_raw = unquote(request.match_info.get("extra", "")).replace(".json", "")
    extras = {}
    if extra_raw:
        for pair in extra_raw.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                extras[k] = unquote(v)

    search_q = (extras.get("search") or "").strip().lower()
    genre_f = (extras.get("genre") or "").strip().lower()
    try:
        skip = max(0, int(extras.get("skip") or 0))
    except ValueError:
        skip = 0

    entries = _v_group_catalog_entries(cat_id)
    if search_q:
        toks = [t for t in re.split(r"\s+", search_q) if t]
        entries = [e for e in entries if all(t in e["_search"] for t in toks)]
    if genre_f:
        entries = [e for e in entries if any(g.lower() == genre_f for g in (e.get("genres") or []))]

    entries.sort(key=lambda x: x["_added"], reverse=True)
    page = entries[skip:skip + 60]
    metas = [{k: v for k, v in e.items() if not k.startswith("_") and v is not None} for e in page]
    return web.json_response({"metas": metas}, headers=_v_cors_headers({"Cache-Control": "public, max-age=120"}))


async def _v_meta_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"meta": None}, status=401, headers=_v_cors_headers())
    req_type = request.match_info.get("type", "movie")
    raw_id = unquote(request.match_info.get("id", "")).replace(".json", "")
    lookup_id = _v_normalize_lookup_id(raw_id)
    items = VIDEO_BY_CANONICAL.get(lookup_id, [])
    if not items:
        return web.json_response({"meta": {}}, headers=_v_cors_headers())

    first = next((i for i in items if i.get("poster")), items[0])
    meta_obj = {
        "id": raw_id,
        "type": req_type,
        "name": first.get("title") or first.get("clean_title") or "Untitled",
        "poster": first.get("poster"),
        "background": first.get("background") or first.get("poster"),
        "description": first.get("description") or f"Streamed from Telegram ({first.get('sourceFolder', 'Cinema')})",
        "releaseInfo": str(first["year"]) if first.get("year") else None,
        "imdbRating": first.get("rating"),
        "genres": first.get("genres") or [],
    }

    if req_type == "series":
        ep_map = {}
        for it in items:
            s = int(it.get("season") or 1)
            e1 = int(it.get("episode") or 1)
            e2 = max(e1, int(it.get("episode_end") or e1))
            for ep_n in range(e1, min(e2, e1 + 200) + 1):
                ep_map.setdefault((s, ep_n), it)
        videos = []
        for (s, e) in sorted(ep_map.keys()):
            it = ep_map[(s, e)]
            videos.append({
                "id": f"{raw_id}:{s}:{e}",
                "title": f"Episode {e}",
                "season": s,
                "episode": e,
                "released": _v_dt.fromtimestamp(int(it.get("added_at") or time.time()), tz=_v_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        meta_obj["videos"] = videos

    meta_obj = {k: v for k, v in meta_obj.items() if v is not None}
    return web.json_response({"meta": meta_obj}, headers=_v_cors_headers({"Cache-Control": "public, max-age=300"}))


def _v_direct_worker_url(item: dict, count_dispatch: bool = False, ttl: int = 172800):
    if not item or int(item.get("sizeBytes") or 0) <= 0:
        return None
    wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
    if wp is None:
        return None
    try:
        iid = str(item["id"])
        return wp.build_tg_stream_url(
            chat_id=int(item["chat_id"]),
            message_id=int(item["msg_id"]),
            file_size=int(item["sizeBytes"]),
            filename=item.get("fileName") or f"{iid}.mkv",
            mime=item.get("mimeType") or "video/x-matroska",
            feature="stremio",
            ttl=ttl,
            count_dispatch=count_dispatch,
            parts=item.get("zip_parts"),
            inner_offset=int(item.get("zip_data_offset") or 0),
            compression_method=0,
        )
    except Exception:
        return None


async def _v_stream_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"streams": []}, status=401, headers=_v_cors_headers())
    req_type = request.match_info.get("type", "movie")
    raw_id = unquote(request.match_info.get("id", "")).replace(".json", "")
    norm_id = _v_normalize_lookup_id(raw_id)

    season_filter, ep_filter = None, None
    base_id = norm_id
    if ":" in norm_id:
        parts = norm_id.split(":")
        if (norm_id.startswith("anilist:") or norm_id.startswith("kitsu:") or norm_id.startswith("tmdb:")) and len(parts) >= 3 and parts[-1].isdigit():
            base_id = f"{parts[0]}:{parts[1]}"
            if len(parts) >= 4 and parts[-2].isdigit():
                season_filter, ep_filter = int(parts[-2]), int(parts[-1])
            else:
                season_filter, ep_filter = 1, int(parts[-1])
        elif len(parts) >= 3 and parts[-1].isdigit() and parts[-2].isdigit():
            base_id = ":".join(parts[:-2])
            season_filter, ep_filter = int(parts[-2]), int(parts[-1])

    candidates = list(VIDEO_BY_CANONICAL.get(base_id, []))
    if req_type == "series" and ep_filter is not None:
        def _ep_match(c, strict_season=True):
            if strict_season and int(c.get("season") or 1) != season_filter:
                return False
            e1 = int(c.get("episode") or 0)
            e2 = int(c.get("episode_end") or e1)
            return e1 <= ep_filter <= e2

        exact = [c for c in candidates if _ep_match(c, strict_season=True)]
        if not exact and season_filter == 1:
            exact = [c for c in candidates if _ep_match(c, strict_season=False)]
        candidates = exact

    candidates.sort(key=lambda c: (int(c.get("segment_part") or 0), -_video_quality_rank(c), -int(c.get("sizeBytes") or 0)))
    base = _video_base_url(request)
    cfg = VIDEO_STATE.get("config") or {}
    addon_name = (cfg.get("addon_name") or "Destiny TG").strip()
    preset = (cfg.get("stream_formatter") or "gdrive").lower()

    streams = []
    for c in candidates:
        res = c.get("resolution") or "HD"
        hdr_tag = f" • {c['hdr']}" if c.get("hdr") else ""
        sz_bytes = int(c.get("sizeBytes") or 0)
        sz_str = _v_pretty_size(sz_bytes)
        fname = c.get("fileName") or f"{c['id']}.mkv"
        safe_fn = quote(fname, safe="-_.~(),'!+;=@")
        stream_url = f"{base}/video/{c['id']}/{safe_fn}"
        langs = c.get("languages") or []
        lang_emojis = " / ".join(dict.fromkeys(_V_LANG_EMOJI_MAP.get(l, "") for l in langs if _V_LANG_EMOJI_MAP.get(l)))
        vis_str = " | ".join(c.get("visual_tags") or ([] if not c.get("hdr") else [c["hdr"]]))
        dur_txt = _v_format_duration(c.get("duration"))
        src_name = c.get("sourceFolder") or "Telegram"

        seg_part = int(c["segment_part"]) if c.get("segment_part") else 0
        part_tag = f" • Part {seg_part}" if seg_part else ""

        badges = []
        if c.get("is_split_video") and c.get("split_parts_count"):
            badges.append(f"🧩 {c['split_parts_count']} Parts" + (" (ZIP)" if c.get("is_zip_entry") else ""))
        elif c.get("is_zip_entry"):
            badges.append("📦 ZIP")
        if seg_part:
            badges.append(f"🧩 Part {seg_part}")
        if c.get("episode_end"):
            badges.append(f"📚 E{int(c.get('episode') or 1):02d}-E{int(c['episode_end']):02d}")
        if c.get("subbed"):
            badges.append("📝 ESub")

        if preset == "prism":
            res_map = {"2160p": "🔥 4K UHD", "1440p": "✨ QHD", "1080p": "🚀 FHD", "720p": "💿 HD", "480p": "📺 SD", "SD": "📺 SD"}
            s_name = f"{res_map.get(res, res)}{hdr_tag}{part_tag}"
            r1 = " | ".join(x for x in [f"🎥 {c['rip']}" if c.get("rip") else "", f"📺 {vis_str}" if vis_str else "", f"🎞️ {c['vcodec']}" if c.get("vcodec") else "", f"⏱️ {dur_txt}" if dur_txt else ""] if x)
            r2 = " | ".join(x for x in [f"🎧 {c['audio']}" if c.get("audio") else "", f"🗣️ {lang_emojis or ', '.join(langs)}" if langs else ""] if x)
            r3 = " | ".join(x for x in [f"📦 {sz_str}", f"📡 {src_name}", *badges] if x)
            desc = "\n".join(x for x in [f"🎬 {c.get('title') or fname}", r1, r2, r3, f"📁 {fname}"] if x)
        elif preset == "torrentio":
            s_name = f"{addon_name} {res}{part_tag}\n{vis_str}" if vis_str else f"{addon_name} {res}{part_tag}"
            meta_line = " ".join(x for x in [f"💾 {sz_str}", f"⏱️ {dur_txt}" if dur_txt else "", f"⚙️ {src_name}", *badges] if x)
            desc = "\n".join(x for x in [fname, meta_line, lang_emojis or (", ".join(langs) if langs else "")] if x)
        elif preset == "minimalistic":
            res_map = {"2160p": "✨ 4K", "1440p": "📀 2K", "1080p": "🧿 1080p", "720p": "💿 720p"}
            s_name = f"{res_map.get(res, res)} ⚡{part_tag}\n{(c.get('rip') or '').upper()}".strip()
            r1 = " • ".join(x for x in [f"🔆 {vis_str}" if vis_str else "", f"🔊 {c['audio']}" if c.get("audio") else ""] if x)
            r2 = " • ".join(x for x in [f"📦 {sz_str}", *badges] if x)
            r3 = f"🌎 {' • '.join(langs)}" if langs else ""
            desc = "\n".join(x for x in [r1, r2, r3] if x)
        elif preset == "torbox":
            s_name = f"{addon_name} ({res}){part_tag}"
            desc = "\n".join(x for x in [
                f"Quality: {' • '.join(x for x in [c.get('rip'), c.get('vcodec'), vis_str] if x) or res}",
                f"Name: {fname}",
                f"Size: {sz_str} | Source: {src_name}" + (f" | Duration: {dur_txt}" if dur_txt else ""),
                f"Languages: {', '.join(langs)}" if langs else "",
                " | ".join(badges) if badges else "",
            ] if x)
        elif preset == "lightgdrive":
            s_name = f"[{addon_name}⚡] {res}{hdr_tag}{part_tag}"
            r1 = " • ".join(x for x in [f"🎥 {c['rip']}" if c.get("rip") else "", f"🎞️ {c['vcodec']}" if c.get("vcodec") else "", f"📡 {c['network']}" if c.get("network") else ""] if x)
            r2 = " • ".join(x for x in [f"📺 {vis_str}" if vis_str else "", f"🎧 {c['audio']}" if c.get("audio") else ""] if x)
            r3 = " • ".join(x for x in [f"📦 {sz_str}", f"⏱️ {dur_txt}" if dur_txt else "", f"🔍 {src_name}", *badges] if x)
            r4 = f"🌐 {lang_emojis or ', '.join(langs)}" if langs else ""
            desc = "\n".join(x for x in [r1, r2, r3, r4] if x)
        else:  # "gdrive" (default — matches Nuvio GDrive 5.2 card)
            s_name = f"[{addon_name}] {res}{hdr_tag}{part_tag}"
            line1 = [x for x in [
                f"🎬 {c['rip']}" if c.get("rip") else "",
                f"🎞️ {c['vcodec']}" if c.get("vcodec") else "",
                f"💾 {sz_str}",
                f"📡 {c['network']}" if c.get("network") else "",
                *badges,
            ] if x]
            line2 = [x for x in [
                f"📺 {vis_str}" if vis_str else "",
                f"🎧 {c['audio']}" if c.get("audio") else "",
                f"🌐 {', '.join(langs)}" if langs else "",
                f"⏱️ {dur_txt}" if dur_txt else "",
                f"📢 {src_name}",
            ] if x]
            rows = [" | ".join(line1)]
            if line2:
                rows.append(" | ".join(line2))
            rows.append(f"📁 {fname}")
            desc = "\n".join(rows)

        is_web_ready = fname.lower().endswith((".mp4", ".webm")) and not any(
            t in str(c.get("audio") or "").lower() for t in ("ac3", "dd+", "dts", "truehd", "atmos")
        )

        if c.get("provider") == "gdrive":
            gd_builder = globals().get("gdrive_build_stream_entries")
            if gd_builder:
                gd_streams = await gd_builder(
                    item=c,
                    s_name=s_name,
                    desc=desc,
                    base_id=base_id,
                    res=res,
                    fname=fname,
                    sz_bytes=sz_bytes,
                    is_web_ready=is_web_ready,
                    fallback_url=stream_url,
                )
                streams.extend(gd_streams)
            continue

        wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
        worker_only_mode = bool(
            wp is not None
            and getattr(wp, "get_stream_mode", lambda: getattr(wp, "_cfg", {}).get("stream_mode", "both"))() == "worker_only"
        )
        direct_worker_url = _v_direct_worker_url(c, count_dispatch=False)

        if direct_worker_url:
            cf_name = f"⚡ {s_name}"
            cf_desc = f"⚡ Telegram CF Edge • 0 Server BW\n{desc}"
            streams.append({
                "name": cf_name,
                "title": cf_desc,
                "description": cf_desc,
                "url": direct_worker_url,
                "behaviorHints": {
                    "bingeGroup": f"destiny-cf-{base_id}-{res}",
                    "filename": fname,
                    "videoSize": sz_bytes,
                    "notWebReady": not is_web_ready,
                },
            })

        if not (direct_worker_url and worker_only_mode):
            tg_name = f"✈️ {s_name}"
            tg_desc = f"✈️ Telegram Direct • Server\n{desc}"
            streams.append({
                "name": tg_name,
                "title": tg_desc,
                "description": tg_desc,
                "url": f"{stream_url}?no_worker=1" if direct_worker_url else stream_url,
                "behaviorHints": {
                    "bingeGroup": f"destiny-{base_id}-{res}",
                    "filename": fname,
                    "videoSize": sz_bytes,
                    "notWebReady": not is_web_ready,
                },
            })

    hi_lookup = globals().get("http_index_lookup_streams")
    if hi_lookup:
        try:
            hi_streams = await asyncio.wait_for(
                hi_lookup(
                    req_type=req_type,
                    base_id=base_id,
                    season_filter=season_filter,
                    ep_filter=ep_filter,
                    addon_name=addon_name,
                    preset=preset,
                ),
                timeout=12.0,
            )
            if hi_streams:
                streams.extend(hi_streams)
        except Exception as exc:
            logger.debug(f"[HttpIndex] Stream lookup skipped for {raw_id}: {exc}")

    return web.json_response({"streams": streams}, headers=_v_cors_headers({"Cache-Control": "no-cache"}))

async def _v_subtitles_handler(request):
    if not _video_check_secret(request):
        return web.json_response({"subtitles": []}, status=401, headers=_v_cors_headers())
    req_type = request.match_info.get("type", "movie")
    raw_id = unquote(request.match_info.get("id", "")).replace(".json", "")
    norm_id = _v_normalize_lookup_id(raw_id)
    season_f, ep_f, base_id = None, None, norm_id
    if ":" in norm_id:
        parts = norm_id.split(":")
        if (norm_id.startswith("anilist:") or norm_id.startswith("kitsu:") or norm_id.startswith("tmdb:")) and len(parts) >= 3 and parts[-1].isdigit():
            base_id = f"{parts[0]}:{parts[1]}"
            season_f, ep_f = (int(parts[-2]), int(parts[-1])) if (len(parts) >= 4 and parts[-2].isdigit()) else (1, int(parts[-1]))
        elif len(parts) >= 3 and parts[-1].isdigit() and parts[-2].isdigit():
            base_id = ":".join(parts[:-2])
            season_f, ep_f = int(parts[-2]), int(parts[-1])

    subs = list(VIDEO_SUBS_BY_CANONICAL.get(base_id, []))
    if req_type == "series" and ep_f is not None:
        subs = [s for s in subs if int(s.get("season") or 1) == season_f and int(s.get("episode") or 0) == ep_f]

    base = _video_base_url(request)
    counts, seen, out = {}, {}, []
    for s in subs:
        lbl = s.get("lang_label") or "Unknown"
        counts[lbl] = counts.get(lbl, 0) + 1
    for s in subs:
        lbl = s.get("lang_label") or "Unknown"
        if counts[lbl] > 1:
            seen[lbl] = seen.get(lbl, 0) + 1
            lang_disp = f"{lbl} ({seen[lbl]})"
        else:
            lang_disp = lbl
        out.append({"id": s["id"], "url": f"{base}/sub/{s['id']}/subtitle{s.get('ext') or '.srt'}", "lang": lang_disp})
    return web.json_response({"subtitles": out}, headers=_v_cors_headers({"Cache-Control": "public, max-age=120"}))


async def _v_sub_file_handler(request):
    if not _video_check_secret(request):
        return web.Response(status=401, text="Unauthorized", headers=_v_cors_headers())
    sid = str(request.match_info.get("sub_id", ""))
    sub = VIDEO_SUB_BY_ID.get(sid)
    if not sub:
        return web.Response(status=404, text="Subtitle not found", headers=_v_cors_headers())
    raw_bytes = VIDEO_SUB_BYTES_CACHE.get(sid)
    if raw_bytes is None:
        if sub.get("provider") == "gdrive":
            gd_fetch = globals().get("gdrive_fetch_file_bytes")
            if not gd_fetch:
                return web.Response(status=503, text="GDrive engine unavailable", headers=_v_cors_headers())
            try:
                raw_bytes = await gd_fetch(sub["gdrive_account_id"], sub["gdrive_file_id"])
                if raw_bytes:
                    VIDEO_SUB_BYTES_CACHE.set(sid, raw_bytes)
            except Exception:
                return web.Response(status=502, text="Failed to fetch GDrive subtitle", headers=_v_cors_headers())
        else:
            owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
            pool, _ = await _get_working_tg_pool(owner_id, int(sub["chat_id"]), int(sub["msg_id"]))
            client = pool[0] if pool else (await _v_get_history_client() or app)
            try:
                msg = await get_client_msg(client, int(sub["chat_id"]), int(sub["msg_id"]))
                bio = await client.download_media(msg, in_memory=True)
                raw_bytes = bio.getvalue() if hasattr(bio, "getvalue") else bytes(bio)
                if raw_bytes:
                    VIDEO_SUB_BYTES_CACHE.set(sid, raw_bytes)
            except Exception:
                return web.Response(status=502, text="Failed to fetch subtitle", headers=_v_cors_headers())
    ext = (sub.get("ext") or ".srt").lower()
    ctype = "text/vtt; charset=utf-8" if ext == ".vtt" else "text/plain; charset=utf-8"
    return web.Response(body=raw_bytes or b"", headers=_v_cors_headers({"Content-Type": ctype, "Cache-Control": "public, max-age=86400"}))

# ------------------------------------------------------------------------------
# High-Speed HTTP 206 Video Streamer (Parallel Worker Pool + Head/Tail RAM Cache)
# ------------------------------------------------------------------------------

async def _v_stream_video(item_id: str, request):
    iid = str(item_id)
    item = VIDEO_BY_ID.get(iid)
    if not item:
        return web.Response(status=404, text="Video not found", headers=_v_cors_headers())

    if item.get("provider") == "gdrive":
        gd_redirect = globals().get("gdrive_handle_video_redirect")
        if gd_redirect:
            return await gd_redirect(item, request)
        return web.Response(status=503, text="GDrive engine unavailable", headers=_v_cors_headers())

    chat_id, msg_id = int(item["chat_id"]), int(item["msg_id"])
    owner_id = int(VIDEO_STATE.get("owner_user_id") or 0)
    pool, primary = None, None

    async def _ensure_pool():
        nonlocal pool, primary
        if primary is None:
            pool, _ = await _get_working_tg_pool(owner_id, chat_id, msg_id)
            primary = pool[0] if pool else (await _v_get_history_client() or app)

    zip_offset = int(item.get("zip_data_offset") or 0)
    total_size = int(item.get("sizeBytes") or 0)
    if total_size <= 0 and not item.get("is_zip_entry"):
        try:
            await _ensure_pool()
            msg = await get_client_msg(primary, chat_id, msg_id)
            media = msg.video or msg.document
            total_size = int(getattr(media, "file_size", 0) or 0)
            item["sizeBytes"] = total_size
        except Exception:
            return web.Response(status=500, text="Unable to determine video size", headers=_v_cors_headers())
    if total_size <= 0:
        return web.Response(status=500, text="Empty video file", headers=_v_cors_headers())

    range_header = request.headers.get("Range", "")
    start, end, is_range = 0, total_size - 1, False
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if m:
            first, last = m.group(1), m.group(2)
            if first == "" and last != "":
                start, end, is_range = max(0, total_size - int(last)), total_size - 1, True
            elif first != "":
                start = int(first)
                end = int(last) if last != "" else total_size - 1
                is_range = True

    if is_range and (start >= total_size or start > end):
        return web.Response(status=416, headers=_v_cors_headers({"Content-Range": f"bytes */{total_size}"}))

    start = max(0, min(start, total_size - 1))
    end = max(start, min(end, total_size - 1))
    bytes_needed = end - start + 1
    etag = f'"{iid}-{total_size}"'

    if not is_range and request.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers=_v_cors_headers({"ETag": etag}))

    resp_headers = _v_cors_headers({
        "Content-Type": item.get("mimeType") or "video/x-matroska",
        "Accept-Ranges": "bytes",
        "Content-Length": str(bytes_needed),
        "ETag": etag,
        "Cache-Control": "public, max-age=86400",
    })
    if is_range:
        resp_headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"

    if request.method == "HEAD":
        return web.Response(status=206 if is_range else 200, headers=resp_headers)

    # 1. Instant RAM hits FIRST for player header probes, MP4 moov / MKV Cues tail probes, and Fast-Start
    head_buf = VIDEO_HEAD_CACHE.get(iid)
    if head_buf and start + bytes_needed <= len(head_buf):
        return web.Response(status=206 if is_range else 200, body=head_buf[start:start + bytes_needed], headers=resp_headers)

    tail_cached = VIDEO_TAIL_CACHE.get(iid)
    if tail_cached:
        t_start, t_bytes = tail_cached
        if start >= t_start and (start + bytes_needed) <= (t_start + len(t_bytes)):
            rel = start - t_start
            return web.Response(status=206 if is_range else 200, body=t_bytes[rel:rel + bytes_needed], headers=resp_headers)

    preamble = VIDEO_FAST_START_CACHE.get(iid)
    if preamble and start < len(preamble) and (start + bytes_needed) <= len(preamble):
        return web.Response(status=206 if is_range else 200, body=preamble[start:start + bytes_needed], headers=resp_headers)

    # 2. Offload Telegram video (single, .001 splits, single/split STORED .zip/.zip.001) to Cloudflare MTProto
    if request.query.get("no_worker") != "1":
        worker_url = _v_direct_worker_url(item, count_dispatch=(not is_range or start == 0))
        if worker_url:
            return web.Response(
                status=302,
                headers=_v_cors_headers({"Location": worker_url, "Cache-Control": "no-store"}),
            )

    await _ensure_pool()

    response = web.StreamResponse(status=206 if is_range else 200, headers=resp_headers)
    await response.prepare(request)

    bytes_sent = 0
    if preamble and start < len(preamble):
        if start == 0 and not VIDEO_HEAD_CACHE.has(iid):
            VIDEO_HEAD_CACHE.set(iid, preamble[:VIDEO_HEAD_SLICE_BYTES])
        slice_end = min(len(preamble), start + bytes_needed)
        part = preamble[start:slice_end]
        try:
            await response.write(part)
            bytes_sent += len(part)
        except Exception:
            return response

    rem_start = start + bytes_sent
    rem_len = bytes_needed - bytes_sent
    if rem_len <= 0:
        try:
            await response.write_eof()
        except Exception:
            pass
        return response
    parts_map = item.get("zip_parts") or [{"msg_id": msg_id, "start": 0, "end": zip_offset + total_size, "size": zip_offset + total_size}]
    gen = parallel_stream_generator(primary, chat_id, parts_map, zip_offset + rem_start, rem_len, valid_pool=pool)

    cache_acc = bytearray(preamble) if (start == 0 and preamble) else bytearray()
    should_cache_front = (start == 0 and len(cache_acc) < VIDEO_FAST_START_BYTES)
    first_chunk_at_zero = (start == 0 and bytes_sent == 0)
    is_tail_probe = (bytes_sent == 0 and start >= max(0, total_size - VIDEO_TAIL_SLICE_BYTES) and bytes_needed <= VIDEO_TAIL_SLICE_BYTES)
    tail_acc = bytearray() if is_tail_probe else None
    sid = _track_stream(request, item.get("fileName") or item.get("title") or iid, owner_id) if "_track_stream" in globals() else None

    try:
        async for chunk in gen:
            if request.transport is None or request.transport.is_closing():
                break
            if should_cache_front and len(cache_acc) < VIDEO_FAST_START_BYTES:
                need = VIDEO_FAST_START_BYTES - len(cache_acc)
                cache_acc.extend(chunk[:need])
                if len(cache_acc) >= VIDEO_FAST_START_BYTES or len(cache_acc) >= total_size:
                    raw_c = bytes(cache_acc)
                    VIDEO_FAST_START_CACHE.set(iid, raw_c)
                    VIDEO_HEAD_CACHE.set(iid, raw_c[:VIDEO_HEAD_SLICE_BYTES])
                    should_cache_front = False
            elif first_chunk_at_zero and not VIDEO_HEAD_CACHE.has(iid):
                VIDEO_HEAD_CACHE.set(iid, chunk[:VIDEO_HEAD_SLICE_BYTES])
            first_chunk_at_zero = False
            if tail_acc is not None:
                tail_acc.extend(chunk)
            await response.write(chunk)
        if tail_acc is not None and len(tail_acc) == bytes_needed:
            VIDEO_TAIL_CACHE.set(iid, (start, bytes(tail_acc)))
        await response.write_eof()
    except (ConnectionResetError, asyncio.CancelledError, BrokenPipeError, ConnectionAbortedError):
        pass
    except Exception as exc:
        if "closing transport" not in str(exc).lower():
            logger.debug(f"[VideoAddon] Stream ended for {iid}: {exc}")
    finally:
        if sid and "_untrack_stream" in globals():
            _untrack_stream(sid)
        if hasattr(gen, "aclose"):
            try:
                await asyncio.wait_for(gen.aclose(), timeout=1.0)
            except Exception:
                pass
    return response


async def _v_video_route_handler(request):
    if not _video_check_secret(request):
        return web.Response(status=401, text="Unauthorized", headers=_v_cors_headers())
    return await _v_stream_video(request.match_info.get("id", ""), request)


async def _v_m3u_handler(request):
    if not _video_check_secret(request):
        return web.Response(status=401, text="Unauthorized", headers=_v_cors_headers())
    base = _video_base_url(request)
    lines = ["#EXTM3U"]
    ordered = sorted(
        VIDEO_INDEX,
        key=lambda v: (
            str(v.get("sourceFolder") or "").lower(),
            str(v.get("media_type") or ""),
            str(v.get("title") or "").lower(),
            int(v.get("season") or 0),
            int(v.get("episode") or 0),
            int(v.get("segment_part") or 0),
        ),
    )
    for v in ordered:
        grp = f"{v.get('sourceFolder') or 'Cinema'} / {(v.get('media_type') or 'movie').title()}"
        logo = f' tvg-logo="{v["poster"]}"' if v.get("poster") else ""
        ep_tag = f" S{int(v['season']):02d}E{int(v['episode']):02d}" if (v.get("season") and v.get("episode")) else ""
        part_tag = f" - Part {int(v['segment_part'])}" if v.get("segment_part") else ""
        label = f"{v.get('title') or v.get('clean_title')}{ep_tag}{part_tag} [{v.get('resolution') or 'HD'}]"
        safe_fn = quote(v.get("_dav_filename") or v.get("fileName") or f"{v['id']}.mkv", safe="-_.~(),'!+;=@")
        lines.append(f'#EXTINF:-1{logo} group-title="{grp}",{label}')
        lines.append(f"{base}/video/{v['id']}/{safe_fn}")
    return web.Response(
        text="\n".join(lines),
        content_type="audio/x-mpegurl",
        charset="utf-8",
        headers=_v_cors_headers({"Content-Disposition": 'inline; filename="destiny_cinema.m3u"'}),
    )


# ------------------------------------------------------------------------------
# WebDAV Server (/stremio/{secret}/dav/ and /stremio/dav/)
# ------------------------------------------------------------------------------

def _v_dav_href(base_prefix, *segs, is_dir=False):
    clean = "/".join(quote(s, safe="-_.~(),'!+;=@") for s in segs if s)
    href = f"{base_prefix}/{clean}" if clean else f"{base_prefix}/"
    if is_dir and not href.endswith("/"):
        href += "/"
    return href

def _v_dav_col_xml(href, name):
    return (
        f"  <D:response><D:href>{href}</D:href><D:propstat><D:prop>"
        f"<D:resourcetype><D:collection/></D:resourcetype>"
        f"<D:displayname>{_html.escape(name)}</D:displayname>"
        f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n"
    )


def _v_dav_file_xml(href, fname, item):
    sz = int(item.get("sizeBytes") or 0)
    mime = item.get("mimeType") or "video/x-matroska"
    return (
        f"  <D:response><D:href>{href}</D:href><D:propstat><D:prop>"
        f"<D:resourcetype/><D:displayname>{_html.escape(fname)}</D:displayname>"
        f"<D:getcontentlength>{sz}</D:getcontentlength>"
        f"<D:getcontenttype>{mime}</D:getcontenttype>"
        f"<D:getetag>&quot;{item['id']}-{sz}&quot;</D:getetag>"
        f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n"
    )


def _v_build_nfo_bytes(item: dict) -> bytes:
    is_mov = (item.get("media_type") == "movie") or bool(item.get("is_anime_movie"))
    tag = "movie" if is_mov else "tvshow"
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', f"<{tag}>"]
    lines.append(f"  <title>{_html.escape(str(item.get('title') or item.get('clean_title') or 'Untitled'))}</title>")
    if item.get("year"):
        lines.append(f"  <year>{int(item['year'])}</year>")
    if item.get("description"):
        lines.append(f"  <plot>{_html.escape(str(item['description']))}</plot>")
    if item.get("rating"):
        lines.append(f"  <rating>{_html.escape(str(item['rating']))}</rating>")
    if item.get("imdb_id"):
        lines.append(f"  <uniqueid type=\"imdb\" default=\"true\">{_html.escape(str(item['imdb_id']))}</uniqueid>")
    if item.get("tmdb_id"):
        lines.append(f"  <uniqueid type=\"tmdb\">{int(item['tmdb_id'])}</uniqueid>")
    for g in (item.get("genres") or []):
        lines.append(f"  <genre>{_html.escape(str(g))}</genre>")
    lines.append(f"</{tag}>")
    return "\n".join(lines).encode("utf-8")


async def _v_webdav_handler(request):
    method = request.method.upper()
    if method == "OPTIONS":
        return web.Response(status=200, headers=_v_cors_headers({"DAV": "1, 2", "MS-Author-Via": "DAV", "Allow": "OPTIONS, GET, HEAD, PROPFIND"}))
    if _video_is_rate_limited(request):
        return web.Response(status=429, text="Too Many Requests", headers=_v_cors_headers({"Retry-After": "60"}))
    if not _video_check_webdav_auth(request):
        _video_note_auth_result(request, False)
        return web.Response(status=401, text="Unauthorized", headers=_v_cors_headers({"WWW-Authenticate": 'Basic realm="DestinyStremio WebDAV"'}))
    _video_note_auth_result(request, True)

    secret = request.match_info.get("secret", "")
    base_prefix = f"/stremio/{secret}/dav" if secret else "/stremio/dav"
    subpath = unquote(request.match_info.get("subpath", "")).strip("/")
    depth = request.headers.get("Depth", "1")

    if method == "PROPFIND":
        def _build_v_dav_xml():
            is_inf = depth.lower() == "infinity"
            parts = ['<?xml version="1.0" encoding="utf-8" ?>\n<D:multistatus xmlns:D="DAV:">\n']

            def _walk(node, cur_segs, recursive):
                if isinstance(node, list):
                    if node and node[0].get("matched"):
                        nfo_name = "movie.nfo" if ((node[0].get("media_type") == "movie") or node[0].get("is_anime_movie")) else "tvshow.nfo"
                        nfo_sz = len(_v_build_nfo_bytes(node[0]))
                        parts.append(
                            f"  <D:response><D:href>{_v_dav_href(base_prefix, *cur_segs, nfo_name)}</D:href><D:propstat><D:prop>"
                            f"<D:resourcetype/><D:displayname>{nfo_name}</D:displayname>"
                            f"<D:getcontentlength>{nfo_sz}</D:getcontentlength>"
                            f"<D:getcontenttype>text/xml; charset=utf-8</D:getcontenttype>"
                            f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n"
                        )
                    for it in sorted(node, key=lambda x: (int(x.get("segment_part") or 0), str(x.get("_dav_filename") or "").lower())):
                        fn = it.get("_dav_filename") or it.get("fileName") or f"{it['id']}.mkv"
                        parts.append(_v_dav_file_xml(_v_dav_href(base_prefix, *cur_segs, fn), fn, it))
                elif isinstance(node, dict):
                    for k in sorted(node.keys(), key=str.lower):
                        nxt_segs = cur_segs + (k,)
                        parts.append(_v_dav_col_xml(_v_dav_href(base_prefix, *nxt_segs, is_dir=True), k))
                        if recursive:
                            _walk(node[k], nxt_segs, True)

            if not subpath:
                parts.append(_v_dav_col_xml(f"{base_prefix}/", "DestinyCinema Library"))
                if depth != "0":
                    _walk(VIDEO_WEBDAV_TREE, (), is_inf)
                parts.append("</D:multistatus>")
                return 207, "".join(parts)

            norm_sub = "/".join(s.strip().lower() for s in subpath.split("/") if s)
            dir_tuple = VIDEO_WEBDAV_DIR_LOOKUP.get(norm_sub)
            if dir_tuple:
                node = VIDEO_WEBDAV_TREE
                for seg in dir_tuple:
                    node = node.get(seg, {})
                parts.append(_v_dav_col_xml(_v_dav_href(base_prefix, *dir_tuple, is_dir=True), dir_tuple[-1]))
                if depth != "0":
                    _walk(node, dir_tuple, is_inf)
                parts.append("</D:multistatus>")
                return 207, "".join(parts)

            iid = VIDEO_WEBDAV_MAP.get(norm_sub) or VIDEO_WEBDAV_MAP.get(norm_sub.split("/")[-1])
            item = VIDEO_BY_ID.get(iid) if iid else None
            if not item:
                return 404, "Not found"
            fn = item.get("_dav_filename") or item.get("fileName") or f"{item['id']}.mkv"
            parts.append(_v_dav_file_xml(_v_dav_href(base_prefix, *(item.get("_dav_parts") or ()), fn), fn, item))
            parts.append("</D:multistatus>")
            return 207, "".join(parts)

        status_code, xml_body = await asyncio.to_thread(_build_v_dav_xml)
        if status_code == 404:
            return web.Response(status=404, text=xml_body, headers=_v_cors_headers())
        return web.Response(status=207, text=xml_body, content_type="application/xml", charset="utf-8", headers=_v_cors_headers({"DAV": "1, 2"}))

    if method in ("GET", "HEAD"):
        if not subpath:
            return web.Response(status=200, text="" if method == "HEAD" else f"DestinyCinema WebDAV active ({len(VIDEO_INDEX)} videos).", headers=_v_cors_headers())
        norm_sub = "/".join(s.strip().lower() for s in subpath.split("/") if s)
        if norm_sub.endswith(("/movie.nfo", "/tvshow.nfo")):
            parent_key = norm_sub.rsplit("/", 1)[0]
            dt = VIDEO_WEBDAV_DIR_LOOKUP.get(parent_key)
            if dt:
                node = VIDEO_WEBDAV_TREE
                for seg in dt:
                    node = node.get(seg, {})
                if isinstance(node, list) and node:
                    nfo_b = _v_build_nfo_bytes(node[0])
                    return web.Response(
                        body=b"" if method == "HEAD" else nfo_b,
                        headers=_v_cors_headers({"Content-Type": "text/xml; charset=utf-8", "Content-Length": str(len(nfo_b))}),
                    )
        iid = VIDEO_WEBDAV_MAP.get(norm_sub) or VIDEO_WEBDAV_MAP.get(norm_sub.split("/")[-1])
        if not iid or iid not in VIDEO_BY_ID:
            return web.Response(status=404, text="File not found", headers=_v_cors_headers())
        return await _v_stream_video(iid, request)

    return web.Response(status=405, text="Method Not Allowed", headers=_v_cors_headers({"Allow": "OPTIONS, GET, HEAD, PROPFIND"}))


# ------------------------------------------------------------------------------
# Dashboard Authenticated Admin APIs (/api/video/*)
# ------------------------------------------------------------------------------

async def _v_read_json(request):
    cached = request.get("json_payload")
    if isinstance(cached, dict) and cached:
        return cached
    try:
        raw_body = await request.read()
        if raw_body:
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {}


async def _api_video_get_config(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    cfg = VIDEO_STATE.get("config") or await db.get_video_addon_config()
    VIDEO_STATE["config"] = cfg
    if not cfg.get("url_secret"):
        cfg["url_secret"] = secrets.token_hex(6)
        await _video_save_config_safe(cfg)
    cfg.setdefault("sources", [])
    if VIDEO_INDEX:
        for s in cfg["sources"]:
            _v_recalc_source_counts(s)
    base = _video_base_url(request)
    root = _video_root_url(request)
    has_auth = _video_has_custom_login(cfg)
    owner_id = int(cfg.get("owner_user_id") or uid)
    manifest_url = f"{base}/manifest.json"
    stremio_install_url = re.sub(r"^https?://", "stremio://", manifest_url)

    return web.json_response({
        "status": "success",
        "enabled": bool(cfg.get("enabled", False)),
        "url_secret": cfg.get("url_secret", ""),
        "public_url": cfg.get("public_url", ""),
        "auth_username": cfg.get("auth_username", ""),
        "auth_password_set": bool((cfg.get("auth_password") or "").strip()),
        "auth_enabled": has_auth,
        "addon_name": cfg.get("addon_name") or "Destiny TG",
        "tmdb_api_key_set": bool((cfg.get("tmdb_api_key") or os.environ.get("TMDB_API_KEY") or "").strip()),
        "omdb_api_key_set": bool((cfg.get("omdb_api_key") or os.environ.get("OMDB_API_KEY") or "").strip()),
        "mal_client_id_set": bool((cfg.get("mal_client_id") or "").strip()),
        "cinemeta_enabled": bool(cfg.get("cinemeta_enabled", True)),
        "anilist_enabled": bool(cfg.get("anilist_enabled", True)),
        "kitsu_enabled": bool(cfg.get("kitsu_enabled", True)),
        "jikan_enabled": bool(cfg.get("jikan_enabled", True)),
        "mdl_enabled": bool(cfg.get("mdl_enabled", True)),
        "auto_scan_new": bool(cfg.get("auto_scan_new", True)),
        "stream_formatter": cfg.get("stream_formatter") or "gdrive",
        "auto_catalogs_enabled": bool(cfg.get("auto_catalogs_enabled", True)),
        "subtitles_count": len(VIDEO_SUBTITLES),
        "nuvio_collection_url": f"{base}/nuvio-collection.json",
        "sources": cfg.get("sources", []),
        "ready": VIDEO_STATE["ready"],
        "scanning": VIDEO_STATE["scanning"],
        "active_source_key": VIDEO_STATE["active_source_key"],
        "active_source_title": VIDEO_STATE["active_source_title"],
        "current_item": VIDEO_STATE.get("current_item", ""),
        "flood_wait_sec": max(0, int(VIDEO_STATE.get("flood_wait_until", 0.0) - time.time())),
        "total_videos": len(VIDEO_INDEX),
        "gdrive_count": sum(1 for v in VIDEO_INDEX if v.get("provider") == "gdrive"),
        "movies_count": sum(1 for v in VIDEO_INDEX if v.get("media_type") == "movie"),
        "series_count": sum(1 for v in VIDEO_INDEX if v.get("media_type") == "series"),
        "anime_count": sum(1 for v in VIDEO_INDEX if v.get("media_type") == "anime"),
        "asian_dramas_count": sum(1 for v in VIDEO_INDEX if v.get("media_type") == "asian_drama"),
        "matched_count": sum(1 for v in VIDEO_INDEX if v.get("matched")),
        "unmatched_count": sum(1 for v in VIDEO_INDEX if not v.get("matched")),
        "stream_bots_count": len(USER_STREAM_BOTS.get(owner_id, [])),
        "manifest_url": manifest_url,
        "stremio_install_url": stremio_install_url,
        "webdav_url": f"{root}/dav/" if has_auth else f"{base}/dav/",
        "m3u_url": f"{base}/playlist.m3u",
    })

async def _api_video_save_settings(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    cfg = VIDEO_STATE.get("config") or await db.get_video_addon_config()
    VIDEO_STATE["config"] = cfg
    cfg.setdefault("sources", [])

    raw_secret = str(data.get("url_secret", "")).strip()
    if raw_secret and not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", raw_secret):
        return web.json_response({"status": "error", "message": "Secret must be 3-64 URL-safe characters."}, status=400)

    if data.get("clear_auth"):
        cfg.pop("auth_username", None)
        cfg.pop("auth_password", None)
    else:
        raw_user = str(data.get("auth_username", cfg.get("auth_username", ""))).strip()
        raw_pass = str(data.get("auth_password", "")).strip()
        if raw_user and not re.fullmatch(r"[A-Za-z0-9._@-]{2,64}", raw_user):
            return web.json_response(
                {"status": "error", "message": "Username must be 2-64 characters (letters, numbers, ., _, -, @)."},
                status=400,
            )
        if raw_pass and len(raw_pass) < 4:
            return web.json_response(
                {"status": "error", "message": "Media password must be at least 4 characters."},
                status=400,
            )
        if raw_user and not (raw_pass or (cfg.get("auth_password") or "").strip()):
            return web.json_response(
                {"status": "error", "message": "Enter a password to activate WebDAV Username/Password login."},
                status=400,
            )
        if raw_pass and not raw_user:
            return web.json_response(
                {"status": "error", "message": "Enter a username along with your password."},
                status=400,
            )
        if raw_user:
            cfg["auth_username"] = raw_user
        else:
            cfg.pop("auth_username", None)
            cfg.pop("auth_password", None)
        if raw_pass:
            cfg["auth_password"] = raw_pass

    cfg["enabled"] = bool(data.get("enabled", cfg.get("enabled", True)))
    cfg["addon_name"] = str(data.get("addon_name") or cfg.get("addon_name") or "Destiny TG").strip()[:32] or "Destiny TG"
    cfg["url_secret"] = raw_secret or cfg.get("url_secret") or secrets.token_hex(6)
    cfg["public_url"] = str(data.get("public_url", "")).strip().rstrip("/")
    cfg["auto_scan_new"] = bool(data.get("auto_scan_new", True))
    cfg["cinemeta_enabled"] = bool(data.get("cinemeta_enabled", True))
    cfg["anilist_enabled"] = bool(data.get("anilist_enabled", True))
    cfg["kitsu_enabled"] = bool(data.get("kitsu_enabled", True))
    cfg["jikan_enabled"] = bool(data.get("jikan_enabled", True))
    cfg["mdl_enabled"] = bool(data.get("mdl_enabled", True))
    preset = str(data.get("stream_formatter") or cfg.get("stream_formatter") or "gdrive").strip().lower()
    if preset not in ("gdrive", "lightgdrive", "minimalistic", "prism", "torrentio", "torbox"):
        preset = "gdrive"
    cfg["stream_formatter"] = preset
    cfg["auto_catalogs_enabled"] = bool(data.get("auto_catalogs_enabled", True))

    for field, clear_flag in (
        ("tmdb_api_key", "clear_tmdb_key"),
        ("omdb_api_key", "clear_omdb_key"),
        ("mal_client_id", "clear_mal_client_id"),
    ):
        if data.get(clear_flag):
            cfg.pop(field, None)
        elif field in data and str(data.get(field) or "").strip():
            cfg[field] = str(data[field]).strip()
    cfg["owner_user_id"] = int(uid)

    await _video_save_config_safe(cfg)
    VIDEO_STATE["owner_user_id"] = int(uid)
    VIDEO_STATE["ready"] = bool(cfg["enabled"])

    if cfg["enabled"]:
        need_sync = False
        if not VIDEO_INDEX:
            stored = await db.get_all_video_items()
            if stored:
                VIDEO_INDEX[:] = stored
                need_sync = True
        if not VIDEO_SUBTITLES:
            stored_subs = await db.get_all_video_subtitles()
            if stored_subs:
                VIDEO_SUBTITLES[:] = stored_subs
                need_sync = True
        if need_sync:
            _v_sync_memory_structures()
        _v_refresh_source_chat_set()
        await _v_bind_listeners()
    else:
        if VIDEO_STATE["scanning"]:
            await stop_video_scan()
        VIDEO_SOURCE_CHAT_IDS.clear()
        VIDEO_FAST_START_CACHE.clear()
        VIDEO_HEAD_CACHE.clear()
        VIDEO_TAIL_CACHE.clear()
        VIDEO_SUB_BYTES_CACHE.clear()
        VIDEO_INDEX.clear()
        VIDEO_BY_ID.clear()
        VIDEO_BY_CANONICAL.clear()
        VIDEO_SUBTITLES.clear()
        VIDEO_SUB_BY_ID.clear()
        VIDEO_SUBS_BY_CANONICAL.clear()

    return web.json_response({"status": "success", "message": "Cinema / Stremio settings saved!"})


async def _api_video_add_source(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    raw_input = str(data.get("source", "")).strip()
    category = str(data.get("category", "auto")).strip().lower()
    if category not in ("auto", "movie", "series", "anime", "asian_drama"):
        category = "auto"
    if not raw_input:
        return web.json_response({"status": "error", "message": "Enter a channel, group, topic (-100.../42), or link."}, status=400)

    VIDEO_STATE["owner_user_id"] = int(uid)
    cfg = VIDEO_STATE.get("config") or await db.get_video_addon_config()
    VIDEO_STATE["config"] = cfg
    cfg.setdefault("sources", [])

    raw_items = [x.strip() for x in re.split(r"[\n,]+", raw_input) if x.strip()]
    added, errors = [], []
    existing_keys = {s["key"] for s in cfg["sources"]}

    for item in raw_items:
        src, err = await _music_resolve_source(item)
        if err:
            errors.append(err)
            continue
        if src["key"] in existing_keys:
            errors.append(f"Already added: {src['title']}")
            continue
        src["category"] = category
        src["matched_count"] = 0
        src["unmatched_count"] = 0
        src["skipped_non_video"] = 0
        cfg["sources"].append(src)
        existing_keys.add(src["key"])
        added.append(src["title"])

    if added:
        cfg["owner_user_id"] = int(uid)
        await _video_save_config_safe(cfg)
        _v_refresh_source_chat_set()
        if cfg.get("enabled"):
            await _v_bind_listeners()

    if not added and errors:
        return web.json_response({"status": "error", "message": "; ".join(errors)}, status=400)
    msg = f"Added {len(added)} source(s) [{category.upper()}]: {', '.join(added)}"
    if errors:
        msg += f" | Skipped: {'; '.join(errors)}"
    return web.json_response({"status": "success", "message": msg, "sources": cfg["sources"]})


async def _api_video_remove_source(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    key = str(data.get("key", "")).strip()
    delete_items = bool(data.get("delete_items", True))

    if VIDEO_STATE.get("scanning") and (not key or VIDEO_STATE.get("active_source_key") == key):
        await stop_video_scan()

    cfg = VIDEO_STATE.get("config") or await db.get_video_addon_config()
    VIDEO_STATE["config"] = cfg
    cfg["sources"] = [s for s in cfg.get("sources", []) if s.get("key") != key]
    await _video_save_config_safe(cfg)
    _v_refresh_source_chat_set()

    if delete_items and key:
        for v in [x for x in VIDEO_INDEX if x.get("source_key") == key]:
            VIDEO_FAST_START_CACHE.delete(v["id"])
            VIDEO_HEAD_CACHE.delete(v["id"])
            VIDEO_TAIL_CACHE.delete(v["id"])
        VIDEO_INDEX[:] = [x for x in VIDEO_INDEX if x.get("source_key") != key]
        VIDEO_SUBTITLES[:] = [s for s in VIDEO_SUBTITLES if s.get("source_key") != key]
        _v_sync_memory_structures()
        await db.delete_video_items_by_source(key)
        await db.delete_video_subtitles_by_source(key)

    return web.json_response({"status": "success", "message": f"Source removed ({key})."})


async def _api_video_scan_control(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    action = str(data.get("action") or "resume").strip().lower()
    source_key = data.get("source_key") or None
    VIDEO_STATE["owner_user_id"] = int(uid)

    if action == "stop":
        return web.json_response(await stop_video_scan())
    if action == "remeta":
        res = await _video_re_enrich_unmatched()
        return web.json_response(res, status=200 if res.get("status") != "error" else 400)
    if action in ("resume", "full"):
        if VIDEO_STATE.get("scanning") and (action == "full" or (source_key and VIDEO_STATE.get("active_source_key") != source_key)):
            await stop_video_scan()
        res = await run_video_scan_queue(mode=action, target_source_key=source_key)
        return web.json_response(res, status=200 if res.get("status") != "error" else 400)
    return web.json_response({"status": "error", "message": f"Unknown action: {action}"}, status=400)


async def _api_video_backup_download(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.Response(status=403, text="Admin access required")
    cfg = VIDEO_STATE.get("config") or await db.get_video_addon_config()
    raw_items = VIDEO_INDEX if VIDEO_INDEX else await db.get_all_video_items()
    meta_cache_docs = await db.get_all_video_meta_cache()
    raw_subs = VIDEO_SUBTITLES if VIDEO_SUBTITLES else await db.get_all_video_subtitles()
    payload = {
        "schema_version": 3,
        "exported_at": int(time.time()),
        "config": cfg,
        "items": [_v_strip_internal(i) for i in raw_items],
        "subtitles": [_v_strip_internal(s) for s in raw_subs],
        "meta_cache": meta_cache_docs,
    }
    gz_bytes = await asyncio.to_thread(lambda: gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8")))
    stamp = _v_dt.now().strftime("%Y%m%d_%H%M")
    return web.Response(
        body=gz_bytes,
        content_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="destiny_cinema_backup_{stamp}.json.gz"'},
    )


async def _api_video_backup_restore(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    if VIDEO_STATE.get("scanning"):
        await stop_video_scan()
    data = await request.post()
    file_field = data.get("file")
    if not file_field:
        return web.json_response({"status": "error", "message": "No backup file uploaded."}, status=400)

    raw_bytes = file_field.file.read()
    try:
        if raw_bytes[:2] == b"\x1f\x8b":
            raw_bytes = await asyncio.to_thread(gzip.decompress, raw_bytes)
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return web.json_response({"status": "error", "message": f"Invalid backup: {exc}"}, status=400)

    items = parsed.get("items") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return web.json_response({"status": "error", "message": "Backup contains no video items."}, status=400)

    if isinstance(parsed.get("config"), dict):
        rcfg = parsed["config"]
        rcfg["owner_user_id"] = int(uid)
        await db.set_video_addon_config(rcfg)
        VIDEO_STATE["config"] = rcfg
        _v_refresh_source_chat_set()

    clean = [
        _v_strip_internal(i)
        for i in items
        if isinstance(i, dict)
        and i.get("id")
        and ((i.get("chat_id") and i.get("msg_id")) or (i.get("provider") == "gdrive" and i.get("gdrive_file_id")))
    ]
    if clean:
        await db.clear_video_items()
        for i in range(0, len(clean), 500):
            await db.bulk_upsert_video_items(clean[i:i + 500])
        VIDEO_INDEX[:] = clean
        _v_sync_memory_structures()
        for s in (VIDEO_STATE.get("config") or {}).get("sources", []):
            _v_recalc_source_counts(s)
        await _video_save_config_safe()

    meta_cache_docs = parsed.get("meta_cache")
    if isinstance(meta_cache_docs, list) and meta_cache_docs:
        await db.clear_video_meta_cache()
        for i in range(0, len(meta_cache_docs), 500):
            await db.bulk_upsert_video_meta_cache(meta_cache_docs[i:i + 500])
        VIDEO_META_CACHE.clear()
        for d in meta_cache_docs:
            if isinstance(d, dict) and d.get("key") and isinstance(d.get("meta"), dict):
                VIDEO_META_CACHE.set(str(d["key"]), d["meta"])
    
    restored_subs = parsed.get("subtitles")
    if isinstance(restored_subs, list) and restored_subs:
        clean_subs = [
            _v_strip_internal(s)
            for s in restored_subs
            if isinstance(s, dict)
            and s.get("id")
            and ((s.get("chat_id") and s.get("msg_id")) or (s.get("provider") == "gdrive" and s.get("gdrive_file_id")))
        ]
        if clean_subs:
            await db.clear_video_subtitles()
            for i in range(0, len(clean_subs), 500):
                await db.bulk_upsert_video_subtitles(clean_subs[i:i + 500])
            VIDEO_SUBTITLES[:] = clean_subs
            _v_sync_memory_structures()

    return web.json_response({"status": "success", "message": f"Restored {len(clean)} video item(s) & {len(VIDEO_SUBTITLES)} subtitle(s) into MongoDB!"})

@web.middleware
async def _video_enabled_middleware(request, handler):
    if request.path.startswith("/stremio/"):
        if not (VIDEO_STATE.get("config") or {}).get("enabled", False):
            return web.json_response({"error": "Cinema / Stremio server is currently disabled."}, status=503, headers=_v_cors_headers())
    return await handler(request)


def register_video_addon_routes(app_web):
    app_web.middlewares.append(_video_enabled_middleware)
    app_web.router.add_route("OPTIONS", "/stremio/{tail:.*}", _v_cors_preflight)

    # Stremio Addon Protocol
    app_web.router.add_get("/stremio/{secret}/manifest.json", _v_manifest_handler)
    app_web.router.add_get("/stremio/{secret}/logo.png", _v_logo_handler)
    app_web.router.add_get("/stremio/{secret}/catalog/{type}/{id}.json", _v_catalog_handler)
    app_web.router.add_get("/stremio/{secret}/catalog/{type}/{id}/{extra:.+}.json", _v_catalog_handler)
    app_web.router.add_get("/stremio/{secret}/meta/{type}/{id:.+}.json", _v_meta_handler)
    app_web.router.add_get("/stremio/{secret}/stream/{type}/{id:.+}.json", _v_stream_handler)
    app_web.router.add_get("/stremio/{secret}/subtitles/{type}/{id:.+}.json", _v_subtitles_handler)
    app_web.router.add_get("/stremio/{secret}/sub/{sub_id}/{fname:.*}", _v_sub_file_handler)
    app_web.router.add_get("/stremio/{secret}/nuvio-collection.json", _v_nuvio_collection_handler)

    # Direct Video Streaming & M3U
    app_web.router.add_route("*", "/stremio/{secret}/video/{id}", _v_video_route_handler)
    app_web.router.add_route("*", "/stremio/{secret}/video/{id}/{fname:.*}", _v_video_route_handler)
    app_web.router.add_get("/stremio/{secret}/playlist.m3u", _v_m3u_handler)

    # WebDAV
    app_web.router.add_route("*", "/stremio/dav", _v_webdav_handler)
    app_web.router.add_route("*", "/stremio/dav/{subpath:.*}", _v_webdav_handler)
    app_web.router.add_route("*", "/stremio/{secret}/dav", _v_webdav_handler)
    app_web.router.add_route("*", "/stremio/{secret}/dav/{subpath:.*}", _v_webdav_handler)

    # Dashboard Admin APIs
    app_web.router.add_get("/api/video/config", _api_video_get_config)
    app_web.router.add_post("/api/video/settings", _api_video_save_settings)
    app_web.router.add_post("/api/video/sources/add", _api_video_add_source)
    app_web.router.add_post("/api/video/sources/remove", _api_video_remove_source)
    app_web.router.add_post("/api/video/scan", _api_video_scan_control)
    app_web.router.add_get("/api/video/backup", _api_video_backup_download)
    app_web.router.add_post("/api/video/restore", _api_video_backup_restore)
    gd_reg = globals().get("register_gdrive_addon_routes")
    if gd_reg:
        gd_reg(app_web)
    hi_reg = globals().get("register_http_index_routes")
    if hi_reg:
        hi_reg(app_web)
