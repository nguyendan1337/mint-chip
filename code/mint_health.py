#!/usr/bin/env python3
"""Mint health watchdog: detect failures, apply safe repairs, escalate rest.

Run by the mint-health hook every 6 hours as a backstop, and with
--in-run at the start of the pre-run, daily final, and watchlist runs
(Dan approved 2026-12-30) so a run detects, safely repairs, verifies,
and then continues its stage instead of failing. In-run mode differs
only in that a long-pending page publish is a warning, never an
escalation: publish-pending must not block a run (decoupled protocol;
the mint-publish-retry hook owns retries). Prints one JSON object:
{ok, mode, repairs[], warnings[], escalations[], checks{}}. Exit 0
healthy/repaired, 2 escalations need a human/agent. Each invocation
attempts each repair once; callers cap repair attempts at 2 per
failure class per run, then stop and report. Safe repairs only:
storage guard, pip reinstall from requirements, stale price lock
removal, Pages source reset, stale page republish. Never trades,
never edits picks/ratings/ledgers, never rewrites history.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HOME = Path.home()
SS = HOME / "workspace" / "stock-screener"
REPO = HOME / "workspace" / "mint-chip-pages"
SITE = "https://nguyendan1337.github.io/mint-chip/"
repairs, warnings, escalations, checks = [], [], [], {}
IN_RUN = "--in-run" in sys.argv[1:]


def run(cmd, cwd=None, timeout=120):
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def check(name, ok, detail=""):
    checks[name] = {"ok": bool(ok), "detail": detail}
    return ok


def du_gb(path):
    r = run(["du", "-sb", str(path)])
    return int(r.stdout.split()[0]) / 1e9 if r.returncode == 0 else 0


def served(url):
    try:
        with urllib.request.urlopen(url + f"?cb={int(time.time())}", timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        return ""


def main():
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    today = now.strftime("%Y-%m-%d")
    weekday = now.weekday() < 5

    # Storage / cache caps -> storage guard repair
    ws = du_gb(HOME / "workspace")
    cache_mb = du_gb(SS / "cache") * 1000 if (SS / "cache").exists() else 0
    if not check("workspace_under_60gb", ws < 60, f"{ws:.1f}GB") or \
       not check("cache_under_900mb", cache_mb < 900, f"{cache_mb:.0f}MB"):
        r = run([sys.executable, str(SS / "storage_guard.py")], timeout=600)
        repairs.append(f"ran storage_guard (exit {r.returncode})")
        if du_gb(HOME / "workspace") >= 60:
            escalations.append("workspace still over 60GB after storage guard")

    # Python packages -> reinstall repair
    r = run([sys.executable, "-c", "import yfinance, feedparser, pandas, numpy"])
    if not check("python_packages", r.returncode == 0, r.stderr.strip()[-200:]):
        r2 = run([sys.executable, "-m", "pip", "install", "--break-system-packages",
                  "-q", "-r", str(SS / "requirements.txt")], timeout=900)
        r3 = run([sys.executable, "-c", "import yfinance, feedparser, pandas, numpy"])
        if r3.returncode == 0:
            repairs.append("reinstalled python packages from requirements.txt")
        else:
            escalations.append("python packages broken and reinstall failed")

    # Stale price-store lock -> remove if owner dead
    lock = SS / "price_cache" / ".lock"
    if lock.exists():
        try:
            pid = int(lock.read_text().strip().split()[0])
            os.kill(pid, 0)
            check("price_lock", True, f"held by live pid {pid}")
        except (ValueError, IndexError):
            check("price_lock", True, "unparseable, left alone")
        except ProcessLookupError:
            lock.unlink()
            repairs.append("removed stale price_cache lock (dead owner)")
            check("price_lock", True, "stale lock removed")
        except PermissionError:
            check("price_lock", True, "held by live pid")

    # Core state files parse
    for name in ("research_store.json", "holdings.json", "watchlist.json"):
        p = SS / name
        try:
            json.loads(p.read_text())
            check(f"json_{name}", True)
        except Exception as e:
            check(f"json_{name}", False, str(e)[:200])
            escalations.append(f"{name} does not parse: {e}")

    # GitHub auth + Pages configuration
    r = run(["gh", "auth", "status"])
    if not check("gh_auth", r.returncode == 0):
        escalations.append("GitHub CLI auth is broken; publishing will fail")
    else:
        r = run(["gh", "api", "repos/nguyendan1337/mint-chip/pages",
                 "--jq", ".source.branch"])
        if not check("pages_source_gh_pages", r.stdout.strip() == "gh-pages",
                     r.stdout.strip()):
            r2 = run(["gh", "api", "-X", "PUT",
                      "repos/nguyendan1337/mint-chip/pages",
                      "-f", "source[branch]=gh-pages", "-f", "source[path]=/"])
            if r2.returncode == 0:
                repairs.append("reset Pages source to gh-pages branch")
            else:
                escalations.append("Pages source is not gh-pages and reset failed")
        r = run(["git", "ls-tree", "--name-only", "origin/gh-pages"], cwd=REPO)
        files = sorted(r.stdout.split())
        if not check("gh_pages_exact_files",
                     files == [".nojekyll", "index.html", "watchlist.html",
                               "watchlist.json"], ",".join(files)):
            escalations.append(f"gh-pages branch has unexpected files: {files}")

    # Canonical cron instruction files match their pointer hashes
    cron_dir = HOME / "workspace/goals/stock-screener-improvements-and-watchlist-mode/crons"
    for md in cron_dir.rglob("mint-chip-*.md"):
        text = md.read_text(errors="replace")
        m = re.search(r"(~/workspace/cron_surgery/\S+\.txt) \(sha256 ([0-9a-f]{64})\)", text)
        if not m:
            continue
        target = Path(m.group(1).replace("~", str(HOME), 1))
        if not target.exists():
            check(f"canonical_{target.name}", False, "missing")
            escalations.append(f"canonical instruction file missing: {target.name}")
            continue
        import hashlib
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if not check(f"canonical_{target.name}", digest == m.group(2)):
            escalations.append(f"canonical file hash mismatch: {target.name}")

    # Pending publish age (retry hook owns retries; escalate if very old)
    pending_file = SS / "publish_pending.json"
    if pending_file.exists():
        try:
            pending = json.loads(pending_file.read_text())
            oldest = min(v["first_pending_at"] for v in pending.values())
            age_h = (datetime.now(ZoneInfo("UTC")) -
                     datetime.fromisoformat(oldest)).total_seconds() / 3600
            check("publish_pending_age", age_h < 4, f"{age_h:.1f}h")
            if age_h >= 4:
                msg = f"page publish pending {age_h:.1f}h despite retries"
                # In-run: pending publish never blocks the run.
                (warnings if IN_RUN else escalations).append(msg)
        except Exception as e:
            escalations.append(f"publish_pending.json unreadable: {e}")
    else:
        check("publish_pending_age", True, "none pending")

    # Page freshness on weekdays once today's frame exists
    if weekday and now.hour >= 14:
        frames = list((SS / "frames").glob(f"frame_{today.replace('-', '')}_*_daily.json"))
        if frames and not pending_file.exists():
            html = served(SITE)
            fresh = today in html
            if not check("index_fresh_today", fresh):
                r = run([sys.executable, str(SS / "publish_pages.py"),
                         "--page", "index", "--marker", today,
                         "--date", today, "--wait-minutes", "3"], timeout=300)
                if r.returncode == 0:
                    repairs.append("republished stale index page")
                else:
                    escalations.append("index page stale today and republish did not verify")
        else:
            check("index_fresh_today", True, "no frame yet or publish pending")

    print(json.dumps({"ok": not escalations,
                      "mode": "in-run" if IN_RUN else "watchdog",
                      "repairs": repairs, "warnings": warnings,
                      "escalations": escalations, "checks": checks}, indent=2))
    return 2 if escalations else 0


if __name__ == "__main__":
    raise SystemExit(main())
