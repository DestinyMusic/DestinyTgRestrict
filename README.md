---
title: Destiny Bypass Engine
emoji: ⚡
colorFrom: gray
colorTo: red
sdk: docker
pinned: false
app_port: 8080
---

<div align="center">

# ⚡ Destiny Bypass Engine
### Universal Media Theater • MKV Remuxer • 24/7 Telegram Automation

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11--3.14-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/MTProto-WZGram%203.1-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="WZGram" />
  <img src="https://img.shields.io/badge/Server-aiohttp%20%2B%20uvloop-2C5BB4?style=flat-square" alt="aiohttp" />
  <img src="https://img.shields.io/badge/DB-MongoDB-47A248?style=flat-square&logo=mongodb&logoColor=white" alt="MongoDB" />
  <img src="https://img.shields.io/badge/Media-FFmpeg%20%7C%20MKVToolNix%20%7C%20SoX-007808?style=flat-square" alt="Media" />
  <img src="https://img.shields.io/badge/Host-Docker%20%7C%20Andronix%20%7C%20Linux-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Deploy" />
</p>

<p align="center">
  <a href="https://github.com/DestinyMusic"><img src="https://img.shields.io/badge/GitHub-DestinyMusic-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub" /></a>
  <a href="https://t.me/DestinyM66"><img src="https://img.shields.io/badge/Telegram-%40DestinyM66-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" /></a>
</p>

<p align="center">
  <a href="#-feature-overview">Features</a> •
  <a href="#-local-installation-andronix-termux--linux">Local Install</a> •
  <a href="#-accessing-the-local-dashboard-127001">Local URLs</a> •
  <a href="#️-environment-configuration">Config</a> •
  <a href="#️-cloud--docker-deployment">Cloud Deploy</a> •
  <a href="#️-master-commands">Commands</a> •
  <a href="#-about-the-developer">Developer</a>
</p>

</div>

---

## ⚡ Feature Overview

| Module | What It Does |
| :--- | :--- |
| **🔐 Bypass & Auto-Resume** | Extracts media from *Restrict Saving Content* chats via native MTProto byte-range streaming. Stateful MongoDB tracking resumes interrupted batch jobs automatically on restart. |
| **🤖 Isolated Bot Pools** | Splits auxiliary bots into **Stream/Editor Bots** (parallel chunk playback & remuxing) and **Task/Watcher Bots** (`/dl` & `/watch`) inside Web Settings. |
| **👁️ 24/7 Live Watchers** | Monitors channels, forum topics, and Bot/User DMs in real time with a Catch-Up Engine that queues missed messages after downtime. |
| **🍿 Universal Media Theater** | Full-stack **PWA** with direct streaming, real-time FFmpeg transcoding (`HEVC/DTS/TrueHD` → `H.264/AAC`), WebGL 3D Anaglyph shaders, synced `.lrc` lyrics, custom `.vtt`/`.srt` subtitles, and external player handoff (**VLC, MX, MPV, Infuse, Outplayer**). |
| **🛠️ Media Track Editor** | Powered by **MKVToolNix**, **FFmpeg**, and **7-Zip**—reorder/strip tracks, inject external audio/subs, clean promotional tags, attach thumbnails, and auto-split `>2 GB` / `>4 GB` uploads. |
| **📉 Forensic Audio DSP** | Generates **SoX + SciPy** spectrograms (`/spec`) with **LUFS**, **Dynamic Range (DR)**, Peak dBFS, and RMS analysis, plus full **MediaInfo** (`/mi`) reports. |
| **🌐 Modern Web Portal** | Custom MongoDB-synced app branding (name + icon), Web QR/OTP Telegram login, Per-Site Cookies Manager (Terabox, HXFile, YouTube), Light/Dark/AMOLED/Anime themes, Android TV Performance Mode, and one-click Git Auto-Updater. |

---

## 💻 Local Installation (Andronix, Termux & Linux)

Self-host the full stack directly on an Android phone, Linux desktop, or VPS without Docker.

> **📱 Android Recommendation — Use Andronix (Ubuntu / Debian):**
> Pair **Termux** with an **Andronix Ubuntu/Debian** rootfs instead of bare Termux. Packages like `mkvtoolnix`, `sox`, `p7zip-full`, `scipy`, `curl_cffi`, and `tgcrypto` install cleanly with standard `apt` libraries and prebuilt Linux wheels.

### 1. Install All Required System Packages
Matches the production `Dockerfile` dependencies so `tgcrypto`, `uvloop`, `scipy`, `lxml`, `curl_cffi`, `yt-dlp`, `mkvmerge`, and `sox` compile and run cleanly:

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y --no-install-recommends \
  python3 python3-venv python3-pip python3-dev \
  build-essential gcc g++ coreutils \
  git curl wget tmux \
  ffmpeg sox mediainfo mkvtoolnix p7zip-full fonts-freefont-ttf
```

### 2. Clone Repository & Install Python Dependencies
```bash
git clone [https://github.com/DestinyMusic/DestinyTgRestrict.git](https://github.com/DestinyMusic/DestinyTgRestrict.git)
cd DestinyTgRestrict

python3 -m venv venv
source venv/bin/activate

pip install --upgrade pip setuptools wheel
pip install --no-cache-dir -r requirements.txt
```

<details>
<summary><b>📦 View Included Python Stack (<code>requirements.txt</code>)</b></summary>

| Category | Packages |
| :--- | :--- |
| **Telegram & Async Core** | `wzgram==3.1.7` *(Pyrogram/Kurigram/Pyrofork compatible)*, `tgcrypto`, `uvloop`, `aiohttp`, `motor`, `dnspython` |
| **Audio DSP & Imaging** | `numpy`, `scipy`, `pyloudnorm`, `mutagen`, `Pillow` |
| **Extractors & Networking** | `yt-dlp[default,curl-cffi]` *(Git master)*, `curl_cffi`, `cloudscraper`, `niquests`, `lxml` |
| **Utilities & Diagnostics** | `psutil`, `python-dotenv`, `telegraph`, `speedtest-cli` |

</details>

### 3. Create `config.env`
Create `config.env` inside the project root (`~/DestinyTgRestrict/config.env`):

```env
API_ID=12345678
API_HASH=your_telegram_api_hash
BOT_TOKEN=123456789:your_bot_token
DB_URI=mongodb+srv://user:pass@cluster.mongodb.net/?retryWrites=true&w=majority
DB_NAME=DestinyTgRestrict
ADMINS=486433780
PORT=8080
```

### 4. Run in Background with `tmux`
```bash
tmux new -s destiny
source venv/bin/activate
python3 main.py
```
* Detach without stopping the bot: press **`Ctrl + B`**, then **`D`**.
* Reattach anytime to inspect live logs: **`tmux attach -t destiny`**.

---

## 🌐 Accessing the Local Dashboard (`127.0.0.1`)

When startup completes (`🌐 Full-Stack Destiny TG Portal started on port 8080...`), the web server binds to `0.0.0.0:8080`. Open the URL matching your device:

| Where You Open the Browser | URL to Use | Notes |
| :--- | :--- | :--- |
| **Same Device** *(Phone running Andronix / Local PC)* | `http://127.0.0.1:8080` or `http://localhost:8080` | Use **`http://`** (not `https://`) for local loopback—there is no SSL cert on `127.0.0.1`. |
| **Same Wi-Fi Network** *(Smart TV, iPad, Laptop)* | `http://<LAN_IP>:8080` *(e.g. `http://192.168.1.15:8080`)* | Run `hostname -I` to get your device IP. Keep plain HTTP on trusted local networks only. |
| **Remote / PWA Over Internet** | `https://<your-tunnel-domain>` | Browsers require **`https://`** for remote PWA installs. Tunnel port `8080` with `cloudflared tunnel --url http://127.0.0.1:8080`, Tailscale, or Ngrok. |

> **🔑 First-Time Login:** Send `/start` to your bot on Telegram first, open `http://127.0.0.1:8080`, enter your Telegram User ID, and click **Forgot Password?** to receive a one-time setup token in your Telegram DM.

---

## ⚙️ Environment Configuration

Set these in `config.env` (local) or your hosting provider's Environment Secrets:

| Variable | Required | Description | Source |
| :--- | :---: | :--- | :--- |
| `API_ID` | ✅ | Telegram API ID | [my.telegram.org](https://my.telegram.org/apps) |
| `API_HASH` | ✅ | Telegram API Hash | [my.telegram.org](https://my.telegram.org/apps) |
| `BOT_TOKEN` | ✅ | Main bot token | [@BotFather](https://t.me/BotFather) |
| `DB_URI` | ✅ | MongoDB Atlas URI | [MongoDB Atlas](https://www.mongodb.com/cloud/atlas/register) |
| `DB_NAME` | ✅ | Database name *(e.g. `DestinyTgRestrict`)* | MongoDB |
| `ADMINS` | ✅ | Comma-separated Admin Telegram User IDs | [@userinfobot](https://t.me/userinfobot) |
| `SUDOS` | ➖ | Comma-separated Sudo User IDs | [@userinfobot](https://t.me/userinfobot) |
| `LOG_CHANNEL` | ➖ | Private channel/group ID for error logs | Telegram |
| `PORT` | ➖ | Web Dashboard port *(Default: `8080`)* | Platform / Custom |
| `CLEANUP_TAGS` | ➖ | Exact tags removed from filenames, captions & metadata | Custom |
| `FILENAME_TEMPLATE` | ➖ | Pattern supporting `{original}`, `{title}`, `{id}`, `{date}`, `{index}`, `{ext}` | Custom |
| `UPSTREAM_REPO` | ➖ | GitHub URL for `/update` & Admin Panel hot-updates | GitHub *(also editable in UI)* |
| `UPSTREAM_BRANCH` | ➖ | Git branch to track *(Default: `main`)* | GitHub |
| `UPSTREAM_TOKEN` | ➖ | GitHub PAT *(only needed for private repos)* | GitHub Settings |
| `AUTO_PIP_UPDATE` | ➖ | Set `true` to auto-run `pip install -r requirements.txt` on update | Optional |

*Auxiliary Stream/Editor and Task/Watcher Bot Tokens are managed dynamically inside **Settings → Multi-Bot Worker Pools** in the Web UI.*

---

## ☁️ Cloud & Docker Deployment

Built on `python:3.14-slim` with all media binaries pre-installed and exposed on port `8080`.

**Supported Hosts:** ⚡ **Koyeb** • 🤗 **Hugging Face Spaces** *(Docker SDK)* • 🚀 **Render / Railway** • 🐳 **Ubuntu / Oracle Cloud VPS (`x86_64` & `aarch64`)**

```bash
docker build -t destiny-engine .
docker run -d --name destiny-engine --restart unless-stopped --env-file config.env -p 8080:8080 destiny-engine
```

---

## 📱 Android & Android TV Companion App

The companion Kotlin + Jetpack Compose app (`DestinyDevice`) mirrors the server dashboard while adding offline-first local tools:

* **Standalone Local Mode:** Plays on-device files, HTTP(S) URLs, and Telegram message links with on-device 3D shaders, WebVTT subtitles, and local trim/rename—no Python server or MongoDB required.
* **Server Sync Mode:** Connects to your Destiny backend for full dashboard control, server-side MKVToolNix remuxing, and cloud uploads.
* **Multi-ABI Builds:** GitHub Actions compiles universal and ABI-specific APKs (`armeabi-v7a`, `arm64-v8a`, `x86`, `x86_64`) with both mobile and Android TV Leanback launcher support. Push a release tag (e.g. `v1.0.0`) to publish sideloadable APKs on GitHub Releases.

---

## 🕹️ Master Commands

| User Commands | Description | Admin Commands | Description |
| :--- | :--- | :--- | :--- |
| `/start` | Alive check & Web Dashboard link | `/status` | Live RAM, CPU, disk & active streams |
| `/login` / `/logout` | Bind or wipe Telegram User Session | `/sos` | Kernel, uptime & lifetime bandwidth |
| `/dl <link>` | Batch or single download with filters | `/botstats` | Active tasks & worker pool breakdown |
| `/watch <link>` | Live auto-forwarder (channels/topics/DMs) | `/broadcast` | Reply to broadcast to all DB users |
| `/watchers` | Interactive watcher manager | `/log` | Download backend `bot.log` |
| `/unwatch <id>` | Remove a specific watcher | `/pixel <url>` | Bypass Pixeldrain limits |
| `/cancel` / `/queue` | Cancel active or queued tasks | `/speedtest` | Server bandwidth test + share card |
| `/chats` | Export Chat, Group, Forum & Bot IDs | `/mi` & `/spec` | MediaInfo report & Audio DSP Spectrogram |
| — | — | `/update` & `/restart` | Hot-pull GitHub updates & reboot cleanly |

<details>
<summary><b>📋 Filter Rules, Thumbnails & Structured Diagnostics</b></summary>

* **Filename Filters:** Use `include: 1080p, season 1` and `exclude: sample, trailer` in Telegram wizards or the Web UI modal.
* **Thumbnails & Cleanup:** Custom thumbnails apply to re-uploaded media; unrestricted media without a custom thumbnail keeps fast server-side copy. Only exact `CLEANUP_TAGS` phrases are stripped—language labels stay intact unless explicitly listed.
* **Structured Logs:** `bot.log` records `FILE_RESULT`, `FILE_ATTEMPT`, and `API_RESULT` with sensitive tokens and URLs redacted. Filter locally with:
  ```bash
  rg 'FILE_RESULT|FILE_ATTEMPT|API_RESULT' bot.log
  ```

</details>

---

## 📊 System Architecture

```text
┌────────────────────────────────────────────────────────────────┐
│                       TELEGRAM SERVERS                         │
│           (Restricted Channels, Forums, DMs, Groups)           │
└───────────────────────────────┬────────────────────────────────┘
                                │ MTProto (User + Worker Pools)
                                ▼
┌────────────────────────────────────────────────────────────────┐
│                  ⚡ DESTINY BYPASS ENGINE ⚡                   │
│   Primary Session  │  Isolated Bot Pools  │  Auto-Resume/Catch │
└───────────────────────────────┬────────────────────────────────┘
                                ▼
┌────────────────────────────────────────────────────────────────┐
│                  AIOHTTP + UVLOOP (Port 8080)                  │
│   Full-Stack PWA   │  FFmpeg + WebGL 3D   │  MKVToolNix + SoX  │
└───────────────┬───────────────────────────────┬────────────────┘
                ▼                               ▼
┌───────────────────────────┐   ┌────────────────────────────────┐
│       MONGODB ATLAS       │   │        CLIENT ENDPOINTS        │
│ Sessions • State • Config │   │ 127.0.0.1 • PWA • VLC • TV App │
└───────────────────────────┘   └────────────────────────────────┘
```

---

## 🔒 Security

Never commit `API_HASH`, `BOT_TOKEN`, auxiliary worker tokens, `DB_URI`, Telegram session strings, or Netscape cookie `.txt` files to Git. Always store secrets in your host's environment manager or a git-ignored `config.env`.

---

## 👨‍💻 About the Developer

<div align="center">

Crafted with pride in **Bharat (India)** 🇮🇳 by **Destiny**

<p align="center">
  <a href="https://github.com/DestinyMusic"><img src="https://img.shields.io/badge/GitHub-%40DestinyMusic-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub" /></a>
  <a href="https://t.me/DestinyM66"><img src="https://img.shields.io/badge/Telegram-%40DestinyM66-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" /></a>
</p>

*Engineered from first principles for self-hosted infrastructure, high-resolution audio/video pipelines, and resilient automation—running smoothly from free cloud containers down to an Android phone in your pocket.*

</div>
