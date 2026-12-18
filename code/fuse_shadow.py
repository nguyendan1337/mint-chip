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


def main(update_shortlist=False):
    q = pd.read_csv(
        f"{RD}/fundamentals/fundamentals_balance_sheet_quarterly_pit.csv",
        parse_dates=["period_end", "filed_date"])
    q["ticker"] = q["tickers"].astype(str).str.split().str[0]
    today = pd.Timestamp.now(tz="America/Los_Angeles").tz_localize(None)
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


if __name__ == "__main__":
    sys.exit(main(update_shortlist="--update-shortlist" in sys.argv))
