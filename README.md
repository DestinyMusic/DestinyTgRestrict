---
title: Destiny TG Portal
emoji: ⚡
colorFrom: blue
colorTo: indigo
sdk: docker
pinned: false
app_port: 8080
---

<div align="center">

<!-- Animated Wave Banner -->
<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0b0f19,50:1e1b4b,100:0ea5e9&height=210&section=header&text=Destiny%20TG%20Portal&fontSize=48&fontColor=ffffff&fontAlignY=38&desc=Telegram%20Media%20Cloud%20%E2%80%A2%20Music%20%2B%20Stremio%20Servers%20%E2%80%A2%2024%2F7%20Automation&descAlignY=62&descSize=15&animation=fadeIn" width="100%" alt="Destiny TG Portal Banner" />

<!-- Animated Feature Ticker -->
<a href="https://github.com/DestinyMusic/DestinyTgRestrict">
  <img src="https://readme-typing-svg.demolab.com?font=Plus+Jakarta+Sans&weight=700&size=17&duration=2600&pause=900&color=38BDF8&center=true&vCenter=true&width=780&lines=Lossless+Music+Server+%E2%80%A2+Resonada,+OpenSubsonic,+WebDAV+%2B+BitChord;Stremio+%2B+Nuvio+Server+%E2%80%A2+Auto-Stitched+Splits+%2B+ZIP64+Streaming;Universal+Media+Theater+%E2%80%A2+WebGL+3D+Anaglyph+%2B+MKVToolNix+Editor;Liquid+Glass+PWA+%E2%80%A2+24/7+Live+Watchers+%2B+1-Click+Git+Branch+Updater" alt="Typing SVG" />
</a>

<br/>

<!-- Tech Stack Badges -->
<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11--3.14-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/MTProto-WZGram%203.1-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="WZGram" />
  <img src="https://img.shields.io/badge/Engine-aiohttp%20%2B%20uvloop-0EA5E9?style=for-the-badge&logo=aiohttp&logoColor=white" alt="aiohttp" />
  <img src="https://img.shields.io/badge/Database-MongoDB-47A248?style=for-the-badge&logo=mongodb&logoColor=white" alt="MongoDB" />
  <img src="https://img.shields.io/badge/Media-FFmpeg%20%7C%20MKVToolNix%20%7C%20SoX-10B981?style=for-the-badge&logo=ffmpeg&logoColor=white" alt="Media" />
  <img src="https://img.shields.io/badge/Deploy-Docker%20%7C%20Linux%20%7C%20Andronix-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Deploy" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPLv3-blue?style=for-the-badge&logo=gnu&logoColor=white" alt="GPL-3.0 License" /></a>
</p>

<p align="center">
  <a href="https://github.com/DestinyMusic"><img src="https://img.shields.io/badge/GitHub-DestinyMusic-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub" /></a>
  <a href="https://t.me/DestinyM66"><img src="https://img.shields.io/badge/Telegram-%40DestinyM66-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" /></a>
</p>

<!-- Quick Jump Navigation -->
<p align="center">
  <a href="#-dedicated-media-servers">Media Servers</a> •
  <a href="#-platform-capabilities">Features</a> •
  <a href="#-security--authentication">Security</a> •
  <a href="#-quick-deployment">Deploy</a> •
  <a href="#%EF%B8%8F-environment-configuration">Config</a> •
  <a href="#%EF%B8%8F-master-commands">Commands</a> •
  <a href="#-system-architecture">Architecture</a>
</p>

</div>

---

## 🎧 Dedicated Media Servers

Turn your Telegram channels, groups, and forum topics into zero-storage, high-speed streaming servers backed by parallel worker bot pools and MongoDB indexing.

### 🎵 Music Server (Hi-Res Lossless, DSD, Dolby Atmos & 360RA)

| Protocol | Compatible Clients | Highlights |
| :--- | :--- | :--- |
| **📂 WebDAV (HTTP / HTTPS)** | **Resonada**, Symfonium, Poweramp, Musicolet, Jellyfin (`rclone`) | 4-level auto-organized library (`Source → Codec/Quality Tier → Album → Track`), HTTP Basic Auth, byte-range streaming. |
| **🎧 OpenSubsonic / Subsonic** | **Resonada**, Symfonium, Feishin, Tempo, Amperfy | Full REST adapter with username + salted MD5 auth, artist/album/folder browsing, search, and cover art extraction. |
| **🎵 Addon Manifest** | **BitChord**, **Laya** | One-scan QR / manifest install with ISRC resolution, Atmos & Hi-Res tier badges, and 6 MB Fast-Start RAM caching. |
| **📜 M3U / M3U8 Playlist** | **Resonada**, VLC, mpv, foobar2000 | Direct playlist export grouped by source and audio quality tier. |

* **Zero-Download Archive Streaming:** Streams `STORED` and `DEFLATE` `.zip` / split `.zip.001` albums straight from Telegram without unpacking to disk.
* **Smart Tagging & Deduplication:** Sniffs FLAC/ALAC/MP4/DSF/ID3/APEv2 headers directly over MTProto, auto-decodes percent-encoded names, and removes lower-quality duplicates while preserving Dolby Atmos & `/keep` tracks.
* **Instant Backup & Restore:** One-click `.json.gz` MongoDB catalog export and restore.

---

### 🎬 Stremio Server (Movies, Series, Anime & Asian Dramas)

| Protocol | Compatible Clients | Highlights |
| :--- | :--- | :--- |
| **🎬 Stremio Addon** | **Stremio** *(Desktop, Mobile, TV)*, **Nuvio** | 1-click `stremio://` install, Nuvio Collection JSON, 6 live-previewable stream card styles (`GDrive 5.2`, `Light GDrive`, `Prism`, `Torrentio`, `Minimalistic`, `TorBox`). |
| **📂 WebDAV + NFO** | Infuse, VidHub, Kodi, Nova Player, VLC | Structured `Movies / Series / Anime / Asian Dramas` folders with auto-generated `movie.nfo` & `tvshow.nfo` files and HTTP Basic Auth. |
| **📜 M3U Playlist** | VLC, mpv, Kodi | Grouped video playlist with posters and episode tags. |

* **Zero-Key Metadata Engine:** Auto-matches posters, ratings, IMDb/Kitsu/AniList/MAL IDs via **Cinemeta, IMDb Suggest, AniList, Kitsu, Jikan, and MyDramaList** — with optional custom **TMDB, OMDb, and MAL** API keys.
* **Smart Auto-Catalogs:** Auto-generates rows for *Telugu, Tamil, Malayalam, Kannada, South Indian, Bollywood, Hollywood, K/C/J/Thai Dramas, Top Rated, Latest, and OTT networks*.
* **Seamless Multi-Part & ZIP64 Engine:** Auto-stitches split uploads (`.mkv.001`, `_part001.mkv`, `.zip.001`) into a single seekable HTTP 206 stream alongside sidecar `.srt`/`.vtt`/`.ass` subtitles.

---

## ⚡ Platform Capabilities

| Module | What It Does |
| :--- | :--- |
| **🔐 Bypass & Auto-Resume** | Extracts media from *Restrict Saving Content* chats via native MTProto byte-range streaming. Stateful MongoDB tracking resumes interrupted batch jobs automatically on restart. |
| **🤖 Isolated Bot Pools** | Splits auxiliary bots into **Stream/Editor Bots** (parallel chunk playback & remuxing) and **Task/Watcher Bots** (`/dl` & `/watch`) inside **Settings → Telegram & Bots**. |
| **👁️ 24/7 Live Watchers** | Monitors channels, forum topics, and Bot/User DMs in real time with a Catch-Up Engine, keyword include/exclude rules, tag cleanup, and custom thumbnails. |
| **🍿 Universal Media Theater** | Full-stack **PWA** with direct play, on-the-fly FFmpeg transcoding (`HEVC/DTS/TrueHD → H.264/AAC`), WebGL 3D Anaglyph shaders, synced `.lrc` lyrics, custom subtitles, and external player handoff (**VLC, MX, MPV, Infuse, Outplayer**). |
| **🛠️ Media Track Editor** | Powered by **MKVToolNix**, **FFmpeg**, and **7-Zip** — reorder/strip/extract tracks, inject external audio/subs, edit global metadata, unpack archives, and auto-split `>2 GB` / `>4 GB` uploads. |
| **📉 Forensic Audio DSP** | Generates **SoX + SciPy** spectrograms (`/spec`) with **LUFS**, **Dynamic Range (DR)**, Peak dBFS, and RMS analysis, plus full **MediaInfo** (`/mi`) reports. |
| **🎨 Liquid Glass Web Portal** | Categorized **Anime (Live Video) / Dark / Light** themes synced across every view, compact Liquid Glass dropdowns, customizable cross-device bottom navigation bar (1–6 slots), Android TV Anti-Lag mode, **3D Globe / 2D Atlas World Explorer**, filterable color-coded logs, and **Admin Panel with auto-loaded Git branch switcher**. |

---

## 🔒 Security & Authentication

* **Secret-Free WebDAV & OpenSubsonic Login:** Set custom **Username + Dedicated Media Password** in Music & Stremio Settings to switch endpoints to clean secret-free URLs (`/music/dav/`, `/music`, `/stremio/dav/`) — keeping secrets out of client logs (such as Resonada exports).
* **Brute-Force Protection:** Per-IP rate limiting automatically throttles repeated failed login attempts (`HTTP 429` / Subsonic error) across WebDAV and OpenSubsonic endpoints.
* **Hardened Web Portal:** `scrypt`-hashed dashboard passwords, `HttpOnly` SameSite cookies, HMAC-signed expiring external stream links, RBAC (`Admin` / `Sudo` / `User`), and automatic token/URL redaction in `bot.log`.
* **Never Commit Secrets:** Keep `API_HASH`, `BOT_TOKEN`, worker tokens, `DB_URI`, session strings, and cookie `.txt` files strictly inside your host's environment variables or a git-ignored `config.env`.

---

## 🚀 Quick Deployment

### ☁️ Option 1: Docker & Cloud Hosting
Built on `python:3.14-slim` with `ffmpeg`, `mkvtoolnix`, `sox`, `mediainfo`, and `p7zip` pre-installed on port `8080`.

**Supported Platforms:** ⚡ **Koyeb** • 🤗 **Hugging Face Spaces** *(Docker SDK)* • 🚀 **Render / Railway** • 🐳 **Oracle Cloud / Ubuntu VPS (`x86_64` & `aarch64`)**

```bash
docker build -t destiny-portal .
docker run -d --name destiny-portal --restart unless-stopped --env-file config.env -p 8080:8080 destiny-portal
```

---

### 💻 Option 2: Local Install (Linux VPS, Desktop & Android via Andronix)

> **📱 Android Tip:** Use **Termux + Andronix (Ubuntu / Debian)** so `mkvtoolnix`, `sox`, `p7zip-full`, `scipy`, `curl_cffi`, and `tgcrypto` install cleanly from `apt` and prebuilt Linux wheels.

```bash
# 1. System packages
sudo apt update && sudo apt upgrade -y
sudo apt install -y --no-install-recommends \
  python3 python3-venv python3-pip python3-dev \
  build-essential gcc g++ coreutils git curl wget tmux \
  ffmpeg sox mediainfo mkvtoolnix p7zip-full fonts-freefont-ttf

# 2. Clone & install Python stack
git clone [https://github.com/DestinyMusic/DestinyTgRestrict.git](https://github.com/DestinyMusic/DestinyTgRestrict.git)
cd DestinyTgRestrict
python3 -m venv venv && source venv/bin/activate
pip install --upgrade pip setuptools wheel
pip install --no-cache-dir -r requirements.txt

# 3. Launch in background with tmux (Detach: Ctrl+B then D)
tmux new -s destiny "source venv/bin/activate && python3 main.py"
```

<details>
<summary><b>🌐 Accessing the Dashboard (Localhost, LAN & Remote HTTPS)</b></summary>

| Device Location | URL | Notes |
| :--- | :--- | :--- |
| **Same Device** *(PC / Andronix)* | `http://127.0.0.1:8080` | Use plain `http://` for local loopback. |
| **Same Wi-Fi** *(TV, iPad, Phone)* | `http://<LAN_IP>:8080` | Run `hostname -I` to find your local IP. |
| **Remote / PWA / Stremio / Resonada** | `https://<tunnel-or-domain>` | Expose port `8080` with `cloudflared tunnel --url http://127.0.0.1:8080`, Nginx, or Caddy. |

> **🔑 First-Time Login:** Send `/start` to your bot on Telegram, open the dashboard, enter your Telegram User ID, and click **Forgot Password?** to receive a one-time setup token in your Telegram DM.

</details>

<details>
<summary><b>📦 Included Python Stack & Companion Android App</b></summary>

* **Core:** `wzgram==3.1.7`, `tgcrypto`, `uvloop`, `aiohttp`, `motor`, `dnspython`
* **Media & DSP:** `numpy`, `scipy`, `pyloudnorm`, `mutagen`, `Pillow`, `yt-dlp[default,curl-cffi]`, `curl_cffi`, `cloudscraper`, `niquests`, `lxml`
* **Companion App (`DestinyDevice`):** Kotlin + Jetpack Compose Android & Android TV app supporting both standalone local playback (on-device 3D shaders, subtitles, trim) and full Server Sync mode via GitHub Actions multi-ABI APK builds.

</details>

---

## ⚙️ Environment Configuration

Create `config.env` in the project root (or set these in your cloud host's Secrets):

```env
API_ID=12345678
API_HASH=your_telegram_api_hash
BOT_TOKEN=123456789:your_bot_token
DB_URI=mongodb+srv://user:pass@cluster.mongodb.net/?retryWrites=true&w=majority
DB_NAME=DestinyTgRestrict
ADMINS=123456789
PORT=8080
```

| Variable | Required | Description | Source |
| :--- | :---: | :--- | :--- |
| `API_ID` / `API_HASH` | ✅ | Telegram MTProto API credentials | [my.telegram.org](https://my.telegram.org/apps) |
| `BOT_TOKEN` | ✅ | Primary Telegram bot token | [@BotFather](https://t.me/BotFather) |
| `DB_URI` / `DB_NAME` | ✅ | MongoDB Atlas connection string & database name | [MongoDB Atlas](https://www.mongodb.com/cloud/atlas/register) |
| `ADMINS` | ✅ | Comma-separated Admin Telegram User IDs | [@userinfobot](https://t.me/userinfobot) |
| `SUDOS` | ➖ | Comma-separated Sudo User IDs | [@userinfobot](https://t.me/userinfobot) |
| `PORT` | ➖ | Web portal & media server port *(Default: `8080`)* | Platform / Custom |
| `LOG_CHANNEL` | ➖ | Private channel/group ID for diagnostic logs | Telegram |
| `CLEANUP_TAGS` | ➖ | Exact phrases stripped from filenames, captions & metadata | Custom |
| `UPSTREAM_REPO` | ➖ | GitHub/GitLab URL for auto-updates *(editable in Admin Panel)* | GitHub / GitLab |
| `UPSTREAM_BRANCH` | ➖ | Target branch *(auto-selectable in Admin Panel dropdown)* | GitHub / GitLab |
| `UPSTREAM_TOKEN` | ➖ | Personal Access Token *(private repos only)* | GitHub Settings |
| `AUTO_PIP_UPDATE` | ➖ | Set `true` to auto-install updated `requirements.txt` on update | Optional |

*Worker Bot Tokens, Music/Stremio credentials, URL secrets, metadata API keys, branding, and cookies are all managed live inside the Web Portal.*

---

## 🕹️ Master Commands

| User Commands | Description | Admin Commands | Description |
| :--- | :--- | :--- | :--- |
| `/start` | Alive check & Web Portal link | `/status` | Live RAM, CPU, disk & active streams |
| `/login` / `/logout` | Bind or wipe Telegram User Session | `/sos` | Kernel, uptime & lifetime bandwidth |
| `/dl <link>` | Batch/single download with filters | `/botstats` | Active tasks & worker pool breakdown |
| `/watch <link>` | Live auto-forwarder (channels/topics/DMs) | `/broadcast` | Reply to broadcast to all DB users |
| `/watchers` / `/unwatch` | Manage or stop live watchers | `/log` | Download redacted `bot.log` |
| `/cancel` / `/queue` | Cancel active or queued tasks | `/pixel <url>` | Bypass Pixeldrain rate limits |
| `/chats` | Export Chat, Group, Forum & Bot IDs | `/speedtest` | Server speed diagnostic + share card |
| — | — | `/mi` & `/spec` | MediaInfo report & Audio DSP Spectrogram |
| — | — | `/update` & `/restart` | Hot-pull Git updates & reboot cleanly |

---

## 📊 System Architecture

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                            TELEGRAM SERVERS                             │
│              (Restricted Channels • Forum Topics • Groups • DMs)        │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ MTProto (User Session + Worker Pools)
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                      ⚡ DESTINY TG PORTAL ENGINE ⚡                      │
│   Parallel Stream Pool  │  Task/Watcher Pool  │  Auto-Resume & Catch-Up │
└────────────────────────────────────┬────────────────────────────────────┘
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                     AIOHTTP + UVLOOP (Port 8080)                        │
│  🎵 Music Server       │  🎬 Stremio Server     │  🍿 Theater & Editor  │
│  Resonada/DAV/Subsonic │  Stremio/Nuvio/DAV/NFO │  WebGL 3D/MKV/SoX DSP │
└──────────────────┬───────────────────────────────────┬──────────────────┘
                   ▼                                   ▼
┌────────────────────────────────────┐  ┌─────────────────────────────────┐
│           MONGODB ATLAS            │  │       AUTHENTICATED CLIENTS     │
│ Sessions • Music/Video DB • Config │  │ PWA • Resonada • Stremio • Kodi │
└────────────────────────────────────┘  └─────────────────────────────────┘
```

---

## 📄 License & Disclaimer

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see the [LICENSE](LICENSE) file for full details.

* **Permissions:** Commercial use, modification, distribution, patent use, and private use.
* **Conditions:** Any modified or redistributed version must disclose source code, retain copyright/license notices, and remain under **GPL-3.0**.
* **Disclaimer:** Intended strictly for managing and streaming your own legally owned media and personal Telegram archives. Users are solely responsible for complying with Telegram's Terms of Service and applicable local laws.

---

## 👨‍💻 About the Developer

<div align="center">

Crafted with pride in **Bharat (India)** 🇮🇳 by **Destiny**

<p align="center">
  <a href="https://github.com/DestinyMusic"><img src="https://img.shields.io/badge/GitHub-%40DestinyMusic-181717?style=for-the-badge&logo=github&logoColor=white" alt="GitHub" /></a>
  <a href="https://t.me/DestinyM66"><img src="https://img.shields.io/badge/Telegram-%40DestinyM66-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram" /></a>
</p>

*Engineered from first principles for self-hosted infrastructure, hi-res lossless audio/video pipelines, and resilient automation — running smoothly from cloud containers down to an Android phone in your pocket.*

<br/>

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0ea5e9,50:1e1b4b,100:0b0f19&height=110&section=footer" width="100%" alt="Footer Wave" />

</div>
