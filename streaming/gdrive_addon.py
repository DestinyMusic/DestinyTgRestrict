# ==============================================================================
# --- MULTI-ACCOUNT GOOGLE DRIVE CINEMA ENGINE (ZERO VPS BANDWIDTH) ---
# ==============================================================================
import asyncio
import hashlib
import io
import json
import pickle
import random
import re
import secrets
import time
from datetime import datetime as _gd_dt
from urllib.parse import parse_qs, quote, urlencode, urlparse

import aiohttp
from aiohttp import web

GDRIVE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GDRIVE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_DRIVES_URL = "https://www.googleapis.com/drive/v3/drives"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
GDRIVE_STREAM_URL = "https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true&acknowledgeAbuse=true"
GDRIVE_DEFAULT_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

GDRIVE_STATE = {
    "config": {
        "enabled": True,
        "show_separate_catalogs": True,
        "merge_into_streams": True,
        "proxied_playback": False,
        "auto_sync_interval_min": 60,
        "catalog_prefix": "GDrive",
    },
    "syncing": False,
    "stop_requested": False,
    "sync_task": None,
    "auto_sync_task": None,
    "active_account_id": "",
    "active_account_label": "",
    "current_item": "",
    "progress": {"scanned": 0, "indexed": 0, "subtitles": 0},
}

_GD_TOKEN_CACHE = {}       # account_id -> {"access_token": str, "expires_at": float}
_GD_TOKEN_LOCKS = {}       # account_id -> asyncio.Lock
_GD_OAUTH_FLOWS = {}       # flow_id -> {"client_id", "client_secret", "redirect_uri", "label", "filename", "created_at"}
_GD_SYNC_META_SEM = asyncio.Semaphore(4)

_GD_GENERIC_FOLDERS = {
    "my drive", "shared drives", "root", "movies", "movie", "films", "film",
    "series", "tv", "tv shows", "shows", "web series", "anime", "animes",
    "anime movies", "donghua", "dramas", "drama", "k-drama", "kdrama", "kdramas",
    "c-drama", "cdrama", "j-drama", "jdrama", "asian drama", "asian dramas",
    "thai drama", "4k", "2160p", "uhd", "1080p", "720p", "480p", "hd", "fhd",
    "remux", "bluray", "web-dl", "webrip", "hevc", "x265", "x264", "dual audio",
    "multi audio", "hindi", "telugu", "tamil", "malayalam", "kannada", "english",
    "japanese", "korean", "chinese", "bollywood", "hollywood", "tollywood",
    "kollywood", "south indian", "subs", "subtitles", "extras", "bonus",
    "specials", "ova", "onas", "completed", "ongoing", "downloads", "media",
    "videos", "video", "cinema", "collection", "collections", "packs",
}
_GD_SEASON_FOLDER_RE = re.compile(r"^(?:season|s|series|cour|part)[\s._-]*0*(\d{1,2})(?:\b|$)", re.I)
_GD_GENERIC_STEM_RE = re.compile(
    r"^(?:(?:s\d{1,2}[\s._-]*)?(?:e|ep|episode|part|cd|disc|disk)?[\s._-]*\d{1,4}|movie|video|film|sample|episode|ep)$",
    re.I,
)
_GD_FOLDER_CAT_RULES = [
    ("anime", re.compile(r"\b(anime|animes|donghua|ova|ona|crunchyroll|subsplease)\b", re.I)),
    ("asian_drama", re.compile(r"\b(k[-\s]?dramas?|c[-\s]?dramas?|j[-\s]?dramas?|thai[-\s]?dramas?|asian[-\s]?dramas?|lakorn|cdrama|kdrama|jdrama)\b", re.I)),
    ("series", re.compile(r"\b(tv[\s._-]?shows?|web[\s._-]?series|series|shows|season[\s._-]?\d{1,2})\b", re.I)),
    ("movie", re.compile(r"\b(movies?|films?|bollywood|hollywood|tollywood|kollywood)\b", re.I)),
]


# ------------------------------------------------------------------------------
# Portable token.pickle Parser & Builder (Works With or Without google-auth)
# ------------------------------------------------------------------------------

class _PortableGDriveCreds:
    """Pickle-compatible stand-in for google.oauth2.credentials.Credentials."""
    def __init__(self, state=None):
        if isinstance(state, dict):
            self.__dict__.update(state)

    def __setstate__(self, state):
        if isinstance(state, dict):
            self.__dict__.update(state)


class _SafeCredsUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        if module.startswith(("google.oauth2", "google.auth", "oauth2client")):
            return _PortableGDriveCreds
        if module in ("builtins", "datetime", "collections"):
            return super().find_class(module, name)
        return _PortableGDriveCreds


class _PortableCredsPickler(pickle.Pickler):
    def save_global(self, obj, name=None):
        if obj is _PortableGDriveCreds:
            return super().save_global(obj, name="Credentials")
        return super().save_global(obj, name=name)


def _gd_extract_from_pickle_bytes(raw_bytes: bytes) -> dict:
    """Safely extracts OAuth fields from any Google Drive token.pickle."""
    try:
        obj = _SafeCredsUnpickler(io.BytesIO(raw_bytes)).load()
    except Exception as exc:
        raise ValueError(f"Invalid pickle file: {exc}")

    src = obj if isinstance(obj, dict) else getattr(obj, "__dict__", {}) or {}

    def _pick(*keys):
        for k in keys:
            v = src.get(k)
            if v:
                return v
            v2 = getattr(obj, k, None)
            if v2:
                return v2
        return ""

    client_id = str(_pick("_client_id", "client_id")).strip()
    client_secret = str(_pick("_client_secret", "client_secret")).strip()
    refresh_token = str(_pick("_refresh_token", "refresh_token")).strip()
    token_uri = str(_pick("_token_uri", "token_uri") or GDRIVE_TOKEN_URL).strip()
    raw_scopes = _pick("_scopes", "scopes", "_default_scopes") or GDRIVE_DEFAULT_SCOPES
    scopes = list(raw_scopes) if isinstance(raw_scopes, (list, tuple, set)) else list(GDRIVE_DEFAULT_SCOPES)

    if not client_id or not client_secret or not refresh_token:
        raise ValueError(
            "token.pickle is missing client_id, client_secret, or refresh_token. "
            "Re-generate with offline access (prompt=consent)."
        )

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "token_uri": token_uri,
        "scopes": scopes,
    }


def _gd_build_pickle_bytes(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    access_token: str = "",
    token_uri: str = GDRIVE_TOKEN_URL,
    scopes=None,
) -> bytes:
    """Builds a real google-auth compatible token.pickle downloadable for any VM/bot."""
    scope_list = list(scopes or GDRIVE_DEFAULT_SCOPES)
    try:
        from google.oauth2.credentials import Credentials
        creds = Credentials(
            token=access_token or None,
            refresh_token=refresh_token,
            token_uri=token_uri or GDRIVE_TOKEN_URL,
            client_id=client_id,
            client_secret=client_secret,
            scopes=scope_list,
        )
        return pickle.dumps(creds)
    except ImportError:
        pass

    # Fallback: write exact google.oauth2.credentials.Credentials pickle stream without google-auth installed
    state = {
        "token": access_token or None,
        "expiry": None,
        "_refresh_token": refresh_token,
        "_id_token": None,
        "_token_uri": token_uri or GDRIVE_TOKEN_URL,
        "_client_id": client_id,
        "_client_secret": client_secret,
        "_scopes": scope_list,
        "_default_scopes": None,
        "_quota_project_id": None,
        "_rapt_token": None,
        "_enable_reauth_refresh": False,
        "_granted_scopes": None,
        "_universe_domain": "googleapis.com",
    }
    orig_mod = _PortableGDriveCreds.__module__
    orig_qual = _PortableGDriveCreds.__qualname__
    try:
        _PortableGDriveCreds.__module__ = "google.oauth2.credentials"
        _PortableGDriveCreds.__qualname__ = "Credentials"
        buf = io.BytesIO()
        _PortableCredsPickler(buf, protocol=4).dump(_PortableGDriveCreds(state))
        return buf.getvalue()
    finally:
        _PortableGDriveCreds.__module__ = orig_mod
        _PortableGDriveCreds.__qualname__ = orig_qual


def _gd_parse_credentials_json(raw_text: str) -> dict:
    """Parses Google Cloud credentials.json (both 'installed' and 'web' formats)."""
    try:
        parsed = json.loads(raw_text)
    except Exception as exc:
        raise ValueError(f"Invalid credentials.json: {exc}")
    node = parsed.get("installed") or parsed.get("web") or parsed
    cid = str(node.get("client_id") or "").strip()
    csec = str(node.get("client_secret") or "").strip()
    if not cid or not csec:
        raise ValueError("credentials.json must contain client_id and client_secret.")
    uris = node.get("redirect_uris") or []
    raw_uri = str(uris[0]).strip() if isinstance(uris, list) and uris else ""
    redirect_uri = raw_uri if raw_uri.startswith(("http://", "https://")) else "http://localhost:8080/"
    return {
        "client_id": cid,
        "client_secret": csec,
        "redirect_uri": redirect_uri,
        "token_uri": str(node.get("token_uri") or GDRIVE_TOKEN_URL).strip(),
    }


# ------------------------------------------------------------------------------
# Async Google OAuth & Drive v3 Client (Token Deduplication + Caching)
# ------------------------------------------------------------------------------

async def _gd_get_access_token(account: dict, force_refresh: bool = False) -> str:
    acc_id = str(account["id"])
    now = time.time()
    cached = _GD_TOKEN_CACHE.get(acc_id)
    if not force_refresh and cached and now < cached["expires_at"]:
        return cached["access_token"]

    lock = _GD_TOKEN_LOCKS.setdefault(acc_id, asyncio.Lock())
    async with lock:
        now = time.time()
        cached = _GD_TOKEN_CACHE.get(acc_id)
        if not force_refresh and cached and now < cached["expires_at"]:
            return cached["access_token"]

        sess = await _video_http()
        token_uri = account.get("token_uri") or GDRIVE_TOKEN_URL
        payload = {
            "client_id": account["client_id"],
            "client_secret": account["client_secret"],
            "refresh_token": account["refresh_token"],
            "grant_type": "refresh_token",
        }
        async with sess.post(token_uri, data=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            body_text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"OAuth refresh failed (HTTP {resp.status}): {body_text[:200]}")
            data = json.loads(body_text)
            tok = data.get("access_token")
            if not tok:
                raise RuntimeError("Google OAuth returned no access_token.")
            expires_in = int(data.get("expires_in") or 3600)
            _GD_TOKEN_CACHE[acc_id] = {
                "access_token": tok,
                "expires_at": time.time() + max(60, expires_in - 300),
            }
            return tok


async def _gd_api_get(account: dict, url: str, params: dict = None) -> dict:
    sess = await _video_http()
    last_exc = None
    for attempt in range(6):
        if GDRIVE_STATE["stop_requested"]:
            raise RuntimeError("Sync stopped by user.")
        try:
            tok = await _gd_get_access_token(account, force_refresh=(attempt > 0))
            headers = {"Authorization": f"Bearer {tok}"}
            async with sess.get(url, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=60, connect=15)) as resp:
                if resp.status == 401 and attempt == 0:
                    continue
                text = await resp.text()
                is_rate_limit = resp.status == 429 or (
                    resp.status == 403 and ("RateLimitExceeded" in text or "rateLimitExceeded" in text or "usageLimits" in text)
                )
                if (is_rate_limit or resp.status in (500, 502, 503, 504)) and attempt < 5:
                    base_wait = min(60.0, (2.5 ** attempt) + 2.0)
                    jitter = random.uniform(0.5, base_wait * 0.4)
                    wait_s = round(base_wait + jitter, 1)
                    logger.warning(f"⏳ [GDrive] Rate limit / HTTP {resp.status} — cooling down {wait_s:.1f}s (attempt {attempt + 1}/6)...")
                    await asyncio.sleep(wait_s)
                    continue
                if resp.status != 200:
                    raise RuntimeError(f"Drive API HTTP {resp.status}: {text[:220]}")
                return json.loads(text)
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError) as exc:
            last_exc = exc
            if attempt < 5 and not GDRIVE_STATE["stop_requested"]:
                base_wait = min(30.0, 2.5 * (attempt + 1))
                jitter = random.uniform(0.25, 2.0)
                await asyncio.sleep(base_wait + jitter)
                continue
            raise RuntimeError(f"Drive API network timeout: {type(exc).__name__} {exc}".strip())
    raise RuntimeError(f"Drive API retries exhausted: {last_exc}")

async def _gd_fetch_account_profile(account: dict) -> dict:
    data = await _gd_api_get(account, GDRIVE_ABOUT_URL, {"fields": "user(displayName,emailAddress)"})
    user = data.get("user") or {}
    return {
        "email": str(user.get("emailAddress") or "").strip(),
        "display_name": str(user.get("displayName") or "").strip(),
    }


async def _gd_list_shared_drives(account: dict) -> list:
    drives = []
    page_token = None
    while True:
        params = {"pageSize": "100", "fields": "nextPageToken,drives(id,name)"}
        if page_token:
            params["pageToken"] = page_token
        data = await _gd_api_get(account, GDRIVE_DRIVES_URL, params)
        drives.extend(data.get("drives") or [])
        page_token = data.get("nextPageToken")
        if not page_token or len(drives) >= 500:
            break
    return drives


async def _gd_list_top_folders(account: dict) -> dict:
    """Returns shared drives + root folders for the dashboard folder picker."""
    drives = await _gd_list_shared_drives(account)
    folders = []
    params = {
        "q": "mimeType='application/vnd.google-apps.folder' and trashed=false and 'root' in parents",
        "corpora": "user",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
        "pageSize": "200",
        "orderBy": "name",
        "fields": "files(id,name)",
    }
    data = await _gd_api_get(account, GDRIVE_FILES_URL, params)
    for f in data.get("files") or []:
        folders.append({"id": f["id"], "name": f["name"], "scope": "My Drive"})

    # Also grab top-level folders inside the first 10 shared drives
    for d in drives[:10]:
        try:
            dparams = {
                "q": f"mimeType='application/vnd.google-apps.folder' and trashed=false and '{d['id']}' in parents",
                "corpora": "drive",
                "driveId": d["id"],
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "pageSize": "100",
                "orderBy": "name",
                "fields": "files(id,name)",
            }
            ddata = await _gd_api_get(account, GDRIVE_FILES_URL, dparams)
            for f in ddata.get("files") or []:
                folders.append({"id": f["id"], "name": f["name"], "scope": d["name"]})
        except Exception:
            pass

    return {"shared_drives": drives, "folders": folders}


async def _gd_paginate_files(
    account: dict,
    query: str,
    fields: str,
    extra_params: dict = None,
    max_items: int = 15000,
    status_prefix: str = "",
):
    items = []
    page_token = None
    page_num = 0
    while True:
        if GDRIVE_STATE["stop_requested"]:
            break
        page_num += 1
        params = {
            "q": query,
            "corpora": "allDrives",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": "500",
            "fields": f"nextPageToken,files({fields})",
        }
        if extra_params:
            params.update(extra_params)
        if page_token:
            params["pageToken"] = page_token
        data = await _gd_api_get(account, GDRIVE_FILES_URL, params)
        batch = data.get("files") or []
        items.extend(batch)
        if status_prefix:
            GDRIVE_STATE["current_item"] = f"{status_prefix} ({len(items)} found, page {page_num})..."
        page_token = data.get("nextPageToken")
        if not page_token or len(items) >= max_items:
            break
        await asyncio.sleep(random.uniform(0.2, 0.6))
    return items

# ------------------------------------------------------------------------------
# Folder-Aware Smart Release Parser (Handles Anime, Dramas, Series, Movies)
# ------------------------------------------------------------------------------

def _gd_resolve_folder_path(parent_ids: list, folder_map: dict, drive_names: dict, drive_id: str = "") -> list:
    chain = []
    seen = set()
    cur = parent_ids[0] if parent_ids else None
    while cur and cur not in seen and len(chain) < 12:
        seen.add(cur)
        if cur in drive_names:
            chain.append(drive_names[cur])
            break
        info = folder_map.get(cur)
        if not info:
            break
        chain.append(info["name"])
        ps = info.get("parents") or []
        cur = ps[0] if ps else None
    if drive_id and drive_id in drive_names and (not chain or chain[-1] != drive_names[drive_id]):
        chain.append(drive_names[drive_id])
    chain.reverse()
    return chain


def _gd_infer_folder_context(path_parts: list):
    """Extracts category hint, season hint, and best show/movie folder title from Drive path."""
    cat_hint = "auto"
    season_hint = None
    candidate_titles = []

    for seg in path_parts:
        s_clean = seg.strip()
        low = s_clean.lower()
        if not s_clean:
            continue

        sm = _GD_SEASON_FOLDER_RE.match(s_clean)
        if sm:
            season_hint = int(sm.group(1))
            continue

        for cat_name, rx in _GD_FOLDER_CAT_RULES:
            if rx.search(s_clean):
                # More specific categories (anime / asian_drama) override generic series/movie
                if cat_hint == "auto" or cat_name in ("anime", "asian_drama"):
                    cat_hint = cat_name

        if low not in _GD_GENERIC_FOLDERS and not re.fullmatch(r"(?:19|20)\d{2}", s_clean):
            candidate_titles.append(s_clean)

    best_folder_title = candidate_titles[-1] if candidate_titles else ""
    return cat_hint, season_hint, best_folder_title


def _gd_is_video_file(f: dict) -> bool:
    fname = str(f.get("name") or "")
    mime = str(f.get("mimeType") or "").lower()
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    if ext in VIDEO_AUDIO_ONLY_EXTS:
        return False
    low = fname.lower()
    if any(skip in low for skip in ("sample.", ".sample", "trailer.", "-trailer", "featurette")):
        return False
    size_b = int(f.get("size") or 0)
    if size_b <= 0:
        return False
    return mime.startswith("video/") or ext in VIDEO_FILE_EXTS


def _gd_make_item_id(account_id: str, file_id: str) -> str:
    h = hashlib.md5(f"{account_id}:{file_id}".encode("utf-8")).hexdigest()[:16]
    return f"gd_{h}"


async def _gd_build_catalog_item(account: dict, f: dict, path_parts: list) -> dict:
    acc_id = str(account["id"])
    acc_label = str(account.get("label") or acc_id)
    file_id = str(f["id"])
    fname = str(f.get("name") or f"{file_id}.mkv").strip()
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "mkv"
    size_bytes = int(f.get("size") or 0)
    vmeta = f.get("videoMediaMetadata") or {}
    width = int(vmeta.get("width") or 0)
    height = int(vmeta.get("height") or 0)
    dur_ms = int(vmeta.get("durationMillis") or 0)
    duration = int(dur_ms // 1000) if dur_ms > 0 else None

    folder_cat, folder_season, folder_title = _gd_infer_folder_context(path_parts)
    folder_path_str = " / ".join(p for p in path_parts if p) or "My Drive"

    # Smart parse: if filename lacks show/movie title (e.g., "01.mkv", "E05.1080p.mkv", "movie.mkv"),
    # prepend the parent folder name so the parser + TMDB/AniList resolves accurately.
    stem = fname.rsplit(".", 1)[0] if "." in fname else fname
    parse_name = fname
    if folder_title:
        pre = _video_parse_release_info(fname, caption=folder_path_str, source_category=folder_cat, width=width, height=height)
        ct = (pre.get("clean_title") or "").strip()
        if (
            not ct
            or len(ct) <= 2
            or ct.isdigit()
            or bool(_GD_GENERIC_STEM_RE.match(ct))
            or bool(_GD_GENERIC_STEM_RE.match(stem.strip()))
        ):
            s_prefix = f"S{folder_season:02d} " if (folder_season and not re.search(r"\bS\d{1,2}\b", fname, re.I)) else ""
            parse_name = f"{folder_title} {s_prefix}{fname}"

    parsed = _video_parse_release_info(
        parse_name,
        caption=folder_path_str,
        source_category=folder_cat,
        width=width,
        height=height,
    )
    if folder_season and parsed.get("media_type") in ("series", "anime", "asian_drama") and not parsed.get("is_anime_movie"):
        if not parsed.get("season") or (parsed["season"] == 1 and not re.search(r"\bS0?1\b|Season[\s._-]*0?1\b", fname, re.I)):
            parsed["season"] = folder_season

    async with _GD_SYNC_META_SEM:
        meta = await _resolve_video_metadata(
            parsed["clean_title"],
            year=parsed["year"],
            media_type=parsed["media_type"],
            is_anime_movie=parsed["is_anime_movie"],
        )

    created_ts = int(time.time())
    raw_ct = str(f.get("createdTime") or f.get("modifiedTime") or "").strip()
    if raw_ct:
        try:
            created_ts = int(_gd_dt.fromisoformat(raw_ct.replace("Z", "+00:00")).timestamp())
        except Exception:
            pass

    source_key = f"gdrive:{acc_id}"
    item = {
        "id": _gd_make_item_id(acc_id, file_id),
        "provider": "gdrive",
        "gdrive_account_id": acc_id,
        "gdrive_file_id": file_id,
        "gdrive_folder_path": folder_path_str,
        "chat_id": 0,
        "msg_id": 0,
        "source_key": source_key,
        "sourceFolder": f"GDrive • {acc_label}",
        "media_type": parsed["media_type"],
        "is_anime_movie": True if parsed["is_anime_movie"] else None,
        "clean_title": parsed["clean_title"],
        "title": meta.get("title") or parsed["clean_title"],
        "year": meta.get("year") or parsed["year"],
        "original_language": meta.get("original_language"),
        "season": parsed["season"],
        "episode": parsed["episode"],
        "episode_end": parsed["episode_end"],
        "segment_part": parsed["segment_part"],
        "canonical_id": meta.get("canonical_id"),
        "imdb_id": meta.get("imdb_id"),
        "tmdb_id": meta.get("tmdb_id"),
        "kitsu_id": meta.get("kitsu_id"),
        "anilist_id": meta.get("anilist_id"),
        "mal_id": meta.get("mal_id"),
        "poster": meta.get("poster") or f.get("thumbnailLink"),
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
        "fileName": fname,
        "mimeType": VIDEO_EXT_TO_MIME.get(ext, f.get("mimeType") or "video/x-matroska"),
        "added_at": created_ts,
    }
    _v_refine_media_type(item, folder_cat)
    return {k: v for k, v in item.items() if v is not None}


async def _gd_build_subtitle_item(account: dict, f: dict, path_parts: list) -> dict:
    acc_id = str(account["id"])
    file_id = str(f["id"])
    fname = str(f.get("name") or f"sub_{file_id}.srt").strip()
    code, label = _v_detect_subtitle_lang(fname)
    folder_cat, folder_season, folder_title = _gd_infer_folder_context(path_parts)
    parse_name = f"{folder_title} {fname}" if (folder_title and _GD_GENERIC_STEM_RE.match(fname.rsplit(".", 1)[0])) else fname
    parsed = _video_parse_release_info(parse_name, caption=" / ".join(path_parts), source_category=folder_cat)
    if folder_season and not parsed.get("season"):
        parsed["season"] = folder_season

    async with _GD_SYNC_META_SEM:
        meta = await _resolve_video_metadata(
            parsed["clean_title"],
            year=parsed["year"],
            media_type=parsed["media_type"],
            is_anime_movie=parsed["is_anime_movie"],
        )
    if not meta.get("canonical_id"):
        return None
    h = hashlib.md5(f"{acc_id}:{file_id}".encode("utf-8")).hexdigest()[:16]
    return {
        "id": f"gdsub_{h}",
        "provider": "gdrive",
        "gdrive_account_id": acc_id,
        "gdrive_file_id": file_id,
        "chat_id": 0,
        "msg_id": 0,
        "source_key": f"gdrive:{acc_id}",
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


# ------------------------------------------------------------------------------
# Multi-Account Recursive Indexer (My Drive + Shared Drives + Starred + Folders)
# ------------------------------------------------------------------------------

async def _gd_resolve_parents_lazy(account: dict, seed_parent_ids: set, folder_map: dict, drive_names: dict, acc_label: str, max_depth: int = 4):
    """Fetches ONLY the parent folders of actual videos (up to 4 levels up) instead of scanning every folder in Drive."""
    sem = asyncio.Semaphore(4)
    frontier = {p for p in seed_parent_ids if p and p not in folder_map and p not in drive_names}

    async def _fetch_one(fid: str):
        async with sem:
            if GDRIVE_STATE["stop_requested"]:
                return
            try:
                info = await _gd_api_get(
                    account,
                    f"{GDRIVE_FILES_URL}/{fid}",
                    {"fields": "id,name,parents,driveId", "supportsAllDrives": "true"},
                )
                folder_map[fid] = {
                    "name": info.get("name") or "",
                    "parents": info.get("parents") or [],
                    "driveId": info.get("driveId") or "",
                }
            except Exception:
                folder_map[fid] = {"name": "", "parents": [], "driveId": ""}

    for depth in range(max_depth):
        if not frontier or GDRIVE_STATE["stop_requested"]:
            break
        all_level = list(frontier)
        next_frontier = set()
        for off in range(0, len(all_level), 200):
            if GDRIVE_STATE["stop_requested"]:
                break
            batch = all_level[off:off + 200]
            GDRIVE_STATE["current_item"] = (
                f"[{acc_label}] Resolving folder paths (level {depth + 1}: {min(off + len(batch), len(all_level))}/{len(all_level)})..."
            )
            await asyncio.gather(*(_fetch_one(fid) for fid in batch), return_exceptions=True)
            for fid in batch:
                for p in (folder_map.get(fid) or {}).get("parents") or []:
                    if p and p not in folder_map and p not in drive_names:
                        next_frontier.add(p)
        frontier = next_frontier

async def _gd_walk_selected_folders(account: dict, root_folder_ids: list, folder_map: dict, acc_label: str):
    """Fast recursive BFS strictly inside user-selected folders (ignores the rest of Drive)."""
    videos_by_id = {}
    subs_by_id = {}
    seen_folders = set()
    queue = [fid for fid in root_folder_ids if fid]

    # Resolve names of the root selected folders so category/title hints work
    await _gd_resolve_parents_lazy(account, set(queue), folder_map, {}, acc_label, max_depth=2)

    fields = "id,name,size,mimeType,parents,driveId,starred,thumbnailLink,createdTime,modifiedTime,videoMediaMetadata"
    while queue and not GDRIVE_STATE["stop_requested"]:
        chunk = []
        while queue and len(chunk) < 15:
            fid = queue.pop(0)
            if fid not in seen_folders:
                seen_folders.add(fid)
                chunk.append(fid)
        if not chunk:
            break

        parents_clause = " or ".join(f"'{fid}' in parents" for fid in chunk)
        q = (
            f"trashed=false and ({parents_clause}) and ("
            "mimeType='application/vnd.google-apps.folder' "
            "or mimeType contains 'video/' "
            "or name contains '.mkv' or name contains '.ts' "
            "or name contains '.srt' or name contains '.vtt' or name contains '.ass')"
        )
        rows = await _gd_paginate_files(
            account,
            q,
            fields,
            max_items=10000,
            status_prefix=f"[{acc_label}] Scanning selected folders ({len(videos_by_id)} videos)",
        )
        for f in rows:
            fid = str(f.get("id") or "")
            if not fid:
                continue
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                folder_map[fid] = {
                    "name": f.get("name") or "",
                    "parents": f.get("parents") or [],
                    "driveId": f.get("driveId") or "",
                }
                if fid not in seen_folders:
                    queue.append(fid)
            elif _gd_is_video_file(f):
                videos_by_id[fid] = f
            elif _v_is_subtitle_filename(f.get("name") or "") and int(f.get("size") or 0) <= 10_000_000:
                subs_by_id[fid] = f

    return list(videos_by_id.values()), list(subs_by_id.values())


async def _gd_sync_single_account(account: dict):
    acc_id = str(account["id"])
    acc_label = str(account.get("label") or acc_id)
    source_key = f"gdrive:{acc_id}"
    GDRIVE_STATE["active_account_id"] = acc_id
    GDRIVE_STATE["active_account_label"] = acc_label
    GDRIVE_STATE["current_item"] = f"[{acc_label}] Loading Drive metadata..."

    try:
        include_my_drive = bool(account.get("include_my_drive", True))
        include_shared = bool(account.get("include_shared_drives", True))
        include_starred = bool(account.get("include_starred", False))
        allowed_drive_ids = [d for d in (account.get("shared_drive_ids") or []) if d]
        selected_folders = [f for f in (account.get("folder_ids") or []) if f]

        shared_drives = await _gd_list_shared_drives(account) if include_shared else []
        drive_names = {d["id"]: d["name"] for d in shared_drives}
        folder_map = {}

        vid_fields = "id,name,size,mimeType,parents,driveId,starred,thumbnailLink,createdTime,modifiedTime,videoMediaMetadata"
        sub_fields = "id,name,size,parents,driveId,starred"
        video_q = "trashed=false and (mimeType contains 'video/' or name contains '.mkv' or name contains '.ts')"
        sub_q = "trashed=false and (name contains '.srt' or name contains '.vtt' or name contains '.ass')"

        # 1. Fast video + subtitle discovery (NO upfront 20,000-folder global scan!)
        if selected_folders:
            filtered_videos, filtered_subs = await _gd_walk_selected_folders(account, selected_folders, folder_map, acc_label)
            if include_starred and not GDRIVE_STATE["stop_requested"]:
                starred_v = await _gd_paginate_files(
                    account,
                    f"starred=true and {video_q}",
                    vid_fields,
                    max_items=5000,
                    status_prefix=f"[{acc_label}] Listing Starred videos",
                )
                seen_v = {v["id"] for v in filtered_videos}
                for sv in starred_v:
                    if _gd_is_video_file(sv) and sv["id"] not in seen_v:
                        filtered_videos.append(sv)
                        seen_v.add(sv["id"])
        else:
            raw_videos = []
            raw_subs = []
            if include_shared and allowed_drive_ids:
                if include_my_drive:
                    raw_videos.extend(await _gd_paginate_files(
                        account, video_q, vid_fields,
                        extra_params={"corpora": "user"},
                        status_prefix=f"[{acc_label}] Listing My Drive videos",
                    ))
                    raw_subs.extend(await _gd_paginate_files(
                        account, sub_q, sub_fields,
                        extra_params={"corpora": "user"}, max_items=5000,
                        status_prefix=f"[{acc_label}] Listing My Drive subtitles",
                    ))
                for did in allowed_drive_ids:
                    if GDRIVE_STATE["stop_requested"]:
                        break
                    dname = drive_names.get(did, did[:12])
                    ep = {"corpora": "drive", "driveId": did}
                    raw_videos.extend(await _gd_paginate_files(
                        account, video_q, vid_fields, extra_params=ep,
                        status_prefix=f"[{acc_label}] Listing '{dname}' videos",
                    ))
                    raw_subs.extend(await _gd_paginate_files(
                        account, sub_q, sub_fields, extra_params=ep, max_items=5000,
                        status_prefix=f"[{acc_label}] Listing '{dname}' subtitles",
                    ))
            else:
                corpora = "allDrives" if (include_shared or include_starred) else "user"
                ep = {"corpora": corpora}
                raw_videos = await _gd_paginate_files(
                    account, video_q, vid_fields, extra_params=ep,
                    status_prefix=f"[{acc_label}] Listing videos",
                )
                raw_subs = await _gd_paginate_files(
                    account, sub_q, sub_fields, extra_params=ep, max_items=5000,
                    status_prefix=f"[{acc_label}] Listing subtitles",
                )

            allowed_set = set(allowed_drive_ids)
            def _in_scope(f: dict) -> bool:
                if include_starred and f.get("starred"):
                    return True
                did = f.get("driveId") or ""
                if did:
                    if not include_shared:
                        return False
                    if allowed_set and did not in allowed_set:
                        return False
                    return True
                return include_my_drive

            seen_vids, filtered_videos = set(), []
            for f in raw_videos:
                fid = f.get("id")
                if fid and fid not in seen_vids and _gd_is_video_file(f) and _in_scope(f):
                    seen_vids.add(fid)
                    filtered_videos.append(f)

            seen_sids, filtered_subs = set(), []
            for f in raw_subs:
                fid = f.get("id")
                if fid and fid not in seen_sids and _v_is_subtitle_filename(f.get("name") or "") and int(f.get("size") or 0) <= 10_000_000 and _in_scope(f):
                    seen_sids.add(fid)
                    filtered_subs.append(f)

            # 2. Lazily resolve ONLY the parent folders of videos/subs we actually found
            parent_ids = {
                (f.get("parents") or [None])[0]
                for f in (filtered_videos + filtered_subs)
                if f.get("parents")
            }
            parent_ids.discard(None)
            await _gd_resolve_parents_lazy(account, parent_ids, folder_map, drive_names, acc_label, max_depth=4)

        # 3. Enrich & catalog videos concurrently in batches of 10 (live DB + UI updates)
        new_items = []
        seen_ids = set()
        total_v = len(filtered_videos)
        logger.info(f"☁️ [GDrive] '{acc_label}': discovered {total_v} video(s), {len(filtered_subs)} subtitle(s). Enriching...")

        async def _process_video(f: dict):
            iid = _gd_make_item_id(acc_id, str(f["id"]))
            existing = VIDEO_BY_ID.get(iid)
            if (
                existing
                and existing.get("matched")
                and existing.get("gdrive_folder_path")
                and int(existing.get("sizeBytes") or 0) == int(f.get("size") or 0)
            ):
                return existing, False
            path_parts = _gd_resolve_folder_path(f.get("parents") or [], folder_map, drive_names, f.get("driveId") or "")
            item = await _gd_build_catalog_item(account, f, path_parts)
            return item, True

        batch_upsert = []
        for start_i in range(0, total_v, 10):
            if GDRIVE_STATE["stop_requested"]:
                break
            slice_v = filtered_videos[start_i:start_i + 10]
            GDRIVE_STATE["current_item"] = (
                f"[{acc_label}] Cataloging {min(start_i + len(slice_v), total_v)}/{total_v} • "
                f"{str(slice_v[0].get('name') or '')[:44]}"
            )
            results = await asyncio.gather(*(_process_video(f) for f in slice_v), return_exceptions=True)
            for res in results:
                GDRIVE_STATE["progress"]["scanned"] += 1
                if isinstance(res, Exception) or not res:
                    continue
                item, is_dirty = res
                seen_ids.add(item["id"])
                new_items.append(item)
                GDRIVE_STATE["progress"]["indexed"] += 1
                if is_dirty:
                    batch_upsert.append(_v_strip_internal(item))

            if len(batch_upsert) >= 20:
                await db.bulk_upsert_video_items(batch_upsert)
                # Update in-memory index live so dashboard counts climb during sync
                by_new = {x["id"]: x for x in new_items}
                VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v["id"] not in by_new] + list(by_new.values())
                _v_sync_memory_structures()
                batch_upsert.clear()

        if batch_upsert:
            await db.bulk_upsert_video_items(batch_upsert)
            batch_upsert.clear()

        if not GDRIVE_STATE["stop_requested"]:
            stale_ids = [
                v["id"] for v in VIDEO_INDEX
                if v.get("source_key") == source_key and v["id"] not in seen_ids
            ]
            if stale_ids:
                await db.delete_video_items(stale_ids)

            VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v.get("source_key") != source_key]
            VIDEO_INDEX.extend(new_items)

        # 4. Subtitles
        new_subs = []
        sub_upsert = []
        for start_i in range(0, len(filtered_subs), 10):
            if GDRIVE_STATE["stop_requested"]:
                break
            slice_s = filtered_subs[start_i:start_i + 10]
            GDRIVE_STATE["current_item"] = f"[{acc_label}] Matching subtitles {min(start_i + len(slice_s), len(filtered_subs))}/{len(filtered_subs)}..."
            s_results = await asyncio.gather(
                *(
                    _gd_build_subtitle_item(
                        account,
                        sf,
                        _gd_resolve_folder_path(sf.get("parents") or [], folder_map, drive_names, sf.get("driveId") or ""),
                    )
                    for sf in slice_s
                ),
                return_exceptions=True,
            )
            for sub_doc in s_results:
                if isinstance(sub_doc, dict) and sub_doc:
                    new_subs.append(sub_doc)
                    sub_upsert.append(_v_strip_internal(sub_doc))
                    GDRIVE_STATE["progress"]["subtitles"] += 1

        if sub_upsert:
            await db.delete_video_subtitles_by_source(source_key)
            await db.bulk_upsert_video_subtitles(sub_upsert)
            VIDEO_SUBTITLES[:] = [s for s in VIDEO_SUBTITLES if s.get("source_key") != source_key]
            VIDEO_SUBTITLES.extend(new_subs)

        _v_sync_memory_structures()
        await db.update_gdrive_account(acc_id, {
            "item_count": len(new_items),
            "last_sync_at": int(time.time()),
            "last_error": "",
        })
        logger.info(f"☁️ [GDrive] Synced '{acc_label}': {len(new_items)} video(s), {len(new_subs)} subtitle(s).")
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        logger.error(f"[GDrive] Sync failed for '{acc_label}': {err_msg}", exc_info=True)
        await db.update_gdrive_account(acc_id, {"last_error": err_msg[:220]})

async def run_gdrive_sync(account_id: str = None) -> dict:
    if GDRIVE_STATE["syncing"]:
        return {"status": "already_syncing", "message": "Google Drive sync is already running."}
    GDRIVE_STATE["syncing"] = True
    try:
        accounts = await db.get_all_gdrive_accounts()
        targets = (
            [a for a in accounts if a["id"] == account_id]
            if account_id
            else [a for a in accounts if a.get("enabled", True)]
        )
        if not targets:
            GDRIVE_STATE["syncing"] = False
            return {"status": "error", "message": "No enabled Google Drive accounts found."}
    except Exception:
        GDRIVE_STATE["syncing"] = False
        raise
    GDRIVE_STATE["stop_requested"] = False
    GDRIVE_STATE["progress"] = {"scanned": 0, "indexed": 0, "subtitles": 0}

    async def _runner():
        my_task = asyncio.current_task()
        try:
            for acc in targets:
                if GDRIVE_STATE["stop_requested"]:
                    break
                await _gd_sync_single_account(acc)
        finally:
            if GDRIVE_STATE.get("sync_task") is my_task:
                GDRIVE_STATE["syncing"] = False
                GDRIVE_STATE["active_account_id"] = ""
                GDRIVE_STATE["active_account_label"] = ""
                GDRIVE_STATE["current_item"] = ""
                GDRIVE_STATE["sync_task"] = None

    GDRIVE_STATE["sync_task"] = asyncio.create_task(_runner())
    return {"status": "success", "message": f"Started Google Drive sync for {len(targets)} account(s)."}


async def stop_gdrive_sync() -> dict:
    GDRIVE_STATE["stop_requested"] = True
    t = GDRIVE_STATE.get("sync_task")
    if t and not t.done():
        t.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout=4.0)
        except Exception:
            pass
    GDRIVE_STATE["syncing"] = False
    GDRIVE_STATE["active_account_id"] = ""
    GDRIVE_STATE["active_account_label"] = ""
    GDRIVE_STATE["current_item"] = ""
    GDRIVE_STATE["sync_task"] = None
    return {"status": "success", "message": "Google Drive sync stopped."}


# ------------------------------------------------------------------------------
# Zero-VPS-Bandwidth Stream Builders (Direct GDrive + CF Worker /http)
# ------------------------------------------------------------------------------

async def gdrive_fetch_file_bytes(account_id: str, file_id: str) -> bytes:
    """Used only for tiny subtitle files (.srt/.vtt)."""
    acc = await db.get_gdrive_account(account_id)
    if not acc:
        raise RuntimeError("GDrive account not found.")
    tok = await _gd_get_access_token(acc)
    url = GDRIVE_STREAM_URL.format(file_id=file_id)
    sess = await _video_http()
    async with sess.get(url, headers={"Authorization": f"Bearer {tok}"}, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"GDrive subtitle HTTP {resp.status}")
        return await resp.read()


async def gdrive_build_stream_entries(
    item: dict,
    s_name: str,
    desc: str,
    base_id: str,
    res: str,
    fname: str,
    sz_bytes: int,
    is_web_ready: bool,
    fallback_url: str = "",
) -> list:
    """
    Returns zero-VPS-bandwidth Stremio/Nuvio stream objects:
      - Direct mode (proxied_playback=False): Player streams straight from Google Drive via proxyHeaders.
      - CF Worker Proxy mode (proxied_playback=True): Streams Google Drive -> CF Worker (/http, ~1-2ms CPU) -> Player.
    """
    gd_cfg = GDRIVE_STATE.get("config") or {}
    if not gd_cfg.get("enabled", True):
        return []
    acc = await db.get_gdrive_account(item.get("gdrive_account_id") or "")
    if not acc or not acc.get("enabled", True):
        return []

    try:
        access_token = await _gd_get_access_token(acc)
    except Exception as exc:
        logger.warning(f"[GDrive] Token refresh failed for stream {item.get('id')}: {exc}")
        return []

    drive_url = GDRIVE_STREAM_URL.format(file_id=item["gdrive_file_id"])
    use_proxy = acc.get("proxied_playback")
    if use_proxy is None:
        use_proxy = bool(gd_cfg.get("proxied_playback", False))

    wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
    cf_proxy_url = None
    if use_proxy and wp is not None:
        try:
            cf_proxy_url = wp.build_http_stream_url(
                target_url=drive_url,
                headers={"Authorization": f"Bearer {access_token}"},
                filename=fname,
                mime=item.get("mimeType") or "video/x-matroska",
                file_size=sz_bytes,
                feature="stremio",
                ttl=3300,
                count_dispatch=False,
            )
        except Exception:
            cf_proxy_url = None

    acc_lbl = acc.get("label") or "GDrive"
    loc_path = str(item.get("gdrive_folder_path") or "").strip()
    loc_line = f"📂 {loc_path}\n" if loc_path else ""
    out = []

    if cf_proxy_url:
        p_desc = f"⚡ Google Drive CF Edge ({acc_lbl}) • 0 Server BW\n{loc_line}{desc}"
        out.append({
            "name": f"⚡ {s_name}",
            "title": p_desc,
            "description": p_desc,
            "url": cf_proxy_url,
            "behaviorHints": {
                "bingeGroup": f"gdrive-cf-{base_id}-{res}",
                "filename": fname,
                "videoSize": sz_bytes,
                "notWebReady": not is_web_ready,
            },
        })
        return out

    # Direct Google Drive playback (0% VPS bandwidth, 0% CF bandwidth — works even with CF Worker OFF)
    d_desc = f"☁️ Google Drive Direct ({acc_lbl}) • 0 Server BW\n{loc_line}{desc}"
    out.append({
        "name": f"☁️ {s_name}",
        "title": d_desc,
        "description": d_desc,
        "url": drive_url,
        "behaviorHints": {
            "bingeGroup": f"gdrive-direct-{base_id}-{res}",
            "filename": fname,
            "videoSize": sz_bytes,
            "notWebReady": True,
            "proxyHeaders": {
                "request": {
                    "Authorization": f"Bearer {access_token}",
                }
            },
        },
    })
    return out


async def gdrive_handle_video_redirect(item: dict, request):
    """
    Handles WebDAV / M3U playback for GDrive items:
      - Fast local HEAD response when file size is known (saves API/Worker calls for Infuse/VidHub probes).
      - If CF Worker is enabled: 302 to signed CF Worker /http pass-through (0% VPS bandwidth).
      - If CF Worker is disabled: streams via VPS with Authorization: Bearer header
        (Google Drive API v3 returns 403 for ?access_token= query params on alt=media).
    """
    acc = await db.get_gdrive_account(item.get("gdrive_account_id") or "")
    if not acc or not acc.get("enabled", True):
        return web.Response(status=404, text="GDrive account disabled or missing", headers=_v_cors_headers())

    fname = item.get("fileName") or f"{item['id']}.mkv"
    mime = item.get("mimeType") or "video/x-matroska"
    sz = int(item.get("sizeBytes") or 0)

    if request.method == "HEAD" and sz > 0 and not request.headers.get("Range"):
        return web.Response(
            status=200,
            headers=_v_cors_headers({
                "Content-Type": mime,
                "Content-Length": str(sz),
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
            }),
        )

    try:
        access_token = await _gd_get_access_token(acc)
    except Exception as exc:
        return web.Response(status=502, text=f"GDrive auth error: {exc}", headers=_v_cors_headers())

    drive_url = GDRIVE_STREAM_URL.format(file_id=item["gdrive_file_id"])
    wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
    if wp is not None:
        try:
            cf_url = wp.build_http_stream_url(
                target_url=drive_url,
                headers={"Authorization": f"Bearer {access_token}"},
                filename=fname,
                mime=mime,
                file_size=sz,
                feature="stremio",
                ttl=3300,
                count_dispatch=True,
            )
            if cf_url:
                return web.Response(status=302, headers=_v_cors_headers({"Location": cf_url, "Cache-Control": "no-store"}))
        except Exception as exc:
            logger.warning(f"[GDrive] CF Worker URL build failed, falling back to VPS stream: {exc}")

    sess = await _video_http()
    req_range = request.headers.get("Range")
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)

    for attempt in range(2):
        tok = access_token if attempt == 0 else await _gd_get_access_token(acc, force_refresh=True)
        up_headers = {"Authorization": f"Bearer {tok}"}
        if req_range:
            up_headers["Range"] = req_range

        try:
            async with sess.request(request.method, drive_url, headers=up_headers, timeout=timeout) as up:
                if up.status == 401 and attempt == 0:
                    continue
                if up.status >= 400:
                    err_txt = await up.text()
                    logger.warning(f"[GDrive] WebDAV/M3U stream HTTP {up.status} for {item.get('id')}: {err_txt[:200]}")
                    return web.Response(status=up.status, text=err_txt[:500], headers=_v_cors_headers())

                out_headers = {
                    "Content-Type": up.headers.get("Content-Type") or mime,
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-store",
                }
                for hk in ("Content-Length", "Content-Range"):
                    if up.headers.get(hk):
                        out_headers[hk] = up.headers[hk]

                resp = web.StreamResponse(status=up.status, headers=_v_cors_headers(out_headers))
                await resp.prepare(request)
                if request.method != "HEAD":
                    try:
                        async for chunk in up.content.iter_chunked(256 * 1024):
                            await resp.write(chunk)
                    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, aiohttp.ClientError):
                        pass
                try:
                    await resp.write_eof()
                except Exception:
                    pass
                return resp
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            return web.Response(status=499)
        except Exception as exc:
            if attempt == 0:
                continue
            logger.warning(f"[GDrive] WebDAV/M3U proxy error for {item.get('id')}: {exc}")
            return web.Response(status=502, text=f"GDrive stream error: {exc}", headers=_v_cors_headers())

    return web.Response(status=502, text="GDrive stream failed", headers=_v_cors_headers())

# ------------------------------------------------------------------------------
# Startup & Auto-Sync Scheduler
# ------------------------------------------------------------------------------

async def _gd_auto_sync_loop():
    while True:
        try:
            cfg = GDRIVE_STATE.get("config") or {}
            interval_min = max(0, int(cfg.get("auto_sync_interval_min", 60)))
            await asyncio.sleep(max(300, interval_min * 60) if interval_min > 0 else 600)
            cfg = GDRIVE_STATE.get("config") or {}
            if cfg.get("enabled", True) and int(cfg.get("auto_sync_interval_min", 60)) > 0 and not GDRIVE_STATE["syncing"]:
                accounts = await db.get_all_gdrive_accounts()
                if any(a.get("enabled", True) for a in accounts):
                    await run_gdrive_sync()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug(f"[GDrive] Auto-sync loop warning: {exc}")


async def init_gdrive_addon_service():
    if GDRIVE_STATE.get("initialized"):
        return
    GDRIVE_STATE["initialized"] = True
    await db.ensure_gdrive_indexes()
    cfg = await db.get_gdrive_addon_config()
    GDRIVE_STATE["config"] = cfg
    if GDRIVE_STATE["auto_sync_task"] is None or GDRIVE_STATE["auto_sync_task"].done():
        GDRIVE_STATE["auto_sync_task"] = asyncio.create_task(_gd_auto_sync_loop())
    accounts = await db.get_all_gdrive_accounts()
    logger.info(f"☁️ [GDrive] Ready ({len(accounts)} account(s) configured).")


# ------------------------------------------------------------------------------
# Dashboard Admin APIs (/api/gdrive/*)
# ------------------------------------------------------------------------------

async def _api_gdrive_status(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    cfg = await db.get_gdrive_addon_config()
    GDRIVE_STATE["config"] = cfg
    accounts = await db.get_all_gdrive_accounts()
    safe_accounts = []
    for a in accounts:
        skey = f"gdrive:{a['id']}"
        live_count = sum(1 for v in VIDEO_INDEX if v.get("source_key") == skey)
        safe_accounts.append({
            "id": a["id"],
            "label": a.get("label") or a["id"],
            "original_filename": a.get("original_filename") or "token.pickle",
            "email": a.get("email") or "",
            "enabled": bool(a.get("enabled", True)),
            "include_my_drive": bool(a.get("include_my_drive", True)),
            "include_shared_drives": bool(a.get("include_shared_drives", True)),
            "include_starred": bool(a.get("include_starred", False)),
            "folder_ids": list(a.get("folder_ids") or []),
            "shared_drive_ids": list(a.get("shared_drive_ids") or []),
            "proxied_playback": a.get("proxied_playback", None),
            "item_count": live_count or int(a.get("item_count") or 0),
            "last_sync_at": int(a.get("last_sync_at") or 0),
            "last_error": str(a.get("last_error") or ""),
            "download_pickle_url": f"/api/gdrive/accounts/{a['id']}/download-pickle",
        })

    gd_items = [v for v in VIDEO_INDEX if v.get("provider") == "gdrive"]
    return web.json_response({
        "status": "success",
        "config": cfg,
        "accounts": safe_accounts,
        "syncing": GDRIVE_STATE["syncing"],
        "active_account_id": GDRIVE_STATE["active_account_id"],
        "active_account_label": GDRIVE_STATE["active_account_label"],
        "current_item": GDRIVE_STATE["current_item"],
        "progress": GDRIVE_STATE["progress"],
        "stats": {
            "total": len(gd_items),
            "movies": sum(1 for v in gd_items if v.get("media_type") == "movie"),
            "series": sum(1 for v in gd_items if v.get("media_type") == "series"),
            "anime": sum(1 for v in gd_items if v.get("media_type") == "anime"),
            "asian_dramas": sum(1 for v in gd_items if v.get("media_type") == "asian_drama"),
        },
    })


async def _api_gdrive_save_config(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    cfg = await db.get_gdrive_addon_config()
    if "enabled" in data:
        cfg["enabled"] = bool(data["enabled"])
    if "show_separate_catalogs" in data:
        cfg["show_separate_catalogs"] = bool(data["show_separate_catalogs"])
    if "merge_into_streams" in data:
        cfg["merge_into_streams"] = bool(data["merge_into_streams"])
    if "proxied_playback" in data:
        cfg["proxied_playback"] = bool(data["proxied_playback"])
    if "auto_sync_interval_min" in data:
        cfg["auto_sync_interval_min"] = max(0, min(1440, int(data["auto_sync_interval_min"] or 0)))
    if "catalog_prefix" in data:
        cfg["catalog_prefix"] = str(data["catalog_prefix"] or "GDrive").strip()[:28] or "GDrive"

    await db.set_gdrive_addon_config(cfg)
    GDRIVE_STATE["config"] = cfg
    return web.json_response({"status": "success", "message": "Google Drive settings saved.", "config": cfg})


async def _api_gdrive_upload_pickle(request):
    """Uploads any .pickle file (token.pickle, sagara.pickle, etc.) into its own isolated MongoDB entry."""
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    post = await request.post()
    file_field = post.get("file")
    if not file_field or not hasattr(file_field, "file"):
        return web.json_response({"status": "error", "message": "Please upload a .pickle file."}, status=400)

    raw_bytes = file_field.file.read()
    orig_filename = str(getattr(file_field, "filename", None) or "token.pickle").strip()
    custom_label = str(post.get("label") or "").strip()

    try:
        creds = _gd_extract_from_pickle_bytes(raw_bytes)
    except ValueError as exc:
        return web.json_response({"status": "error", "message": str(exc)}, status=400)

    temp_acc = {"id": f"probe_{secrets.token_hex(4)}", **creds}
    try:
        profile = await _gd_fetch_account_profile(temp_acc)
    except Exception as exc:
        return web.json_response({"status": "error", "message": f"Token verification failed: {exc}"}, status=400)
    finally:
        _GD_TOKEN_CACHE.pop(temp_acc["id"], None)

    label = custom_label or profile.get("email") or orig_filename.rsplit(".", 1)[0]
    saved = await db.add_gdrive_account({
        "label": label,
        "original_filename": orig_filename,
        "email": profile.get("email") or "",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"],
        "token_uri": creds["token_uri"],
        "scopes": creds["scopes"],
        "pickle_data": raw_bytes,
        "include_my_drive": str(post.get("include_my_drive", "true")).lower() != "false",
        "include_shared_drives": str(post.get("include_shared_drives", "true")).lower() != "false",
        "include_starred": str(post.get("include_starred", "false")).lower() == "true",
    })
    return web.json_response({
        "status": "success",
        "message": f"Connected Google Drive: {saved['label']} ({saved['email'] or orig_filename})",
        "account": saved,
        "download_pickle_url": f"/api/gdrive/accounts/{saved['id']}/download-pickle",
    })


async def _api_gdrive_oauth_start(request):
    """Starts OAuth from uploaded credentials.json OR pasted client_id + client_secret."""
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)

    ctype = (request.content_type or "").lower()
    client_id, client_secret, redirect_uri, token_uri, label, filename = "", "", "http://localhost:8080/", GDRIVE_TOKEN_URL, "", "token.pickle"

    if "multipart" in ctype:
        post = await request.post()
        label = str(post.get("label") or "").strip()
        filename = str(post.get("filename") or "").strip() or (f"{label}.pickle" if label else "token.pickle")
        file_field = post.get("file")
        if file_field and hasattr(file_field, "file"):
            raw_txt = file_field.file.read().decode("utf-8", errors="ignore")
            try:
                parsed = _gd_parse_credentials_json(raw_txt)
            except ValueError as exc:
                return web.json_response({"status": "error", "message": str(exc)}, status=400)
            client_id = parsed["client_id"]
            client_secret = parsed["client_secret"]
            redirect_uri = parsed["redirect_uri"]
            token_uri = parsed["token_uri"]
        else:
            client_id = str(post.get("client_id") or "").strip()
            client_secret = str(post.get("client_secret") or "").strip()
            redirect_uri = str(post.get("redirect_uri") or "http://localhost:8080/").strip()
    else:
        data = await _v_read_json(request)
        label = str(data.get("label") or "").strip()
        filename = str(data.get("filename") or "").strip() or (f"{label}.pickle" if label else "token.pickle")
        if data.get("credentials_json"):
            try:
                parsed = _gd_parse_credentials_json(str(data["credentials_json"]))
            except ValueError as exc:
                return web.json_response({"status": "error", "message": str(exc)}, status=400)
            client_id = parsed["client_id"]
            client_secret = parsed["client_secret"]
            redirect_uri = parsed["redirect_uri"]
            token_uri = parsed["token_uri"]
        else:
            client_id = str(data.get("client_id") or "").strip()
            client_secret = str(data.get("client_secret") or "").strip()
            redirect_uri = str(data.get("redirect_uri") or "http://localhost:8080/").strip()

    if not client_id or not client_secret:
        return web.json_response({"status": "error", "message": "Provide credentials.json or Client ID & Client Secret."}, status=400)

    if not filename.endswith(".pickle"):
        filename += ".pickle"

    flow_id = secrets.token_hex(8)
    _GD_OAUTH_FLOWS[flow_id] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "token_uri": token_uri,
        "label": label,
        "filename": filename,
        "created_at": time.time(),
    }
    # Prune stale OAuth flows (> 30 min)
    for k in list(_GD_OAUTH_FLOWS.keys()):
        if time.time() - _GD_OAUTH_FLOWS[k]["created_at"] > 1800:
            _GD_OAUTH_FLOWS.pop(k, None)

    auth_url = f"{GDRIVE_AUTH_URL}?" + urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(GDRIVE_DEFAULT_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    })
    return web.json_response({
        "status": "success",
        "flow_id": flow_id,
        "auth_url": auth_url,
        "redirect_uri": redirect_uri,
    })


async def _api_gdrive_oauth_complete(request):
    """Exchanges the pasted redirect URL (or code), saves account + portable token.pickle, and returns download link."""
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    flow_id = str(data.get("flow_id") or "").strip()
    raw_input = str(data.get("redirect_url") or data.get("code") or "").strip()
    flow = _GD_OAUTH_FLOWS.get(flow_id)
    if not flow:
        return web.json_response({"status": "error", "message": "OAuth session expired. Start Step 1 again."}, status=400)
    if not raw_input:
        return web.json_response({"status": "error", "message": "Paste the redirected URL or authorization code."}, status=400)

    code = raw_input
    if "://" in raw_input or "code=" in raw_input:
        qs = parse_qs(urlparse(raw_input).query)
        if qs.get("code"):
            code = qs["code"][0]

    sess = await _video_http()
    async with sess.post(
        flow["token_uri"],
        data={
            "code": code,
            "client_id": flow["client_id"],
            "client_secret": flow["client_secret"],
            "redirect_uri": flow["redirect_uri"],
            "grant_type": "authorization_code",
        },
        timeout=aiohttp.ClientTimeout(total=20),
    ) as resp:
        txt = await resp.text()
        if resp.status != 200:
            return web.json_response({"status": "error", "message": f"Google token exchange failed: {txt[:220]}"}, status=400)
        tok_data = json.loads(txt)

    refresh_token = str(tok_data.get("refresh_token") or "").strip()
    access_token = str(tok_data.get("access_token") or "").strip()
    if not refresh_token:
        return web.json_response(
            {"status": "error", "message": "No refresh_token returned. Revoke app access in Google Account settings and retry."},
            status=400,
        )

    pickle_bytes = _gd_build_pickle_bytes(
        client_id=flow["client_id"],
        client_secret=flow["client_secret"],
        refresh_token=refresh_token,
        access_token=access_token,
        token_uri=flow["token_uri"],
        scopes=GDRIVE_DEFAULT_SCOPES,
    )

    temp_acc = {
        "id": f"probe_{secrets.token_hex(4)}",
        "client_id": flow["client_id"],
        "client_secret": flow["client_secret"],
        "refresh_token": refresh_token,
        "token_uri": flow["token_uri"],
    }
    profile = {"email": ""}
    try:
        profile = await _gd_fetch_account_profile(temp_acc)
    except Exception:
        pass
    finally:
        _GD_TOKEN_CACHE.pop(temp_acc["id"], None)

    custom_label = str(data.get("label") or flow.get("label") or "").strip()
    orig_filename = str(data.get("filename") or flow.get("filename") or "token.pickle").strip()
    if not orig_filename.endswith(".pickle"):
        orig_filename += ".pickle"

    saved = await db.add_gdrive_account({
        "label": custom_label or profile.get("email") or orig_filename.rsplit(".", 1)[0],
        "original_filename": orig_filename,
        "email": profile.get("email") or "",
        "client_id": flow["client_id"],
        "client_secret": flow["client_secret"],
        "refresh_token": refresh_token,
        "token_uri": flow["token_uri"],
        "scopes": GDRIVE_DEFAULT_SCOPES,
        "pickle_data": pickle_bytes,
    })
    _GD_OAUTH_FLOWS.pop(flow_id, None)

    return web.json_response({
        "status": "success",
        "message": f"Google Drive authorized & saved as {orig_filename}!",
        "account": saved,
        "download_pickle_url": f"/api/gdrive/accounts/{saved['id']}/download-pickle",
    })


async def _api_gdrive_download_pickle(request):
    """Downloads the saved token.pickle for any account so it can be reused on another VM."""
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.Response(status=403, text="Admin access required")
    acc_id = str(request.match_info.get("account_id") or "").strip()
    fname, raw_bytes = await db.get_gdrive_account_pickle(acc_id)
    if not raw_bytes:
        acc = await db.get_gdrive_account(acc_id)
        if not acc:
            return web.Response(status=404, text="Account not found")
        raw_bytes = _gd_build_pickle_bytes(
            client_id=acc["client_id"],
            client_secret=acc["client_secret"],
            refresh_token=acc["refresh_token"],
            token_uri=acc.get("token_uri") or GDRIVE_TOKEN_URL,
            scopes=acc.get("scopes") or GDRIVE_DEFAULT_SCOPES,
        )
        fname = acc.get("original_filename") or f"{acc.get('label') or acc_id}.pickle"
        await db.update_gdrive_account(acc_id, {"pickle_data": raw_bytes})

    safe_fname = re.sub(r'[^A-Za-z0-9._ -]', '_', fname).strip() or "token.pickle"
    if not safe_fname.endswith(".pickle"):
        safe_fname += ".pickle"
    return web.Response(
        body=raw_bytes,
        content_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_fname}"'},
    )


async def _api_gdrive_update_account(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    acc_id = str(request.match_info.get("account_id") or "").strip()
    data = await _v_read_json(request)
    updates = {}
    for k in ("label", "original_filename"):
        if k in data and str(data[k]).strip():
            updates[k] = str(data[k]).strip()[:100]
    for k in ("enabled", "include_my_drive", "include_shared_drives", "include_starred"):
        if k in data:
            updates[k] = bool(data[k])
    if "proxied_playback" in data:
        v = data["proxied_playback"]
        updates["proxied_playback"] = None if (v is None or v == "" or v == "inherit") else bool(v)
    if "folder_ids" in data and isinstance(data["folder_ids"], list):
        updates["folder_ids"] = [str(x).strip() for x in data["folder_ids"] if str(x).strip()]
    if "shared_drive_ids" in data and isinstance(data["shared_drive_ids"], list):
        updates["shared_drive_ids"] = [str(x).strip() for x in data["shared_drive_ids"] if str(x).strip()]

    ok = await db.update_gdrive_account(acc_id, updates)
    if not ok:
        return web.json_response({"status": "error", "message": "Account not found."}, status=404)
    return web.json_response({"status": "success", "message": "Google Drive account updated."})


async def _api_gdrive_delete_account(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    acc_id = str(request.match_info.get("account_id") or "").strip()
    if GDRIVE_STATE["syncing"] and GDRIVE_STATE["active_account_id"] == acc_id:
        await stop_gdrive_sync()
    ok = await db.delete_gdrive_account(acc_id)
    _GD_TOKEN_CACHE.pop(acc_id, None)
    skey = f"gdrive:{acc_id}"
    VIDEO_INDEX[:] = [v for v in VIDEO_INDEX if v.get("source_key") != skey]
    VIDEO_SUBTITLES[:] = [s for s in VIDEO_SUBTITLES if s.get("source_key") != skey]
    _v_sync_memory_structures()
    if not ok:
        return web.json_response({"status": "error", "message": "Account not found."}, status=404)
    return web.json_response({"status": "success", "message": "Google Drive account & its catalog items removed."})


async def _api_gdrive_list_folders(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    acc_id = str(request.match_info.get("account_id") or "").strip()
    acc = await db.get_gdrive_account(acc_id)
    if not acc:
        return web.json_response({"status": "error", "message": "Account not found."}, status=404)
    try:
        listing = await _gd_list_top_folders(acc)
        return web.json_response({"status": "success", **listing})
    except Exception as exc:
        return web.json_response({"status": "error", "message": str(exc)}, status=502)


async def _api_gdrive_sync_control(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    action = str(data.get("action") or "sync").strip().lower()
    account_id = str(data.get("account_id") or "").strip() or None
    if action == "stop":
        return web.json_response(await stop_gdrive_sync())
    res = await run_gdrive_sync(account_id=account_id)
    return web.json_response(res, status=200 if res.get("status") != "error" else 400)


def register_gdrive_addon_routes(app_web):
    app_web.router.add_get("/api/gdrive/status", _api_gdrive_status)
    app_web.router.add_post("/api/gdrive/config", _api_gdrive_save_config)
    app_web.router.add_post("/api/gdrive/accounts/upload-pickle", _api_gdrive_upload_pickle)
    app_web.router.add_post("/api/gdrive/oauth/start", _api_gdrive_oauth_start)
    app_web.router.add_post("/api/gdrive/oauth/complete", _api_gdrive_oauth_complete)
    app_web.router.add_get("/api/gdrive/accounts/{account_id}/download-pickle", _api_gdrive_download_pickle)
    app_web.router.add_post("/api/gdrive/accounts/{account_id}/update", _api_gdrive_update_account)
    app_web.router.add_post("/api/gdrive/accounts/{account_id}/delete", _api_gdrive_delete_account)
    app_web.router.add_get("/api/gdrive/accounts/{account_id}/folders", _api_gdrive_list_folders)
    app_web.router.add_post("/api/gdrive/sync", _api_gdrive_sync_control)
