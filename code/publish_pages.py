#!/usr/bin/env python3
"""Robust Mint page publishing.

Archive commits stay on main (done by the cron bodies). This script owns the
public page deploy: it syncs a tiny gh-pages branch (index.html,
watchlist.html, watchlist.json, .nojekyll only), pushes it, polls the Pages
build, and verifies the served HTML contains an expected marker.

Exit codes:
  0  served page verified
  3  publish pending (GitHub Pages did not deploy in time); a fallback copy
     was uploaded and publish_pending.json records the retry state. Callers
     must NOT block downstream work on this.
  1  hard failure (git/auth/script error)
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
MAIN_CLONE = HOME / "workspace" / "mint-chip-pages"
DEPLOY_CLONE = HOME / "workspace" / "mint-chip-gh-pages"
PENDING = HOME / "workspace" / "stock-screener" / "publish_pending.json"
REPO = "nguyendan1337/mint-chip"
SITE = "https://nguyendan1337.github.io/mint-chip/"
PAGE_FILES = ["index.html", "watchlist.html", "watchlist.json"]
PAGE_URLS = {"index": SITE, "watchlist": SITE + "watchlist.html"}


def run(cmd, cwd=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {r.stderr.strip()[:500]}")
    return r


def gh_json(args):
    r = run(["gh", "api"] + args)
    return json.loads(r.stdout)


def ensure_deploy_clone():
    if not (DEPLOY_CLONE / ".git").exists():
        run(["git", "clone", "--branch", "gh-pages", "--single-branch",
             f"https://github.com/{REPO}.git", str(DEPLOY_CLONE)])
    run(["git", "fetch", "origin", "gh-pages"], cwd=DEPLOY_CLONE)
    run(["git", "checkout", "gh-pages"], cwd=DEPLOY_CLONE)
    run(["git", "reset", "--hard", "origin/gh-pages"], cwd=DEPLOY_CLONE)


def sync_and_push(date):
    lock = MAIN_CLONE / ".publish.lock"
    lock.touch(exist_ok=True)
    import fcntl
    fh = open(lock, "w")
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        return _sync_and_push_locked(date)
    finally:
        fh.close()


def _sync_and_push_locked(date):
    ensure_deploy_clone()
    for name in PAGE_FILES:
        src = MAIN_CLONE / name
        if src.exists():
            shutil.copy2(src, DEPLOY_CLONE / name)
    (DEPLOY_CLONE / ".nojekyll").touch()
    run(["git", "add", "-A"], cwd=DEPLOY_CLONE)
    status = run(["git", "status", "--porcelain"], cwd=DEPLOY_CLONE).stdout.strip()
    if status:
        run(["git", "-c", "user.name=Mint Publisher",
             "-c", "user.email=mint-publisher@localhost",
             "commit", "-qm", f"Publish Mint pages {date}"], cwd=DEPLOY_CLONE)
        run(["git", "push", "origin", "gh-pages"], cwd=DEPLOY_CLONE)
    head = run(["git", "rev-parse", "HEAD"], cwd=DEPLOY_CLONE).stdout.strip()
    remote = run(["git", "ls-remote", "origin", "gh-pages"],
                 cwd=DEPLOY_CLONE).stdout.split()[0]
    if head != remote:
        raise RuntimeError("gh-pages push not confirmed on origin")
    return head


def served_contains(page, marker):
    url = PAGE_URLS[page] + f"?cb={int(time.time())}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return marker in resp.read().decode("utf-8", "replace")
    except Exception:
        return False


def wait_for_deploy(page, marker, wait_minutes):
    deadline = time.time() + wait_minutes * 60
    rebuilds = 0
    while time.time() < deadline:
        if served_contains(page, marker):
            return True
        try:
            build = gh_json([f"repos/{REPO}/pages/builds/latest"])
        except Exception:
            build = {}
        if build.get("status") == "errored" and rebuilds < 3:
            rebuilds += 1
            run(["gh", "api", "-X", "POST", f"repos/{REPO}/pages/builds"],
                check=False)
        time.sleep(20)
    return served_contains(page, marker)


def upload_fallback(html_path):
    r = run(["/opt/hatch/bin/remote-storage", "upload-file",
             "--path", str(Path(html_path).resolve())], check=False)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return {"raw": r.stdout.strip()[:500]}


def load_pending():
    if PENDING.exists():
        try:
            return json.loads(PENDING.read_text())
        except Exception:
            return {}
    return {}


def save_pending(data):
    if data:
        PENDING.write_text(json.dumps(data, indent=2))
    elif PENDING.exists():
        PENDING.unlink()


def publish(page, marker, date, html_path, wait_minutes):
    head = sync_and_push(date)
    print(f"gh-pages head {head}")
    if wait_for_deploy(page, marker, wait_minutes):
        pending = load_pending()
        pending.pop(page, None)
        save_pending(pending)
        print(f"PUBLISH VERIFIED {page} marker={marker!r}")
        return 0
    fallback = upload_fallback(html_path) if html_path else None
    pending = load_pending()
    pending[page] = {
        "marker": marker,
        "date": date,
        "html": str(html_path) if html_path else None,
        "fallback": fallback,
        "first_pending_at": pending.get(page, {}).get(
            "first_pending_at", datetime.now(timezone.utc).isoformat()),
        "last_attempt_at": datetime.now(timezone.utc).isoformat(),
    }
    save_pending(pending)
    print(f"PUBLISH PENDING {page} fallback={json.dumps(fallback)}")
    return 3


def retry_pending(wait_minutes):
    pending = load_pending()
    if not pending:
        print("NO PENDING PUBLISH")
        return 0
    date = datetime.now().strftime("%Y-%m-%d")
    sync_and_push(date)
    run(["gh", "api", "-X", "POST", f"repos/{REPO}/pages/builds"], check=False)
    still = {}
    for page, info in pending.items():
        if wait_for_deploy(page, info["marker"], wait_minutes):
            print(f"PUBLISH VERIFIED (retry) {page}")
        else:
            info["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
            still[page] = info
            print(f"PUBLISH STILL PENDING {page} since {info['first_pending_at']}")
    save_pending(still)
    return 0 if not still else 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--page", choices=["index", "watchlist"])
    ap.add_argument("--marker")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--html")
    ap.add_argument("--wait-minutes", type=float, default=12)
    ap.add_argument("--retry-pending", action="store_true")
    args = ap.parse_args()
    # Locking lives inside sync_and_push: the publish lock is held only for
    # the git sync/push, never during the Pages build poll, so a slow GitHub
    # deploy cannot block archive pushes or the other page's publish.
    try:
        if args.retry_pending:
            return retry_pending(args.wait_minutes)
        if not args.page or not args.marker:
            ap.error("--page and --marker are required unless --retry-pending")
        return publish(args.page, args.marker, args.date,
                       Path(args.html) if args.html else None,
                       args.wait_minutes)
    except Exception as e:
        print(f"PUBLISH HARD FAILURE: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
