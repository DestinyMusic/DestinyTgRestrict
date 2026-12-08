---
title: Destiny Bypass Engine
emoji: ⚡
colorFrom: gray
colorTo: red
sdk: docker
pinned: false
app_port: 8080
---

# ⚡ Destiny Bypass Engine & Universal Media Theater

**High-Speed Telegram Restricted Content Engine, Full-Stack PWA Media Theater, MKV Remuxer & 24/7 Surveillance System**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Pyrogram](https://img.shields.io/badge/MTProto-Pyrogram%20%2F%20Kurigram-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)
![aiohttp](https://img.shields.io/badge/Web%20Engine-aiohttp%20%2B%20uvloop-2C5BB4?style=for-the-badge)
![MongoDB](https://img.shields.io/badge/Database-MongoDB%20Atlas-47A248?style=for-the-badge&logo=mongodb&logoColor=white)
![Docker](https://img.shields.io/badge/Deploy-Docker%20%7C%20Andronix%20%7C%20Linux-2496ED?style=for-the-badge&logo=docker&logoColor=white)
[![GitHub](https://img.shields.io/badge/GitHub-DestinyMusic-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/DestinyMusic)
[![Telegram](https://img.shields.io/badge/Telegram-%40DestinyM66-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/DestinyM66)

---

## 📑 Quick Navigation
* [Core Infrastructure](#-core-infrastructure)
* [Universal Web Dashboard & Media Theater](#-universal-web-dashboard--media-theater)
* [Media Track Editor & Remuxer](#️-media-track-editor--remuxer)
* [Forensic Audio DSP & Media Analysis](#-forensic-audio-dsp--media-analysis)
* [Environment Configuration](#️-environment-configuration)
* [Local Installation (Andronix, Termux & Linux)](#-local-installation-andronix-termux--linux)
* [Accessing the Local Web Dashboard (`127.0.0.1`)](#-accessing-the-local-web-dashboard-127001)
* [Cloud & Docker Deployment](#️-cloud--docker-deployment)
* [Android & Android TV App](#-android--android-tv-app)
* [Master Commands & Diagnostics](#️-master-commands)
* [System Architecture](#-system-architecture)
* [Security](#-security)
* [About the Developer](#-about-the-developer)

---

## 🚀 Core Infrastructure

A lightweight, asynchronous engine built on `uvloop` and `aiohttp` to extract, process, forward, and stream media from Telegram chats and channels—including environments where saving or forwarding is restricted.

* **🔐 Restricted Content Protocol:** Fetches media from chats with *Restrict Saving Content* enabled using native MTProto byte-range streaming.
* **🧠 Stateful MongoDB Persistence:** Tracks active batch progress, watcher checkpoints, worker tokens, cookies, and custom app branding in MongoDB so interrupted jobs resume automatically after a reboot.
* **🤖 Isolated Multi-Bot Worker Pools:** Separates auxiliary bots into two dedicated pools via the Web Dashboard:
  * **Stream & Editor Bots:** Handle parallel chunk reads for the Media Theater, Spectrogram DSP, and Media Editor.
  * **Task & Watcher Bots:** Handle `/dl` batch cloning and live `/watch` auto-forwarding without competing for stream bandwidth.
* **👁️ 24/7 Live Surveillance & Catch-Up Engine:** Monitors source channels, forum topics, and Bot/User DMs in real time, automatically catching up on missed messages after downtime.
* **📦 Split & Archive Streaming:** Handles multi-part `.001` files, automatic splitting for `>2 GB` / `>4 GB` uploads, and direct playback/extraction from uncompressed (`STORED`) `.zip`, `.7z`, and `.rar` archives.
* **🔄 One-Click Git Auto-Updater:** Pulls upstream commits directly from GitHub via the Admin Panel or `/update` without wiping local sessions or configs.

---

## 🍿 Universal Web Dashboard & Media Theater

Accessible from any browser on port `8080` and installable as a **Progressive Web App (PWA)** with custom app name and icon branding synced across devices via MongoDB.

* **Direct Browser Streaming:** Streams Telegram MKV/MP4/FLAC files and direct HTTP(S) links straight to the browser without waiting for a full server download.
* **On-the-Fly FFmpeg Transcoding:** Detects browser-incompatible video/audio codecs (such as `HEVC/x265`, `DTS`, `TrueHD`, or `5.1` surround) and remuxes or transcodes them in real time while preserving resolution.
* **External Player Handoff:** Generates signed stream links for **VLC, MX Player, MPV, Infuse, and Outplayer** with full track and metadata support.
* **Advanced Subtitle & Lyrics Engine:** Renders embedded tracks, external `.vtt`/`.srt` files (URL or local upload), and synced `.lrc` lyrics with live sync offset sliders, font/color/background controls, and top-screen SDH positioning.
* **3D Anaglyph WebGL Pipeline:** Built-in GPU shader converting Side-by-Side (SBS) and Top/Bottom 3D videos into Red/Cyan, Green/Magenta, Blue/Amber, or VR layouts on the fly.
* **Adaptive Glassmorphism & Performance Modes:** Includes Dark, AMOLED, Light (`Pure White`, `Daylight Sky`, `Rose Quartz`), and Anime themes, plus a one-tap **Performance Mode** tailored for Android TVs and low-RAM devices.
* **Web QR & OTP Telegram Login:** Connect your Telegram account directly from the Settings tab by scanning a QR code or entering a phone OTP—no terminal prompts required.
* **Per-Site Cookies Manager:** Upload and persist Netscape `cookies.txt` files for Terabox, HXFile, YouTube, and social platforms directly from the Theater UI.

---

## 🛠️ Media Track Editor & Remuxer

Built-in web workspace powered by **MKVToolNix (`mkvmerge`)**, **FFmpeg**, and **7-Zip**:

* **Track Management:** Reorder, toggle, rename, or change language/default flags on video, audio, and subtitle streams.
* **External Muxing & Extraction:** Inject external audio or subtitle tracks into a container, or extract raw audio/subtitle/video streams as standalone files.
* **Metadata & Tag Cleanup:** Edit global tags (`Title`, `Artist`, `Album`, `Comment`), strip promotional release-group watermarks, attach custom thumbnails, and upload to Telegram (with auto-splitting) or GoFile.

---

## 📉 Forensic Audio DSP & Media Analysis

* **Audio Spectrograms (`/spec`):** Downloads an audio sample and renders a high-resolution frequency spectrogram via **SoX** and **SciPy** to spot lossy transcodes, brick-wall cutoffs, and spectral gaps.
* **Mastering Diagnostics:** Computes integrated **LUFS**, **Dynamic Range (DR)**, **True Peak (dBFS)**, and **RMS** levels.
* **MediaInfo Inspector (`/mi`):** Extracts complete container and stream headers (`ffprobe` / `mediainfo`) directly from Telegram or HTTP links into the Web UI or Telegraph.

---

## ⚙️ Environment Configuration

Configure these variables in `config.env` (for local setups) or in your cloud host's Environment Secrets manager:

| Variable | Description | Where to Get It |
| :--- | :--- | :--- |
| `API_ID` | Your Telegram API ID. | [my.telegram.org](https://my.telegram.org/apps) |
| `API_HASH` | Your Telegram API Hash. | [my.telegram.org](https://my.telegram.org/apps) |
| `BOT_TOKEN` | Main Telegram bot token from `@BotFather`. | [@BotFather](https://t.me/BotFather) |
| `DB_URI` | MongoDB Atlas connection string. | [MongoDB Atlas](https://www.mongodb.com/cloud/atlas/register) |
| `DB_NAME` | MongoDB database name (e.g., `DestinyTgRestrict`). | *(Create in MongoDB)* |
| `ADMINS` | Comma-separated Telegram User IDs with full admin access. | [@userinfobot](https://t.me/userinfobot) |
| `SUDOS` | Comma-separated secondary admin User IDs. | [@userinfobot](https://t.me/userinfobot) |
| `LOG_CHANNEL` | Private Telegram channel/group ID for backend logs. | *(Your private channel ID)* |
| `PORT` | Web Dashboard HTTP port (Default: `8080`). | *(Optional)* |
| `CLEANUP_TAGS` | Comma-separated exact tags stripped from filenames, captions, and metadata. | *(Optional)* |
| `FILENAME_TEMPLATE` | Output naming pattern (`{original}`, `{title}`, `{id}`, `{date}`, `{index}`, `{ext}`). | *(Optional)* |
| `UPSTREAM_REPO` | GitHub repository URL for `/update` and Admin Panel hot-updates. | *(Optional — also editable in Web UI)* |
| `UPSTREAM_BRANCH` | Git branch to track (Default: `main`). | *(Optional)* |
| `UPSTREAM_TOKEN` | GitHub Personal Access Token (only needed for private repos). | *(Optional)* |

*Auxiliary Stream/Editor and Task/Watcher Bot Tokens are configured dynamically inside **Settings → Multi-Bot Worker Pools** in the Web Dashboard.*

---

## 💻 Local Installation (Andronix, Termux & Linux)

You can self-host the entire engine locally on an Android phone, Linux desktop, or VPS without Docker.

### 📱 Recommended for Android: Andronix (Ubuntu / Debian)
Running inside **Andronix** (paired with Termux) is strongly recommended over plain Termux because Andronix gives you a standard Ubuntu/Debian rootfs where `ffmpeg`, `sox`, `mkvtoolnix`, `p7zip-full`, and Python wheels install cleanly via `apt` without compilation issues.

### 1. Install System Dependencies
Inside your **Andronix Ubuntu/Debian** shell (or any Ubuntu/Debian VPS):
```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y git python3 python3-venv python3-pip ffmpeg sox mkvtoolnix mediainfo p7zip-full tmux
```

### 2. Clone the Repository & Create a Virtual Environment
```bash
git clone [https://github.com/DestinyMusic/DestinyTgRestrict.git](https://github.com/DestinyMusic/DestinyTgRestrict.git)
cd DestinyTgRestrict
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configure `config.env`
Create a `config.env` file in the project root (`~/DestinyTgRestrict/config.env`):
```env
API_ID=12345678
API_HASH=your_telegram_api_hash
BOT_TOKEN=123456789:your_bot_token
DB_URI=mongodb+srv://user:pass@cluster.mongodb.net/?retryWrites=true&w=majority
DB_NAME=DestinyTgRestrict
ADMINS=486433780
PORT=8080
```

### 4. Start the Engine in the Background (`tmux`)
Using `tmux` keeps the server running even when you close your terminal app:
```bash
tmux new -s destiny
source venv/bin/activate
python3 main.py
```
* Press `Ctrl + B`, then `D` to detach and leave the server running in the background.
* Run `tmux attach -t destiny` anytime to view live terminal logs.

---

## 🌐 Accessing the Local Web Dashboard (`127.0.0.1`)

Once `python3 main.py` prints `🌐 Full-Stack Destiny TG Portal started on port 8080...`, the server binds to `0.0.0.0:8080`. Use the URL that matches where your browser is running:

| Access Scenario | URL to Open in Browser | Notes |
| :--- | :--- | :--- |
| **Same Device** (Phone running Andronix, or local PC) | `http://127.0.0.1:8080` or `http://localhost:8080` | Local loopback uses **`http://`** (not `https://`), since there is no SSL certificate on `127.0.0.1`. |
| **Other Devices on Same Wi-Fi** (Smart TV, iPad, Laptop) | `http://<DEVICE_LAN_IP>:8080` *(e.g., `http://192.168.1.15:8080`)* | Find your local IP with `hostname -I` or `ip addr`. Keep traffic on a trusted home/LAN network. |
| **Remote Access / PWA Install over Internet** | `https://<your-tunnel-domain>` | Browsers require **`https://`** (or `localhost`) for PWA installation and remote security. Wrap port `8080` with **Cloudflare Tunnel** (`cloudflared tunnel --url http://127.0.0.1:8080`), **Tailscale**, or **Ngrok**. |

> **First Login Tip:** Send `/start` to your bot on Telegram first to register your account in MongoDB, then open `http://127.0.0.1:8080`, enter your Telegram User ID, and click **Forgot Password?** to receive a one-time setup token in your Telegram DM.

---

## ☁️ Cloud & Docker Deployment

The repository includes a pre-configured `Dockerfile` bundling Python, `uvloop`, `aiohttp`, `ffmpeg`, `sox`, and `mkvtoolnix` on port `8080`.

**Supported Cloud Platforms:**
* ⚡ **Koyeb** *(Recommended free-tier Docker host)*
* 🤗 **Hugging Face Spaces** *(Docker SDK, `app_port: 8080`)*
* 🚀 **Render / Railway**
* 🐳 **Any Docker VPS (Ubuntu / Oracle Cloud `x86_64` & `aarch64`):**
  ```bash
  docker build -t destiny-engine .
  docker run -d --name destiny-engine --restart unless-stopped --env-file config.env -p 8080:8080 destiny-engine
  ```

---

## 📱 Android & Android TV App

The companion Android app (`DestinyDevice`) uses a Kotlin and Jetpack Compose workspace with translucent glass styling and dedicated **Tasks**, **Theater**, **Editor**, and **Settings** tabs:

* **Standalone & Hybrid Operation:** Local theater plays on-device files, direct HTTP(S) URLs, and Telegram message links with on-device 3D modes and WebVTT subtitles—without needing a running Python server or MongoDB for local playback and trim/rename tools.
* **Server Sync Mode:** Connect to your self-hosted Destiny server URL for the full remote dashboard, server-side MKVToolNix remuxing, and cloud uploads.
* **Multi-Architecture APKs:** GitHub Actions builds universal and ABI-specific APKs (`armeabi-v7a`, `arm64-v8a`, `x86`, `x86_64`) supporting both Android phones/tablets and Android TV Leanback launchers. Push a version tag (e.g., `v1.0.0`) to publish release APKs for sideloading.

---

## 🕹️ Master Commands

### 🟢 User Commands

| Command | Description |
| :--- | :--- |
| `/start` | Check bot status and get your Web Dashboard link. |
| `/login` | Bind your Telegram User Session via phone OTP / 2FA. |
| `/logout` | Disconnect your Telegram Session and clear active tasks. |
| `/dl <link>` | Smart Downloader for single posts or message ranges, with media-type and keyword filters. |
| `/watch <link>` | Set up a live auto-forwarder for a channel, forum topic, or DM. |
| `/unwatch <id>` | Stop and remove a specific live watcher. |
| `/watchers` | Interactive manager for all active surveillance watchers. |
| `/cancel` | Safely cancel an active batch download task. |
| `/queue` | Inspect active and queued tasks. |
| `/chats` | Dialog Explorer: Export Chat, Group, Forum, Bot, and Channel IDs. |

* **Filename & Tag Filters:** In `/dl` and `/watch` setup (or the Web UI task modal), filter files using `include: 1080p, season 1` and `exclude: sample, trailer`. Exact phrases in `CLEANUP_TAGS` are stripped from filenames, captions, and internal metadata while preserving language labels.
* **Custom Thumbnails:** Attach a custom thumbnail photo during task/watcher setup to apply it to re-uploaded media; unrestricted media without a custom thumbnail uses fast server-side copy.

### 🔴 Admin & System Commands

| Command | Description |
| :--- | :--- |
| `/status` | Live snapshot of RAM, CPU, disk usage, and active streams. |
| `/sos` | Deep telemetry (kernel, lifetime bandwidth accounting, uptime). |
| `/botstats` | Per-user active task and worker breakdown. |
| `/broadcast` | Reply to any message to broadcast it to registered users. |
| `/log` | Download the backend `bot.log` file. |
| `/pixel <url>` | Bypass Pixeldrain rate limits and generate direct CDN links. |
| `/speedtest` | Run a server bandwidth diagnostic with a shareable result card. |
| `/mi <link>` | Technical MediaInfo inspection output to Telegraph. |
| `/spec <link>` | Forensic Audio DSP, LUFS/DR metrics, and Spectrogram PNG. |
| `/update` | Pull the latest commits from `UPSTREAM_REPO` and hot-restart. |
| `/restart` | Cleanly restart the bot process and auto-resume active tasks. |

### 📋 Diagnostics
The backend writes structured `FILE_RESULT`, `FILE_ATTEMPT`, and `API_RESULT` entries to `bot.log` with sensitive URLs and tokens redacted. Admins can inspect logs via `/log`, the **System Logs** tab in the Web UI, or on the host with:
```bash
rg 'FILE_RESULT|FILE_ATTEMPT|API_RESULT' bot.log
```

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
│                                                                │
│  ┌─────────────────┐ ┌─────────────────┐ ┌──────────────────┐  │
│  │ Primary Client  │ │ Isolated Pools  │ │  Auto-Resume &   │  │
│  │ (User Session)  │ │ (Stream / Task) │ │ Catch-Up Engine  │  │
│  └────────┬────────┘ └────────┬────────┘ └────────┬─────────┘  │
└───────────┼───────────────────┼───────────────────┼────────────┘
            │                   │                   │
            ▼                   ▼                   ▼
┌────────────────────────────────────────────────────────────────┐
│                    AIOHTTP + UVLOOP SERVER                     │
│                      (0.0.0.0 : Port 8080)                     │
│                                                                │
│  ┌─────────────────┐ ┌─────────────────┐ ┌──────────────────┐  │
│  │ Full-Stack PWA  │ │ FFmpeg & WebGL  │ │ MKVToolNix & DSP │  │
│  │  (Liquid UI)    │ │  3D / Transcode │ │ (Remux / SoX)    │  │
│  └────────┬────────┘ └────────┬────────┘ └────────┬─────────┘  │
└───────────┼───────────────────┼───────────────────┼────────────┘
            │                   │                   │
            ▼                   ▼                   ▼
┌───────────────────┐ ┌──────────────────────────────────────────┐
│   MONGODB ATLAS   │ │             CLIENT ENDPOINTS             │
│ (Sessions, State, │ │ (Local 127.0.0.1, PWA, VLC/MPV, Android) │
│  Branding, Pools) │ │                                          │
└───────────────────┘ └──────────────────────────────────────────┘
```

---

## 🔒 Security

Keep all credentials strictly private and do not commit them to version control:
* `API_HASH`
* `BOT_TOKEN` & Auxiliary Worker Bot Tokens
* `DB_URI`
* Telegram Session Strings & Netscape Cookie Files (`*.txt`)

Set all secrets through your host's environment variable manager or a git-ignored `config.env` file.

---

## 👨‍💻 About the Developer

Crafted with pride in **Bharat (India)** 🇮🇳 by **Destiny**.

* **GitHub:** [@DestinyMusic](https://github.com/DestinyMusic)
* **Telegram:** [@DestinyM66](https://t.me/DestinyM66)

Built from first principles out of a passion for self-hosted infrastructure, high-resolution audio/video engineering, and resilient automation—designed to run smoothly whether deployed on a free cloud container or right in your pocket on an Android phone via Andronix.
