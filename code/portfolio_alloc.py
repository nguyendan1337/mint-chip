#!/usr/bin/env python3
"""Portfolio allocation section for the Mint watchlist page.

Reads holdings.json (Dan's actual positions, updated via chat) and a
cached price history (portfolio_prices.csv), tests several ways of
spreading the same money across the same names on past formations,
and recommends a small set of exact-dollar moves toward the
hybrid cap-6 plus tech-cap-50 target.

Display only: nothing here feeds picks, ratings, or gates. Every
public entry point fails soft (returns "" / None) so a missing
holdings file, a stale price cache, or a download failure can never
break a Mint run. Reader copy follows COPY_PHILOSOPHY.md: plain
words, one idea per block, no em dashes, honest about the testing
being past formations on today's holdings.
"""
import html as _html
import json
import os
import time

HOLDINGS_FILE = "holdings.json"
PRICE_CACHE = "portfolio_prices.csv"
SEED_PRICES = os.path.join("..", "portfolio_opt_2026-12-12", "prices.csv")
CACHE_MAX_AGE_S = 24 * 3600
MIN_MOVE = 500.0          # only surface moves at least this large
MAX_TURNOVER = 0.08       # sells capped at this share of the portfolio
MAX_MOVES_EACH = 4        # at most this many sells and this many buys
CORE_BUY_MIN = 4000.0     # adds only to positions already this large,
                          # so rebalancing never builds a new core
                          # position in a small satellite name
TAX_GAIN_LIMIT = 25.0     # never recommend selling a name up at
                          # least this much since buying; the tax
                          # bill eats the allocation gain
# Fallback classification when frame rows are unavailable. Frame
# kind/category wins when present. SPMO, TSLA and TTWO count as
# tech-heavy even though their frame categories are broader.
FALLBACK_FUNDS = {"VGT", "SPMO", "DIVB", "VFLO", "CIBR", "VTV", "IBBQ"}
TECH_HEAVY_EXTRA = {"SPMO", "TSLA", "TTWO"}
# Recommended target, Dan 2026-12-21: cap every name at 6% with
# tech-heavy names capped at 50%. Moves are a half-step toward
# that target, only when distance to target exceeds the band.
REC_STEP = 0.5
REC_BAND = 0.075


# ---------------------------------------------------------------- data
def _load_holdings(base_dir):
    path = os.path.join(base_dir, HOLDINGS_FILE)
    with open(path) as f:
        h = json.load(f)
    positions = {}
    for t, rec in (h.get("positions") or {}).items():
        try:
            value = float(rec.get("value"))
        except Exception:
            continue
        if value <= 0:
            continue
        try:
            gain = float(rec.get("gain_pct"))
        except Exception:
            gain = None
        try:
            shares = float(rec.get("shares"))
        except Exception:
            shares = None
        try:
            cost = float(rec.get("cost_basis"))
        except Exception:
            cost = None
        positions[str(t).upper()] = {"value": value, "gain_pct": gain,
                                     "shares": shares,
                                     "cost_basis": cost}
    if len(positions) < 3:
        return None
    return {"updated": str(h.get("updated") or ""),
            "cash": float(h.get("cash") or 0.0),
            "do_not_sell": {str(t).upper()
                            for t in (h.get("do_not_sell") or [])},
            "positions": positions}


def _read_cache(path):
    import pandas as pd
    px = pd.read_csv(path, index_col=0, parse_dates=True)
    px.columns = [str(c).upper() for c in px.columns]
    return px.sort_index()


def _refresh_prices(base_dir, tickers):
    """7y daily adjusted closes via yfinance. Raises on any failure;
    the caller falls back to whatever cache exists."""
    import pandas as pd
    import yfinance as yf
    raw = yf.download(tickers, period="7y", interval="1d",
                      auto_adjust=True, progress=False, threads=False)
    if raw is None or raw.empty:
        raise RuntimeError("empty download")
    close = raw["Close"] if "Close" in raw else raw
    if isinstance(close, pd.Series):
        close = close.to_frame(tickers[0])
    close.columns = [str(c).upper() for c in close.columns]
    close = close.dropna(how="all")
    if close.empty or len(close) < 300:
        raise RuntimeError("download too short")
    close.to_csv(os.path.join(base_dir, PRICE_CACHE))
    return close


def _load_prices(base_dir, tickers):
    cache = os.path.join(base_dir, PRICE_CACHE)
    px = None
    if os.path.exists(cache):
        try:
            px = _read_cache(cache)
        except Exception:
            px = None
    if px is None:
        seed = os.path.normpath(os.path.join(base_dir, SEED_PRICES))
        if os.path.exists(seed):
            try:
                px = _read_cache(seed)
                px.to_csv(cache)
            except Exception:
                px = None
    missing = [t for t in tickers if px is None or t not in px.columns]
    stale = (not os.path.exists(cache)
             or time.time() - os.path.getmtime(cache) > CACHE_MAX_AGE_S)
    if missing or stale:
        try:
            px = _refresh_prices(base_dir, tickers)
        except Exception:
            pass  # stale cache (or none) is handled by the caller
    if px is None:
        return None
    keep = [t for t in tickers if t in px.columns
            and px[t].notna().sum() > 300]
    if len(keep) < 3:
        return None
    return px[keep]


# ------------------------------------------------------------- schemes
def _norm(weights):
    s = sum(weights.values())
    if s <= 0:
        return {}
    return {k: v / s for k, v in weights.items()}


def _cap(weights, cap):
    w = dict(weights)
    for _ in range(80):
        over = {k: v - cap for k, v in w.items() if v > cap}
        if not over:
            break
        excess = sum(over.values())
        for k in over:
            w[k] = cap
        under = [k for k, v in w.items() if v < cap]
        tot = sum(w[k] for k in under)
        for k in under:
            w[k] += excess * (w[k] / tot if tot else 1.0 / len(under))
    return w


def _available(px, tickers, date):
    hist = px.loc[:date]
    return [t for t in tickers
            if t in hist.columns and hist[t].notna().sum() > 250]


def _is_fund(ticker, meta_map):
    meta = (meta_map or {}).get(ticker) or {}
    if meta.get("kind"):
        return str(meta["kind"]).lower() == "etf"
    return ticker in FALLBACK_FUNDS


def _is_tech_heavy(ticker, meta_map):
    meta = (meta_map or {}).get(ticker) or {}
    return (ticker in TECH_HEAVY_EXTRA
            or str(meta.get("category") or "").lower() == "technology")


def _scheme_weights(name, px, tickers, date, current_w, meta_map=None):
    """Weights for one scheme formed at `date` on prior data only.
    Displayed schemes are balanced 65/35, tech cap, name cap,
    momentum, expected-return tilt and maximal expected return.
    Calmer and blend remain internal suggested-moves inputs."""
    avail = _available(px, tickers, date)
    if len(avail) < 3:
        return {}
    if name in ("current", "recommended", "mintfuse80", "mintfuse70", "mintfuse60"):
        return _norm({t: current_w.get(t, 0.0) for t in avail})
    if name in ("expected8", "max8"):
        # Signal rows, Dan 2026-12-21. Today: expected return
        # signal, with a momentum kicker for max8. Historical
        # formations use momentum-based proxies because past
        # expected returns for these holdings were not recorded:
        # expected8 proxy is half momentum, half calmer; max8
        # proxy is top-8 momentum capped at 15%.
        hist = px.loc[:date]
        recent = date >= px.index.max() - __import__("pandas").Timedelta(days=7)
        if not recent:
            if name == "expected8":
                return _scheme_weights("blend", px, tickers, date,
                                       current_w, meta_map)
            raw = {}
            for t in avail:
                s = hist[t].dropna()
                raw[t] = (max(s.iloc[-21] / s.iloc[-252] - 1.0, 0.0)
                          if len(s) > 252 else 0.0)
            top = sorted(avail, key=lambda t: raw.get(t, 0.0),
                         reverse=True)[:8]
            return _cap(_norm({t: (raw.get(t, 0.0) if t in top else 0.0)
                               for t in avail}), 0.15)
        raw = {}
        for t in avail:
            s = hist[t].dropna()
            mom = (s.iloc[-21] / s.iloc[-252] - 1.0
                   if len(s) > 252 else 0.0)
            signal = (meta_map or {}).get(t, {}).get("signal")
            base = max(float(signal), 0.005) if signal is not None else 0.005
            raw[t] = (base + 0.03 * min(max(mom, 0.0), 1.5)
                      if name == "max8" else base)
        if name == "expected8":
            return _cap(_norm(raw), 0.08)
        top = sorted(avail, key=lambda t: raw.get(t, 0.0),
                     reverse=True)[:8]
        return _cap(_norm({t: (raw.get(t, 0.0) if t in top else 0.0)
                           for t in avail}), 0.15)
    if name == "cap6":
        return _cap(_norm({t: current_w.get(t, 0.0) for t in avail}),
                    0.06)
    if name == "techcap50":
        w = _norm({t: current_w.get(t, 0.0) for t in avail})
        tech_w = sum(w[t] for t in avail if _is_tech_heavy(t, meta_map))
        if tech_w <= 0.50 or tech_w >= 1.0:
            return w
        return {t: w[t] * (0.50 / tech_w
                            if _is_tech_heavy(t, meta_map)
                            else 0.50 / (1.0 - tech_w))
                for t in avail}
    if name in ("core60", "core65", "core70"):
        fund_share = {"core60": 0.60, "core65": 0.65,
                      "core70": 0.70}[name]
        funds = [t for t in avail if _is_fund(t, meta_map)]
        stocks = [t for t in avail if not _is_fund(t, meta_map)]
        if not funds or not stocks:
            return {}
        return {t: (fund_share / len(funds) if t in funds
                    else (1.0 - fund_share) / len(stocks))
                for t in avail}
    if name == "momentum":
        hist = px.loc[:date]
        raw = {}
        for t in avail:
            s = hist[t].dropna()
            raw[t] = max(s.iloc[-21] / s.iloc[-252] - 1.0, 0.0)
        return _cap(_norm(raw), 0.08)
    if name == "calmer":
        rets = px.loc[:date, avail].pct_change().dropna().tail(756)
        iv = 1.0 / rets.std()
        return _norm({t: float(iv[t]) for t in avail})
    if name == "blend":
        a = _scheme_weights("momentum", px, tickers, date, current_w,
                            meta_map)
        b = _scheme_weights("calmer", px, tickers, date, current_w,
                            meta_map)
        return _norm({t: 0.5 * a.get(t, 0.0) + 0.5 * b.get(t, 0.0)
                      for t in avail})
    return {}


def _hold_return(px, weights, start, days=365):
    import pandas as pd
    end = start + pd.Timedelta(days=days)
    total, covered = 0.0, 0.0
    for t, w in weights.items():
        s = px[t].loc[start:end].dropna()
        if len(s) > 1:
            total += w * (s.iloc[-1] / s.iloc[0] - 1.0)
            covered += w
    if covered < 0.8:
        return None
    return total / covered


def _backtest(name, px, tickers, current_w, meta_map=None):
    """December formations (avg/worst 1y), monthly formations
    (blowup rate: down more than 15% over the year), five-year
    multiples with annual re-formation, trailing 3y volatility of
    today's weights."""
    import pandas as pd
    last = px.index.max()
    dec_vals = []
    for y in range(last.year - 6, last.year):
        d = pd.Timestamp(f"{y}-12-10")
        if d + pd.Timedelta(days=365) > last + pd.Timedelta(days=31):
            continue
        w = _scheme_weights(name, px, tickers, d, current_w, meta_map)
        v = _hold_return(px, w, d) if w else None
        if v is not None:
            dec_vals.append(v)
    dec_vals = dec_vals[-6:]
    blow = n_month = 0
    worst_month = None
    for d in pd.date_range("2020-01-31", last - pd.Timedelta(days=365),
                           freq="M"):
        w = _scheme_weights(name, px, tickers, d, current_w, meta_map)
        v = _hold_return(px, w, d) if w else None
        if v is None:
            continue
        n_month += 1
        if v < -0.15:
            blow += 1
        worst_month = v if worst_month is None else min(worst_month, v)
    five = []
    for sy in (last.year - 6, last.year - 5):
        val, ok = 1.0, True
        for k in range(5):
            d = pd.Timestamp(f"{sy + k}-12-10")
            w = _scheme_weights(name, px, tickers, d, current_w, meta_map)
            v = _hold_return(px, w, d) if w else None
            if v is None:
                ok = False
                break
            val *= 1.0 + v
        if ok:
            five.append(val)
    w_today = _scheme_weights(name, px, tickers, last, current_w, meta_map)
    vol = None
    if w_today:
        import numpy as np
        cols = [t for t in w_today if t in px.columns]
        rets = px[cols].pct_change().dropna().tail(756)
        port = rets.mul(pd.Series({t: w_today[t] for t in cols}),
                        axis=1).sum(axis=1)
        if len(port) > 60:
            vol = float(port.std() * np.sqrt(252))
    return {
        "avg_1y": (sum(dec_vals) / len(dec_vals)) if dec_vals else None,
        "worst_1y": min(dec_vals) if dec_vals else None,
        "blowup_rate": (blow / n_month) if n_month else None,
        "five_year": five,
        "vol": vol,
        "weights_today": w_today,
    }


def _mint_fuse_names(base_dir):
    """Latest Mint stock picks and Fuse top two, display variants only."""
    mint=[]; fuse=[]
    try:
        import glob
        frames=sorted(glob.glob(os.path.join(base_dir,"frames","frame_*_daily.json")))
        if frames:
            with open(frames[-1]) as f: frame=json.load(f)
            mint=[str(r.get("ticker")).upper() for r in frame.get("chart",{}).get("stocks",[]) if r.get("ticker")]
    except Exception: mint=[]
    try:
        with open(os.path.join(base_dir,"fuse_shadow.jsonl")) as f:
            lines=[x for x in f if x.strip()]
        if lines:
            rec=json.loads(lines[-1]); fuse=[str(x.get("ticker")).upper() for x in rec.get("picks",[]) if x.get("ticker")]
    except Exception: fuse=[]
    return mint[:10], fuse[:2]

def _blend_weights(base_w,mint,fuse,base_share,mint_share,fuse_share):
    if not mint or not fuse: return {}
    out={t:w*base_share for t,w in base_w.items()}
    for t in mint: out[t]=out.get(t,0.0)+mint_share/len(mint)
    for t in fuse: out[t]=out.get(t,0.0)+fuse_share/len(fuse)
    return _norm(out)

# ------------------------------------------------------- recommendation
def _recommend(px, tickers, holdings, total, meta_map=None):
    """Half-step toward hybrid target: cap every name at 6%, with
    tech-heavy names capped at 50%. Exact-dollar moves of at
    least MIN_MOVE, sells capped at MAX_TURNOVER, ratings
    guardrail, missing-history names keep current weight capped
    at 6% instead of silently targeting zero."""
    last = px.index.max()
    current_w = {t: holdings["positions"][t]["value"] / total
                 for t in tickers}
    target_w = _scheme_weights("cap6", px, tickers, last,
                               current_w, meta_map)
    if not target_w:
        return [], _norm(current_w)
    target_w = dict(target_w)
    for t in tickers:
        if t not in target_w:
            target_w[t] = min(current_w.get(t, 0.0), 0.06)
    target_w = _norm(target_w)
    tech_w = sum(target_w.get(t, 0.0) for t in tickers
                 if _is_tech_heavy(t, meta_map))
    if 0.50 < tech_w < 1.0:
        target_w = _norm({
            t: target_w.get(t, 0.0) * (0.50 / tech_w
                                       if _is_tech_heavy(t, meta_map)
                                       else 0.50 / (1.0 - tech_w))
            for t in tickers})
    distance = 0.5 * sum(abs(current_w.get(t, 0.0)
                             - target_w.get(t, 0.0)) for t in tickers)
    if distance <= REC_BAND:
        return [], _norm(current_w)
    raw = []
    for t in tickers:
        desired = current_w[t] + REC_STEP * (target_w.get(t, 0.0)
                                             - current_w[t])
        delta = desired * total - holdings["positions"][t]["value"]
        if abs(delta) >= MIN_MOVE:
            raw.append({"ticker": t, "delta": delta})
    def rating(t):
        return (meta_map or {}).get(t, {}).get("rating")
    def signal(t):
        v = (meta_map or {}).get(t, {}).get("signal")
        return float(v) if v is not None else 0.0
    sells_list = [m for m in raw if m["delta"] < 0
                  and m["ticker"] not in holdings.get("do_not_sell", set())
                  and (holdings["positions"][m["ticker"]]["gain_pct"]
                       or 0.0) < TAX_GAIN_LIMIT]
    sells_list.sort(key=lambda m: (0 if rating(m["ticker"]) == "SELL" else 1,
                                   signal(m["ticker"]), m["delta"]))
    sells_list = sells_list[:MAX_MOVES_EACH]
    buys_list = [m for m in raw if m["delta"] > 0
                 and rating(m["ticker"]) != "SELL"
                 and holdings["positions"][m["ticker"]]["value"]
                 >= CORE_BUY_MIN]
    buys_list.sort(key=lambda m: (0 if rating(m["ticker"]) == "BUY" else 1,
                                  -m["delta"]))
    buys_list = buys_list[:MAX_MOVES_EACH]
    if not sells_list or not buys_list:
        return [], _norm(current_w)
    sells = sum(-m["delta"] for m in sells_list)
    cap = MAX_TURNOVER * total
    if sells > cap:
        sells_list = [dict(m, delta=m["delta"] * cap / sells)
                      for m in sells_list]
        sells = cap
    buys = sum(m["delta"] for m in buys_list)
    buys_list = [dict(m, delta=m["delta"] * sells / buys)
                 for m in buys_list]
    moves = sells_list + buys_list
    for m in moves:
        m["amount"] = int(round(abs(m["delta"])))
        m["current_value"] = int(round(
            holdings["positions"][m["ticker"]]["value"]))
        m["target_value"] = int(round(
            holdings["positions"][m["ticker"]]["value"] + m["delta"]))
        m["gain_pct"] = holdings["positions"][m["ticker"]]["gain_pct"]
    moves = [m for m in moves if m["amount"] >= 1]
    moves.sort(key=lambda m: (m["delta"] > 0, -abs(m["delta"])))
    rec_w = dict(current_w)
    for m in moves:
        rec_w[m["ticker"]] = (holdings["positions"][m["ticker"]]["value"]
                              + m["delta"]) / total
    return moves, _norm(rec_w)

# -------------------------------------------------------------- render
_CSS = """
.pf-wrap { margin-top: 6px; }
.pf-card { position: relative; overflow: hidden; margin-bottom: 12px;
  border: 1px solid rgba(255,255,255,0.14); border-radius: 16px;
  background: rgba(255,255,255,0.028);
  box-shadow: 0 8px 28px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.18);
  padding: 16px 18px; }
.pf-lead { font-size: 16px; color: #cfd6cf; line-height: 1.6; margin: 0 0 6px; }
.pf-lead b { color: var(--gold); }
.pf-sub { font-size: 14px; color: #93a093; line-height: 1.55; margin: 0 0 12px; }
.pf-scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
.pf-table { width: 100%; border-collapse: collapse; font-size: 15px;
  color: #cfd6cf; min-width: 560px; }
.pf-table th { font-size: 11px; font-weight: 600; letter-spacing: 0.08em;
  text-transform: uppercase; color: #93a093; text-align: right;
  padding: 6px 8px; border-bottom: 1px solid rgba(255,255,255,0.14);
  white-space: nowrap; }
.pf-table th:first-child { text-align: left; }
.pf-table td { text-align: right; padding: 7px 8px; white-space: nowrap;
  border-bottom: 1px solid rgba(255,255,255,0.06);
  font-variant-numeric: tabular-nums; }
.pf-table td:first-child { text-align: left; font-weight: 600; }
.pf-table tr.pf-rec td { background: rgba(255,213,79,0.07); }
.pf-table tr.pf-rec td:first-child { color: var(--gold); }
.pf-table tr.pf-current td { background: rgba(125,211,252,0.08);
  box-shadow: inset 3px 0 0 #7dd3fc; }
.pf-table tr.pf-current td:first-child { color: #7dd3fc; }
.pf-sortable th { cursor: pointer; user-select: none; }
.pf-sortable th:hover { color: var(--gold); }
.pf-pos { color: #4ade80; }
.pf-neg { color: #f87171; }
.pf-moves { list-style: none; margin: 0; padding: 0; }
.pf-moves li { padding: 8px 2px; font-size: 16px;
  color: #cfd6cf; border-bottom: 1px solid rgba(255,255,255,0.06); }
.pf-moves li:last-child { border-bottom: none; }
.pf-act { font-size: 11px; font-weight: 700; letter-spacing: 0.08em;
  border-radius: 8px; padding: 2px 8px; white-space: nowrap; }
.pf-act.sell { color: #f87171; background: rgba(248,113,113,0.10);
  border: 1px solid rgba(248,113,113,0.35); }
.pf-act.buy { color: #4ade80; background: rgba(74,222,128,0.10);
  border: 1px solid rgba(74,222,128,0.35); }
.pf-tick { font-weight: 700; letter-spacing: 0.03em; }
.pf-amt { font-weight: 700; font-variant-numeric: tabular-nums; }
.pf-move-main { display: flex; flex-wrap: wrap; gap: 4px 8px;
  align-items: baseline; }
.pf-position { color: #93a093; font-size: 14px; margin-top: 2px;
  font-variant-numeric: tabular-nums; }
.pf-tag { display: block; color: #93a093; font-size: 13px;
  font-style: italic; margin-top: 2px; }
.pf-hold { min-width: 430px; }
@media (max-width: 700px) {
  .pf-card { padding: 14px 12px; }
  .pf-table, .pf-hold { min-width: 0; font-size: 12px; }
  .pf-table th, .pf-table td { padding: 6px 3px; white-space: normal; }
  .pf-table th { font-size: 9px; letter-spacing: 0.04em; }
}
"""


def _pct(x, signed=True):
    if x is None:
        return "n/a"
    return f"{x * 100:+.1f}%" if signed else f"{x * 100:.1f}%"


def _money(x):
    return f"${x:,.0f}"


def _sort_attr(x):
    if x is None:
        return ""
    return f' data-sort="{float(x):.10g}"'


def _signed_cell(x):
    if x is None:
        return "<td>n/a</td>"
    cls = "pf-pos" if x >= 0 else "pf-neg"
    return f'<td class="{cls}"{_sort_attr(x)}>{_pct(x)}</td>'


# Sortable portfolio tables, Dan 2026-12-21: scoped to
# .pf-sortable only, so Mint and Fuse tables are untouched.
# First click uses each header's data-best direction (best
# first), second click flips. Cells without data-sort (n/a)
# always sort last, in either direction.
_SORT_JS = """<script>(function(){
document.querySelectorAll(".pf-sortable").forEach(function(tbl){
var ths=tbl.querySelectorAll("thead th");
ths.forEach(function(th,ci){
th.addEventListener("click",function(){
var bestAsc=th.getAttribute("data-best")==="asc";
var asc=th.dataset.asc===undefined?bestAsc:th.dataset.asc==="0";
ths.forEach(function(o){delete o.dataset.asc;
o.textContent=o.textContent.replace(/ [\u25b2\u25bc]$/,"");});
th.dataset.asc=asc?"1":"0";
th.textContent+=asc?" \u25b2":" \u25bc";
var body=tbl.querySelector("tbody");
var rows=Array.prototype.slice.call(body.querySelectorAll("tr"));
function val(r){var c=r.children[ci];
var t=c.getAttribute("data-sort");
if(t===null)return null;
var n=parseFloat(t);
return isNaN(n)?String(t).toLowerCase():n;}
rows.sort(function(a,b){
var x=val(a),y=val(b);
if(x===null&&y===null)return 0;
if(x===null)return 1;
if(y===null)return -1;
var c=(typeof x==="number"&&typeof y==="number")
?x-y:String(x).localeCompare(String(y));
return asc?c:-c;});
rows.forEach(function(r){body.appendChild(r);});
});});
});
})();</script>"""


def render_portfolio_section(base_dir, frame_rows=None):
    """HTML for the watchlist 'Your portfolio' section, or "" when
    holdings/prices are unavailable. Never raises."""
    try:
        return _render(base_dir, frame_rows)
    except Exception:
        return ""


def _render(base_dir, frame_rows):
    holdings = _load_holdings(base_dir)
    if not holdings:
        return ""
    tickers = sorted(holdings["positions"])
    mint_names, fuse_names = _mint_fuse_names(base_dir)
    px = _load_prices(base_dir, sorted(set(tickers+mint_names+fuse_names)))
    if px is None:
        return ""
    # Mark to market: share counts times the latest close, so values
    # stay current between Dan's screenshot updates (which are only
    # needed after trades). Gain recomputed from cost basis.
    try:
        full = _read_cache(os.path.join(base_dir, PRICE_CACHE))
        last_px = full.iloc[-1]
        for t, p in holdings["positions"].items():
            if p.get("shares") and t in full.columns:
                price = float(last_px[t])
                if price > 0:
                    p["value"] = p["shares"] * price
                    if p.get("cost_basis"):
                        p["gain_pct"] = (p["value"] / p["cost_basis"]
                                         - 1.0) * 100.0
    except Exception:
        pass
    total = sum(p["value"] for p in holdings["positions"].values())
    if total <= 0:
        return ""
    priced = [t for t in tickers if t in px.columns]
    if len(priced) < 3:
        return ""
    current_w = {t: holdings["positions"][t]["value"] / total
                 for t in priced}

    # Classification for the displayed structure checks. Frame
    # kind/category is authoritative; fallbacks cover a missing row.
    meta_map = {}
    for r in frame_rows or []:
        try:
            ticker = str(r.get("ticker")).upper()
        except Exception:
            continue
        if ticker:
            signal = None
            try:
                if str(r.get("kind")) == "stock":
                    signal = float(r.get("est_next_1y"))
                else:
                    # Fund rows carry a 0-100 quality score, not an
                    # expected return. Map it to a modest return
                    # signal only for ranking the maximal row.
                    signal = 0.04 + (float(r.get("est_next_1y")) - 50.0) * 0.0012
            except Exception:
                signal = None
            meta_map[ticker] = {"kind": r.get("kind"),
                                "category": r.get("category"),
                                "rating": r.get("rating"),
                                "signal": signal}

    moves, rec_w = _recommend(px, priced, holdings, total, meta_map)
    # Final variants, Dan 2026-12-27: keep current, suggested
    # moves, balanced, cap-6 and max expected return; replace
    # weakest tech-cap/momentum/expected-tilt rows with tested
    # Mint/Fuse blends. Display only; Fuse gate unchanged.
    blend_base = rec_w if rec_w else current_w
    mf80 = _blend_weights(blend_base, mint_names, fuse_names, 0.80, 0.10, 0.10)
    mf70 = _blend_weights(blend_base, mint_names, fuse_names, 0.70, 0.10, 0.20)
    mf60 = _blend_weights(blend_base, mint_names, fuse_names, 0.60, 0.25, 0.15)
    schemes = [("current", "Current portfolio", current_w),
               ("core65", "Balanced: 65% ETFs, 35% stocks", None),
               ("cap6", "Cap every name at 6%", None)]
    if mf80:
        schemes.append(("mintfuse80", "Mint/Fuse balanced: 80% moves, 10% Mint, 10% Fuse", mf80))
    if mf70:
        schemes.append(("mintfuse70", "Mint/Fuse offense: 70% moves, 10% Mint, 20% Fuse", mf70))
    if mf60:
        schemes.append(("mintfuse60", "Mint/Fuse safer: 60% moves, 25% Mint, 15% Fuse", mf60))
    schemes.append(("max8", "Max expected return: top 8 names", None))
    if moves and rec_w:
        schemes.insert(1, ("recommended", "After suggested moves", rec_w))
    stats = {}
    for key, _label, static_w in schemes:
        if key == "recommended" and not rec_w:
            continue
        w = static_w if static_w else current_w
        stats[key] = _backtest(key, px, priced, w, meta_map)

    updated = holdings["updated"]
    cash = holdings["cash"]
    parts = [f"<style>{_CSS}</style>",
             '<h2>Your portfolio</h2>',
             '<div class="pf-wrap">',
             '<div class="pf-card">',
             f'<p class="pf-lead"><b>{_money(total + cash)}</b> in total, '
             f'{_money(total)} invested across '
             f'{len(holdings["positions"])} names'
             + (f' and {_money(cash)} in cash' if cash >= 1 else '')
             + (f', as of {_html.escape(updated)}' if updated else '')
             + '.</p>',
             '<p class="pf-sub">The table tests other ways of spreading '
             'the same money across these same names. Each line was '
             'formed on past dates and held for a year, so it compares '
             'the spreads with each other. It is not a forecast, and '
             'the names are the ones held today, which flatters every '
             'line alike. A blowup year means the whole portfolio fell '
             'more than 15%. '
             + "The current portfolio line is today's spread, "
             + ('and the after suggested moves line is the spread '
                'after the moves below, both compared on the same '
                'past formations. ' if moves and rec_w else
                'compared on the same past formations. ')
             + 'Tap a column heading to sort. '
             + 'The balanced line is 65% in ETFs and '
             '35% in stocks, spread evenly inside each side. The '
             'max expected return line holds only the eight names '
             'with the strongest expected return and momentum '
             'signals today, capped at 15% each. Past expected-'
             'return lines use momentum-based stand-ins, because '
             'past expected returns for these names were not '
             'recorded. Tech-heavy names are the technology funds '
             'and stocks, plus the momentum fund, Tesla and '
             'Take-Two.</p>',
             '<div class="pf-scroll">'
             '<table class="pf-table pf-sortable pf-alloc">',
             '<thead><tr><th data-best="asc">Spread</th>'
             '<th data-best="desc">Average year</th>'
             '<th data-best="desc">Worst year</th>'
             '<th data-best="asc">Blowup years</th>'
             '<th data-best="desc">Five years</th>'
             '<th data-best="asc">Bumpiness</th></tr></thead>'
             '<tbody>']
    for key, label, _w in schemes:
        s = stats.get(key)
        if not s:
            continue
        five = "/".join(f"{v:.2f}x" for v in s["five_year"]) or "n/a"
        five_vals = sorted(s["five_year"])
        five_sort = None
        if five_vals:
            mid = len(five_vals) // 2
            five_sort = (five_vals[mid] if len(five_vals) % 2
                         else 0.5 * (five_vals[mid - 1]
                                     + five_vals[mid]))
        cls = (' class="pf-current"' if key == "current" else
               ' class="pf-rec"'
               if key in ("recommended", "core65", "mintfuse80", "max8") else "")
        parts.append(
            f'<tr{cls}><td data-sort="'
            f'{_html.escape(label, quote=True)}">'
            f'{_html.escape(label)}</td>'
            + _signed_cell(s["avg_1y"])
            + _signed_cell(s["worst_1y"])
            + f'<td{_sort_attr(s["blowup_rate"])}>'
            f'{_pct(s["blowup_rate"], signed=False)}</td>'
            + f'<td{_sort_attr(five_sort)}>{five}</td>'
            + f'<td{_sort_attr(s["vol"])}>'
            f'{_pct(s["vol"], signed=False)}</td></tr>')
    parts.append('</tbody></table></div></div>')

    if moves:
        parts.append('<div class="pf-card">')
        parts.append('<p class="pf-lead"><b>Suggested moves.</b> '
                     'A half-step toward capping every name at 6% '
                     'and tech-heavy names at 50%, '
                     'keeping the trading small and skipping sales '
                     'that would trigger a large tax bill. Sells '
                     'first, then buys with the same money.</p>')
        parts.append('<ul class="pf-moves">')
        for m in moves:
            sell = m["delta"] < 0
            tag = ""
            if sell and m["gain_pct"] is not None:
                if m["gain_pct"] < 0:
                    tag = ('<span class="pf-tag">at a loss, so the sale '
                           'also banks a tax loss</span>')
                elif m["gain_pct"] >= 25:
                    tag = (f'<span class="pf-tag">up '
                           f'{m["gain_pct"]:.0f}% since buying, so expect '
                           'a tax bill on the gain</span>')
            parts.append(
                f'<li><div class="pf-move-main">'
                f'<span class="pf-act {"sell" if sell else "buy"}">'
                f'{"SELL" if sell else "BUY"}</span>'
                f'<span class="pf-amt">{_money(m["amount"])}</span>'
                f'<span>of</span>'
                f'<span class="pf-tick">{_html.escape(m["ticker"])}</span>'
                f'</div><div class="pf-position">Position: '
                f'{_money(m["current_value"])} \u2192 '
                f'{_money(m["target_value"])}</div>{tag}</li>')
        parts.append('</ul></div>')

    parts.append('<div class="pf-card">')
    parts.append('<p class="pf-lead"><b>What you hold.</b> '
                 'Tap a column heading to sort.</p>')
    parts.append('<div class="pf-scroll">'
                 '<table class="pf-table pf-hold pf-sortable">')
    parts.append('<thead><tr><th data-best="asc">Name</th>'
                 '<th data-best="desc">Value</th>'
                 '<th data-best="desc">Share</th>'
                 '<th data-best="desc">Gain since buying</th>'
                 '</tr></thead><tbody>')
    for t, p in sorted(holdings["positions"].items(),
                       key=lambda kv: -kv[1]["value"]):
        share = p["value"] / (total + cash) if total + cash else 0
        gain = p["gain_pct"]
        if gain is None:
            gain_html = '<td>n/a</td>'
        else:
            cls = "pf-pos" if gain >= 0 else "pf-neg"
            gain_html = (f'<td class="{cls}"{_sort_attr(gain)}>'
                         f'{gain:+.1f}%</td>')
        parts.append(
            f'<tr><td data-sort="{_html.escape(t, quote=True)}">'
            f'{_html.escape(t)}</td>'
            f'<td{_sort_attr(p["value"])}>{_money(p["value"])}</td>'
            f'<td{_sort_attr(share)}>{share * 100:.1f}%</td>'
            f'{gain_html}</tr>')
    if cash >= 1:
        share = cash / (total + cash)
        parts.append(
            f'<tr><td data-sort="Cash">Cash</td>'
            f'<td{_sort_attr(cash)}>{_money(cash)}</td>'
            f'<td{_sort_attr(share)}>{share * 100:.1f}%</td>'
            '<td>n/a</td></tr>')
    parts.append('</tbody></table></div></div>')
    parts.append('</div>')
    parts.append(_SORT_JS)
    return "\n".join(parts) + "\n"


if __name__ == "__main__":
    import sys
    base = os.path.dirname(os.path.abspath(__file__))
    html_out = render_portfolio_section(base)
    print(html_out if html_out else "(section omitted)")
    sys.exit(0 if html_out else 1)
