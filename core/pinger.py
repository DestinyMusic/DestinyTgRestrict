import asyncio
import logging
import os
import traceback
import aiohttp

logger = logging.getLogger("BotLogger")


async def keep_alive_pinger():
    """Periodically self-pings the Space's external /health URL to prevent sleep."""
    sleep_time = max(int(os.environ.get("PING_INTERVAL", "1200")), 300)  # Default: 20 min

    # Wait for web/server.py to bind its port, then run an immediate startup check
    await asyncio.sleep(25)

    while True:
        try:
            base = (os.environ.get("BASE_URL") or "").strip().rstrip("/")
            if not base:
                logger.warning("[KeepAlive] Skipped: BASE_URL env var is not set.")
                await asyncio.sleep(sleep_time)
                continue

            ping_url = f"{base}/health"
            headers = {"User-Agent": "DestinyTgRestrict-KeepAlive/1.0"}
            hf_token = (os.environ.get("HF_TOKEN") or "").strip()
            if hf_token:
                headers["Authorization"] = f"Bearer {hf_token}"

            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(ping_url, allow_redirects=True) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    if resp.status == 200 and "application/json" in ctype:
                        logger.info(f"[KeepAlive] OK -> {ping_url} (200)")
                    elif resp.status == 200:
                        logger.warning(
                            f"[KeepAlive] Got 200 HTML instead of JSON from {ping_url} "
                            "(likely HF auth redirect — check HF_TOKEN secret & .hf.space BASE_URL)"
                        )
                    else:
                        logger.warning(
                            f"[KeepAlive] {ping_url} returned {resp.status} "
                            "(check HF_TOKEN, BASE_URL, and app_port in README.md)"
                        )

        except asyncio.CancelledError:
            logger.info("[KeepAlive] Pinger stopped.")
            break
        except asyncio.TimeoutError:
            logger.warning("[KeepAlive] Timeout connecting to keep-alive URL.")
        except Exception:
            logger.error("[KeepAlive] Ping failed:\n" + traceback.format_exc())

        await asyncio.sleep(sleep_time)
