import asyncio
import base64
import builtins
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode, urlparse

import aiohttp

logger = logging.getLogger("worker_pool")

VALID_STRATEGIES = ("least_used", "round_robin", "priority")
VALID_STREAM_MODES = ("both", "worker_only")
VALID_FEATURES = ("music", "stremio", "direct_stream", "bg_proxy")
_CALLBACK_MAX_AGE = 300
_UNSUPPORTED_ARCHIVE_RX = re.compile(r"\.(rar|7z)(\.\d{2,3})?$", re.IGNORECASE)
_CF_GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
_CF_ANALYTICS_QUERY = """
query($accountTag: String!, $start: Time!, $end: Time!) {
  viewer {
    accounts(filter: { accountTag: $accountTag }) {
      workersInvocationsAdaptive(
        limit: 1000
        filter: { datetime_geq: $start, datetime_leq: $end }
      ) {
        sum {
          requests
          errors
          subrequests
        }
      }
    }
  }
}
""".strip()


def _utc_day_str(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _utc_reset_info(now: Optional[datetime] = None) -> tuple[int, str]:
    dt = now or datetime.now(timezone.utc)
    next_midnight = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    secs = max(0, int((next_midnight - dt).total_seconds()))
    h, rem = divmod(secs, 3600)
    m, _ = divmod(rem, 60)
    return secs, f"{h}h {m:02d}m"


def _normalize_worker_url(raw: str) -> str:
    val = str(raw or "").strip()
    if not val:
        raise ValueError("Worker URL is required.")
    if "://" not in val:
        val = f"https://{val}"
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Worker URL must start with https:// or http://")
    if not parsed.netloc or any(c.isspace() for c in val):
        raise ValueError("Invalid Worker URL hostname.")
    clean_path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def sign_worker_token(payload: dict, secret: str) -> str:
    """Produces URL-safe '<b64url_json>.<b64url_hmac_sha256>' verifiable via WebCrypto in worker.js."""
    if not secret:
        raise ValueError("Missing worker signing secret.")
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    payload_b64 = _b64url_encode(raw_json)
    sig_bytes = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig_bytes)}"


def _hmac_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _clean_bot_tokens(raw) -> list[str]:
    if isinstance(raw, str):
        items = re.split(r"[\n,]+", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    return list(dict.fromkeys(str(t).strip() for t in items if ":" in str(t)))


class WorkerPoolManager:
    """
    Multi-Worker Pool & Live Quota Router:
      - Master ON/OFF, per-worker ON/OFF, and per-feature offload toggles
      - Exact daily quota tracking via Cloudflare GraphQL + Zero-Token fallback
      - Automatic rotation, cooldown failover, and direct Tunnel/Server fallback
      - HMAC-SHA256 signed URLs for /http, /tg, /img, and virtual split/ZIP byte-maps
    """

    CONFIG_DOC_ID = "worker_pool_settings"

    def __init__(self):
        self._lock = asyncio.Lock()
        self._db = None
        self._poller_task: Optional[asyncio.Task] = None
        self._shutting_down = False
        self._rr_cursor = 0

        self._cfg = {
            "enabled": False,
            "strategy": "least_used",
            "stream_mode": "both",
            "portal_url": "",
            "pinned_worker_id": "",
            "allow_split_stitch": True,
            "chunk_window_mb": 16,
            "features": {f: True for f in VALID_FEATURES},
            "workers": [],
        }
        # Runtime telemetry keyed by worker_id (kept in RAM; resets at 00:00 UTC)
        self._runtime: dict[str, dict] = {}

    def _default_runtime(self) -> dict:
        return {
            "utc_day": _utc_day_str(),
            "healthy": True,
            "latency_ms": None,
            "last_check": 0.0,
            "last_error": "",
            "cooldown_until": 0.0,
            "mode": "",
            "version": 1,
            "has_secret": None,
            "has_mtproto": None,
            "bot_slots": 0,
            "parallel_bots": 1,
            "max_window_mb": 16,
            "has_portal_proxy": False,
            "cf_used_today": None,
            "cf_errors_today": 0,
            "cf_subrequests_today": 0,
            "cf_synced_at": 0.0,
            "worker_reported_count": None,
            "local_dispatches_today": 0,
            "local_est_requests_today": 0,
        }

    def _get_rt(self, wid: str) -> dict:
        today = _utc_day_str()
        rt = self._runtime.get(wid)
        if rt is None:
            rt = self._default_runtime()
            self._runtime[wid] = rt
        elif rt.get("utc_day") != today:
            # Midnight UTC rollover: reset daily counters cleanly
            rt["utc_day"] = today
            rt["cf_used_today"] = None
            rt["cf_errors_today"] = 0
            rt["cf_subrequests_today"] = 0
            rt["worker_reported_count"] = None
            rt["local_dispatches_today"] = 0
            rt["local_est_requests_today"] = 0
            rt["cooldown_until"] = 0.0
        return rt

    def _scrub(self, text: str) -> str:
        out = str(text or "")
        for w in self._cfg.get("workers") or []:
            for k in ("cf_api_token", "signing_secret"):
                sec = str(w.get(k) or "")
                if sec and len(sec) >= 6:
                    out = out.replace(sec, "***")
            for bt in w.get("bot_tokens") or []:
                bsec = str(bt or "")
                if bsec and len(bsec) >= 6:
                    out = out.replace(bsec, "***")
        return out[:320]

    # ------------------------------------------------------------------
    # MongoDB Persistence
    # ------------------------------------------------------------------
    async def load_config(self):
        if self._db is None:
            return
        try:
            doc = await self._db.db.config.find_one({"_id": self.CONFIG_DOC_ID})
            if not isinstance(doc, dict):
                return
            self._cfg["enabled"] = bool(doc.get("enabled", False))
            strat = str(doc.get("strategy") or "least_used")
            self._cfg["strategy"] = strat if strat in VALID_STRATEGIES else "least_used"
            smode = str(doc.get("stream_mode") or "both").strip().lower()
            self._cfg["stream_mode"] = smode if smode in VALID_STREAM_MODES else "both"
            self._cfg["portal_url"] = str(doc.get("portal_url") or "").strip().rstrip("/")
            self._cfg["pinned_worker_id"] = str(doc.get("pinned_worker_id") or "").strip()
            self._cfg["allow_split_stitch"] = bool(doc.get("allow_split_stitch", True))
            self._cfg["chunk_window_mb"] = max(1, min(64, int(doc.get("chunk_window_mb") or 16)))

            raw_feat = doc.get("features") if isinstance(doc.get("features"), dict) else {}
            self._cfg["features"] = {f: bool(raw_feat.get(f, True)) for f in VALID_FEATURES}

            cleaned_workers = []
            for item in doc.get("workers") or []:
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                wid = str(item.get("id") or f"w_{uuid.uuid4().hex[:8]}")
                daily_lim = max(1000, int(item.get("daily_limit") or 100000))
                safety_lim = max(500, min(daily_lim, int(item.get("safety_limit") or int(daily_lim * 0.9))))
                cleaned_workers.append({
                    "id": wid,
                    "name": str(item.get("name") or "Cloudflare Worker").strip()[:48],
                    "url": str(item.get("url")).strip().rstrip("/"),
                    "enabled": bool(item.get("enabled", True)),
                    "signing_secret": str(item.get("signing_secret") or secrets.token_urlsafe(32)),
                    "bot_tokens": _clean_bot_tokens(item.get("bot_tokens") or []),
                    "daily_limit": daily_lim,
                    "safety_limit": safety_lim,
                    "priority": max(1, min(100, int(item.get("priority") or 1))),
                    "cf_account_id": str(item.get("cf_account_id") or "").strip(),
                    "cf_api_token": str(item.get("cf_api_token") or "").strip(),
                    "created_at": float(item.get("created_at") or time.time()),
                })
                self._get_rt(wid)
            self._cfg["workers"] = cleaned_workers
        except Exception as exc:
            logger.warning(f"[WorkerPool] Failed to load MongoDB config: {exc}")

    async def save_config(self):
        if self._db is None:
            return
        try:
            await self._db.db.config.update_one(
                {"_id": self.CONFIG_DOC_ID},
                {"$set": {**self._cfg, "updated_at": time.time()}},
                upsert=True,
            )
        except Exception as exc:
            logger.warning(f"[WorkerPool] Failed to save config: {exc}")

    # ------------------------------------------------------------------
    # Lifecycle & Background Health / Cloudflare Quota Poller
    # ------------------------------------------------------------------
    async def init_and_boot(self, db):
        self._db = db
        await self.load_config()
        if self._poller_task is None or self._poller_task.done():
            self._poller_task = asyncio.create_task(self._poll_loop())
        if self._cfg.get("enabled") and self._cfg.get("workers"):
            asyncio.create_task(self.refresh_all_telemetry())

    async def stop(self):
        self._shutting_down = True
        task = self._poller_task
        self._poller_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _poll_loop(self):
        try:
            while not self._shutting_down:
                await asyncio.sleep(60.0)
                if self._shutting_down:
                    return
                if self._cfg.get("enabled") and self._cfg.get("workers"):
                    try:
                        await self.refresh_all_telemetry()
                    except Exception as exc:
                        logger.warning(f"[WorkerPool] Poller cycle warning: {exc}")
        except asyncio.CancelledError:
            pass

    async def _probe_worker_health(self, session: aiohttp.ClientSession, w: dict):
        wid = w["id"]
        rt = self._get_rt(wid)
        health_url = f"{w['url']}/health"
        t0 = time.monotonic()
        try:
            async with session.get(health_url, allow_redirects=False) as resp:
                elapsed = round((time.monotonic() - t0) * 1000.0, 1)
                rt["latency_ms"] = elapsed
                rt["last_check"] = time.time()
                if resp.status == 200:
                    rt["healthy"] = True
                    rt["last_error"] = ""
                    if time.monotonic() >= rt.get("cooldown_until", 0.0):
                        rt["cooldown_until"] = 0.0
                    try:
                        body = await resp.json(content_type=None)
                        if isinstance(body, dict):
                            if isinstance(body.get("requests"), int):
                                rt["worker_reported_count"] = max(0, body["requests"])
                            if body.get("mode"):
                                rt["mode"] = str(body["mode"])
                            if isinstance(body.get("version"), int):
                                rt["version"] = int(body["version"])
                            if "has_secret" in body:
                                rt["has_secret"] = bool(body["has_secret"])
                            if "has_mtproto" in body:
                                rt["has_mtproto"] = bool(body["has_mtproto"])
                            if isinstance(body.get("bot_slots"), int):
                                rt["bot_slots"] = max(0, int(body["bot_slots"]))
                            if isinstance(body.get("parallel_bots"), int):
                                rt["parallel_bots"] = max(1, int(body["parallel_bots"]))
                            if isinstance(body.get("max_window_mb"), int):
                                rt["max_window_mb"] = max(1, int(body["max_window_mb"]))
                            if "has_portal_proxy" in body:
                                rt["has_portal_proxy"] = bool(body["has_portal_proxy"])
                            if body.get("has_secret") is False:
                                rt["last_error"] = "Worker STREAM_SECRET is missing."
                            if body.get("quota_exceeded"):
                                rt["cooldown_until"] = time.monotonic() + 600.0
                                rt["last_error"] = "Worker reported daily quota exceeded."
                    except Exception:
                        pass
                elif resp.status in (429, 503):
                    rt["healthy"] = False
                    rt["last_error"] = f"HTTP {resp.status} (rate/quota limited)"
                    rt["cooldown_until"] = time.monotonic() + 300.0
                else:
                    rt["healthy"] = False
                    rt["last_error"] = f"Health check returned HTTP {resp.status}"
                    rt["cooldown_until"] = time.monotonic() + 90.0
        except Exception as exc:
            rt["latency_ms"] = None
            rt["last_check"] = time.time()
            rt["healthy"] = False
            rt["last_error"] = self._scrub(f"{type(exc).__name__}: {exc}")
            rt["cooldown_until"] = time.monotonic() + 90.0

    async def _fetch_cf_graphql_usage(self, session: aiohttp.ClientSession, w: dict):
        acc_id = (w.get("cf_account_id") or "").strip()
        api_tok = (w.get("cf_api_token") or "").strip()
        if not acc_id or not api_tok:
            return
        wid = w["id"]
        rt = self._get_rt(wid)
        now_utc = datetime.now(timezone.utc)
        start_iso = now_utc.strftime("%Y-%m-%dT00:00:00Z")
        end_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        headers = {
            "Authorization": f"Bearer {api_tok}",
            "Content-Type": "application/json",
        }
        body = {
            "query": _CF_ANALYTICS_QUERY,
            "variables": {"accountTag": acc_id, "start": start_iso, "end": end_iso},
        }
        try:
            async with session.post(_CF_GRAPHQL_URL, headers=headers, json=body) as resp:
                if resp.status != 200:
                    rt["last_error"] = f"CF Analytics HTTP {resp.status}"
                    return
                data = await resp.json(content_type=None)
                if data.get("errors"):
                    err_msg = str(data["errors"][0].get("message") or "CF GraphQL error")
                    rt["last_error"] = self._scrub(err_msg)
                    return
                accounts = (((data.get("data") or {}).get("viewer") or {}).get("accounts")) or []
                total_req = 0
                total_err = 0
                total_sub = 0
                for acc in accounts:
                    for row in acc.get("workersInvocationsAdaptive") or []:
                        s = row.get("sum") or {}
                        total_req += int(s.get("requests") or 0)
                        total_err += int(s.get("errors") or 0)
                        total_sub += int(s.get("subrequests") or 0)
                rt["cf_used_today"] = total_req
                rt["cf_errors_today"] = total_err
                rt["cf_subrequests_today"] = total_sub
                rt["cf_synced_at"] = time.time()
        except Exception as exc:
            logger.debug(f"[WorkerPool] CF GraphQL sync warning for {wid}: {exc}")

    async def refresh_all_telemetry(
        self,
        worker_id: Optional[str] = None,
        _allow_auto_sync: bool = True,
    ) -> dict:
        workers = list(self._cfg.get("workers") or [])
        if worker_id:
            workers = [w for w in workers if w["id"] == worker_id]
        if not workers:
            return self.get_status()

        timeout = aiohttp.ClientTimeout(total=8, connect=4)
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            tasks = []
            for w in workers:
                if not w.get("enabled") and not worker_id:
                    continue
                tasks.append(self._probe_worker_health(session, w))
                if w.get("cf_account_id") and w.get("cf_api_token"):
                    tasks.append(self._fetch_cf_graphql_usage(session, w))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        if _allow_auto_sync:
            to_sync = []
            for w in workers:
                if not w.get("enabled"):
                    continue
                rt = self._get_rt(w["id"])
                if not rt.get("healthy"):
                    continue
                if rt.get("mode") == "mtproto-stateless":
                    if not rt.get("has_mtproto"):
                        to_sync.append(w["id"])
                    continue
                expected_bots = await self.resolve_worker_bots(w)
                if expected_bots and (
                    int(rt.get("bot_slots") or 0) != len(expected_bots)
                    or not rt.get("has_mtproto")
                ):
                    to_sync.append(w["id"])
            for wid in to_sync:
                await self.sync_workers(worker_id=wid)

        return self.get_status()

    # ------------------------------------------------------------------
    # Quota Calculation & Lock-Free Worker Selection
    # ------------------------------------------------------------------
    def _effective_usage(self, w: dict) -> tuple[int, str]:
        rt = self._get_rt(w["id"])
        if rt.get("cf_used_today") is not None:
            return int(rt["cf_used_today"]), "exact"
        est = max(int(rt.get("local_est_requests_today") or 0), int(rt.get("worker_reported_count") or 0))
        return est, "estimated"

    def _is_worker_eligible(self, w: dict) -> bool:
        if not w.get("enabled"):
            return False
        rt = self._get_rt(w["id"])
        now_m = time.monotonic()
        if rt.get("cooldown_until", 0.0) > now_m:
            return False
        if not rt.get("healthy", True):
            return False
        used, _ = self._effective_usage(w)
        if used >= int(w.get("safety_limit") or 90000):
            return False
        return True

    def is_feature_enabled(self, feature: str) -> bool:
        if not self._cfg.get("enabled"):
            return False
        return bool((self._cfg.get("features") or {}).get(feature, False))

    def get_stream_mode(self) -> str:
        mode = str(self._cfg.get("stream_mode") or "both").strip().lower()
        return mode if mode in VALID_STREAM_MODES else "both"

    def get_portal_url(self) -> str:
        """Dashboard portal_url (MongoDB) first, then config.env (PORTAL_URL / PUBLIC_URL / etc.)."""
        saved = str(self._cfg.get("portal_url") or "").strip().rstrip("/")
        if saved.startswith(("http://", "https://")):
            return saved
        for env_key in ("PORTAL_URL", "RENDER_EXTERNAL_URL", "PUBLIC_URL", "BASE_URL", "WEB_URL"):
            v = (os.environ.get(env_key) or "").strip().rstrip("/")
            if v.startswith(("http://", "https://")):
                return v
        for dom_key in ("KOYEB_PUBLIC_DOMAIN", "RAILWAY_PUBLIC_DOMAIN", "SPACE_HOST"):
            d = (os.environ.get(dom_key) or "").strip().rstrip("/")
            if d:
                return d if d.startswith(("http://", "https://")) else f"https://{d}"
        return ""

    def verify_worker_callback(self, method: str, path: str, body: bytes, ts: str, sig: str) -> Optional[dict]:
        """Verifies HMAC(signing_secret, '{ts}\\n{METHOD} {path}\\n{body}') from a Cloudflare Worker."""
        if not ts or not sig:
            return None
        try:
            if abs(time.time() - int(ts)) > _CALLBACK_MAX_AGE:
                return None
        except (TypeError, ValueError):
            return None
        body_str = (body or b"").decode("utf-8", "replace")
        msg = f"{ts}\n{method.upper()} {path}\n{body_str}"
        for w in self._cfg.get("workers") or []:
            sec = str(w.get("signing_secret") or "")
            if not sec:
                continue
            if hmac.compare_digest(_hmac_hex(sec, msg), str(sig).strip().lower()):
                return w
        return None

    async def resolve_worker_bots(self, worker: dict) -> list[str]:
        bots = _clean_bot_tokens(worker.get("bot_tokens") or [])
        if bots or self._db is None:
            return bots
        cursor = self._db.col.find({"$or": [
            {"stream_tokens": {"$exists": True, "$ne": []}},
            {"bot_tokens": {"$exists": True, "$ne": []}},
        ]})
        collected = []
        async for doc in cursor:
            collected.extend(doc.get("stream_tokens") or doc.get("bot_tokens") or [])
        return _clean_bot_tokens(collected)

    async def sync_workers(self, worker_id: Optional[str] = None) -> tuple[int, list[str], dict]:
        """Pushes signed api_id, api_hash, and bot_tokens (or stream_tokens fallback) via POST /api/sync."""
        api_id, api_hash = 0, ""
        for mod_name in ("config", "core.config"):
            if api_id and api_hash:
                break
            try:
                _cfg_mod = __import__(mod_name, fromlist=["API_ID", "API_HASH"])
                api_id = api_id or int(getattr(_cfg_mod, "API_ID", 0) or 0)
                api_hash = api_hash or str(getattr(_cfg_mod, "API_HASH", "") or "").strip()
            except Exception:
                pass
        api_id = api_id or int(os.environ.get("API_ID") or 0)
        api_hash = api_hash or str(os.environ.get("API_HASH") or "").strip()

        targets = [w for w in (self._cfg.get("workers") or []) if not worker_id or w["id"] == worker_id]
        if not targets:
            return 0, ["No matching workers to sync."], self.get_status()

        synced, errors = 0, []
        timeout = aiohttp.ClientTimeout(total=12, connect=5)
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            for w in targets:
                if not w.get("enabled") and not worker_id:
                    continue
                bots = await self.resolve_worker_bots(w)
                body_str = json.dumps(
                    {
                        "api_id": api_id,
                        "api_hash": api_hash,
                        "bots": bots,
                        "portal_url": self.get_portal_url(),
                    },
                    separators=(",", ":"),
                )
                ts = str(int(time.time()))
                sig = _hmac_hex(w["signing_secret"], f"{ts}\nPOST /api/sync\n{body_str}")
                headers = {
                    "X-CF-Time": ts,
                    "X-CF-Sig": sig,
                    "Content-Type": "application/json",
                }
                try:
                    async with session.post(f"{w['url']}/api/sync", data=body_str, headers=headers) as resp:
                        if resp.status == 200:
                            synced += 1
                        else:
                            txt = (await resp.text())[:140]
                            errors.append(f"{w['name']}: HTTP {resp.status} {txt}")
                except Exception as exc:
                    errors.append(f"{w['name']}: {self._scrub(str(exc))}")

        pool = await self.refresh_all_telemetry(worker_id=worker_id, _allow_auto_sync=False)
        return synced, errors, pool

    def pick_worker(
        self,
        feature: str = "stremio",
        est_bytes: int = 0,
        count_dispatch: bool = True,
        require_mtproto: bool = False,
    ) -> Optional[dict]:
        """Fast lock-free selection of the best healthy Worker with remaining safe quota."""
        if not self.is_feature_enabled(feature):
            return None
        candidates = [w for w in (self._cfg.get("workers") or []) if self._is_worker_eligible(w)]
        if require_mtproto:
            candidates = [w for w in candidates if self._get_rt(w["id"]).get("has_mtproto") is not False]
        if not candidates:
            return None

        pinned_id = str(self._cfg.get("pinned_worker_id") or "").strip()
        pinned = next((w for w in candidates if w["id"] == pinned_id), None) if pinned_id else None

        if pinned is not None:
            chosen = pinned
        else:
            strat = self._cfg.get("strategy", "least_used")
            if strat == "round_robin":
                chosen = candidates[self._rr_cursor % len(candidates)]
                self._rr_cursor = (self._rr_cursor + 1) % 1_000_000
            elif strat == "priority":
                candidates.sort(key=lambda w: (int(w.get("priority") or 1), self._effective_usage(w)[0]))
                chosen = candidates[0]
            else:
                # least_used: balance across accounts by lowest percentage of daily limit consumed
                candidates.sort(
                    key=lambda w: (
                        self._effective_usage(w)[0] / max(1, int(w.get("daily_limit") or 100000)),
                        int(w.get("priority") or 1),
                    )
                )
                chosen = candidates[0]

        if count_dispatch:
            rt = self._get_rt(chosen["id"])
            rt["local_dispatches_today"] = int(rt.get("local_dispatches_today") or 0) + 1
            win_bytes = max(1, int(self._cfg.get("chunk_window_mb") or 16)) * 1024 * 1024
            est_reqs = max(1, math.ceil(est_bytes / win_bytes)) if est_bytes > 0 else 1
            rt["local_est_requests_today"] = int(rt.get("local_est_requests_today") or 0) + min(est_reqs, 5000)

        return chosen

    def report_worker_failure(self, worker_id: str, reason: str = "", cooldown_sec: float = 300.0):
        rt = self._get_rt(worker_id)
        rt["healthy"] = False
        rt["last_error"] = self._scrub(reason or "Worker error reported")
        rt["cooldown_until"] = time.monotonic() + max(30.0, float(cooldown_sec))

    # ------------------------------------------------------------------
    # Signed Offload URL Builders (Paired with Phase 3 cloudflare/worker.js)
    # ------------------------------------------------------------------
    def _chunk_window_bytes(self) -> int:
        return max(1, min(64, int(self._cfg.get("chunk_window_mb") or 16))) * 1024 * 1024

    def build_bg_proxy_url(self, image_url: str, ttl: int = 86400) -> Optional[str]:
        if not image_url or not str(image_url).startswith(("http://", "https://")):
            return None
        w = self.pick_worker(feature="bg_proxy", est_bytes=0, count_dispatch=True)
        if not w:
            return None
        payload = {
            "v": 1,
            "k": "img",
            "u": str(image_url).strip(),
            "exp": int(time.time()) + int(ttl),
        }
        tok = sign_worker_token(payload, w["signing_secret"])
        return f"{w['url']}/img?{urlencode({'t': tok})}"

    def build_http_stream_url(
        self,
        target_url: str,
        headers: Optional[dict] = None,
        filename: str = "",
        mime: str = "",
        file_size: int = 0,
        feature: str = "direct_stream",
        ttl: int = 43200,
        count_dispatch: bool = True,
    ) -> Optional[str]:
        if not target_url or not str(target_url).startswith(("http://", "https://")):
            return None
        w = self.pick_worker(feature=feature, est_bytes=file_size, count_dispatch=count_dispatch)
        if not w:
            return None
        safe_headers = {}
        if isinstance(headers, dict):
            for hk in ("Cookie", "Referer", "Authorization", "User-Agent"):
                if headers.get(hk):
                    safe_headers[hk] = str(headers[hk])
        payload = {
            "v": 1,
            "k": "http",
            "u": str(target_url).strip(),
            "w": self._chunk_window_bytes(),
            "exp": int(time.time()) + int(ttl),
        }
        if safe_headers:
            payload["h"] = safe_headers
        if filename:
            payload["n"] = str(filename)[:180]
        if mime:
            payload["m"] = str(mime)[:80]
        if file_size > 0:
            payload["s"] = int(file_size)
        tok = sign_worker_token(payload, w["signing_secret"])
        return f"{w['url']}/http?{urlencode({'t': tok})}"

    def build_virtual_stream_url(
        self,
        parts: list,
        total_size: int,
        inner_offset: int = 0,
        filename: str = "",
        mime: str = "",
        compression_method: int = 0,
        feature: str = "stremio",
        ttl: int = 172800,
        count_dispatch: bool = True,
    ) -> Optional[str]:
        """
        Builds a signed Worker URL for:
          - Single files (1 part, inner_offset=0)
          - Raw .001/.002/.003 splits (N parts, inner_offset=0)
          - Stored .zip / split .zip.001 (N parts, inner_offset=entry_data_offset, compression_method=0)
        Returns None (triggering clean server fallback) for deflated ZIPs, RAR/7z, or >40 parts.
        """
        if int(compression_method or 0) != 0:
            return None
        if filename and _UNSUPPORTED_ARCHIVE_RX.search(filename):
            return None
        if not isinstance(parts, list) or not parts or len(parts) > 40:
            return None
        if len(parts) > 1 and not self._cfg.get("allow_split_stitch", True):
            return None
        if int(total_size or 0) <= 0 or int(inner_offset or 0) < 0:
            return None

        clean_parts = []
        combined_len = 0
        for p in parts:
            if not isinstance(p, dict):
                return None
            pu = str(p.get("u") or p.get("url") or "").strip()
            pl = int(p.get("l") or p.get("size") or 0)
            if not pu.startswith(("http://", "https://")) or pl <= 0:
                return None
            entry = {"u": pu, "l": pl}
            if isinstance(p.get("h"), dict) and p["h"]:
                entry["h"] = {k: str(v) for k, v in p["h"].items() if k in ("Cookie", "Referer", "Authorization", "User-Agent")}
            clean_parts.append(entry)
            combined_len += pl

        if combined_len < int(inner_offset) + int(total_size):
            return None

        w = self.pick_worker(feature=feature, est_bytes=int(total_size), count_dispatch=count_dispatch)
        if not w:
            return None

        payload = {
            "v": 1,
            "k": "vmap",
            "s": int(total_size),
            "o": int(inner_offset),
            "w": self._chunk_window_bytes(),
            "p": clean_parts,
            "exp": int(time.time()) + int(ttl),
        }
        if filename:
            payload["n"] = str(filename)[:180]
        if mime:
            payload["m"] = str(mime)[:80]

        tok = sign_worker_token(payload, w["signing_secret"])
        return f"{w['url']}/vmap?{urlencode({'t': tok})}"

    def build_tg_stream_url(
        self,
        chat_id: int | str,
        message_id: int,
        file_size: int,
        filename: str = "",
        mime: str = "",
        feature: str = "stremio",
        ttl: int = 172800,
        count_dispatch: bool = True,
        parts: Optional[list] = None,
        inner_offset: int = 0,
        compression_method: int = 0,
        comp_size: int = 0,
    ) -> Optional[str]:
        """
        Signed MTProto v3 stream URL for Telegram files of ANY size:
          - Single files (.mkv, .mp4, .flac, .dsf, etc.)
          - Raw .001/.002/... splits (parts=[[msg_id, size], ...])
          - Single & split STORED .zip/.zip.001 (inner_offset > 0, compression_method=0)
          - Single & split DEFLATE .zip/.zip.001 (compression_method=8, comp_size > 0)
        Returns None -> clean server fallback for unsupported formats or disabled pool.
        """
        if not chat_id or not message_id or int(file_size or 0) <= 0:
            return None
        comp_m = int(compression_method or 0)
        if comp_m not in (0, 8):
            return None
        if comp_m == 8 and int(comp_size or 0) <= 0:
            return None
        off_i = max(0, int(inner_offset or 0))
        if filename and _UNSUPPORTED_ARCHIVE_RX.search(filename):
            return None

        clean_parts = None
        if isinstance(parts, list) and len(parts) > 1:
            if not self._cfg.get("allow_split_stitch", True) or len(parts) > 100:
                return None
            clean_parts = []
            combined_len = 0
            for p in parts:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    pm, pl = int(p[0]), int(p[1])
                elif isinstance(p, dict):
                    pm = int(p.get("msg_id") or p.get("mid") or 0)
                    pl = int(p.get("size") or p.get("l") or 0)
                else:
                    return None
                if pm <= 0 or pl <= 0:
                    return None
                clean_parts.append([pm, pl])
                combined_len += pl
            phys_need = int(comp_size) if comp_m == 8 else int(file_size)
            if combined_len < off_i + phys_need:
                return None

        w = self.pick_worker(
            feature=feature,
            est_bytes=int(file_size),
            count_dispatch=count_dispatch,
            require_mtproto=True,
        )
        if not w:
            return None
        if comp_m == 8 and self._get_rt(w["id"]).get("mode") == "mtproto-stateless":
            return None

        payload = {
            "v": 3 if (clean_parts or off_i > 0 or comp_m != 0) else 2,
            "k": "tg",
            "cid": chat_id,
            "mid": int(message_id),
            "s": int(file_size),
            "w": self._chunk_window_bytes(),
            "exp": int(time.time()) + int(ttl),
        }
        if off_i > 0:
            payload["o"] = off_i
        if clean_parts:
            payload["p"] = clean_parts
        if comp_m == 8:
            payload["z"] = 8
            payload["cs"] = int(comp_size)
        if filename:
            payload["n"] = str(filename)[:180]
        if mime:
            payload["m"] = str(mime)[:80]

        tok = sign_worker_token(payload, w["signing_secret"])
        return f"{w['url']}/tg?{urlencode({'t': tok})}"

    # ------------------------------------------------------------------
    # Admin CRUD & Toggle Operations
    # ------------------------------------------------------------------
    async def set_enabled(self, enabled: bool, worker_id: Optional[str] = None) -> dict:
        async with self._lock:
            if worker_id:
                found = next((w for w in self._cfg["workers"] if w["id"] == worker_id), None)
                if not found:
                    raise ValueError("Worker not found.")
                found["enabled"] = bool(enabled)
                if found["enabled"]:
                    rt = self._get_rt(worker_id)
                    rt["cooldown_until"] = 0.0
                    rt["healthy"] = True
                    rt["last_error"] = ""
            else:
                self._cfg["enabled"] = bool(enabled)
            await self.save_config()

        if enabled:
            await self.refresh_all_telemetry(worker_id=worker_id)
        return self.get_status()

    async def select_worker(self, worker_id: Optional[str] = None, cycle: bool = False) -> dict:
        """Pin traffic to a specific Worker URL, cycle to the next Worker URL, or reset to Auto-Rotate."""
        async with self._lock:
            enabled_workers = [w for w in self._cfg["workers"] if w.get("enabled")]
            if cycle:
                if not enabled_workers:
                    self._cfg["pinned_worker_id"] = ""
                else:
                    ids = [w["id"] for w in enabled_workers]
                    cur = str(self._cfg.get("pinned_worker_id") or "")
                    next_idx = (ids.index(cur) + 1) % len(ids) if cur in ids else 0
                    self._cfg["pinned_worker_id"] = ids[next_idx]
            else:
                wid = str(worker_id or "").strip()
                if wid and not any(w["id"] == wid for w in self._cfg["workers"]):
                    raise ValueError("Worker not found.")
                self._cfg["pinned_worker_id"] = wid
            await self.save_config()
            return self.get_status()

    async def update_pool_config(self, payload: dict) -> dict:
        async with self._lock:
            if "enabled" in payload:
                self._cfg["enabled"] = bool(payload["enabled"])
            if "strategy" in payload and payload["strategy"]:
                strat = str(payload["strategy"]).strip().lower()
                if strat not in VALID_STRATEGIES:
                    raise ValueError(f"Strategy must be one of: {', '.join(VALID_STRATEGIES)}")
                self._cfg["strategy"] = strat
            portal_changed = False
            if "stream_mode" in payload and payload["stream_mode"]:
                smode = str(payload["stream_mode"]).strip().lower()
                if smode not in VALID_STREAM_MODES:
                    raise ValueError(f"stream_mode must be one of: {', '.join(VALID_STREAM_MODES)}")
                self._cfg["stream_mode"] = smode
            if "portal_url" in payload:
                raw_pu = str(payload.get("portal_url") or "").strip().rstrip("/")
                if raw_pu and not raw_pu.startswith(("http://", "https://")):
                    raise ValueError("Portal Origin URL must start with http:// or https://")
                if raw_pu != str(self._cfg.get("portal_url") or ""):
                    self._cfg["portal_url"] = raw_pu
                    portal_changed = True
            if "allow_split_stitch" in payload:
                self._cfg["allow_split_stitch"] = bool(payload["allow_split_stitch"])
            if "chunk_window_mb" in payload and payload["chunk_window_mb"] is not None:
                self._cfg["chunk_window_mb"] = max(1, min(64, int(payload["chunk_window_mb"])))
            if isinstance(payload.get("features"), dict):
                feat_map = dict(self._cfg["features"])
                for f in VALID_FEATURES:
                    if f in payload["features"]:
                        feat_map[f] = bool(payload["features"][f])
                self._cfg["features"] = feat_map
            await self.save_config()

        if portal_changed and self._cfg.get("workers"):
            _, _, pool = await self.sync_workers()
            return pool
        return self.get_status()

    async def add_worker(self, payload: dict) -> tuple[dict, dict]:
        async with self._lock:
            url = _normalize_worker_url(payload.get("url") or "")
            if any(w["url"].lower() == url.lower() for w in self._cfg["workers"]):
                raise ValueError("A Worker with this URL already exists in the pool.")
            daily_lim = max(1000, int(payload.get("daily_limit") or 100000))
            raw_safe = payload.get("safety_limit")
            safety_lim = max(500, min(daily_lim, int(raw_safe) if raw_safe else int(daily_lim * 0.9)))
            wid = f"w_{uuid.uuid4().hex[:8]}"
            secret_val = str(payload.get("signing_secret") or "").strip() or secrets.token_urlsafe(32)

            clean_bots = _clean_bot_tokens(payload.get("bot_tokens") or [])
            worker = {
                "id": wid,
                "name": str(payload.get("name") or f"Worker {len(self._cfg['workers']) + 1}").strip()[:48],
                "url": url,
                "enabled": bool(payload.get("enabled", True)),
                "signing_secret": secret_val,
                "bot_tokens": clean_bots,
                "daily_limit": daily_lim,
                "safety_limit": safety_lim,
                "priority": max(1, min(100, int(payload.get("priority") or (len(self._cfg["workers"]) + 1)))),
                "cf_account_id": str(payload.get("cf_account_id") or "").strip(),
                "cf_api_token": str(payload.get("cf_api_token") or "").strip(),
                "created_at": time.time(),
            }
            self._cfg["workers"].append(worker)
            self._get_rt(wid)
            await self.save_config()

        if clean_bots:
            await self.sync_workers(worker_id=wid)
        else:
            await self.refresh_all_telemetry(worker_id=wid)
        return worker, self.get_status()

    async def update_worker(self, worker_id: str, payload: dict) -> dict:
        async with self._lock:
            w = next((item for item in self._cfg["workers"] if item["id"] == worker_id), None)
            if not w:
                raise ValueError("Worker not found.")

            if "name" in payload and str(payload["name"]).strip():
                w["name"] = str(payload["name"]).strip()[:48]
            if "url" in payload and str(payload["url"]).strip():
                new_url = _normalize_worker_url(payload["url"])
                if any(other["id"] != worker_id and other["url"].lower() == new_url.lower() for other in self._cfg["workers"]):
                    raise ValueError("Another Worker already uses this URL.")
                w["url"] = new_url
            if "enabled" in payload:
                w["enabled"] = bool(payload["enabled"])
            if "daily_limit" in payload and payload["daily_limit"]:
                w["daily_limit"] = max(1000, int(payload["daily_limit"]))
                if w["safety_limit"] > w["daily_limit"]:
                    w["safety_limit"] = int(w["daily_limit"] * 0.9)
            if "safety_limit" in payload and payload["safety_limit"]:
                w["safety_limit"] = max(500, min(w["daily_limit"], int(payload["safety_limit"])))
            if "priority" in payload and payload["priority"] is not None:
                w["priority"] = max(1, min(100, int(payload["priority"])))
            if "cf_account_id" in payload:
                w["cf_account_id"] = str(payload.get("cf_account_id") or "").strip()
            if payload.get("clear_cf_api_token"):
                w["cf_api_token"] = ""
            elif str(payload.get("cf_api_token") or "").strip():
                w["cf_api_token"] = str(payload["cf_api_token"]).strip()
            bots_changed = False
            if payload.get("clear_bot_tokens"):
                w["bot_tokens"] = []
                bots_changed = True
            elif "bot_tokens" in payload and payload["bot_tokens"]:
                w["bot_tokens"] = _clean_bot_tokens(payload["bot_tokens"])
                bots_changed = True
            if payload.get("rotate_secret"):
                w["signing_secret"] = secrets.token_urlsafe(32)
            elif str(payload.get("signing_secret") or "").strip():
                w["signing_secret"] = str(payload["signing_secret"]).strip()

            rt = self._get_rt(worker_id)
            rt["cooldown_until"] = 0.0
            rt["healthy"] = True
            rt["last_error"] = ""
            await self.save_config()

        if bots_changed:
            await self.sync_workers(worker_id=worker_id)
        else:
            await self.refresh_all_telemetry(worker_id=worker_id)
        return self.get_status()

    async def remove_worker(self, worker_id: str) -> dict:
        async with self._lock:
            before = len(self._cfg["workers"])
            self._cfg["workers"] = [w for w in self._cfg["workers"] if w["id"] != worker_id]
            if len(self._cfg["workers"]) == before:
                raise ValueError("Worker not found.")
            if self._cfg.get("pinned_worker_id") == worker_id:
                self._cfg["pinned_worker_id"] = ""
            self._runtime.pop(worker_id, None)
            await self.save_config()
            return self.get_status()

    # ------------------------------------------------------------------
    # Live Status & Quota Snapshot for Dashboard UI
    # ------------------------------------------------------------------
    def get_status(self) -> dict:
        now_utc = datetime.now(timezone.utc)
        now_m = time.monotonic()
        resets_in_sec, resets_in_str = _utc_reset_info(now_utc)

        worker_views = []
        total_used = 0
        total_limit = 0
        total_safe_limit = 0
        healthy_count = 0
        eligible_count = 0

        for w in self._cfg.get("workers") or []:
            rt = self._get_rt(w["id"])
            used, quota_mode = self._effective_usage(w)
            daily_limit = int(w.get("daily_limit") or 100000)
            safety_limit = int(w.get("safety_limit") or 90000)
            left = max(0, daily_limit - used)
            safe_left = max(0, safety_limit - used)
            used_pct = round(min(100.0, (used / max(1, daily_limit)) * 100.0), 1)
            left_pct = round(max(0.0, 100.0 - used_pct), 1)
            cooldown_left = max(0, int(rt.get("cooldown_until", 0.0) - now_m))
            eligible = self._is_worker_eligible(w)

            if w.get("enabled"):
                total_used += used
                total_limit += daily_limit
                total_safe_limit += safety_limit
                if rt.get("healthy", True) and cooldown_left == 0:
                    healthy_count += 1
                if eligible:
                    eligible_count += 1

            state_label = "disabled"
            if w.get("enabled"):
                if used >= safety_limit:
                    state_label = "quota_capped"
                elif cooldown_left > 0 or not rt.get("healthy", True):
                    state_label = "degraded"
                else:
                    state_label = "online"

            worker_views.append({
                "id": w["id"],
                "name": w["name"],
                "url": w["url"],
                "enabled": bool(w.get("enabled")),
                "is_pinned": bool(w["id"] == self._cfg.get("pinned_worker_id")),
                "state": state_label,
                "eligible": eligible,
                "mode": rt.get("mode", ""),
                "version": int(rt.get("version") or 1),
                "has_secret": rt.get("has_secret"),
                "has_mtproto": rt.get("has_mtproto"),
                "bot_slots": int(rt.get("bot_slots") or 0),
                "parallel_bots": int(rt.get("parallel_bots") or 1),
                "max_window_mb": int(rt.get("max_window_mb") or 16),
                "has_portal_proxy": bool(rt.get("has_portal_proxy")),
                "bot_tokens_count": len(w.get("bot_tokens") or []),
                "priority": int(w.get("priority") or 1),
                "signing_secret": w["signing_secret"],
                "daily_limit": daily_limit,
                "safety_limit": safety_limit,
                "used": used,
                "left": left,
                "safe_left": safe_left,
                "used_pct": used_pct,
                "left_pct": left_pct,
                "quota_mode": quota_mode,
                "cf_account_id": w.get("cf_account_id", ""),
                "cf_api_token_set": bool(w.get("cf_api_token")),
                "cf_errors_today": int(rt.get("cf_errors_today") or 0),
                "cf_subrequests_today": int(rt.get("cf_subrequests_today") or 0),
                "cf_synced_at": rt.get("cf_synced_at") or 0.0,
                "local_dispatches_today": int(rt.get("local_dispatches_today") or 0),
                "latency_ms": rt.get("latency_ms"),
                "last_check": rt.get("last_check") or 0.0,
                "cooldown_left_sec": cooldown_left,
                "last_error": rt.get("last_error", ""),
            })

        total_left = max(0, total_limit - total_used)
        total_used_pct = round(min(100.0, (total_used / max(1, total_limit)) * 100.0), 1) if total_limit else 0.0
        total_left_pct = round(max(0.0, 100.0 - total_used_pct), 1) if total_limit else 0.0

        fallback_url = self.get_portal_url()

        return {
            "enabled": bool(self._cfg.get("enabled")),
            "strategy": self._cfg.get("strategy", "least_used"),
            "stream_mode": self.get_stream_mode(),
            "portal_url": str(self._cfg.get("portal_url") or ""),
            "pinned_worker_id": str(self._cfg.get("pinned_worker_id") or ""),
            "strategies": list(VALID_STRATEGIES),
            "allow_split_stitch": bool(self._cfg.get("allow_split_stitch", True)),
            "chunk_window_mb": int(self._cfg.get("chunk_window_mb") or 16),
            "features": dict(self._cfg.get("features") or {}),
            "utc_day": _utc_day_str(now_utc),
            "resets_in_sec": resets_in_sec,
            "resets_in_str": resets_in_str,
            "total_workers": len(worker_views),
            "healthy_workers": healthy_count,
            "eligible_workers": eligible_count,
            "using_server_fallback": (not self._cfg.get("enabled")) or eligible_count == 0,
            "fallback_url": fallback_url,
            "total_used": total_used,
            "total_limit": total_limit,
            "total_safe_limit": total_safe_limit,
            "total_left": total_left,
            "total_used_pct": total_used_pct,
            "total_left_pct": total_left_pct,
            "workers": worker_views,
        }


WORKER_POOL = WorkerPoolManager()

builtins.WORKER_POOL = WORKER_POOL
builtins.pick_offload_worker = WORKER_POOL.pick_worker
builtins.build_worker_http_url = WORKER_POOL.build_http_stream_url
builtins.build_worker_virtual_url = WORKER_POOL.build_virtual_stream_url
builtins.build_worker_tg_url = WORKER_POOL.build_tg_stream_url
builtins.build_worker_bg_url = WORKER_POOL.build_bg_proxy_url
