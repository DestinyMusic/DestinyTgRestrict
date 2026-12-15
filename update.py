import hashlib
import json
import os
import sys
import shutil
import logging
import urllib.request
from pathlib import Path
from subprocess import run as srun, TimeoutExpired
from dotenv import load_dotenv

logger = logging.getLogger("Updater")
BUILD_HASH_FILE = Path(".last_build_hashes.json")

if os.path.exists("config.env"):
    load_dotenv("config.env")


def _fetch_upstream_from_db():
    """Reads upstream_repo, upstream_branch & upstream_token from MongoDB."""
    try:
        from pymongo import MongoClient
        raw_uris = os.environ.get("DB_URI") or os.environ.get("DATABASE") or ""
        uris = [u.strip() for u in raw_uris.replace(",", " ").split() if u.strip()]
        if not uris:
            return None, None, None, None

        db_name = os.environ.get("DB_NAME", "DestinyTgRestrict").strip() or "DestinyTgRestrict"
        client = MongoClient(
            uris[0],
            serverSelectionTimeoutMS=20000,
            connectTimeoutMS=15000,
            socketTimeoutMS=20000,
            readPreference="primaryPreferred",
        )
        doc = client[db_name]["config"].find_one({"_id": "app_settings"})
        client.close()

        if doc:
            repo = (doc.get("upstream_repo") or "").strip() or None
            branch = (doc.get("upstream_branch") or "").strip() or None
            token = (doc.get("upstream_token") or "").strip() or None
            webhook = (doc.get("deploy_webhook") or "").strip() or None
            return repo, branch, token, webhook
    except Exception as exc:
        logger.warning(f"update.py: DB lookup skipped ({exc})")
    return None, None, None, None

def _file_sha256(path_str: str):
    p = Path(path_str)
    if not p.is_file():
        return None
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except Exception:
        return None


def _load_saved_build_hashes() -> dict:
    if BUILD_HASH_FILE.is_file():
        try:
            data = json.loads(BUILD_HASH_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    # First run on a fresh install/image: snapshot what is currently built/installed
    baseline = {
        "requirements": _file_sha256("requirements.txt"),
        "dockerfile": _file_sha256("Dockerfile"),
    }
    _save_build_hashes(baseline["requirements"], baseline["dockerfile"])
    return baseline


def _save_build_hashes(req_hash, docker_hash):
    try:
        BUILD_HASH_FILE.write_text(
            json.dumps({"requirements": req_hash, "dockerfile": docker_hash}),
            encoding="utf-8",
        )
    except Exception:
        pass


def get_pending_build_changes() -> dict:
    """Compares current on-disk requirements.txt & Dockerfile against last actually built/installed hashes."""
    installed = _load_saved_build_hashes()
    cur_req = _file_sha256("requirements.txt")
    cur_docker = _file_sha256("Dockerfile")
    return {
        "requirements": bool(cur_req and installed.get("requirements") != cur_req),
        "dockerfile": bool(cur_docker and installed.get("dockerfile") and installed.get("dockerfile") != cur_docker),
    }


def _apply_build_actions(with_build: bool, installed: dict, new_short: str):
    """
    Checks current on-disk requirements.txt & Dockerfile against last *installed* hashes.
    Returns (ok: bool, did_work: bool, notes: list[str], error_msg: str)
    """
    cur_req = _file_sha256("requirements.txt")
    cur_docker = _file_sha256("Dockerfile")
    reqs_changed = bool(cur_req and installed.get("requirements") != cur_req)
    docker_changed = bool(cur_docker and installed.get("dockerfile") and installed.get("dockerfile") != cur_docker)
    if cur_docker and not installed.get("dockerfile"):
        installed["dockerfile"] = cur_docker
        _save_build_hashes(installed.get("requirements"), installed.get("dockerfile"))

    notes = []
    did_work = False
    in_docker = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    pip_timeout = int(os.environ.get("PIP_INSTALL_TIMEOUT", "600"))

    if not with_build:
        # Never overwrite installed hashes on No-Build pulls so a later With-Build still catches them
        if reqs_changed or docker_changed:
            pending = ", ".join(x for x, f in (("requirements.txt", reqs_changed), ("Dockerfile", docker_changed)) if f)
            notes.append(f"⏭️ Skipped build ({pending} pending — click Update With Build when ready)")
        return True, False, notes, ""

    if reqs_changed:
        try:
            pip_proc = srun(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-q", "-r", "requirements.txt"],
                capture_output=True, text=True, timeout=pip_timeout,
            )
            if pip_proc.returncode != 0:
                err_tail = (pip_proc.stderr or pip_proc.stdout or "").strip()[-400:]
                return False, False, notes, f"Code at {new_short}, but pip install failed:\n{err_tail}"
            installed["requirements"] = cur_req
            _save_build_hashes(installed.get("requirements"), installed.get("dockerfile"))
            notes.append("📦 Installed updated requirements.txt")
            did_work = True
        except TimeoutExpired:
            return False, False, notes, f"Code at {new_short}, but pip install timed out ({pip_timeout}s)."

    if docker_changed:
        webhook_url = get_deploy_webhook()
        if webhook_url:
            try:
                code = _trigger_deploy_webhook(webhook_url)
                installed["dockerfile"] = cur_docker
                _save_build_hashes(installed.get("requirements"), installed.get("dockerfile"))
                notes.append(f"🐳 Dockerfile changed — triggered rebuild webhook (HTTP {code})")
                did_work = True
            except Exception as exc:
                notes.append(f"⚠️ Dockerfile changed — webhook failed ({exc}); manual Docker rebuild needed")
        elif in_docker:
            notes.append("⚠️ Dockerfile changed — rebuild Docker image manually for OS/ENV updates")
        else:
            installed["dockerfile"] = cur_docker
            _save_build_hashes(installed.get("requirements"), installed.get("dockerfile"))
            notes.append("ℹ️ Dockerfile changed (local install — verify any new apt packages manually)")

    if not reqs_changed and not docker_changed:
        notes.append("⚡ No requirements/Docker changes — fast code restart")

    return True, did_work, notes, ""

def _trigger_deploy_webhook(url: str):
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={"Content-Type": "application/json", "User-Agent": "DestinyTG-Updater/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status


def get_deploy_webhook():
    _, _, _, db_webhook = _fetch_upstream_from_db()
    return db_webhook or os.environ.get("DEPLOY_WEBHOOK_URL", "").strip() or None


def get_upstream_config():
    db_repo, db_branch, db_token, _ = _fetch_upstream_from_db()
    repo = db_repo or os.environ.get("UPSTREAM_REPO", "").strip() or None
    branch = db_branch or os.environ.get("UPSTREAM_BRANCH", "").strip() or "main"
    token = db_token or os.environ.get("UPSTREAM_TOKEN", "").strip() or None

    auth_repo = repo
    if repo and token and repo.startswith("https://github.com/") and "@" not in repo:
        auth_repo = repo.replace("https://github.com/", f"https://{token}@github.com/", 1)

    return repo, auth_repo, branch

def get_current_commit(short=True):
    if not Path(".git").exists():
        return "unknown", "No git metadata"
    fmt = "%h|%s" if short else "%H|%s"
    res = srun(["git", "log", "-1", f"--format={fmt}"], capture_output=True, text=True)
    if res.returncode == 0 and "|" in res.stdout:
        sha, msg = res.stdout.strip().split("|", 1)
        return sha, msg
    return "unknown", ""


def run_git_update(repo_override=None, branch_override=None, with_build=None):
    """
    Returns (ok: bool, up_to_date: bool, summary: str, old_sha: str, new_sha: str, changelog: str)
    with_build=False -> Always fast restart (never runs pip or deploy webhook).
    with_build=True  -> Smart build: only runs pip / deploy webhook if requirements.txt or Dockerfile changed.
    with_build=None  -> Falls back to AUTO_PIP_UPDATE env var.
    """
    if with_build is None:
        with_build = os.environ.get("AUTO_PIP_UPDATE", "").lower() in {"1", "true", "yes"}
    repo, auth_repo, branch = get_upstream_config()
    if repo_override:
        repo = repo_override.strip()
        auth_repo = repo
    if branch_override:
        branch = branch_override.strip()

    if not auth_repo:
        return False, False, "UPSTREAM_REPO is not configured in Admin Panel or config.env.", "", "", ""

    old_short, old_msg = get_current_commit(short=True)
    old_full, _ = get_current_commit(short=False)
    if old_full == "unknown" and os.path.exists(".last_commit_sha"):
        old_full = Path(".last_commit_sha").read_text(encoding="utf-8").strip() or "unknown"
        if old_full != "unknown":
            old_short = old_full[:7]
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

    # 1. Fast remote HEAD check (<1 second, ~1 KB) before touching local files
    try:
        ls_proc = srun(
            ["git", "ls-remote", auth_repo, f"refs/heads/{branch}"],
            capture_output=True, text=True, env=git_env, timeout=20
        )
    except TimeoutExpired:
        return False, False, "GitHub check timed out (20s). Check network connection.", old_short, old_short, ""

    if ls_proc.returncode != 0:
        err = ls_proc.stderr.strip()
        if "Authentication failed" in err or "could not read Username" in err or "Repository not found" in err:
            err = "Authentication failed or repo not found — check Repo URL & GitHub Token (PAT)."
        return False, False, f"Git check failed: {err}", old_short, old_short, ""

    remote_lines = ls_proc.stdout.strip().splitlines()
    if not remote_lines:
        return False, False, f"Branch '{branch}' not found on remote repository.", old_short, old_short, ""

    remote_full = remote_lines[0].split()[0].strip()

    installed_hashes = _load_saved_build_hashes()

    # 2. Even if already on the latest commit, still execute pending builds when With Build is clicked
    if old_full != "unknown" and old_full == remote_full:
        if with_build:
            pending = get_pending_build_changes()
            if pending["requirements"] or pending["dockerfile"]:
                b_ok, did_work, b_notes, b_err = _apply_build_actions(True, installed_hashes, old_short)
                if not b_ok:
                    return False, False, b_err, old_short, old_short, ""
                summary = f"Code up to date ({old_short}) | " + " • ".join(b_notes)
                return True, (not did_work), summary, old_short, old_short, ""
        return True, True, f"Already up to date! ({old_short}: {old_msg})", old_short, old_short, ""

    # 3. New commits found — back up local config files and pull shallow snapshot
    backup_files = {}
    for fname in ("config.env", ".env", "update.py"):
        if os.path.exists(fname):
            with open(fname, "rb") as f:
                backup_files[fname] = f.read()

    if not Path(".git").exists():
        srun(["git", "init", "-q"], capture_output=True, text=True, env=git_env)

    # Clear any stale Git lock files left behind by a timed-out or crashed run
    for lock_file in Path(".git").rglob("*.lock"):
        try:
            lock_file.unlink()
        except Exception:
            pass

    exclude_path = Path(".git/info/exclude")
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    exclude_path.write_text(
        "config.env\n.env\n.last_commit_sha\n.last_build_hashes.json\n.restart_msg.json\n"
        "*.session\n*.session*\n*.log\n*.txt\nvenv/\n__pycache__/\ndownloads_*/\n",
        encoding="utf-8",
    )

    srun(["git", "config", "core.fsync", "none"], capture_output=True, text=True, env=git_env)
    if srun(["git", "remote", "set-url", "origin", auth_repo], capture_output=True, text=True, env=git_env).returncode != 0:
        srun(["git", "remote", "add", "origin", auth_repo], capture_output=True, text=True, env=git_env)

    fetch_timeout = int(os.environ.get("GIT_FETCH_TIMEOUT", "300"))
    fetch_cmd = [
        "git", "-c", "core.fsync=none", "-c", "http.version=HTTP/1.1",
        "fetch", "--depth=1", "--no-tags", "origin", branch, "-q",
    ]

    try:
        proc = srun(fetch_cmd, capture_output=True, text=True, env=git_env, timeout=fetch_timeout)
    except TimeoutExpired:
        for fname, content in backup_files.items():
            with open(fname, "wb") as f:
                f.write(content)
        return False, False, f"Git fetch timed out ({fetch_timeout}s). Try again on a stronger connection.", old_short, old_short, ""

    if proc.returncode != 0:
        for fname, content in backup_files.items():
            with open(fname, "wb") as f:
                f.write(content)
        return False, False, f"Git fetch failed: {proc.stderr.strip()}", old_short, old_short, ""

    changelog = ""
    if old_short != "unknown":
        log_proc = srun(
            ["git", "log", f"{old_short}..origin/{branch}", "--oneline", "-n", "10"],
            capture_output=True, text=True, env=git_env
        )
        if log_proc.returncode == 0:
            changelog = log_proc.stdout.strip()

    reset_proc = srun(["git", "reset", "--hard", f"origin/{branch}", "-q"], capture_output=True, text=True, env=git_env)

    for fname, content in backup_files.items():
        if fname == "update.py" and os.path.exists("update.py"):
            continue
        with open(fname, "wb") as f:
            f.write(content)

    if reset_proc.returncode != 0:
        return False, False, f"Git reset failed: {reset_proc.stderr.strip()}", old_short, old_short, ""

    new_short, new_msg = get_current_commit(short=True)
    new_full, _ = get_current_commit(short=False)
    if new_full != "unknown":
        Path(".last_commit_sha").write_text(new_full, encoding="utf-8")

    b_ok, _, build_notes, b_err = _apply_build_actions(bool(with_build), installed_hashes, new_short)
    if not b_ok:
        return False, False, b_err, old_short, new_short, changelog

    summary = f"Updated {old_short} ➔ {new_short} ({new_msg})"
    if build_notes:
        summary += " | " + " • ".join(build_notes)
    return True, False, summary, old_short, new_short, changelog

if __name__ == "__main__" or os.environ.get("AUTO_UPDATE", "").lower() in {"1", "true", "yes"}:
    ok, up_to_date, msg, _, _, _ = run_git_update()
    print(f"[Updater] {msg}")
