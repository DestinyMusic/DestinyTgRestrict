import asyncio
import logging
import os
import traceback
from urllib.parse import urlparse
import aiohttp

logger = logging.getLogger("BotLogger")


def _normalize_url(val: str) -> str:
    val = val.strip()
    if not val:
        return ""
    if not val.startswith(("http://", "https://")):
        val = f"https://{val}"
    return val.rstrip("/")


def _detect_deployment() -> tuple[str, str, int]:
    """
    Returns (platform_name, base_url, default_interval_seconds).
    Explicit env vars always take priority over platform auto-detection.
    """
    # 1. Manual overrides (works on any host or custom domain)
    for key in ("BASE_URL", "WEB_URL", "DASHBOARD_URL", "APP_URL"):
        val = _normalize_url(os.environ.get(key) or "")
        if val:
            is_render = bool(os.environ.get("RENDER") or ".onrender.com" in val)
            return ("Custom", val, 600 if is_render else 1200)

    # 2. Hugging Face Spaces
    space_host = _normalize_url(os.environ.get("SPACE_HOST") or "")
    if space_host:
        return ("HuggingFace", space_host, 1200)

    # 3. Render (15-min spin-down -> default 10-min ping)
    render_url = _normalize_url(
        os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        or ""
    )
    if render_url:
        return ("Render", render_url, 600)

    # 4. Koyeb (1-hour scale-to-zero -> default 20-min ping)
    koyeb_domain = _normalize_url(os.environ.get("KOYEB_PUBLIC_DOMAIN") or "")
    if koyeb_domain:
        return ("Koyeb", koyeb_domain, 1200)

    # 5. Railway
    railway_domain = _normalize_url(os.environ.get("RAILWAY_PUBLIC_DOMAIN") or "")
    if railway_domain:
        return ("Railway", railway_domain, 1200)

    # 6. Fly.io
    fly_app = (os.environ.get("FLY_APP_NAME") or "").strip()
    if fly_app:
        return ("Fly.io", f"https://{fly_app}.fly.dev", 1200)

    return ("Local/VPS", "", 1200)


async def keep_alive_pinger():
    """Universal keep-alive pinger across HF Spaces, Render, Koyeb, Railway, Fly.io, and custom hosts."""
    # Wait for aiohttp to finish binding the port, then run an immediate startup check
    await asyncio.sleep(25)

    while True:
        platform_name, base, default_interval = _detect_deployment()

        raw_interval = (os.environ.get("PING_INTERVAL") or "").strip()
        if raw_interval.isdigit():
            sleep_time = max(int(raw_interval), 300)
        else:
            sleep_time = default_interval

        try:
            if not base:
                logger.info("[KeepAlive] No PaaS host or BASE_URL detected (VPS/Local mode) — skipping ping.")
                await asyncio.sleep(sleep_time)
                continue

            ping_path = (os.environ.get("PING_PATH") or "/health").strip()
            if not ping_path.startswith("/"):
                ping_path = f"/{ping_path}"
            ping_url = f"{base}{ping_path}"

            headers = {"User-Agent": "DestinyTgRestrict-KeepAlive/1.0"}

            # Only attach HF_TOKEN when targeting a Hugging Face Space
            host = (urlparse(ping_url).hostname or "").lower()
            hf_token = (os.environ.get("HF_TOKEN") or "").strip()
            if hf_token and host.endswith(".hf.space"):
                headers["Authorization"] = f"Bearer {hf_token}"

            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(ping_url, allow_redirects=True) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if resp.status == 200 and "application/json" in ctype:
                        logger.info(f"[KeepAlive:{platform_name}] OK -> {ping_url} (200) [next in {sleep_time}s]")
                    elif resp.status == 200:
                        logger.warning(
                            f"[KeepAlive:{platform_name}] Got 200 HTML instead of JSON from {ping_url} "
                            "(check HF_TOKEN if Private Space, or verify /health route)"
                        )
                    else:
                        logger.warning(
                            f"[KeepAlive:{platform_name}] {ping_url} returned {resp.status} "
                            "(check auth token, URL, or exposed port)"
                        )

        except asyncio.CancelledError:
            logger.info("[KeepAlive] Pinger stopped.")
            break
        except asyncio.TimeoutError:
            logger.warning(f"[KeepAlive:{platform_name}] Timeout connecting to keep-alive URL.")
        except Exception:
            logger.error(f"[KeepAlive:{platform_name}] Ping failed:\n" + traceback.format_exc())

        await asyncio.sleep(sleep_time)
