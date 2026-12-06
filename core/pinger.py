import asyncio
import logging
import os
import traceback
from urllib.parse import urlparse
import aiohttp

logger = logging.getLogger("BotLogger")


def _normalize(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    return (url if url.startswith(("http://", "https://")) else f"https://{url}").rstrip("/")


def _detect_target() -> tuple[str, str, int]:
    """Returns (platform, base_url, default_interval_sec)."""
    for key in ("BASE_URL", "WEB_URL", "DASHBOARD_URL", "APP_URL"):
        val = _normalize(os.environ.get(key, ""))
        if val:
            is_render = bool(os.environ.get("RENDER") or ".onrender.com" in val)
            return ("Custom", val, 600 if is_render else 1200)

    if host := _normalize(os.environ.get("SPACE_HOST", "")):
        return ("HuggingFace", host, 3600)
    if url := _normalize(os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")):
        return ("Render", url, 600)
    if host := _normalize(os.environ.get("KOYEB_PUBLIC_DOMAIN", "")):
        return ("Koyeb", host, 1200)
    if host := _normalize(os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")):
        return ("Railway", host, 1200)
    if app := os.environ.get("FLY_APP_NAME", "").strip():
        return ("Fly.io", f"https://{app}.fly.dev", 1200)

    return ("VPS/Local", "", 1200)


async def keep_alive_pinger():
    """Minimal universal self-pinger for PaaS deployments."""
    await asyncio.sleep(25)

    while True:
        platform, base, default_interval = _detect_target()
        raw_interval = os.environ.get("PING_INTERVAL", "").strip()
        sleep_time = max(int(raw_interval), 300) if raw_interval.isdigit() else default_interval

        if not base:
            logger.info("[KeepAlive] No PaaS host or BASE_URL set; pinger idle.")
            await asyncio.sleep(sleep_time)
            continue

        path = os.environ.get("PING_PATH", "/health").strip()
        ping_url = f"{base}{path if path.startswith('/') else '/' + path}"

        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        hf_token = os.environ.get("HF_TOKEN", "").strip()
        if hf_token and (urlparse(ping_url).hostname or "").lower().endswith(".hf.space"):
            headers["Authorization"] = f"Bearer {hf_token}"

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers=headers) as session:
                async with session.get(ping_url, allow_redirects=True) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if resp.status == 200 and "application/json" in ctype:
                        logger.info(f"[KeepAlive:{platform}] OK -> {ping_url} (200)")
                    elif resp.status == 429:
                        retry = resp.headers.get("Retry-After", "?")
                        logger.warning(f"[KeepAlive:{platform}] 429 edge rate-limit (Retry-After={retry})")
                    else:
                        logger.warning(f"[KeepAlive:{platform}] {ping_url} -> {resp.status} ({ctype.split(';')[0]})")
        except asyncio.CancelledError:
            break
        except asyncio.TimeoutError:
            logger.warning(f"[KeepAlive:{platform}] Timeout pinging {ping_url}")
        except Exception:
            logger.error(f"[KeepAlive:{platform}] Ping error:\n{traceback.format_exc()}")

        await asyncio.sleep(sleep_time)
