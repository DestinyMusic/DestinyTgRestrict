# ==============================================================================
# --- ON-DEMAND HTTP OPEN-DIRECTORY STREAMING ENGINE (0% VPS BANDWIDTH) ---
# ==============================================================================
import asyncio
import gc
import html as _hi_html
import re
import time
import unicodedata
import uuid
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from aiohttp import web

HTTP_INDEX_STATE = {
    "config": {
        "enabled": False,
        "proxied_playback": False,
        "index_ttl_min": 360,
        "max_streams_per_query": 15,
        "sources": [],
    },
    "initialized": False,
    "refreshing": False,
    "last_refresh_at": 0,
    "last_error": "",
}

# Compact RAM caches (discard raw HTML immediately after parsing)
# key = (source_id, path) -> {"fetched_at": float, "entries": int, "by_title": dict, "files": list}
_HI_ROOT_CACHE = {}
_HI_ROOT_LOCKS = {}
# key = full_url -> {"fetched_at": float, "rows": list}
_HI_SUBDIR_CACHE = _VideoLRU(80 if _V_LOW_RAM else 200)
# key = (req_type, base_id) -> {"fetched_at": float, "title": str, "year": int|None, "alts": list[str]}
_HI_ID_CACHE = _VideoLRU(250 if _V_LOW_RAM else 600)

_HI_SUBDIR_TTL_SEC = 1800
_HI_ID_TTL_SEC = 86400

_HI_TR_ENTRY_RE = re.compile(
    r'<tr[^>]*\bdata-entry="true"[^>]*\bdata-name="([^"]*)"[^>]*\bdata-url="([^"]*)"[^>]*>.*?'
    r'<td[^>]*\bclass="size"[^>]*\bdata-sort="(-?\d+)"',
    re.I | re.S,
)
_HI_HREF_FALLBACK_RE = re.compile(r'<a\s+[^>]*href="([^"]+)"[^>]*>([^<]+)</a>', re.I)
_HI_YEAR_TAIL_RE = re.compile(r"[\s._-]*[\(\[](19\d\d|20\d\d)[\)\]]\s*$")
_HI_SEASON_DIR_RE = re.compile(r"(?:^|[\s._-])(?:season|s|series|cour)[\s._-]*0*(\d{1,2})(?:\b|$)", re.I)


def _hi_norm_title(text: str) -> str:
    s = _hi_html.unescape(str(text or "")).strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _hi_split_name_year(raw_name: str):
    clean = _hi_html.unescape(str(raw_name or "")).strip().rstrip("/")
    yr = None
    m = _HI_YEAR_TAIL_RE.search(clean)
    if m:
        yr = int(m.group(1))
        clean = clean[: m.start()].strip()
    return _hi_norm_title(clean), yr


def _hi_is_video_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low or low.endswith("/") or "." not in low:
        return False
    if any(bad in low for bad in ("sample.", ".sample", "trailer.", "-trailer", "featurette")):
        return False
    ext = low.rsplit(".", 1)[-1]
    return ext in VIDEO_FILE_EXTS


def _hi_clean_paths(raw) -> list:
    if isinstance(raw, str):
        items = re.split(r"[\n,]+", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    out = []
    for p in items:
        s = str(p or "").strip()
        if not s:
            continue
        if not s.startswith("/"):
            s = "/" + s
        if not s.endswith("/"):
            s += "/"
        if s not in out:
            out.append(s)
    return out


def _hi_clean_urls(raw) -> list:
    if isinstance(raw, str):
        items = re.split(r"[\n,\s]+", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    out = []
    for u in items:
        s = str(u or "").strip().rstrip("/")
        if s.startswith(("http://", "https://")) and s not in out:
            out.append(s)
    return out


async def _hi_fetch_html(url: str, timeout_sec: int = 25) -> tuple:
    """Returns (html_text, final_effective_url). Auto-bypasses 403 via HTTP/2 curl or CF Worker."""
    sess = await _video_http()
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
    }

    last_status = 0
    # 1. Direct aiohttp
    async with sess.get(
        url,
        headers=headers,
        allow_redirects=True,
        timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10),
    ) as resp:
        last_status = resp.status
        if resp.status == 200:
            return await resp.text(errors="ignore"), str(resp.url)

    # 2. Fallback on 403: HTTP/2 curl (bypasses Python aiohttp TLS/HTTP1.1 blocks)
    if last_status == 403:
        try:
            proc = await asyncio.create_subprocess_exec(
                "curl", "-sSL", "--http2", "--compressed",
                "--max-time", str(timeout_sec),
                "-A", ua,
                "-H", "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "-H", "Accept-Language: en-US,en;q=0.9",
                "-w", "\n__HI_META__%{http_code}__HI_SEP__%{url_effective}",
                url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec + 5)
            raw = stdout.decode("utf-8", errors="ignore")
            if "__HI_META__" in raw:
                body, meta = raw.rsplit("\n__HI_META__", 1)
                code_str, eff_url = (meta.split("__HI_SEP__", 1) + [url])[:2]
                if code_str.strip() == "200" and body:
                    return body, (eff_url.strip() or url)
                if code_str.strip().isdigit():
                    last_status = int(code_str.strip())
        except Exception:
            pass

    # 3. Fallback on 403: Cloudflare Worker /http proxy (bypasses VPS datacenter IP blocks)
    if last_status == 403:
        wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
        if wp is not None:
            cf_u = wp.build_http_stream_url(
                target_url=url,
                filename="index.html",
                mime="text/html",
                file_size=0,
                feature="direct_stream",
                ttl=300,
                count_dispatch=False,
            )
            if cf_u:
                async with sess.get(
                    cf_u,
                    headers={"User-Agent": ua},
                    allow_redirects=True,
                    timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10),
                ) as cresp:
                    if cresp.status == 200:
                        text = await cresp.text(errors="ignore")
                        if text and ("data-entry" in text or "<a " in text):
                            return text, url
                    last_status = cresp.status

    raise RuntimeError(f"HTTP {last_status} for {url}")

def _hi_parse_directory_rows(raw_html: str, page_url: str) -> list:
    """
    Parses a.111477.xyz custom <tr data-entry="true"> tables (with exact byte sizes)
    and falls back to generic Apache/Nginx/Caddy <a href> directory listings.
    Returns list of tuples: (name, full_url, is_dir, size_bytes)
    """
    rows = []
    for m in _HI_TR_ENTRY_RE.finditer(raw_html):
        name = _hi_html.unescape(m.group(1)).strip()
        rel_url = _hi_html.unescape(m.group(2)).strip()
        size_val = int(m.group(3))
        if not name or not rel_url or name in ("..", "../"):
            continue
        is_dir = (size_val < 0) or rel_url.endswith("/")
        full_url = urljoin(page_url, rel_url)
        rows.append((name, full_url, is_dir, max(0, size_val)))

    if rows:
        return rows

    # Generic fallback for standard open directories
    for m in _HI_HREF_FALLBACK_RE.finditer(raw_html):
        href = _hi_html.unescape(m.group(1)).strip()
        label = _hi_html.unescape(m.group(2)).strip()
        if not href or href.startswith(("?", "#", "javascript:", "mailto:")) or href in ("../", "/"):
            continue
        is_dir = href.endswith("/")
        name = unquote(href.rstrip("/").rsplit("/", 1)[-1]) or label.rstrip("/")
        if not name or name in ("..", "Parent Directory"):
            continue
        rows.append((name, urljoin(page_url, href), is_dir, 0))
    return rows


async def _hi_get_root_index(source: dict, rel_path: str, force: bool = False) -> dict:
    sid = str(source["id"])
    base_url = str(source["base_url"]).rstrip("/")
    key = (sid, rel_path)
    ttl_sec = max(1800, int((HTTP_INDEX_STATE.get("config") or {}).get("index_ttl_min", 360)) * 60)

    cached = _HI_ROOT_CACHE.get(key)
    if not force and cached and (time.time() - cached["fetched_at"]) < ttl_sec:
        return cached

    lock = _HI_ROOT_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _HI_ROOT_CACHE.get(key)
        if not force and cached and (time.time() - cached["fetched_at"]) < ttl_sec:
            return cached

        candidates = _hi_clean_urls([base_url, *(source.get("mirror_urls") or [])])
        raw_html, effective_url, last_err = "", "", None
        for cand_base in candidates:
            target_url = urljoin(cand_base + "/", rel_path.lstrip("/"))
            try:
                raw_html, effective_url = await _hi_fetch_html(target_url, timeout_sec=35)
                break
            except Exception as exc:
                last_err = exc
                continue
        if not raw_html:
            raise RuntimeError(f"All mirrors failed for {rel_path}: {last_err}")

        parsed_rows = _hi_parse_directory_rows(raw_html, effective_url)
        del raw_html  # Release large HTML buffer immediately

        by_title = {}
        root_files = []
        for name, full_url, is_dir, size_b in parsed_rows:
            if is_dir:
                nt, yr = _hi_split_name_year(name)
                if nt:
                    by_title.setdefault(nt, []).append((yr or 0, name, full_url))
            elif _hi_is_video_name(name):
                p = _video_parse_release_info(name)
                nt = _hi_norm_title(p.get("clean_title") or name)
                if nt:
                    root_files.append((nt, int(p.get("year") or 0), name, full_url, size_b))

        entry = {
            "fetched_at": time.time(),
            "entries": len(parsed_rows),
            "by_title": by_title,
            "files": root_files,
        }
        _HI_ROOT_CACHE[key] = entry
        gc.collect()
        logger.info(f"🌐 [HttpIndex] Cached {source.get('name', sid)} {rel_path}: {len(parsed_rows)} entries")
        return entry


async def _hi_get_subdir_rows(dir_url: str, force: bool = False) -> list:
    cached = _HI_SUBDIR_CACHE.get(dir_url)
    if not force and cached and (time.time() - cached["fetched_at"]) < _HI_SUBDIR_TTL_SEC:
        return cached["rows"]
    raw_html, effective_url = await _hi_fetch_html(dir_url, timeout_sec=12)
    rows = _hi_parse_directory_rows(raw_html, effective_url)
    _HI_SUBDIR_CACHE.set(dir_url, {"fetched_at": time.time(), "rows": rows})
    return rows


# ------------------------------------------------------------------------------
# IMDb / TMDB / Kitsu / AniList ID -> Title & Year Resolution
# ------------------------------------------------------------------------------

async def _hi_resolve_id_meta(req_type: str, base_id: str) -> dict:
    key = f"{req_type}::{base_id}"
    cached = _HI_ID_CACHE.get(key)
    if cached and (time.time() - cached["fetched_at"]) < _HI_ID_TTL_SEC:
        return cached

    # 1. Instant 0ms hit if already in local Telegram/GDrive index
    local = VIDEO_BY_CANONICAL.get(base_id) or []
    if local:
        first = local[0]
        title = first.get("title") or first.get("clean_title") or ""
        if title:
            out = {
                "fetched_at": time.time(),
                "title": title,
                "year": int(first["year"]) if first.get("year") else None,
                "alts": [first["clean_title"]] if first.get("clean_title") and first.get("clean_title") != title else [],
            }
            _HI_ID_CACHE.set(key, out)
            return out

    sess = await _video_http()
    title, year, alts = "", None, []

    # 2. Public Cinemeta lookup for IMDb tt... IDs (zero API key required)
    if base_id.startswith("tt"):
        ctype = "movie" if req_type == "movie" else "series"
        try:
            async with sess.get(
                f"https://v3-cinemeta.strem.io/meta/{ctype}/{base_id}.json",
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status == 200:
                    m = (await resp.json()).get("meta") or {}
                    title = str(m.get("name") or "").strip()
                    ym = re.search(r"(19\d\d|20\d\d)", str(m.get("releaseInfo") or m.get("year") or ""))
                    if ym:
                        year = int(ym.group(1))
                    for a in (m.get("aliases") or []):
                        if a and str(a).strip():
                            alts.append(str(a).strip())
        except Exception:
            pass

        # Fallback to TMDB /find if Cinemeta missed & TMDB key exists
        if not title:
            res = await _tmdb_get(f"/find/{base_id}", {"external_source": "imdb_id"})
            if res:
                bucket = (res.get("movie_results") or []) if req_type == "movie" else (res.get("tv_results") or [])
                if not bucket:
                    bucket = (res.get("movie_results") or []) + (res.get("tv_results") or [])
                if bucket:
                    top = bucket[0]
                    title = str(top.get("title") or top.get("name") or "").strip()
                    orig = str(top.get("original_title") or top.get("original_name") or "").strip()
                    if orig and orig != title:
                        alts.append(orig)
                    rd = str(top.get("release_date") or top.get("first_air_date") or "")
                    if len(rd) >= 4 and rd[:4].isdigit():
                        year = int(rd[:4])

    # 3. TMDB ID
    elif base_id.startswith("tmdb:"):
        tid = base_id.split(":", 1)[1]
        ep = "movie" if req_type == "movie" else "tv"
        top = await _tmdb_get(f"/{ep}/{tid}")
        if top:
            title = str(top.get("title") or top.get("name") or "").strip()
            orig = str(top.get("original_title") or top.get("original_name") or "").strip()
            if orig and orig != title:
                alts.append(orig)
            rd = str(top.get("release_date") or top.get("first_air_date") or "")
            if len(rd) >= 4 and rd[:4].isdigit():
                year = int(rd[:4])

    # 4. Kitsu ID
    elif base_id.startswith("kitsu:"):
        kid = base_id.split(":", 1)[1]
        try:
            async with sess.get(
                f"https://kitsu.io/api/edge/anime/{kid}",
                headers={"Accept": "application/vnd.api+json"},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status == 200:
                    attr = ((await resp.json()).get("data") or {}).get("attributes") or {}
                    tmap = attr.get("titles") or {}
                    title = str(tmap.get("en") or tmap.get("en_jp") or attr.get("canonicalTitle") or "").strip()
                    for cand in (tmap.get("en_jp"), attr.get("canonicalTitle"), tmap.get("en")):
                        if cand and str(cand).strip() and str(cand).strip() != title:
                            alts.append(str(cand).strip())
                    sd = str(attr.get("startDate") or "")
                    if len(sd) >= 4 and sd[:4].isdigit():
                        year = int(sd[:4])
        except Exception:
            pass

    out = {"fetched_at": time.time(), "title": title, "year": year, "alts": alts[:4]}
    if title:
        _HI_ID_CACHE.set(key, out)
    return out


# ------------------------------------------------------------------------------
# On-Demand Directory Matcher & Stremio Card Formatter
# ------------------------------------------------------------------------------

def _hi_match_root_dirs(idx: dict, norm_titles: list, year=None, is_series: bool = False) -> list:
    by_title = idx.get("by_title") or {}
    matched = []
    seen_urls = set()

    for nt in norm_titles:
        if not nt:
            continue
        candidates = by_title.get(nt) or []
        for yr, name, url in candidates:
            if url in seen_urls:
                continue
            if not is_series and year and yr and abs(int(yr) - int(year)) > 1:
                continue
            seen_urls.add(url)
            matched.append((yr, name, url))

        # Handle titles with "The " prefix/drop difference
        alt_nt = nt[4:] if nt.startswith("the ") else f"the {nt}"
        for yr, name, url in (by_title.get(alt_nt) or []):
            if url in seen_urls:
                continue
            if not is_series and year and yr and abs(int(yr) - int(year)) > 1:
                continue
            seen_urls.add(url)
            matched.append((yr, name, url))

    # Prefer exact year match first
    if year:
        matched.sort(key=lambda x: (0 if x[0] == year else (1 if x[0] and abs(x[0] - year) <= 1 else 2), x[1]))
    return matched[:4]


def _hi_episode_matches(fname: str, season_filter: int, ep_filter: int) -> bool:
    p = _video_parse_release_info(fname, source_category="series")
    s = int(p.get("season") or 1)
    e1 = int(p.get("episode") or 0)
    e2 = int(p.get("episode_end") or e1)
    if e1 > 0 and s == season_filter and e1 <= ep_filter <= e2:
        return True
    # Anime / single-season fallback when season==1 and filename only has E05 / - 05
    if season_filter == 1 and e1 > 0 and e1 <= ep_filter <= e2 and not re.search(r"\bS0?[2-9]\d?\b", fname, re.I):
        return True
    return False


async def _hi_collect_source_files(
    source: dict,
    req_type: str,
    norm_titles: list,
    year=None,
    season_filter=None,
    ep_filter=None,
) -> list:
    """Returns list of dicts: {source_name, proxied_override, filename, url, size_bytes, folder_path}."""
    paths = source.get("movie_paths") or ["/movies/"] if req_type == "movie" else source.get("series_paths") or ["/tvs/"]
    found = []
    seen_urls = set()

    async def _scan_path(rel_path: str):
        try:
            idx = await _hi_get_root_index(source, rel_path, force=False)
        except Exception as exc:
            logger.debug(f"[HttpIndex] Failed loading {source.get('name')} {rel_path}: {exc}")
            return

        # 1. Check loose root-level video files (e.g. files placed directly in /movies/)
        for f_nt, f_yr, fname, furl, fsz in idx.get("files") or []:
            if furl in seen_urls:
                continue
            if f_nt in norm_titles and (not year or not f_yr or abs(f_yr - year) <= 1):
                if req_type == "series" and ep_filter is not None and not _hi_episode_matches(fname, season_filter or 1, ep_filter):
                    continue
                seen_urls.add(furl)
                found.append({
                    "source_name": source.get("name") or "HTTP Index",
                    "proxied_override": source.get("proxied_playback"),
                    "filename": fname,
                    "url": furl,
                    "size_bytes": fsz,
                    "folder_path": rel_path.strip("/"),
                })

        # 2. Match directories for this title
        dirs = _hi_match_root_dirs(idx, norm_titles, year=year, is_series=(req_type != "movie"))
        for _yr, dir_name, dir_url in dirs:
            try:
                rows = await _hi_get_subdir_rows(dir_url)
            except Exception:
                continue

            sub_dirs = []
            for name, furl, is_dir, fsz in rows:
                if is_dir:
                    sub_dirs.append((name, furl))
                elif _hi_is_video_name(name) and furl not in seen_urls:
                    if req_type == "series" and ep_filter is not None and not _hi_episode_matches(name, season_filter or 1, ep_filter):
                        continue
                    seen_urls.add(furl)
                    found.append({
                        "source_name": source.get("name") or "HTTP Index",
                        "proxied_override": source.get("proxied_playback"),
                        "filename": name,
                        "url": furl,
                        "size_bytes": fsz,
                        "folder_path": f"{rel_path.strip('/')}/{dir_name}",
                    })

            # 3. For series (or movie subfolders like 4K/Season 01), descend 1 level into matching subfolders
            target_subs = []
            if req_type != "movie" and season_filter is not None:
                for sname, surl in sub_dirs:
                    sm = _HI_SEASON_DIR_RE.search(sname)
                    if sm and int(sm.group(1)) == int(season_filter):
                        target_subs.append((sname, surl))
                if not target_subs and int(season_filter) == 1:
                    # Handle non-numbered single-season subfolders
                    target_subs = [x for x in sub_dirs if not _HI_SEASON_DIR_RE.search(x[0])][:2]
            else:
                target_subs = sub_dirs[:3]

            for sname, surl in target_subs[:3]:
                try:
                    sub_rows = await _hi_get_subdir_rows(surl)
                except Exception:
                    continue
                for fname, furl, is_dir, fsz in sub_rows:
                    if is_dir or not _hi_is_video_name(fname) or furl in seen_urls:
                        continue
                    if req_type != "movie" and ep_filter is not None and not _hi_episode_matches(fname, season_filter or 1, ep_filter):
                        continue
                    seen_urls.add(furl)
                    found.append({
                        "source_name": source.get("name") or "HTTP Index",
                        "proxied_override": source.get("proxied_playback"),
                        "filename": fname,
                        "url": furl,
                        "size_bytes": fsz,
                        "folder_path": f"{rel_path.strip('/')}/{dir_name}/{sname}",
                    })

    await asyncio.gather(*(_scan_path(p) for p in paths), return_exceptions=True)
    return found


def _hi_format_stream_card(entry: dict, req_type: str, base_id: str, addon_name: str, preset: str) -> dict:
    fname = entry["filename"]
    sz_bytes = int(entry.get("size_bytes") or 0)
    sz_str = _v_pretty_size(sz_bytes)
    src_name = entry.get("source_name") or "HTTP Index"
    folder_path = entry.get("folder_path") or ""

    parsed = _video_parse_release_info(fname, caption=folder_path, source_category=("movie" if req_type == "movie" else "series"))
    res = parsed.get("resolution") or "HD"
    hdr = parsed.get("hdr")
    hdr_tag = f" • {hdr}" if hdr else ""
    langs = parsed.get("languages") or []
    lang_emojis = " / ".join(dict.fromkeys(_V_LANG_EMOJI_MAP.get(l, "") for l in langs if _V_LANG_EMOJI_MAP.get(l)))
    vis_str = " | ".join(parsed.get("visual_tags") or ([] if not hdr else [hdr]))
    badges = ["📝 ESub"] if parsed.get("subbed") else []

    if preset == "prism":
        res_map = {"2160p": "🔥 4K UHD", "1440p": "✨ QHD", "1080p": "🚀 FHD", "720p": "💿 HD", "480p": "📺 SD", "SD": "📺 SD"}
        s_name = f"{res_map.get(res, res)}{hdr_tag}"
        r1 = " | ".join(x for x in [f"🎥 {parsed['rip']}" if parsed.get("rip") else "", f"📺 {vis_str}" if vis_str else "", f"🎞️ {parsed['vcodec']}" if parsed.get("vcodec") else ""] if x)
        r2 = " | ".join(x for x in [f"🎧 {parsed['audio']}" if parsed.get("audio") else "", f"🗣️ {lang_emojis or ', '.join(langs)}" if langs else ""] if x)
        r3 = " | ".join(x for x in [f"📦 {sz_str}", f"📡 {src_name}", *badges] if x)
        desc = "\n".join(x for x in [r1, r2, r3, f"📁 {fname}"] if x)
    elif preset == "torrentio":
        s_name = f"{addon_name} {res}\n{vis_str}" if vis_str else f"{addon_name} {res}"
        meta_line = " ".join(x for x in [f"💾 {sz_str}", f"⚙️ {src_name}", *badges] if x)
        desc = "\n".join(x for x in [fname, meta_line, lang_emojis or (", ".join(langs) if langs else "")] if x)
    elif preset == "minimalistic":
        res_map = {"2160p": "✨ 4K", "1440p": "📀 2K", "1080p": "🧿 1080p", "720p": "💿 720p"}
        s_name = f"{res_map.get(res, res)} ⚡\n{(parsed.get('rip') or '').upper()}".strip()
        r1 = " • ".join(x for x in [f"🔆 {vis_str}" if vis_str else "", f"🔊 {parsed['audio']}" if parsed.get("audio") else ""] if x)
        r2 = " • ".join(x for x in [f"📦 {sz_str}", *badges] if x)
        r3 = f"🌎 {' • '.join(langs)}" if langs else ""
        desc = "\n".join(x for x in [r1, r2, r3] if x)
    elif preset == "torbox":
        s_name = f"{addon_name} ({res})"
        desc = "\n".join(x for x in [
            f"Quality: {' • '.join(x for x in [parsed.get('rip'), parsed.get('vcodec'), vis_str] if x) or res}",
            f"Name: {fname}",
            f"Size: {sz_str} | Source: {src_name}",
            f"Languages: {', '.join(langs)}" if langs else "",
        ] if x)
    elif preset == "lightgdrive":
        s_name = f"[{addon_name}⚡] {res}{hdr_tag}"
        r1 = " • ".join(x for x in [f"🎥 {parsed['rip']}" if parsed.get("rip") else "", f"🎞️ {parsed['vcodec']}" if parsed.get("vcodec") else ""] if x)
        r2 = " • ".join(x for x in [f"📺 {vis_str}" if vis_str else "", f"🎧 {parsed['audio']}" if parsed.get("audio") else ""] if x)
        r3 = " • ".join(x for x in [f"📦 {sz_str}", f"🔍 {src_name}", *badges] if x)
        r4 = f"🌐 {lang_emojis or ', '.join(langs)}" if langs else ""
        desc = "\n".join(x for x in [r1, r2, r3, r4] if x)
    else:
        s_name = f"[{addon_name}] {res}{hdr_tag}"
        line1 = [x for x in [
            f"🎬 {parsed['rip']}" if parsed.get("rip") else "",
            f"🎞️ {parsed['vcodec']}" if parsed.get("vcodec") else "",
            f"💾 {sz_str}",
            f"📡 {parsed['network']}" if parsed.get("network") else "",
            *badges,
        ] if x]
        line2 = [x for x in [
            f"📺 {vis_str}" if vis_str else "",
            f"🎧 {parsed['audio']}" if parsed.get("audio") else "",
            f"🌐 {', '.join(langs)}" if langs else "",
            f"📢 {src_name}",
        ] if x]
        rows = [" | ".join(line1)]
        if line2:
            rows.append(" | ".join(line2))
        rows.append(f"📁 {fname}")
        desc = "\n".join(rows)

    cfg = HTTP_INDEX_STATE.get("config") or {}
    use_proxy = entry.get("proxied_override")
    if use_proxy is None:
        use_proxy = bool(cfg.get("proxied_playback", False))

    final_url = entry["url"]
    is_cf = False
    if use_proxy:
        wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
        if wp is not None:
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "mkv"
            cf_u = wp.build_http_stream_url(
                target_url=final_url,
                filename=fname,
                mime=VIDEO_EXT_TO_MIME.get(ext, "video/x-matroska"),
                file_size=sz_bytes,
                feature="direct_stream",
                ttl=43200,
                count_dispatch=False,
            )
            if cf_u:
                final_url = cf_u
                is_cf = True

    loc_line = f"📂 /{folder_path}\n" if folder_path else ""
    hdr_prefix = f"⚡ {src_name} CF Edge • 0 Server BW\n" if is_cf else f"🌐 {src_name} Direct • 0 Server BW\n"
    card_name = f"⚡ {s_name}" if is_cf else f"🌐 {s_name}"
    card_desc = f"{hdr_prefix}{loc_line}{desc}"

    is_web_ready = fname.lower().endswith((".mp4", ".webm")) and not any(
        t in str(parsed.get("audio") or "").lower() for t in ("ac3", "dd+", "dts", "truehd", "atmos")
    )
    rank = _video_quality_rank(parsed)

    parsed_origin = urlparse(entry["url"])
    origin_referer = f"{parsed_origin.scheme}://{parsed_origin.netloc}/"
    behavior_hints = {
        "bingeGroup": f"httpidx-{base_id}-{res}",
        "filename": fname,
        "videoSize": sz_bytes,
        "notWebReady": True if not is_cf else (not is_web_ready),
    }
    if not is_cf:
        behavior_hints["proxyHeaders"] = {
            "request": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Referer": origin_referer,
            }
        }

    return {
        "_rank": rank,
        "_size": sz_bytes,
        "name": card_name,
        "title": card_desc,
        "description": card_desc,
        "url": final_url,
        "behaviorHints": behavior_hints,
    }

async def http_index_lookup_streams(
    req_type: str,
    base_id: str,
    season_filter=None,
    ep_filter=None,
    addon_name: str = "Destiny TG",
    preset: str = "gdrive",
) -> list:
    cfg = HTTP_INDEX_STATE.get("config") or {}
    if not cfg.get("enabled", False):
        return []
    sources = [s for s in (cfg.get("sources") or []) if s.get("enabled", True) and s.get("base_url")]
    if not sources:
        return []

    meta = await _hi_resolve_id_meta(req_type, base_id)
    title = (meta.get("title") or "").strip()
    if not title:
        return []

    year = meta.get("year")
    norm_titles = list(dict.fromkeys(
        _hi_norm_title(t) for t in [title, *(meta.get("alts") or [])] if _hi_norm_title(t)
    ))
    if not norm_titles:
        return []

    raw_lists = await asyncio.gather(
        *(_hi_collect_source_files(s, req_type, norm_titles, year=year, season_filter=season_filter, ep_filter=ep_filter) for s in sources),
        return_exceptions=True,
    )

    entries = []
    seen_urls = set()
    for res in raw_lists:
        if isinstance(res, list):
            for item in res:
                if item["url"] not in seen_urls:
                    seen_urls.add(item["url"])
                    entries.append(item)

    if not entries:
        return []

    cards = [_hi_format_stream_card(e, req_type, base_id, addon_name, preset) for e in entries]
    cards.sort(key=lambda c: (-c["_rank"], -c["_size"]))
    max_n = int(cfg.get("max_streams_per_query") or 15)
    return [{k: v for k, v in c.items() if not k.startswith("_")} for c in cards[:max_n]]


async def refresh_http_indexes(source_id: str = None) -> dict:
    if HTTP_INDEX_STATE["refreshing"]:
        return {"status": "already_refreshing", "message": "HTTP Index refresh already running."}
    cfg = HTTP_INDEX_STATE.get("config") or await db.get_http_index_config()
    targets = [
        s for s in (cfg.get("sources") or [])
        if (s["id"] == source_id if source_id else s.get("enabled", True)) and s.get("base_url")
    ]
    if not targets:
        return {"status": "error", "message": "No enabled HTTP index sources found."}

    HTTP_INDEX_STATE["refreshing"] = True
    HTTP_INDEX_STATE["last_error"] = ""
    total_entries = 0
    errors = []
    try:
        for src in targets:
            all_paths = list(dict.fromkeys((src.get("movie_paths") or []) + (src.get("series_paths") or [])))
            for p in all_paths:
                try:
                    res = await _hi_get_root_index(src, p, force=True)
                    total_entries += int(res.get("entries") or 0)
                except Exception as exc:
                    errors.append(f"{src.get('name')} {p}: {exc}")
        HTTP_INDEX_STATE["last_refresh_at"] = int(time.time())
        HTTP_INDEX_STATE["last_error"] = "; ".join(errors[:3])
        if errors and total_entries == 0:
            return {"status": "error", "message": "; ".join(errors[:2])}
        msg = f"Cached {total_entries:,} directory entries in RAM."
        if errors:
            msg += f" ({len(errors)} path warning(s))"
        return {"status": "success", "message": msg, "total_entries": total_entries}
    finally:
        HTTP_INDEX_STATE["refreshing"] = False


async def init_http_index_service():
    if HTTP_INDEX_STATE.get("initialized"):
        return
    HTTP_INDEX_STATE["initialized"] = True
    cfg = await db.get_http_index_config()
    HTTP_INDEX_STATE["config"] = cfg
    logger.info(f"🌐 [HttpIndex] Ready (enabled={cfg.get('enabled')}, {len(cfg.get('sources') or [])} source(s)).")


# ------------------------------------------------------------------------------
# Dashboard Admin APIs (/api/http-index/*)
# ------------------------------------------------------------------------------

async def _api_http_index_status(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    cfg = await db.get_http_index_config()
    HTTP_INDEX_STATE["config"] = cfg

    sources_view = []
    total_cached = 0
    for s in cfg.get("sources") or []:
        sid = s["id"]
        paths = list(dict.fromkeys((s.get("movie_paths") or []) + (s.get("series_paths") or [])))
        src_entries = 0
        last_ts = 0
        for p in paths:
            c = _HI_ROOT_CACHE.get((sid, p))
            if c:
                src_entries += int(c.get("entries") or 0)
                last_ts = max(last_ts, int(c.get("fetched_at") or 0))
        total_cached += src_entries
        sources_view.append({**s, "cached_entries": src_entries, "cached_at": last_ts})

    return web.json_response({
        "status": "success",
        "config": {
            "enabled": bool(cfg.get("enabled", False)),
            "proxied_playback": bool(cfg.get("proxied_playback", False)),
            "index_ttl_min": int(cfg.get("index_ttl_min", 360)),
            "max_streams_per_query": int(cfg.get("max_streams_per_query", 15)),
        },
        "sources": sources_view,
        "refreshing": HTTP_INDEX_STATE["refreshing"],
        "total_cached_entries": total_cached,
        "last_refresh_at": HTTP_INDEX_STATE["last_refresh_at"],
        "last_error": HTTP_INDEX_STATE["last_error"],
    })


async def _api_http_index_save_config(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    cfg = await db.get_http_index_config()
    if "enabled" in data:
        cfg["enabled"] = bool(data["enabled"])
    if "proxied_playback" in data:
        cfg["proxied_playback"] = bool(data["proxied_playback"])
    if "index_ttl_min" in data:
        cfg["index_ttl_min"] = max(30, min(1440, int(data["index_ttl_min"] or 360)))
    if "max_streams_per_query" in data:
        cfg["max_streams_per_query"] = max(1, min(40, int(data["max_streams_per_query"] or 15)))
    await db.set_http_index_config(cfg)
    HTTP_INDEX_STATE["config"] = cfg
    return web.json_response({"status": "success", "message": "HTTP Index settings saved."})


async def _api_http_index_add_source(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    raw_url = str(data.get("base_url") or "").strip().rstrip("/")
    if not raw_url.startswith(("http://", "https://")):
        return web.json_response({"status": "error", "message": "Base URL must start with http:// or https://"}, status=400)
    parsed = urlparse(raw_url)
    if not parsed.netloc:
        return web.json_response({"status": "error", "message": "Invalid Base URL."}, status=400)

    cfg = await db.get_http_index_config()
    src = {
        "id": f"idx_{uuid.uuid4().hex[:8]}",
        "name": str(data.get("name") or parsed.netloc).strip()[:48],
        "base_url": raw_url,
        "mirror_urls": _hi_clean_urls(data.get("mirror_urls") or []),
        "enabled": True,
        "movie_paths": _hi_clean_paths(data.get("movie_paths") or ["/movies/"]),
        "series_paths": _hi_clean_paths(data.get("series_paths") or ["/tvs/"]),
        "proxied_playback": None,
    }
    cfg.setdefault("sources", []).append(src)
    await db.set_http_index_config(cfg)
    HTTP_INDEX_STATE["config"] = cfg
    return web.json_response({"status": "success", "message": f"Added HTTP Index '{src['name']}'.", "source": src})


async def _api_http_index_update_source(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    sid = str(request.match_info.get("source_id") or "").strip()
    data = await _v_read_json(request)
    cfg = await db.get_http_index_config()
    target = next((s for s in cfg.get("sources") or [] if s["id"] == sid), None)
    if not target:
        return web.json_response({"status": "error", "message": "Source not found."}, status=404)

    if "name" in data and str(data["name"]).strip():
        target["name"] = str(data["name"]).strip()[:48]
    if "base_url" in data and str(data["base_url"]).strip().startswith(("http://", "https://")):
        target["base_url"] = str(data["base_url"]).strip().rstrip("/")
    if "mirror_urls" in data:
        target["mirror_urls"] = _hi_clean_urls(data.get("mirror_urls"))
    if "enabled" in data:
        target["enabled"] = bool(data["enabled"])
    if "movie_paths" in data:
        target["movie_paths"] = _hi_clean_paths(data["movie_paths"])
    if "series_paths" in data:
        target["series_paths"] = _hi_clean_paths(data["series_paths"])
    if "proxied_playback" in data:
        v = data["proxied_playback"]
        target["proxied_playback"] = None if (v is None or v == "" or v == "inherit") else bool(v)

    for k in [k for k in list(_HI_ROOT_CACHE.keys()) if k[0] == sid]:
        _HI_ROOT_CACHE.pop(k, None)
    await db.set_http_index_config(cfg)
    HTTP_INDEX_STATE["config"] = cfg
    return web.json_response({"status": "success", "message": "HTTP Index source updated."})

async def _api_http_index_delete_source(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    sid = str(request.match_info.get("source_id") or "").strip()
    cfg = await db.get_http_index_config()
    before = len(cfg.get("sources") or [])
    cfg["sources"] = [s for s in (cfg.get("sources") or []) if s["id"] != sid]
    if len(cfg["sources"]) == before:
        return web.json_response({"status": "error", "message": "Source not found."}, status=404)
    for k in [k for k in list(_HI_ROOT_CACHE.keys()) if k[0] == sid]:
        _HI_ROOT_CACHE.pop(k, None)
    await db.set_http_index_config(cfg)
    HTTP_INDEX_STATE["config"] = cfg
    return web.json_response({"status": "success", "message": "HTTP Index source removed."})


async def _api_http_index_refresh(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    sid = str(data.get("source_id") or "").strip() or None
    res = await refresh_http_indexes(source_id=sid)
    return web.json_response(res, status=200 if res.get("status") != "error" else 400)


async def _api_http_index_test(request):
    uid = request["authenticated_user_id"]
    if not await db.is_user_admin(uid):
        return web.json_response({"status": "error", "message": "Admin access required."}, status=403)
    data = await _v_read_json(request)
    raw_q = str(data.get("query") or "").strip()
    req_type = str(data.get("type") or "movie").strip().lower()
    if req_type not in ("movie", "series"):
        req_type = "movie"
    if not raw_q:
        return web.json_response({"status": "error", "message": "Enter an IMDb ID (tt15239678) or Title (Dune 2021)."}, status=400)

    season_f, ep_f = None, None
    vcfg = VIDEO_STATE.get("config") or {}
    addon_name = (vcfg.get("addon_name") or "Destiny TG").strip()
    preset = (vcfg.get("stream_formatter") or "gdrive").lower()

    # Support IMDb/TMDB/Kitsu IDs directly OR plain title search
    if raw_q.startswith(("tt", "tmdb:", "kitsu:")):
        parts = raw_q.split(":")
        base_id = raw_q
        if len(parts) >= 3 and parts[-1].isdigit() and parts[-2].isdigit():
            base_id = ":".join(parts[:-2])
            season_f, ep_f = int(parts[-2]), int(parts[-1])
            req_type = "series"
        # Temporarily bypass master enabled check during manual test
        orig_en = HTTP_INDEX_STATE["config"].get("enabled", False)
        HTTP_INDEX_STATE["config"]["enabled"] = True
        try:
            streams = await http_index_lookup_streams(req_type, base_id, season_f, ep_f, addon_name, preset)
        finally:
            HTTP_INDEX_STATE["config"]["enabled"] = orig_en
        return web.json_response({"status": "success", "count": len(streams), "streams": streams})

    # Plain title test (e.g. "Zootopia 2016" or "Breaking Bad S01E01")
    se_m = re.search(r"\bS(\d{1,2})E(\d{1,3})\b", raw_q, re.I)
    if se_m:
        req_type = "series"
        season_f, ep_f = int(se_m.group(1)), int(se_m.group(2))
        raw_q = raw_q[: se_m.start()].strip()
    yr_m = re.search(r"\b(19\d\d|20\d\d)\b", raw_q)
    yr = int(yr_m.group(1)) if yr_m else None
    clean_t = re.sub(r"\b(19\d\d|20\d\d)\b", "", raw_q).strip()
    nt = _hi_norm_title(clean_t)

    sources = [s for s in (HTTP_INDEX_STATE["config"].get("sources") or []) if s.get("enabled", True) and s.get("base_url")]
    raw_lists = await asyncio.gather(
        *(_hi_collect_source_files(s, req_type, [nt], year=yr, season_filter=season_f, ep_filter=ep_f) for s in sources),
        return_exceptions=True,
    )
    entries = [it for sub in raw_lists if isinstance(sub, list) for it in sub]
    cards = [_hi_format_stream_card(e, req_type, nt, addon_name, preset) for e in entries]
    cards.sort(key=lambda c: (-c["_rank"], -c["_size"]))
    out = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cards[:15]]
    return web.json_response({"status": "success", "count": len(out), "streams": out})


def register_http_index_routes(app_web):
    app_web.router.add_get("/api/http-index/status", _api_http_index_status)
    app_web.router.add_post("/api/http-index/config", _api_http_index_save_config)
    app_web.router.add_post("/api/http-index/sources/add", _api_http_index_add_source)
    app_web.router.add_post("/api/http-index/sources/{source_id}/update", _api_http_index_update_source)
    app_web.router.add_post("/api/http-index/sources/{source_id}/delete", _api_http_index_delete_source)
    app_web.router.add_post("/api/http-index/refresh", _api_http_index_refresh)
    app_web.router.add_post("/api/http-index/test", _api_http_index_test)
