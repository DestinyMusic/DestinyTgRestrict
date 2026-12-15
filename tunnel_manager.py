import asyncio
import atexit
import builtins
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import tarfile
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger("tunnel_manager")

VALID_PROVIDERS = (
    "cloudflare_quick",
    "cloudflare_named",
    "tailscale_funnel",
    "ngrok",
    "custom",
)
VALID_CF_PROTOCOLS = ("auto", "http2", "quic")
VALID_TAILSCALE_PORTS = (443, 8443, 10000)

_ANSI_RX = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TRYCF_RX = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com\b")
_NGROK_RX = re.compile(r"https://[a-zA-Z0-9.-]+\.ngrok(?:-[a-z]+)?\.(?:io|app|dev|free)\b")
_FATAL_AUTH_PATTERNS = (
    "invalid tunnel token",
    "provided tunnel token is not valid",
    "authentication failed",
    "err_ngrok_105",
    "err_ngrok_107",
    "err_ngrok_108",
    "err_ngrok_4018",
)
_FATAL_CONFIG_PATTERNS = (
    "token is missing",
    "authtoken is missing",
    "custom https domain url",
    "unsupported tunnel provider",
    "requires the host 'tailscaled'",
)


def _detect_linux_arch() -> str:
    m = platform.machine().lower()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    if m.startswith("arm"):
        return "arm"
    if m in ("i386", "i686", "x86"):
        return "386"
    return "amd64"


def _safe_int(val, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def normalize_public_url(raw: str, require_https: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = f"https://{val}"
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")
    if require_https and parsed.scheme != "https":
        raise ValueError("URL must use https://")
    if not parsed.netloc or any(c.isspace() for c in val) or "@" in parsed.netloc:
        raise ValueError("Invalid URL hostname")
    clean_path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


def detect_env_server_url(port: int = 8080) -> str:
    """Auto-detects host/cloud URL when no manual fallback URL is saved."""
    for env_key in ("RENDER_EXTERNAL_URL", "PUBLIC_URL", "BASE_URL", "WEB_URL"):
        v = (os.environ.get(env_key) or "").strip().rstrip("/")
        if v.startswith(("http://", "https://")):
            return v
    for domain_key in ("KOYEB_PUBLIC_DOMAIN", "SPACE_HOST", "RAILWAY_PUBLIC_DOMAIN"):
        d = (os.environ.get(domain_key) or "").strip().rstrip("/")
        if d:
            return d if d.startswith(("http://", "https://")) else f"https://{d}"
    return f"http://127.0.0.1:{int(port or 8080)}"


class TunnelManager:
    """
    Production-grade HTTPS tunnel & proxy manager with:
      - Master ON/OFF toggle + single-active-provider switching
      - Authoritative 1.1.1.1 DoH + edge route verification (avoids NXDOMAIN cache poisoning)
      - Automatic QUIC -> HTTP2 fallback for restricted networks/containers
      - Process-group isolation, pipe draining, token redaction & self-healing watchdog
      - MongoDB persistence (`db.db.config`, `_id="tunnel_settings"`)
    """

    CONFIG_DOC_ID = "tunnel_settings"
    HEALTH_CHECK_INTERVAL = 45.0
    HEALTH_FAIL_THRESHOLD = 3

    def __init__(self):
        self._lock = asyncio.Lock()
        self._db = None
        self._port = 8080
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._shutting_down = False
        self._manual_stop = False

        self._status = "off"  # off | installing | starting | running | reconnecting | error
        self._live_url = ""
        self._last_error = ""
        self._started_at = 0.0
        self._restart_count = 0
        self._logs = deque(maxlen=80)
        self._url_listeners: list[Callable] = []
        self._active_tailscale_port: Optional[int] = None

        self._bin_dir = self._pick_executable_bin_dir()

        self._cfg = {
            "enabled": False,
            "provider": "cloudflare_quick",
            "cf_tunnel_token": "",
            "cf_protocol": "auto",
            "ngrok_authtoken": "",
            "tailscale_port": 443,
            "auto_sync_media": True,
            "fallback_server_url": "",
            "url_overrides": {p: "" for p in VALID_PROVIDERS},
        }

        atexit.register(self._atexit_kill)

    def _pick_executable_bin_dir(self) -> Path:
        candidates = [
            Path.cwd() / ".bin",
            Path.home() / ".local" / "bin",
            Path("/tmp/destiny_bin"),
        ]
        for cand in candidates:
            probe = cand / f".exec_probe_{uuid.uuid4().hex[:6]}.sh"
            try:
                cand.mkdir(parents=True, exist_ok=True)
                probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(probe, 0o755)
                if os.access(probe, os.X_OK):
                    return cand
            except Exception:
                continue
            finally:
                probe.unlink(missing_ok=True)
        return Path.cwd()

    def _scrub(self, text: str) -> str:
        out = _ANSI_RX.sub("", str(text or ""))
        for secret_key in ("cf_tunnel_token", "ngrok_authtoken"):
            sec = self._cfg.get(secret_key) or ""
            if sec and len(sec) >= 6:
                out = out.replace(sec, "***")
        out = re.sub(
            r"(?i)\b(token|authtoken|authorization)\b(\s*[:=]\s*)([^\s\"',;]{6,})",
            r"\1\2***",
            out,
        )
        return out[:360]

    def _push_log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self._logs.append(f"[{ts}] {self._scrub(msg)}")

    def register_url_listener(self, callback: Callable):
        if callback not in self._url_listeners:
            self._url_listeners.append(callback)

    def _signal_proc_group(self, proc: asyncio.subprocess.Process, sig: int):
        if not proc or proc.returncode is not None:
            return
        try:
            if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                pgid = os.getpgid(proc.pid)
                if pgid == proc.pid:
                    os.killpg(pgid, sig)
                    return
            proc.send_signal(sig)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _atexit_kill(self):
        proc = self._proc
        if proc and proc.returncode is None:
            self._signal_proc_group(proc, signal.SIGTERM)

    # ------------------------------------------------------------------
    # URL Resolution & Media Sync
    # ------------------------------------------------------------------
    def get_fallback_url(self, request=None) -> str:
        saved = (self._cfg.get("fallback_server_url") or "").strip().rstrip("/")
        if saved:
            return saved
        env_url = detect_env_server_url(self._port)
        if not env_url.startswith("http://127.0.0.1"):
            return env_url
        if request is not None:
            try:
                proto = (
                    request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
                    or ("https" if request.secure else "http")
                )
                host = (request.headers.get("X-Forwarded-Host") or request.host or "").strip()
                if host:
                    return f"{proto}://{host}".rstrip("/")
            except Exception:
                pass
        return env_url

    def get_override_url(self, provider: Optional[str] = None) -> str:
        prov = provider or self._cfg.get("provider") or "cloudflare_quick"
        overrides = self._cfg.get("url_overrides") or {}
        return str(overrides.get(prov) or "").strip().rstrip("/")

    def get_effective_url(self, fallback: str = "", request=None) -> str:
        if self._cfg.get("enabled"):
            override = self.get_override_url()
            if override:
                return override
            if self._live_url:
                return self._live_url.rstrip("/")
        if fallback:
            return str(fallback).strip().rstrip("/")
        return self.get_fallback_url(request=request)

    async def _notify_url_changed(self):
        effective = self.get_effective_url()
        builtins.ACTIVE_TUNNEL_URL = effective if self._cfg.get("enabled") else ""

        if self._cfg.get("auto_sync_media", True):
            for state_name in ("MUSIC_STATE", "VIDEO_STATE"):
                st = getattr(builtins, state_name, None)
                if isinstance(st, dict):
                    st["tunnel_effective_url"] = effective if self._cfg.get("enabled") else ""
                    if "public_url" in st and effective:
                        st["public_url"] = effective

        for cb in list(self._url_listeners):
            try:
                res = cb(effective, bool(self._cfg.get("enabled")))
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                logger.warning(f"[Tunnel] URL listener error: {exc}")

    # ------------------------------------------------------------------
    # MongoDB Persistence
    # ------------------------------------------------------------------
    async def load_config(self):
        if self._db is None:
            return
        try:
            doc = await self._db.db.config.find_one({"_id": self.CONFIG_DOC_ID})
            if isinstance(doc, dict):
                self._cfg["enabled"] = bool(doc.get("enabled", False))
                prov = str(doc.get("provider") or "cloudflare_quick")
                self._cfg["provider"] = prov if prov in VALID_PROVIDERS else "cloudflare_quick"
                self._cfg["cf_tunnel_token"] = str(doc.get("cf_tunnel_token") or "").strip()
                cf_proto = str(doc.get("cf_protocol") or "auto").lower()
                self._cfg["cf_protocol"] = cf_proto if cf_proto in VALID_CF_PROTOCOLS else "auto"
                self._cfg["ngrok_authtoken"] = str(doc.get("ngrok_authtoken") or "").strip()
                ts_port = _safe_int(doc.get("tailscale_port"), 443)
                self._cfg["tailscale_port"] = ts_port if ts_port in VALID_TAILSCALE_PORTS else 443
                self._cfg["auto_sync_media"] = bool(doc.get("auto_sync_media", True))
                self._cfg["fallback_server_url"] = str(doc.get("fallback_server_url") or "").strip().rstrip("/")
                raw_ov = doc.get("url_overrides") if isinstance(doc.get("url_overrides"), dict) else {}
                self._cfg["url_overrides"] = {
                    p: str(raw_ov.get(p) or "").strip().rstrip("/") for p in VALID_PROVIDERS
                }
        except Exception as exc:
            logger.warning(f"[Tunnel] Failed to load MongoDB config: {exc}")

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
            logger.warning(f"[Tunnel] Failed to persist config: {exc}")

    # ------------------------------------------------------------------
    # Binary Locator & Auto-Installer
    # ------------------------------------------------------------------
    def _find_binary(self, name: str) -> Optional[str]:
        local_bin = self._bin_dir / name
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            return str(local_bin)
        return shutil.which(name)

    def get_binaries_status(self) -> dict:
        return {
            "cloudflared": bool(self._find_binary("cloudflared")),
            "ngrok": bool(self._find_binary("ngrok")),
            "tailscale": bool(self._find_binary("tailscale")),
            "bin_dir": str(self._bin_dir),
            "arch": _detect_linux_arch(),
        }

    async def ensure_binary(self, name: str) -> str:
        existing = self._find_binary(name)
        if existing:
            return existing

        if platform.system().lower() != "linux":
            raise RuntimeError(f"Auto-install only supports Linux. Install '{name}' manually in PATH.")

        arch = _detect_linux_arch()
        if name == "cloudflared":
            url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
            return await self._download_raw_binary(name, url)

        if name == "ngrok":
            if arch not in ("amd64", "arm64", "arm", "386"):
                raise RuntimeError(f"Unsupported architecture '{arch}' for ngrok.")
            url = f"https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-{arch}.tgz"
            return await self._download_tgz_binary(name, url)

        if name == "tailscale":
            raise RuntimeError(
                "Tailscale requires the host 'tailscaled' daemon. Install & sign in on the host OS first."
            )

        raise RuntimeError(f"Unknown binary: {name}")

    @staticmethod
    def _verify_elf_binary(path: Path, name: str):
        size = path.stat().st_size
        if size < 500_000:
            raise RuntimeError(f"Downloaded {name} binary looks incomplete ({size} bytes).")
        with open(path, "rb") as f:
            magic = f.read(4)
        if magic != b"\x7fELF":
            raise RuntimeError(f"Downloaded {name} is not a valid Linux ELF executable.")

    async def _download_raw_binary(self, name: str, url: str) -> str:
        dest = self._bin_dir / name
        tmp = self._bin_dir / f".{name}.tmp.{uuid.uuid4().hex[:8]}"
        self._push_log(f"Downloading {name} ({_detect_linux_arch()})...")
        timeout = aiohttp.ClientTimeout(total=120, connect=20)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Download failed for {name}: HTTP {resp.status}")
                    total = 0
                    with open(tmp, "wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            f.write(chunk)
                            total += len(chunk)
            self._verify_elf_binary(tmp, name)
            os.chmod(tmp, 0o755)
            os.replace(tmp, dest)
            self._push_log(f"Installed {name} -> {dest} ({total / (1024 * 1024):.1f} MB)")
            return str(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    async def _download_tgz_binary(self, name: str, url: str) -> str:
        dest = self._bin_dir / name
        tag = uuid.uuid4().hex[:8]
        tgz_tmp = self._bin_dir / f".{name}.tgz.{tag}"
        bin_tmp = self._bin_dir / f".{name}.tmp.{tag}"
        self._push_log(f"Downloading {name} archive ({_detect_linux_arch()})...")
        timeout = aiohttp.ClientTimeout(total=120, connect=20)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Download failed for {name}: HTTP {resp.status}")
                    with open(tgz_tmp, "wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            f.write(chunk)

            def _extract_sync():
                with tarfile.open(tgz_tmp, "r:gz") as tf:
                    member = next(
                        (m for m in tf.getmembers() if m.isfile() and Path(m.name).name == name),
                        None,
                    )
                    if not member:
                        raise RuntimeError(f"Archive did not contain '{name}' binary.")
                    src = tf.extractfile(member)
                    if src is None:
                        raise RuntimeError(f"Failed to read '{name}' from archive.")
                    with open(bin_tmp, "wb") as out_f:
                        shutil.copyfileobj(src, out_f)

            await asyncio.to_thread(_extract_sync)
            self._verify_elf_binary(bin_tmp, name)
            os.chmod(bin_tmp, 0o755)
            os.replace(bin_tmp, dest)
            self._push_log(f"Installed {name} -> {dest}")
            return str(dest)
        except Exception:
            bin_tmp.unlink(missing_ok=True)
            raise
        finally:
            tgz_tmp.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Process Lifecycle & Subprocess Cleanup
    # ------------------------------------------------------------------
    async def _terminate_proc(self, cancel_watchdog: bool = True):
        if cancel_watchdog:
            wd = self._watchdog_task
            self._watchdog_task = None
            if wd and not wd.done() and wd is not asyncio.current_task():
                wd.cancel()
                try:
                    await wd
                except (asyncio.CancelledError, Exception):
                    pass

        if self._active_tailscale_port is not None:
            ts_bin = self._find_binary("tailscale")
            ts_port = self._active_tailscale_port
            self._active_tailscale_port = None
            if ts_bin:
                try:
                    p = await asyncio.create_subprocess_exec(
                        ts_bin, "funnel", f"--https={ts_port}", "off",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(p.wait(), timeout=6.0)
                    self._push_log(f"Disabled Tailscale Funnel on port {ts_port}.")
                except Exception as exc:
                    self._push_log(f"Tailscale off warning: {exc}")

        proc = self._proc
        self._proc = None
        if proc and proc.returncode is None:
            self._signal_proc_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._signal_proc_group(proc, signal.SIGKILL)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    pass
            except Exception:
                pass

        rd = self._reader_task
        self._reader_task = None
        if rd and not rd.done() and rd is not asyncio.current_task():
            rd.cancel()
            try:
                await rd
            except (asyncio.CancelledError, Exception):
                pass

    async def _drain_stream(self, proc: asyncio.subprocess.Process, on_line: Optional[Callable] = None):
        stream = proc.stdout
        if not stream:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = _ANSI_RX.sub("", raw.decode("utf-8", errors="replace")).strip()
                if not line:
                    continue
                self._push_log(line)
                if on_line:
                    try:
                        on_line(line)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._push_log(f"Log reader stopped: {exc}")

    # ------------------------------------------------------------------
    # DNS & Edge Readiness Helpers (Avoids Local NXDOMAIN Cache Poisoning)
    # ------------------------------------------------------------------
    async def _check_doh_resolved(self, session: aiohttp.ClientSession, hostname: str) -> bool:
        """Queries Cloudflare 1.1.1.1 DoH directly so poisoned ISP/local DNS caches cannot mask propagation."""
        try:
            async with session.get(
                "https://1.1.1.1/dns-query",
                params={"name": hostname, "type": "A"},
                headers={"Accept": "application/dns-json"},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    return data.get("Status") == 0 and bool(data.get("Answer"))
        except Exception:
            pass
        return False

    async def _verify_quick_tunnel_ready(
        self, proc: asyncio.subprocess.Process, tunnel_url: str, max_wait: float = 30.0
    ):
        host_only = urlparse(tunnel_url).hostname or ""
        if not host_only:
            raise RuntimeError("Invalid trycloudflare.com URL parsed from output.")

        # Initial grace delay BEFORE touching local OS resolver to avoid caching an early NXDOMAIN
        self._push_log(f"Waiting for Cloudflare DNS & edge route ({host_only})...")
        await asyncio.sleep(2.5)

        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + max_wait
        doh_ok = False
        local_dns_ok = False
        edge_ok = False

        timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    raise RuntimeError(f"cloudflared exited during DNS verification (code {proc.returncode}).")

                if not doh_ok:
                    doh_ok = await self._check_doh_resolved(session, host_only)

                if doh_ok and not local_dns_ok:
                    try:
                        await loop.getaddrinfo(host_only, 443, type=socket.SOCK_STREAM)
                        local_dns_ok = True
                    except OSError:
                        local_dns_ok = False

                if local_dns_ok:
                    try:
                        async with session.head(tunnel_url, allow_redirects=False) as resp:
                            # 530 = Cloudflare Argo Tunnel edge route not yet registered
                            if resp.status != 530:
                                edge_ok = True
                                break
                    except Exception:
                        pass
                elif doh_ok and (deadline - time.monotonic()) < 12.0:
                    # 1.1.1.1 already resolves the record; local/ISP resolver likely cached an early NXDOMAIN
                    edge_ok = True
                    break

                await asyncio.sleep(1.5)

        if not doh_ok and not local_dns_ok:
            raise RuntimeError(
                f"DNS for {host_only} did not propagate within {int(max_wait)}s. "
                "Check outbound network or switch to HTTP2 / ngrok."
            )

        if doh_ok and not local_dns_ok:
            self._push_log(
                f"DNS live on 1.1.1.1 for {host_only}; local DNS still caching NXDOMAIN "
                "(wait ~60s for local cache expiry or set device DNS to 1.1.1.1)."
            )
        elif not edge_ok:
            self._push_log(f"DNS resolved for {host_only}; edge route still warming up.")

    # ------------------------------------------------------------------
    # Provider Launchers
    # ------------------------------------------------------------------
    async def _start_locked(self, _from_watchdog: bool = False):
        self._shutting_down = False
        self._manual_stop = False
        await self._terminate_proc(cancel_watchdog=not _from_watchdog)

        if not self._cfg.get("enabled"):
            self._status = "off"
            self._live_url = ""
            self._last_error = ""
            self._started_at = 0.0
            await self._notify_url_changed()
            return

        provider = self._cfg.get("provider", "cloudflare_quick")
        self._live_url = ""
        self._last_error = ""
        self._status = "starting"

        try:
            if provider == "custom":
                ov = self.get_override_url("custom")
                if not ov:
                    raise RuntimeError("Enter your custom HTTPS domain URL first.")
                self._live_url = ov
                self._status = "running"
                self._started_at = time.time()
                self._push_log(f"Custom HTTPS domain active: {ov}")
                await self._notify_url_changed()
                return

            if provider == "cloudflare_quick":
                await self._launch_cloudflare_quick()
            elif provider == "cloudflare_named":
                await self._launch_cloudflare_named()
            elif provider == "ngrok":
                await self._launch_ngrok()
            elif provider == "tailscale_funnel":
                await self._launch_tailscale_funnel()
            else:
                raise RuntimeError(f"Unsupported tunnel provider: {provider}")

            self._started_at = time.time()
            self._status = "running"
            await self._notify_url_changed()

            if self._proc is not None:
                self._watchdog_task = asyncio.create_task(self._watchdog_loop(provider))

        except Exception as exc:
            self._last_error = self._scrub(str(exc))
            self._status = "error"
            self._live_url = ""
            self._push_log(f"ERROR ({provider}): {self._last_error}")
            logger.warning(f"[Tunnel] Provider '{provider}' failed: {self._last_error}")
            await self._terminate_proc(cancel_watchdog=not _from_watchdog)
            await self._notify_url_changed()

    async def _run_cf_quick_once(self, cf_bin: str, proto: str, reg_timeout: float) -> str:
        self._live_url = ""
        cmd = [
            cf_bin, "tunnel", "--no-autoupdate",
            "--protocol", proto,
            "--url", f"http://127.0.0.1:{self._port}",
        ]
        url_event = asyncio.Event()
        reg_event = asyncio.Event()

        def _on_line(line: str):
            low = line.lower()
            m = _TRYCF_RX.search(line)
            if m and not self._live_url:
                self._live_url = m.group(0).rstrip("/")
                url_event.set()
            if "registered tunnel connection" in low or "connection registered" in low:
                reg_event.set()

        self._push_log(f"Starting Cloudflare Quick Tunnel on 127.0.0.1:{self._port} (protocol={proto})...")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        self._proc = proc
        self._reader_task = asyncio.create_task(self._drain_stream(proc, _on_line))

        deadline = time.monotonic() + reg_timeout
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                raise RuntimeError(f"cloudflared exited early (code {proc.returncode}). Check tunnel logs.")
            if url_event.is_set() and reg_event.is_set():
                return self._live_url
            await asyncio.sleep(0.35)

        if not self._live_url:
            raise RuntimeError(f"Timed out waiting for trycloudflare.com URL ({int(reg_timeout)}s).")
        if not reg_event.is_set():
            raise TimeoutError(f"Quick tunnel URL generated, but edge registration stalled on protocol={proto}.")
        return self._live_url

    async def _launch_cloudflare_quick(self):
        self._status = "installing"
        cf_bin = await self.ensure_binary("cloudflared")
        self._status = "starting"

        proto = self._cfg.get("cf_protocol") or "auto"
        try:
            # Give 'auto' 15s to register; if UDP/QUIC is blocked, fail over cleanly to HTTP2
            wait_sec = 15.0 if proto == "auto" else 28.0
            tunnel_url = await self._run_cf_quick_once(cf_bin, proto, wait_sec)
        except TimeoutError as exc:
            if proto != "auto":
                raise RuntimeError(str(exc))
            self._push_log("QUIC/auto edge handshake stalled; falling back to HTTP2...")
            await self._terminate_proc(cancel_watchdog=False)
            tunnel_url = await self._run_cf_quick_once(cf_bin, "http2", 25.0)

        await self._verify_quick_tunnel_ready(self._proc, tunnel_url, max_wait=30.0)
        self._push_log(f"Cloudflare Quick Tunnel ready: {tunnel_url}")

    async def _launch_cloudflare_named(self):
        token = (self._cfg.get("cf_tunnel_token") or "").strip()
        if not token:
            raise RuntimeError("Cloudflare Named Tunnel token is missing. Paste your tunnel token first.")

        self._status = "installing"
        cf_bin = await self.ensure_binary("cloudflared")
        self._status = "starting"

        proto = self._cfg.get("cf_protocol") or "auto"
        cmd = [cf_bin, "tunnel", "--no-autoupdate", "--protocol", proto, "run"]
        env = {**os.environ, "TUNNEL_TOKEN": token}

        ready_event = asyncio.Event()
        fatal_msg = {"text": ""}

        def _on_line(line: str):
            low = line.lower()
            if "registered tunnel connection" in low or "connection registered" in low:
                ready_event.set()
            elif any(p in low for p in _FATAL_AUTH_PATTERNS):
                fatal_msg["text"] = line
                ready_event.set()

        self._push_log(f"Starting Cloudflare Named Tunnel (protocol={proto})...")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        self._proc = proc
        self._reader_task = asyncio.create_task(self._drain_stream(proc, _on_line))

        wait_proc = asyncio.create_task(proc.wait())
        wait_ready = asyncio.create_task(ready_event.wait())
        try:
            await asyncio.wait(
                {wait_proc, wait_ready}, timeout=30.0, return_when=asyncio.FIRST_COMPLETED
            )
            if fatal_msg["text"]:
                raise RuntimeError(f"Invalid Cloudflare Tunnel token: {fatal_msg['text']}")
            if proc.returncode is not None:
                raise RuntimeError(f"cloudflared exited early (code {proc.returncode}). Verify your tunnel token.")
            ov = self.get_override_url("cloudflare_named")
            self._live_url = ov
            if ready_event.is_set():
                self._push_log(
                    "Cloudflare Named Tunnel connected"
                    + (f": {ov}" if ov else " (set your public hostname via Change URL).")
                )
            else:
                self._push_log("Cloudflare Named Tunnel process started (connecting to edge...).")
        finally:
            for t in (wait_proc, wait_ready):
                if not t.done():
                    t.cancel()

    async def _launch_ngrok(self):
        token = (self._cfg.get("ngrok_authtoken") or "").strip()
        if not token:
            raise RuntimeError("ngrok authtoken is missing. Paste your ngrok token first.")

        self._status = "installing"
        ng_bin = await self.ensure_binary("ngrok")
        self._status = "starting"

        cmd = [ng_bin, "http", f"http://127.0.0.1:{self._port}", "--log=stdout"]
        ov = self.get_override_url("ngrok")
        if ov:
            cmd.extend(["--url", ov])

        env = {**os.environ, "NGROK_AUTHTOKEN": token}
        found_event = asyncio.Event()
        fatal_msg = {"text": ""}

        def _on_line(line: str):
            low = line.lower()
            if any(p in low for p in _FATAL_AUTH_PATTERNS):
                fatal_msg["text"] = line
                found_event.set()
                return
            m = _NGROK_RX.search(line)
            if m and not self._live_url:
                self._live_url = m.group(0).rstrip("/")
                found_event.set()

        self._push_log(f"Starting ngrok tunnel on 127.0.0.1:{self._port}...")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        self._proc = proc
        self._reader_task = asyncio.create_task(self._drain_stream(proc, _on_line))

        deadline = time.monotonic() + 25.0
        timeout = aiohttp.ClientTimeout(total=2)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while time.monotonic() < deadline:
                if fatal_msg["text"]:
                    raise RuntimeError(f"ngrok auth failed: {fatal_msg['text']}")
                if proc.returncode is not None:
                    raise RuntimeError(f"ngrok exited early (code {proc.returncode}). Check tunnel logs.")
                if self._live_url:
                    break
                try:
                    async with session.get("http://127.0.0.1:4040/api/tunnels") as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            for tun in data.get("tunnels") or []:
                                pu = str(tun.get("public_url") or "")
                                if pu.startswith("https://"):
                                    self._live_url = pu.rstrip("/")
                                    break
                except Exception:
                    pass
                if self._live_url:
                    break
                await asyncio.sleep(0.6)

        if not self._live_url:
            if ov:
                self._live_url = ov
            else:
                raise RuntimeError("Timed out waiting for ngrok HTTPS URL (25s).")
        self._push_log(f"ngrok tunnel ready: {self._live_url}")

    async def _launch_tailscale_funnel(self):
        ts_bin = await self.ensure_binary("tailscale")
        ts_port = int(self._cfg.get("tailscale_port") or 443)
        if ts_port not in VALID_TAILSCALE_PORTS:
            ts_port = 443

        self._push_log(f"Enabling Tailscale Funnel (HTTPS :{ts_port} -> 127.0.0.1:{self._port})...")
        cmd = [ts_bin, "funnel", "--bg", f"--https={ts_port}", f"http://127.0.0.1:{self._port}"]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        out_txt = _ANSI_RX.sub("", out.decode("utf-8", errors="replace")).strip()
        if out_txt:
            for ln in out_txt.splitlines()[-5:]:
                self._push_log(ln)
        if proc.returncode != 0:
            raise RuntimeError(out_txt or f"tailscale funnel failed (exit {proc.returncode}).")

        self._active_tailscale_port = ts_port

        url = ""
        try:
            st_proc = await asyncio.create_subprocess_exec(
                ts_bin, "status", "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            st_out, _ = await asyncio.wait_for(st_proc.communicate(), timeout=8.0)
            st_data = json.loads(st_out.decode("utf-8", errors="replace"))
            dns_name = str((st_data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
            if dns_name:
                url = f"https://{dns_name}" if ts_port == 443 else f"https://{dns_name}:{ts_port}"
        except Exception:
            pass

        if not url:
            m = re.search(r"https://[a-zA-Z0-9.-]+\.ts\.net(?::\d+)?", out_txt)
            if m:
                url = m.group(0).rstrip("/")

        self._live_url = url or self.get_override_url("tailscale_funnel")
        self._push_log(f"Tailscale Funnel active: {self._live_url or 'enabled'}")

    # ------------------------------------------------------------------
    # Self-Healing Watchdog + Periodic Tunnel Health Check
    # ------------------------------------------------------------------
    async def _probe_tunnel_health(self, expected_provider: str) -> bool:
        """Returns False only when an active HTTP-based tunnel clearly stops responding."""
        if expected_provider == "ngrok":
            try:
                timeout = aiohttp.ClientTimeout(total=3.0)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    async with s.get("http://127.0.0.1:4040/api/tunnels") as r:
                        if r.status == 200:
                            data = await r.json(content_type=None)
                            return bool(data.get("tunnels"))
            except Exception:
                return False
        if expected_provider == "cloudflare_quick" and self._live_url:
            host_only = urlparse(self._live_url).hostname or ""
            if not host_only:
                return True
            try:
                timeout = aiohttp.ClientTimeout(total=5.0)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    if not await self._check_doh_resolved(s, host_only):
                        return False
            except Exception:
                pass
        return True

    async def _watchdog_loop(self, expected_provider: str):
        consecutive_failures = 0
        health_failures = 0
        try:
            while not self._shutting_down and not self._manual_stop:
                if not self._cfg.get("enabled") or self._cfg.get("provider") != expected_provider:
                    return

                proc = self._proc
                if proc is not None and proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=self.HEALTH_CHECK_INTERVAL)
                    except asyncio.TimeoutError:
                        # Process is still alive; verify tunnel hasn't silently died
                        healthy = await self._probe_tunnel_health(expected_provider)
                        if healthy:
                            health_failures = 0
                            continue
                        health_failures += 1
                        if health_failures < self.HEALTH_FAIL_THRESHOLD:
                            continue
                        self._push_log(
                            f"{expected_provider} failed {health_failures} health checks; forcing restart..."
                        )
                        health_failures = 0
                        async with self._lock:
                            await self._terminate_proc(cancel_watchdog=False)

                if self._shutting_down or self._manual_stop or not self._cfg.get("enabled"):
                    return
                if self._cfg.get("provider") != expected_provider:
                    return

                recent_logs = "\n".join(list(self._logs)[-12:]).lower()
                err_low = (self._last_error or "").lower()
                if any(p in recent_logs or p in err_low for p in _FATAL_AUTH_PATTERNS + _FATAL_CONFIG_PATTERNS):
                    self._status = "error"
                    self._live_url = ""
                    await self._notify_url_changed()
                    return

                alive_for = time.time() - self._started_at if self._started_at else 0.0
                consecutive_failures = 1 if alive_for >= 45.0 else (consecutive_failures + 1)
                backoff = min(60, 5 * (2 ** min(consecutive_failures - 1, 4)))

                exit_info = f"code {proc.returncode}" if (proc and proc.returncode is not None) else "disconnected"
                self._status = "reconnecting"
                self._last_error = f"{expected_provider} ({exit_info}); retrying in {backoff}s..."
                self._push_log(self._last_error)
                await self._notify_url_changed()
                await asyncio.sleep(backoff)

                if self._shutting_down or self._manual_stop or not self._cfg.get("enabled"):
                    return

                async with self._lock:
                    if not self._cfg.get("enabled") or self._cfg.get("provider") != expected_provider:
                        return
                    self._restart_count += 1
                    await self._start_locked(_from_watchdog=True)
                    if self._proc is not None:
                        return  # Fresh watchdog spawned by _start_locked
                    # If _start_locked failed, loop continues and backs off again instead of dying
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Public Control API
    # ------------------------------------------------------------------
    async def init_and_boot(self, db, port: int):
        async with self._lock:
            self._shutting_down = False
            self._db = db
            self._port = int(port or 8080)
            await self.load_config()
            if self._cfg.get("enabled"):
                await self._start_locked()
            else:
                await self._notify_url_changed()

    async def stop(self):
        self._shutting_down = True
        self._manual_stop = True
        async with self._lock:
            await self._terminate_proc()
            self._status = "off"
            self._live_url = ""
            await self._notify_url_changed()

    async def set_enabled(self, enabled: bool, provider: Optional[str] = None) -> dict:
        async with self._lock:
            if provider is not None:
                if provider not in VALID_PROVIDERS:
                    raise ValueError(f"Unsupported provider: {provider}")
                self._cfg["provider"] = provider
            self._cfg["enabled"] = bool(enabled)
            self._manual_stop = not self._cfg["enabled"]
            if self._cfg["enabled"]:
                self._shutting_down = False
            await self.save_config()
            if self._cfg["enabled"]:
                await self._start_locked()
            else:
                await self._terminate_proc()
                self._status = "off"
                self._live_url = ""
                self._last_error = ""
                self._started_at = 0.0
                self._push_log("Tunnel disabled — reverted to Direct Server URL fallback.")
                await self._notify_url_changed()
            return self.get_status()

    async def update_config(self, payload: dict) -> dict:
        async with self._lock:
            prev_provider = self._cfg["provider"]
            prev_enabled = self._cfg["enabled"]
            needs_restart = False

            if "provider" in payload and payload["provider"]:
                prov = str(payload["provider"]).strip()
                if prov not in VALID_PROVIDERS:
                    raise ValueError(f"Unsupported provider: {prov}")
                if prov != prev_provider:
                    needs_restart = True
                self._cfg["provider"] = prov

            if "enabled" in payload:
                self._cfg["enabled"] = bool(payload["enabled"])

            if "cf_protocol" in payload and payload["cf_protocol"]:
                proto = str(payload["cf_protocol"]).strip().lower()
                if proto not in VALID_CF_PROTOCOLS:
                    raise ValueError("cf_protocol must be auto, http2, or quic")
                if proto != self._cfg["cf_protocol"]:
                    needs_restart = True
                self._cfg["cf_protocol"] = proto

            if "tailscale_port" in payload and payload["tailscale_port"] is not None:
                tsp = _safe_int(payload["tailscale_port"], 443)
                if tsp not in VALID_TAILSCALE_PORTS:
                    raise ValueError("tailscale_port must be 443, 8443, or 10000")
                if tsp != self._cfg["tailscale_port"]:
                    needs_restart = True
                self._cfg["tailscale_port"] = tsp

            if "auto_sync_media" in payload:
                self._cfg["auto_sync_media"] = bool(payload["auto_sync_media"])

            if payload.get("clear_cf_token"):
                self._cfg["cf_tunnel_token"] = ""
                needs_restart = True
            elif str(payload.get("cf_tunnel_token") or "").strip():
                self._cfg["cf_tunnel_token"] = str(payload["cf_tunnel_token"]).strip()
                needs_restart = True

            if payload.get("clear_ngrok_token"):
                self._cfg["ngrok_authtoken"] = ""
                needs_restart = True
            elif str(payload.get("ngrok_authtoken") or "").strip():
                self._cfg["ngrok_authtoken"] = str(payload["ngrok_authtoken"]).strip()
                needs_restart = True

            if "fallback_server_url" in payload:
                raw_fb = str(payload.get("fallback_server_url") or "").strip()
                self._cfg["fallback_server_url"] = normalize_public_url(raw_fb) if raw_fb else ""

            if isinstance(payload.get("url_overrides"), dict):
                ov_map = dict(self._cfg["url_overrides"])
                for p, u in payload["url_overrides"].items():
                    if p in VALID_PROVIDERS:
                        raw_u = str(u or "").strip()
                        ov_map[p] = normalize_public_url(raw_u) if raw_u else ""
                if ov_map != self._cfg["url_overrides"] and self._cfg["provider"] in ("ngrok", "custom"):
                    needs_restart = True
                self._cfg["url_overrides"] = ov_map

            await self.save_config()

            apply_now = bool(payload.get("apply_now", True))
            if apply_now:
                if not self._cfg["enabled"]:
                    self._manual_stop = True
                    await self._terminate_proc()
                    self._status = "off"
                    self._live_url = ""
                    self._last_error = ""
                    self._started_at = 0.0
                    await self._notify_url_changed()
                elif (not prev_enabled) or needs_restart or self._status in ("off", "error"):
                    await self._start_locked()
                else:
                    await self._notify_url_changed()
            else:
                await self._notify_url_changed()

            return self.get_status()

    async def change_url(self, provider: Optional[str], raw_url: str) -> dict:
        """Sets or clears the Change URL override for any provider immediately."""
        async with self._lock:
            prov = str(provider or self._cfg["provider"]).strip()
            if prov not in VALID_PROVIDERS:
                raise ValueError(f"Unsupported provider: {prov}")
            cleaned = normalize_public_url(raw_url) if str(raw_url or "").strip() else ""
            self._cfg["url_overrides"][prov] = cleaned
            await self.save_config()

            if self._cfg["enabled"] and self._cfg["provider"] == prov:
                if prov == "custom":
                    if cleaned:
                        self._live_url = cleaned
                        self._status = "running"
                        self._last_error = ""
                    else:
                        self._live_url = ""
                        self._status = "error"
                        self._last_error = "Custom domain URL cleared."
                elif prov == "ngrok":
                    await self._start_locked()
                    return self.get_status()
                elif prov == "cloudflare_named":
                    self._live_url = cleaned
            self._push_log(f"Updated URL override for {prov}: {cleaned or '(auto-detect)'}")
            await self._notify_url_changed()
            return self.get_status()

    async def new_url(self) -> dict:
        """Explicit helper for 'New URL' button: clears quick-tunnel override and mints a fresh URL."""
        return await self.restart(clear_override=True)

    async def restart(self, clear_override: bool = False) -> dict:
        async with self._lock:
            dirty = False
            prov = self._cfg.get("provider", "cloudflare_quick")
            if not self._cfg.get("enabled"):
                self._cfg["enabled"] = True
                dirty = True
            if (clear_override or prov == "cloudflare_quick") and self._cfg["url_overrides"].get(prov):
                self._cfg["url_overrides"][prov] = ""
                dirty = True
            if dirty:
                await self.save_config()
            self._restart_count += 1
            await self._start_locked()
            return self.get_status()

    def get_status(self, request=None) -> dict:
        provider = self._cfg.get("provider", "cloudflare_quick")
        enabled = bool(self._cfg.get("enabled"))
        override_url = self.get_override_url(provider)
        fallback_url = self.get_fallback_url(request=request)
        effective_url = self.get_effective_url(request=request)
        uptime_sec = int(time.time() - self._started_at) if (self._status == "running" and self._started_at) else 0

        return {
            "enabled": enabled,
            "provider": provider,
            "providers": list(VALID_PROVIDERS),
            "status": self._status,
            "effective_url": effective_url,
            "live_url": self._live_url,
            "override_url": override_url,
            "fallback_url": fallback_url,
            "fallback_server_url_saved": self._cfg.get("fallback_server_url", ""),
            "using_fallback": (not enabled) or (effective_url == fallback_url and not override_url and not self._live_url),
            "auto_sync_media": bool(self._cfg.get("auto_sync_media", True)),
            "cf_protocol": self._cfg.get("cf_protocol", "auto"),
            "tailscale_port": int(self._cfg.get("tailscale_port") or 443),
            "cf_token_set": bool(self._cfg.get("cf_tunnel_token")),
            "ngrok_token_set": bool(self._cfg.get("ngrok_authtoken")),
            "url_overrides": dict(self._cfg.get("url_overrides") or {}),
            "binaries": self.get_binaries_status(),
            "uptime_sec": uptime_sec,
            "restart_count": self._restart_count,
            "last_error": self._last_error,
            "logs": list(self._logs)[-30:],
        }


TUNNEL_MANAGER = TunnelManager()


def get_effective_public_url(fallback: str = "", request=None) -> str:
    """Global helper usable by web/server.py, music_addon, video_addon, and Phase 2 worker_pool."""
    return TUNNEL_MANAGER.get_effective_url(fallback=fallback, request=request)


builtins.TUNNEL_MANAGER = TUNNEL_MANAGER
builtins.get_effective_public_url = get_effective_public_url
