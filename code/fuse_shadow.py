#!/usr/bin/env python3
"""Fuse shadow record (frozen 2026-12-17, Dan approved).

Display shortlist is ten names (2026-12-18, Dan directive):
all ten displayed names are recorded daily in this same file
(shortlist + displayed10) as display history; the scored
verdict remains the top-2 picks only.

Champion: TTM earnings growth >100%, P/E>0, 3 consecutive positive
YoY quarterly net-income growth, rank past-year + 6m return,
top 2, max 1/sector, equal weight, yearly recycling.
Record-only: appends one JSON line per run to fuse_shadow.jsonl.
With --if-missing, reuses today's existing record instead of
appending a duplicate; the Mint daily final stage uses that mode
so the published page carries the same day's Fuse picks.
Never modifies Mint picks, ratings, or holdings.
"""
import json
import os
import sys

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
RD = os.path.join(BASE, "research_data")
OUT = os.path.join(BASE, "fuse_shadow.jsonl")
SECTORS = os.path.join(BASE, "fuse_sectors.json")


def _condense(summary, limit=340):
    """First one/two sentences of a business summary, plain copy:
    no em dashes, no stray control characters, complete sentence."""
    s = " ".join(str(summary or "").split())
    s = "".join(ch if ord(ch) >= 32 else " " for ch in s)
    s = s.replace("\u2014", ", ").replace("\u2013", ", ")
    s = s.replace("\x96", ", ").replace("\x97", ", ")
    if not s:
        return ""
    import re as _re
    s = _re.sub(r"\b(Inc|Corp|Ltd|Co)\. (?=[a-z])", r"\1@@ ", s)
    parts, out = s.split(". "), ""
    for p in parts:
        p = p.replace("@@", ".")
        cand = (out + ". " + p).strip() if out else p.strip()
        if len(cand) > limit and out:
            break
        out = cand
        if len(out) >= 140:
            break
    out = out.strip().rstrip(",")
    if out and not out.endswith("."):
        out += "."
    return out


def business_info(tickers):
    """Company name + what the business does (2026-12-18, Dan
    directive), per ticker: business_summaries.json cache first,
    else yfinance longName/longBusinessSummary, cached back with
    the same locked merge screener.py uses. Never invented:
    a name with no source summary gets an empty business line.
    Fail-soft per ticker."""
    cache_path = os.path.join(BASE, "business_summaries.json")
    cache = {}
    try:
        cache = json.load(open(cache_path))
    except Exception:
        cache = {}
    out, fetched = {}, {}
    for t in tickers:
        e = cache.get(t) or {}
        if e.get("summary"):
            out[t] = dict(name=e.get("name") or t,
                          business=_condense(e["summary"]))
    missing = [t for t in tickers if t not in out]
    if missing:
        try:
            import yfinance as yf
        except Exception:
            yf = None
        for t in missing:
            name, summary = t, ""
            if yf is not None:
                try:
                    info = yf.Ticker(str(t)).info or {}
                    name = (info.get("longName")
                            or info.get("shortName") or t)
                    summary = info.get("longBusinessSummary") or ""
                except Exception:
                    pass
            out[t] = dict(name=name, business=_condense(summary))
            if summary:
                fetched[t] = {"name": name, "summary": summary[:700]}
    if fetched:
        try:
            import fcntl
            with open(cache_path + ".lock", "w") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    current = json.load(open(cache_path))
                except Exception:
                    current = {}
                current.update(fetched)
                tmp = cache_path + f".tmp.{os.getpid()}"
                with open(tmp, "w") as fh:
                    json.dump(current, fh, indent=1)
                os.replace(tmp, cache_path)
        except Exception:
            pass
    return out


_GATE_FAIL_TEXT = {
    "implied_upside": "analysts' average price target sits below "
                      "the current price",
    "filing:ey": "earnings yield in Mint's barred band",
    "filing:cash": "cash is too large a share of assets",
    "filing:lev": "debt is too small a share of assets",
    "filing:ni": "net income yield in Mint's barred band",
    "risk_strikes": "two or more price risk strikes",
}


def mint_gate_info(shortlist):
    """Would each Fuse name pass Mint's stock gates today?
    (2026-12-18, Dan directive; display only.) Mechanical fences
    via production screener._fence_screen_stocks, US-only universe
    via domicile, past-year return vs VGT. Research-stage gates
    (stability grade, expected-return floor) are reported only
    when the name is in today's Mint frame; otherwise stated as
    not evaluated. Fail-soft: unknown on any error."""
    tickers = [p["ticker"] for p in shortlist]
    out = {t: {"pass": None,
               "reason": "Mint gate status could not be "
                         "evaluated today."} for t in tickers}
    try:
        import glob as _glob

        import yfinance as yf

        import screener as _scr
        data = yf.download(tickers + ["VGT"], period="14mo",
                           auto_adjust=True, progress=False,
                           threads=True)["Close"]
        vgt = data["VGT"].dropna()
        vgt_ret = float(vgt.iloc[-1] / vgt.iloc[-253] - 1)
        rows, countries = [], {}
        for t in tickers:
            s = data[t].dropna()
            rows.append(dict(
                ticker=t,
                ret_6m=float(s.iloc[-1] / s.iloc[-127] - 1),
                ret_6m_skip1m=float(s.iloc[-22] / s.iloc[-148] - 1)
                if len(s) > 148 else None,
                ret_1y=float(s.iloc[-1] / s.iloc[-253] - 1)))
            try:
                countries[t] = str(
                    (yf.Ticker(t).info or {}).get("country") or "")
            except Exception:
                countries[t] = ""
        results, _df = _scr._fence_screen_stocks(pd.DataFrame(rows))
        frame_rows = {}
        try:
            _frames = sorted(_glob.glob(
                os.path.join(BASE, "frames", "frame_*_daily.json")))
            if _frames:
                _fd = json.load(open(_frames[-1]))
                frame_rows = {r["ticker"]: r for r in _fd["rows"]
                              if r.get("kind") == "stock"}
        except Exception:
            frame_rows = {}
        for r in rows:
            t = r["ticker"]
            res = results.get(t) or {}
            fails = list(res.get("fails") or [])
            reasons = [_GATE_FAIL_TEXT.get(f, f) for f in fails]
            country = countries.get(t, "")
            if country and country not in ("United States", "USA"):
                fails.append("foreign")
                reasons.insert(
                    0, f"foreign-domiciled ({country}), outside "
                       "Mint's US-only universe")
            if r["ret_1y"] <= vgt_ret:
                fails.append("benchmark")
                reasons.append(
                    "past-year return does not beat Mint's stock "
                    "benchmark")
            fr = frame_rows.get(t)
            if not fails:
                reason = ("Passes Mint's mechanical gates today: "
                          "past-year return beats the benchmark, "
                          "analyst target above price, filing "
                          "checks clear, fewer than two risk "
                          "strikes.")
                if fr:
                    reason += (
                        f" In today's Mint frame with stability "
                        f"{fr.get('stability')} and expected return "
                        f"{float(fr.get('est_next_1y') or 0) * 100:+.1f}%; "
                        f"{fr.get('outcome_reason') or ''}").rstrip()
                else:
                    reason += (" Mint research scores were not "
                               "evaluated for this name.")
                out[t] = {"pass": True,
                          "reason": reason.replace("\u2014", ",")}
            else:
                out[t] = {
                    "pass": False,
                    "reason": "Would not pass Mint's gates today: "
                              + "; ".join(reasons) + "."}
    except Exception:
        pass
    return out


def enrich_shortlist(rec):
    info = business_info([p["ticker"] for p in rec["shortlist"]])
    gates = mint_gate_info(rec["shortlist"])
    for p in rec["shortlist"]:
        e = info.get(p["ticker"]) or {}
        p["name"] = e.get("name") or p["ticker"]
        p["business"] = e.get("business") or ""
        p["mint_gate"] = gates.get(p["ticker"]) or {
            "pass": None, "reason": "Mint gate status could not "
                                    "be evaluated today."}
    return rec


def thesis_text(ticker, growth, ret1y, ret6m, sector="?"):
    """Plain reader thesis from the pick's own stats (2026-12-18,
    Dan directive: each Fuse pick expands into its thesis).
    Honest, not promising, no em dashes."""
    g = growth * 100
    r1 = ret1y * 100
    r6 = ret6m * 100
    sec = (f" It sits in {sector}." if sector and sector != "?"
           else "")
    if r6 >= 0:
        run = (f"its stock is up {r1:+.0f}% over the past year "
               f"and {r6:+.0f}% over the past six months")
    else:
        run = (f"its stock is up {r1:+.0f}% over the past year, "
               f"though it has cooled {r6:+.0f}% over the past "
               "six months")
    return (f"{ticker} is here because its earnings grew "
            f"{g:+.0f}% over the past year, with three straight "
            f"quarters of earnings gains, and {run}.{sec} Fuse "
            "looks for exactly that pairing: profits more than "
            "doubling while the price run is still strong, the "
            "pattern that has preceded the biggest next-year "
            "gains in testing. The risk is the flip side: runs "
            "this steep often reverse hard, most names like this "
            "do not double again, and nothing here promises it "
            "continues.")


def existing_record(date_str):
    """Latest recorded Fuse entry for date_str, or None."""
    if not os.path.exists(OUT):
        return None
    found = None
    with open(OUT) as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("date") == date_str:
                found = rec
    return found


def main(update_shortlist=False, if_missing=False):
    today = pd.Timestamp.now(tz="America/Los_Angeles").tz_localize(None)
    if if_missing and not update_shortlist:
        existing = existing_record(str(today.date()))
        if existing is not None:
            print(f"Fuse record for {today.date()} already exists; "
                  "reusing it without appending a duplicate.")
            print(json.dumps(existing, indent=1))
            return 0
    q = pd.read_csv(
        f"{RD}/fundamentals/fundamentals_balance_sheet_quarterly_pit.csv",
        parse_dates=["period_end", "filed_date"])
    q["ticker"] = q["tickers"].astype(str).str.split().str[0]
    q = q[q.filed_date <= today].sort_values("filed_date")
    rows = []
    for t, gall in q.groupby("ticker"):
        g = gall.dropna(subset=["net_income"]).drop_duplicates(
            "period_end", keep="first").sort_values("period_end")
        if len(g) < 8:
            continue
        ni = g.net_income.values.astype(float)
        diffs = ni[-3:] - ni[-6:-3] if len(ni) >= 6 else []
        # YoY diffs for last 3 quarters: quarter i vs i-3 (standalone
        # Q1-Q3 reporting cadence), matching the backtest definition
        last3 = [ni[-1] - ni[-4], ni[-2] - ni[-5], ni[-3] - ni[-6]] \
            if len(ni) >= 6 else []
        consec = int(sum(1 for x in last3 if x > 0)) if last3 else 0
        ttm, prior = ni[-4:].sum(), ni[-8:-4].sum()
        sh = gall.shares_outstanding.dropna()
        if not len(sh):
            sh = gall.shares_diluted_wavg.dropna()
        if not len(sh) or prior == 0:
            continue
        rows.append(dict(ticker=t, growth=(ttm - prior) / abs(prior),
                         ttm=ttm, shares=float(sh.iloc[-1]), consec=consec))
    d = pd.DataFrame(rows)
    cand = d[(d.growth > 1) & (d.ttm > 0) & (d.consec >= 3)].copy()
    print(f"candidates pre-price: {len(cand)}")
    import yfinance as yf
    ticks = sorted(cand.ticker.unique())
    data = yf.download(ticks, period="14mo", auto_adjust=True,
                       progress=False, threads=True)
    px = data["Close"]
    sectors = {}
    if os.path.exists(SECTORS):
        sectors = json.load(open(SECTORS))
    out = []
    for _, r in cand.iterrows():
        s = px[r.ticker].dropna() if r.ticker in px else pd.Series(dtype=float)
        if len(s) < 260:
            continue
        price = float(s.iloc[-1])
        mcap = price * r.shares
        if price < 5 or mcap < 2e9:
            continue
        out.append(dict(ticker=r.ticker, price=round(price, 2),
                        mcap=mcap, pe=mcap / r.ttm, growth=r.growth,
                        ret1y=price / float(s.iloc[-253]) - 1,
                        ret6m=price / float(s.iloc[-127]) - 1,
                        sector=sectors.get(r.ticker, "?"),
                        consec=int(r.consec)))
    c = pd.DataFrame(out)
    c["score"] = c.ret1y.clip(upper=3) + c.ret6m.clip(upper=2)
    c = c.sort_values("score", ascending=False)
    picks, seen = [], set()
    for _, r in c.iterrows():
        if r.sector in seen and r.sector != "?":
            continue
        seen.add(r.sector)
        picks.append(r)
        if len(picks) == 2:
            break
    rec = dict(date=str(today.date()),
               picks=[dict(ticker=p.ticker, price=p.price,
                           growth=round(float(p.growth), 3),
                           ret1y=round(float(p.ret1y), 3),
                           ret6m=round(float(p.ret6m), 3),
                           sector=p.sector) for p in picks],
               candidates=int(len(c)),
               top10=c.head(10).ticker.tolist(),
               displayed10=c.head(10).ticker.tolist(),
               shortlist=[dict(ticker=r.ticker, price=round(float(r.price),2),
                               growth=round(float(r.growth),3),
                               ret1y=round(float(r.ret1y),3),
                               ret6m=round(float(r.ret6m),3),
                               sector=r.sector,
                               thesis=thesis_text(
                                   r.ticker, float(r.growth),
                                   float(r.ret1y), float(r.ret6m),
                                   r.sector))
                          for r in c.head(10).itertuples()])
    enrich_shortlist(rec)
    # Visibility flags (2026-12-18, display only): recent spinoff /
    # new listing with limited standalone history, foreign domicile.
    # Never affects picks; fails soft.
    try:
        import datetime as _dt
        _flag_path = os.path.join(BASE, "fuse_flags.json")
        _flags = {}
        if os.path.exists(_flag_path):
            _flags = json.load(open(_flag_path))
        for _p in rec["shortlist"]:
            _t = _p["ticker"]
            try:
                _info = yf.Ticker(_t).info or {}
                _notes = []
                _country = str(_info.get("country") or "")
                if _country and _country not in ("United States", "USA"):
                    _notes.append(
                        f"foreign-domiciled ({_country}), "
                        "outside Mint universe")
                _first = _info.get("firstTradeDateEpochUtc")
                if _first:
                    _age_y = ((_dt.datetime.now(_dt.timezone.utc)
                               .timestamp() - float(_first))
                              / (365.25 * 86400))
                    if _age_y < 3:
                        _notes.append(
                            "recent listing/spinoff, limited "
                            "standalone history")
                if _notes:
                    _flags[_t] = "; ".join(_notes)
                elif _t in _flags and "spinoff" not in _flags[_t]:
                    pass
            except Exception:
                continue
        with open(_flag_path, "w") as _fh:
            json.dump(_flags, _fh)
    except Exception:
        pass
    if update_shortlist:
        # Display-only refresh (2026-12-18): replace today's
        # shortlist with the top 10; the shadow top-2 record is
        # never touched, and only when the recomputed top 2
        # matches the recorded picks exactly.
        lines = [ln for ln in open(OUT) if ln.strip()]
        last = json.loads(lines[-1])
        assert last["date"] == rec["date"], "no record for today"
        assert [p["ticker"] for p in last["picks"]] == \
            [p["ticker"] for p in rec["picks"]], "top-2 changed"
        last["shortlist"] = rec["shortlist"]
        last["top10"] = rec["top10"]
        last["displayed10"] = rec["displayed10"]
        lines[-1] = json.dumps(last) + "\n"
        with open(OUT, "w") as f:
            f.writelines(lines)
        print("shortlist updated to top 10; picks unchanged:",
              [p["ticker"] for p in last["picks"]])
        print(json.dumps(last, indent=1))
        return 0
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(json.dumps(rec, indent=1))
    return 0


def enrich_today():
    """Display-only: add name/business to today's existing record.
    Picks, prices, order untouched."""
    lines = [ln for ln in open(OUT) if ln.strip()]
    last = json.loads(lines[-1])
    before = [(p["ticker"], p["price"]) for p in last["picks"]]
    enrich_shortlist(last)
    assert [(p["ticker"], p["price"]) for p in last["picks"]] == before
    lines[-1] = json.dumps(last) + "\n"
    with open(OUT, "w") as f:
        f.writelines(lines)
    for p in last["shortlist"]:
        print(p["ticker"], "|", p.get("name"), "|",
              (p.get("business") or "")[:110])
    return 0


if __name__ == "__main__":
    if "--enrich-shortlist" in sys.argv:
        sys.exit(enrich_today())
    sys.exit(main(update_shortlist="--update-shortlist" in sys.argv,
                  if_missing="--if-missing" in sys.argv))
