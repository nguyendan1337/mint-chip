#!/usr/bin/env python3
"""Bound Mint storage growth forever. Idempotent; safe to run anytime.

Rules (Dan, 2026-12-30):
- logs: gzip after 30 days, delete gz after 365 days (GitHub releases archive daily logs)
- local frames/manifests: gzip after 45 days (repo archive copies are already .json.gz;
  recent local frames stay plain JSON for rerender/audit tooling)
- intermediates: research bundles deleted after 21 days, charts after 45 days
  (published pages live on the gh-pages branch; fallback links expire anyway)
- scratch: delete study scratch dirs older than 14 days
- report sizes and warn past thresholds; never deletes ledgers, research_data,
  holdings, or anything under research_data/
"""
import gzip
import json
import shutil
import subprocess
import time
from pathlib import Path

SS = Path.home() / "workspace" / "stock-screener"
NOW = time.time()
DAY = 86400
actions = []


def age_days(p):
    return (NOW - p.stat().st_mtime) / DAY


def gzip_file(p):
    out = p.with_suffix(p.suffix + ".gz")
    if out.exists():
        return
    with open(p, "rb") as f_in, gzip.open(out, "wb", compresslevel=9) as f_out:
        shutil.copyfileobj(f_in, f_out)
    p.unlink()
    actions.append(f"gzipped {p.name}")


def main():
    logs = SS / "logs"
    if logs.exists():
        for p in logs.iterdir():
            if p.suffix == ".log" and age_days(p) > 30:
                gzip_file(p)
            elif p.name.endswith(".log.gz") and age_days(p) > 365:
                p.unlink(); actions.append(f"deleted old log {p.name}")
    for d in ("frames", "manifests"):
        root = SS / d
        if root.exists():
            for p in root.glob("*.json"):
                if age_days(p) > 45:
                    gzip_file(p)
    for p in SS.glob("research_bundle_*.json"):
        if age_days(p) > 21:
            p.unlink(); actions.append(f"deleted bundle {p.name}")
    for pat in ("chart_*.html", "watchlist_chart_*.html"):
        for p in SS.glob(pat):
            if age_days(p) > 45:
                p.unlink(); actions.append(f"deleted chart {p.name}")
    scratch = Path.home() / "workspace" / ".scratch"
    if scratch.exists():
        for p in scratch.iterdir():
            if p.is_dir() and age_days(p) > 14:
                shutil.rmtree(p, ignore_errors=True)
                actions.append(f"deleted scratch {p.name}")

    def du(path):
        r = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True)
        return int(r.stdout.split()[0]) if r.returncode == 0 else 0

    report = {
        "actions": len(actions),
        "workspace_gb": round(du(Path.home() / "workspace") / 1e9, 2),
        "stock_screener_gb": round(du(SS) / 1e9, 2),
        "cache_mb": round(du(SS / "cache") / 1e6) if (SS / "cache").exists() else 0,
        "logs_mb": round(du(logs) / 1e6) if logs.exists() else 0,
        "frames_mb": round(du(SS / "frames") / 1e6) if (SS / "frames").exists() else 0,
    }
    warnings = []
    if report["workspace_gb"] > 60:
        warnings.append("workspace over 60GB")
    if report["cache_mb"] > 900:
        warnings.append("StepCache over its 750MB cap")
    report["warnings"] = warnings
    print(json.dumps(report, indent=2))
    for a in actions[:20]:
        print(a)
    return 1 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
