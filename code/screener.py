#!/usr/bin/env python3
"""
Stock screener: EVERY stock beating your benchmark (full yfinance universe),
fundamentals pulled for all outperformers, trash filtered, scored for
continuation + low drawdown risk, top scorers researched via dynamic news
risk layer. Presents top 10 (max 2 per sector).

Free APIs only: yfinance (screener + prices + fundamentals + news),
Google News RSS. No API keys required.

Universe source: yfinance's screener (Yahoo Finance data), paged in full —
US-listed (NYSE/Nasdaq), market cap >= $2B, price >= $5 by default.

Usage:
  python3 screener.py --benchmark SPMO
  python3 screener.py --benchmark VGT --test   (quick test, 60 outperformers max)
  python3 screener.py --compare-benchmarks     (show SPMO vs VGT vs DIVB vs VFLO)
  python3 screener.py --min-mcap 1000000000    (include smaller caps)

Stored in: ~/workspace/stock-screener/
Run whenever you want fresh results.
"""
import argparse
import os
import re
import sys
import time
import warnings
# Pin the process timezone to the user's timezone (America/Los_Angeles).
# datetime.now() follows the ambient TZ, which varies between execution
# contexts (interactive shells, cron workers, subagents) — without this pin,
# evening runs produced UTC-dated cache partitions, log files, and bundle
# names (e.g. cache/20261004 for an Oct 3 run), splitting the warm cache
# and mislabeling research provenance. All pipeline dates are user-local.
os.environ["TZ"] = "America/Los_Angeles"
time.tzset()
from collections import Counter
from datetime import datetime, timedelta, timezone


def run_stamp():
    """Human page stamp: '2026-10-05 1:30pm PT' (TZ pinned above)."""
    return datetime.now().strftime("%Y-%m-%d %-I:%M%p").lower() + " PT"


def pipeline_today():
    """Cache-partition date: user-local, rewound to Friday on weekends.

    Markets are closed Sat/Sun, so a weekend run would refetch Friday's
    closes into a new partition. Rewinding to Friday lets weekend runs reuse
    the warm partition instead. Log/bundle/chart filenames keep the true
    date — only the cache partition rewinds."""
    d = datetime.now().date()
    if d.weekday() == 5:      # Saturday -> Friday
        d -= timedelta(days=1)
    elif d.weekday() == 6:    # Sunday -> Friday
        d -= timedelta(days=2)
    return d.strftime("%Y%m%d")

warnings.filterwarnings("ignore")

try:
    import yfinance as yf
    import pandas as pd
    import numpy as np
    import requests
    import feedparser
except ImportError as e:
    print(f"Missing dependency: {e}")
    print("Run: pip3 install --break-system-packages yfinance pandas numpy requests feedparser")
    sys.exit(1)

CACHE_DIR = "cache"
BENCHMARK_CHOICES = ["SPMO", "VGT", "DIVB", "VFLO", "VOO"]

# ETF portfolio dedupe aliases: tickers mapping to the same underlying
# portfolio (different wrappers). Surfaced by research; extend as found.
_ETF_PORTFOLIO_ALIASES = {
    "qqq": "nasdaq100",
    "qqqm": "nasdaq100",
}

# Generic negative sentiment words (not event-specific, just tone)
NEGATIVE_WORDS = {
    "downgrade", "downgraded", "miss", "misses", "warning", "lawsuit",
    "investigation", "probe", "cut", "cuts", "layoff", "fraud",
    "default", "bankruptcy", "recall", "fine", "penalty", "concern",
    "fear", "risk", "fall", "falls", "drop", "drops", "plunge",
    "slump", "weak", "disappoint", "scandal", "resign"
}

# Fundamental good-news words only: earnings/contract/approval milestones.
# Deliberately EXCLUDES analyst upgrades, price targets, and social-media
# chatter — those are noise, not thesis-changing developments.
POSITIVE_WORDS = {
    "raised guidance", "raises guidance", "beat estimates", "beats estimates",
    "topped estimates", "record revenue", "record earnings", "record profit",
    "contract win", "contract awarded", "wins contract", "deal signed",
    "fda approval", "approved by fda", "regulatory approval",
    "dividend increase", "raises dividend", "dividend raised",
    "buyback", "share repurchase",
}

STOPWORDS = set("""
a an the and or but if then else when at by for with about into through during
before after above below to from up down in out on off over under again further
once here there all any both each few more most other some such no nor not only
own same so than too very can will just don should now of as is are was were be
been being have has had having do does did doing would could ought i'm you he she
it we they them his her its our their this that these those i me my we us what
which who whom whose where why how stock market stocks shares price trading
global economy economic economies market markets wall street finance financial
reuters yahoo bloomberg cnbc wsj barron's investing business news today
""".split())


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a") as f:
                f.write(f"{datetime.now().isoformat()} [INFO] {msg}\n")
        except Exception:
            pass


def log_error(msg):
    """Log an error with traceback to console and log file."""
    import traceback
    tb = traceback.format_exc()
    print(f"[{datetime.now().strftime('%H:%M:%S')}] ERROR: {msg}", flush=True)
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a") as f:
                f.write(f"{datetime.now().isoformat()} [ERROR] {msg}\n")
                if tb and "NoneType: None" not in tb:
                    f.write(tb + "\n")
        except Exception:
            pass


def _load_philosophy():
    """Investor philosophy text, stamped into every log and run summary so any
    reviewer (human or LLM) gets the values the mechanism serves."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "PHILOSOPHY.md")) as f:
            return f.read().strip()
    except Exception:
        return ""


def _prune_logs(max_age_days=120, max_mb=500):
    """Bound local run logs on write; durable logs live in releases."""
    try:
        import time as _time
        entries=[]
        total=0
        cutoff=_time.time()-max_age_days*86400
        for name in os.listdir("logs"):
            path=os.path.join("logs",name)
            if not os.path.isfile(path):
                continue
            mtime=os.path.getmtime(path); size=os.path.getsize(path)
            if mtime < cutoff:
                os.remove(path)
            else:
                entries.append((mtime,path,size)); total+=size
        for _,path,size in sorted(entries):
            if total <= max_mb*1024*1024:
                break
            os.remove(path); total-=size
    except Exception:
        pass


def setup_logging():
    """Create logs/ dir and a timestamped log file for this run."""
    global LOG_FILE
    try:
        os.makedirs("logs", exist_ok=True)
        _prune_logs()
        LOG_FILE = os.path.join(
            "logs", f"screener_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        with open(LOG_FILE, "w") as f:
            f.write(f"=== screener run started {datetime.now().isoformat()} ===\n")
            f.write(f"args: {' '.join(sys.argv)}\n")
            f.write(f"cwd: {os.getcwd()}\n")
            phil = _load_philosophy()
            if phil:
                f.write("--- investor philosophy ---\n" + phil + "\n")
                f.write("--- end philosophy ---\n")
    except Exception as e:
        print(f"WARNING: could not set up log file: {e}", flush=True)
        LOG_FILE = None
    return LOG_FILE


def continue_logging(path):
    """Continue a previous phase's log file so one pipeline run = one log.

    Phase A writes its log path into the research bundle meta; Phase B picks
    it up and appends. An auditor (human or LLM) reads a single file and sees
    every stage: universe -> cuts -> research -> selection."""
    global LOG_FILE
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        LOG_FILE = path
        with open(LOG_FILE, "a") as f:
            f.write(f"\n=== continuing log {datetime.now().isoformat()} ===\n")
            f.write(f"args: {' '.join(sys.argv)}\n")
    except Exception as e:
        print(f"WARNING: could not continue log file {path}: {e}", flush=True)
        LOG_FILE = None
    return LOG_FILE


LOG_FILE = None


def get_all_screener_stocks(min_mcap=2_000_000_000, min_price=5.0):
    """Pull the FULL US-listed universe from yfinance's screener (paged).

    Returns list of dicts: ticker / name / pct_52w (52-week % change).
    No cap — this is the broad pool we then filter down to outperformers.
    """
    log("Paging yfinance screener for full US universe (mcap>=${:.0f}B, price>=${:.0f})...".format(
        min_mcap / 1e9, min_price))
    try:
        from yfinance.screener.query import EquityQuery as EqyQy
        q = EqyQy('and', [
            EqyQy('eq', ['region', 'us']),
            EqyQy('is-in', ['exchange', 'NMS', 'NYQ', 'ASE', 'NGM', 'NCM', 'BTS']),
            # NMS/NYQ/ASE + NGM (Nasdaq Global Market) + NCM (Nasdaq Capital
            # Market) + BTS (CBOE BZX). 2026-10-03 audit: NGM/NCM/BTS were
            # missing, silently dropping ~105 US-listed stocks >=$2B including
            # AAOI (+242% 52w%), SITM (+126%), PTGX (+118%) — same bug class as
            # the ETF PCX/BTS fixes. OTC (PNK/OQX/OQB) stays excluded by design
            # (not exchange-listed).
            EqyQy('gte', ['intradaymarketcap', min_mcap]),
            EqyQy('gte', ['intradayprice', min_price]),
        ])
        quotes = []
        offset = 0
        while True:
            # Per-page retry: a 429 on page 6 must not discard pages 1-5.
            # 3 attempts with backoff; accumulated quotes are kept either way.
            batch, total = None, 0
            for attempt in (1, 2, 3):
                try:
                    res = yf.screen(q, size=250, offset=offset,
                                    sortField='intradaymarketcap', sortAsc=False)
                    batch = res.get('quotes', []) or []
                    total = res.get('total', 0)
                    break
                except Exception as e:
                    log(f"  screener page offset {offset}: attempt {attempt} "
                        f"failed ({e})")
                    time.sleep(2 * attempt)
            if batch is None:
                log(f"  screener page offset {offset}: giving up after 3 "
                    f"attempts — keeping {len(quotes)} quotes fetched so far")
                break
            quotes.extend(batch)
            total = total or 0
            log(f"  page offset {offset}: {len(quotes)}/{total} fetched")
            if len(batch) < 250 or (total and len(quotes) >= total):
                break
            offset += 250
            time.sleep(0.4)
        out, seen = [], set()
        _exchanges = {}
        for x in quotes:
            sym = x.get('symbol')
            pct = x.get('fiftyTwoWeekChangePercent')
            if sym and pct is not None and sym not in seen:
                seen.add(sym)
                _exchanges[x.get('exchange')] = \
                    _exchanges.get(x.get('exchange'), 0) + 1
                out.append({
                    "ticker": sym,
                    "name": x.get('longName') or x.get('shortName') or sym,
                    "pct_52w": float(pct),
                })
        log(f"Universe: {len(out)} stocks from yfinance screener")
        log(f"Universe exchanges: {dict(sorted(_exchanges.items(), key=lambda kv: -kv[1]))}")
        return out
    except Exception as e:
        log(f"yfinance screener failed ({e})")
        return []


def _prior_info_records(tickers, cache_root, only_date=None):
    """Most recent cached info records for tickers, recovered from prior
    StepCache date partitions (fundamentals_*.pkl / etf_fundamentals_*.pkl),
    newest partition first. A record counts only if it passes the same
    validity test as a fresh fetch. Returns {ticker: info}.

    only_date (2026-12-02, download audit C-1): restrict the scan to one
    partition. get_fundamentals uses it to consult TODAY's per-set blobs
    before fetching, without letting prior-day records pre-empt a fresh
    fetch (prior days remain failure-fallback only, as before)."""
    import glob as _glob
    import pickle as _pickle
    want = set(tickers)
    found = {}
    if not want or not cache_root or not os.path.isdir(cache_root):
        return found
    if only_date:
        dates = [only_date] if os.path.isdir(
            os.path.join(cache_root, only_date)) else []
    else:
        dates = sorted((d for d in os.listdir(cache_root)
                        if len(d) == 8 and d.isdigit()), reverse=True)
    for d in dates:
        if not want:
            break
        files = sorted(_glob.glob(os.path.join(
            cache_root, d, "fundamentals_*.pkl"))) + sorted(_glob.glob(
                os.path.join(cache_root, d, "etf_fundamentals_*.pkl")))
        for p in files:
            if not want:
                break
            try:
                with open(p, "rb") as f:
                    blob = _pickle.load(f)
            except Exception:
                continue
            if not isinstance(blob, dict):
                continue
            for t in list(want):
                info = blob.get(t)
                if info and info.get("regularMarketPrice") is not None:
                    found[t] = info
                    want.discard(t)
    return found


def get_fundamentals(tickers, workers=6, cache_root=None):
    """Fetch fundamentals via yfinance info for ALL tickers (threaded).

    Fault-tolerant (2026-11-19, pool-audit fix 2): each ticker is retried
    with backoff before being given up, and a ticker still missing after
    that falls back to its most recent cached info record from a prior
    run's StepCache partition (cache_root) rather than running blind.
    Every fallback use is logged.

    PER-TICKER INFO CACHE (2026-12-02, download audit C-1): when
    cache_root is supplied, each ticker is first served from its own
    same-day StepCache entry (info_<TICKER>, the px_<TICKER> pattern),
    then from today's per-set blobs (fundamentals_*/etf_fundamentals_*),
    and only the remainder is fetched; every successful fetch writes
    its info_<TICKER> entry. Because all three callers (daily stocks,
    ETF leg, run_watchlist) come through here, the watchlist no longer
    bypasses the cache and subset/superset calls share records.
    NUANCE, accepted per the audit (INVENTORY Note A): a flow may now
    reuse a record fetched earlier the same day by another flow (e.g.
    the watchlist reusing the daily run's record from ~30 minutes
    earlier). The only price-like fields any consumer reads are
    regularMarketPrice — used as a validity gate and as a fallback
    behind the downloaded closes — plus average-volume fields, also
    fallback-only; everything else consumed is filing-cadence data.
    Same-day values are the values a fresh fetch would return today."""
    log(f"Fetching fundamentals for {len(tickers)} tickers ({workers} threads)...")
    infos = {}
    from concurrent.futures import ThreadPoolExecutor

    cache = None
    if cache_root:
        try:
            from cache import StepCache
            cache = StepCache(cache_root, log=log,
                              date_str=pipeline_today())
        except Exception:
            cache = None
    todo = list(tickers)
    if cache is not None:
        todo = []
        for t in tickers:
            hit = cache.get(f"info_{t}")
            if hit and hit.get("regularMarketPrice") is not None:
                infos[t] = hit
            else:
                todo.append(t)
        if todo and len(infos) < len(tickers):
            blob = _prior_info_records(todo, cache_root,
                                       only_date=pipeline_today())
            if blob:
                infos.update(blob)
                todo = [t for t in todo if t not in infos]
        if infos:
            log(f"fundamentals: {len(infos)}/{len(tickers)} tickers "
                f"served from today's per-ticker/per-set cache")

    def fetch(t):
        for attempt in range(3):
            try:
                info = yf.Ticker(t).info
                if info and info.get("regularMarketPrice") is not None:
                    return t, info
            except Exception:
                pass
            if attempt < 2:
                time.sleep(0.75 * (2 ** attempt))
        return t, None

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for t, info in ex.map(fetch, todo):
            done += 1
            if done % 50 == 0:
                log(f"  fundamentals {done}/{len(todo)}...")
            if info:
                infos[t] = info
                if cache is not None:
                    cache.put(f"info_{t}", info)
    log(f"Got fundamentals for {len(infos)}/{len(tickers)} tickers")
    missing = [t for t in tickers if t not in infos]
    if missing and cache_root:
        recovered = _prior_info_records(missing, cache_root)
        if recovered:
            infos.update(recovered)
            log(f"fundamentals fallback: {len(recovered)}/{len(missing)} "
                f"tickers with no fresh info are running on their most "
                f"recent cached info record: "
                + ", ".join(sorted(recovered)))
    return infos


def apply_trash_filters(rows, closes, infos, us_only=True):
    """Hard filters to drop obvious trash BEFORE scoring, using fundamentals.

    Transparent rules (tune as needed):
    - price history >= 120 trading days
    - 10-day avg dollar volume >= $2M (illiquid = trash)
    - 1y max drawdown not worse than -70% (blown-up behavior)
    - market cap >= $2B and price >= $5 already enforced at screener level
    - us_only: drop companies not domiciled in the United States (yfinance
      'country'; names with no country data are kept, not dropped)
    Everything subtler is handled by the scorer's z-scores.
    Returns (kept_rows, report_dict).
    """
    report = {}
    dropped_names = {}
    def _drop(reason, t):
        report[reason] = report.get(reason, 0) + 1
        dropped_names.setdefault(reason, []).append(t)
    kept = []
    for r in rows:
        t = r["ticker"]
        s = closes.get(t)
        if s is None or len(s) < 120:
            _drop("no_price_history", t)
            continue
        if _religious_theme(r.get("name", ""), t):
            _drop("religious_theme", t)
            continue
        dd = max_drawdown(s)
        if not pd.isna(dd) and dd < -0.70:
            _drop("drawdown_worse_than_-70%", t)
            continue
        info = infos.get(t, {})
        if us_only:
            ctry = info.get("country")
            if ctry and ctry != "United States":
                _drop("foreign_domicile", t)
                continue
        try:
            adv = info.get("averageDailyVolume10Day") or info.get("averageVolume") or 0
            px = info.get("regularMarketPrice") or s.iloc[-1]
            if float(adv) * float(px) < 2_000_000:
                _drop("dollar_volume_lt_$2M", t)
                continue
        except Exception:
            pass
        kept.append(r)
    report["kept"] = len(kept)
    report["dropped_total"] = len(rows) - len(kept)
    report["dropped_names"] = dropped_names
    return kept, report


def download_prices(tickers, period="1y", batch_size=80, min_rows=50):
    """Batch download adjusted closes, in chunks with retry.

    Yahoo rate-limits big batches (shows up as bogus 'possibly delisted'
    errors), so we go chunk by chunk and retry misses individually.

    min_rows is the sanity floor on returned history length. It defaults to
    50 (the 1y use case); short-window callers (e.g. the 5d ledger fetch) must
    pass a smaller floor, or every result is discarded — 5 rows never clears
    a 50-row bar. (This exact bug silently zeroed the ledger price fetch.)
    """
    tickers = list(dict.fromkeys(tickers))  # dedupe, keep order
    log(f"Downloading {period} prices for {len(tickers)} tickers (this takes a bit)...")
    # --- PRICE CACHE AMENDMENT (2026-12-02, Dan directed) -------------------
    # download_prices now routes through price_store.get_closes: a
    # persistent per-ticker store (price_cache/, one file per ticker)
    # that fetches only the missing tail (batched, 15-trading-day
    # overlap, overlap-rescale for Yahoo retroactive adjustments),
    # slices the requested period window locally, and falls back to
    # Stooq (splice-scaled) after one per-ticker retry round. The
    # signature and return contract ({ticker: Close Series}, tickers
    # shorter than min_rows absent) are unchanged. If price_store is
    # unavailable, the legacy fresh-download path below runs exactly
    # as before. See price_store.py for the full design.
    try:
        import price_store as _price_store
        return _price_store.get_closes(tickers, period=period,
                                       min_rows=min_rows, log=log,
                                       batch_size=batch_size)
    except Exception as _ps_e:
        log(f"  price_store unavailable ({_ps_e}), using legacy download")
    closes = {}

    def extract(data, batch):
        got = 0
        if isinstance(data.columns, pd.MultiIndex):
            for t in batch:
                try:
                    s = data[t]["Close"].dropna()
                    if len(s) >= min_rows and t not in closes:
                        closes[t] = s
                        got += 1
                except Exception:
                    continue
        else:
            try:
                s = data["Close"].dropna()
                if len(s) >= min_rows and batch[0] not in closes:
                    closes[batch[0]] = s
                    got += 1
            except Exception:
                pass
        return got

    for i in range(0, len(tickers), batch_size):
        batch = tickers[i:i + batch_size]
        try:
            data = yf.download(
                batch, period=period, auto_adjust=True, progress=False,
                threads=True, group_by="ticker"
            )
            extract(data, batch)
        except Exception as e:
            log(f"  batch {i}-{i + len(batch)} failed ({e}), will retry individually")
        missing = [t for t in batch if t not in closes]
        if missing:
            time.sleep(2)
            for t in missing:
                try:
                    d = yf.download(t, period=period, auto_adjust=True,
                                    progress=False, threads=False)
                    close = d["Close"].dropna() if "Close" in d else pd.Series(dtype=float)
                    # handle single-ticker multiindex quirk
                    if isinstance(close, pd.DataFrame):
                        close = close.iloc[:, 0].dropna()
                    if len(close) >= min_rows:
                        closes[t] = close
                except Exception:
                    continue
                time.sleep(0.3)
        log(f"  progress: {len(closes)}/{len(tickers)}")
        time.sleep(1)
    log(f"Got price history for {len(closes)}/{len(tickers)} tickers")
    return closes


def calc_return(series, days=None):
    if series is None or len(series) < 2:
        return np.nan
    s = series.dropna()
    if days:
        s = s.iloc[-days:] if len(s) >= days else s
    if len(s) < 2:
        return np.nan
    return float(s.iloc[-1] / s.iloc[0] - 1)


def max_drawdown(series):
    s = series.dropna()
    if len(s) < 2:
        return np.nan
    roll_max = s.cummax()
    dd = (s - roll_max) / roll_max
    return float(dd.min())  # negative number, e.g. -0.25


def drawdown_frequency(series, window=21, thresh=-0.10):
    """Fraction of rolling 1-month windows that lost more than 10%.

    Depth-only drawdown misses 'death by a thousand cuts': a name that dips
    15% every other month has the same maxdd as one with a single 15% dip,
    but very different post-buy pain risk. Used to scale the EV downside.
    """
    s = series.dropna()
    if len(s) < window + 1:
        return 0.0
    rets = s.pct_change(window).dropna()
    if len(rets) == 0:
        return 0.0
    return float((rets < thresh).mean())


def zscore(series):
    s = pd.Series(series, dtype=float)
    mu = s.mean(skipna=True)
    sd = s.std(skipna=True)
    if pd.isna(sd) or sd == 0:
        return pd.Series([0.0] * len(s), index=s.index)
    # missing values -> neutral 0, not NaN (NaN would poison the whole score)
    return ((s - mu) / sd).fillna(0)


def build_scores(closes, infos, min_rows=120):
    """Score for: continue to do well + minimize chance of going negative after buying.

    Heavily weights: persistent momentum + trend + quality + LOW risk
    (low vol, shallow drawdown, low leverage, reasonable valuation).

    min_rows: benchmark mode needs 120d+ of history; watchlist mode passes 60
    so short-history names (recent IPOs) are scored, not silently dropped.
    """
    rows = []
    for t, info in infos.items():
        px = closes.get(t)
        if px is None or len(px) < min_rows:
            continue
        daily_ret = px.pct_change().dropna()
        row = {"ticker": t}
        row["sector"] = info.get("sector", "Unknown")
        row["name"] = info.get("longName", t) or t

        # --- momentum / trend ---
        row["ret_1y"] = calc_return(px)
        row["ret_6m"] = calc_return(px, 126)
        # momentum skip: 6m run EXCLUDING the most recent month (21 trading
        # days) — standard academic treatment for short-term reversal.
        # The upside component of EV uses this, not ret_6m.
        row["ret_6m_skip1m"] = (calc_return(px.iloc[:-21], 126)
                               if px is not None and len(px.dropna()) > 21
                               else np.nan)
        row["ret_3m"] = calc_return(px, 63)
        row["ret_1m"] = calc_return(px, 21)
        row["ret_2w"] = calc_return(px, 10)
        sma50 = px.rolling(50).mean().iloc[-1] if len(px) >= 50 else np.nan
        sma200 = px.rolling(200).mean().iloc[-1] if len(px) >= 200 else np.nan
        sma20 = px.rolling(20).mean().iloc[-1] if len(px) >= 20 else np.nan
        last = px.iloc[-1]
        row["above50"] = 1.0 if not pd.isna(sma50) and last > sma50 else 0.0
        row["above200"] = 1.0 if not pd.isna(sma200) and last > sma200 else 0.0
        row["dist_20dma"] = float(last / sma20 - 1) if sma20 and not pd.isna(sma20) and sma20 > 0 else 0.0
        hi252 = px.rolling(252).max().iloc[-1] if len(px) >= 60 else np.nan
        # avoid buying extremely extended into 52w high (reversal risk)
        row["dist_high"] = float(last / hi252) if hi252 and hi252 > 0 else np.nan

        # --- quality ---
        row["roe"] = info.get("returnOnEquity", np.nan)
        row["margin"] = info.get("profitMargins", np.nan)
        row["earn_growth"] = info.get("earningsGrowth", np.nan)
        row["rev_growth"] = info.get("revenueGrowth", np.nan)
        fcf = info.get("freeCashflow", np.nan)
        row["fcf_pos"] = 1.0 if isinstance(fcf, (int, float)) and fcf > 0 else 0.0
        dte = info.get("debtToEquity", np.nan)
        row["dte"] = float(dte) if isinstance(dte, (int, float)) else np.nan

        # --- value (avoid overpaying for momentum) ---
        fpe = info.get("forwardPE", np.nan)
        row["fpe"] = float(fpe) if isinstance(fpe, (int, float)) and fpe > 0 else np.nan
        ptb = info.get("priceToBook", np.nan)
        row["ptb"] = float(ptb) if isinstance(ptb, (int, float)) and ptb > 0 else np.nan

        # --- risk (the "don't go negative right after I buy" part) ---
        row["vol60"] = float(daily_ret.iloc[-60:].std() * np.sqrt(252)) if len(daily_ret) >= 60 else np.nan
        row["maxdd"] = max_drawdown(px)  # negative
        row["dd_freq"] = drawdown_frequency(px)  # how often it hurts, not just how deep
        beta = info.get("beta", np.nan)
        row["beta"] = float(beta) if isinstance(beta, (int, float)) else np.nan

        rows.append(row)

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    # Z-scores (higher = better). Invert bad metrics.
    df["z_6m"] = zscore(df["ret_6m"].fillna(0))
    df["z_3m"] = zscore(df["ret_3m"].fillna(0))
    # blowoff-top penalty: vertical 2-week spike or extended far above 20DMA
    # (buying the spike = the classic "goes negative right after buying")
    spike = (df["ret_2w"].fillna(0) - 0.15).clip(lower=0) + \
            (df["dist_20dma"].fillna(0) - 0.10).clip(lower=0)
    df["z_blowoff"] = zscore(-spike)
    # penalize extremely extended (>0.98 of high) slightly
    df["z_ext"] = zscore((-(df["dist_high"].fillna(0.9) - 0.9).abs()))
    df["z_trend"] = zscore(df["above50"] + df["above200"])

    df["z_roe"] = zscore(df["roe"])
    df["z_margin"] = zscore(df["margin"])
    df["z_earn"] = zscore(df["earn_growth"])
    df["z_fcf"] = zscore(df["fcf_pos"])
    df["z_dte"] = zscore(-df["dte"].fillna(df["dte"].median()))

    df["z_fpe"] = zscore(-df["fpe"].fillna(df["fpe"].median()))
    df["z_ptb"] = zscore(-df["ptb"].fillna(df["ptb"].median()))

    df["z_vol"] = zscore(-df["vol60"].fillna(df["vol60"].median()))
    df["z_dd"] = zscore(df["maxdd"].fillna(df["maxdd"].median()))  # less negative = better
    # penalize high beta (>1.5)
    beta_pen = df["beta"].fillna(1.0).apply(lambda b: -abs(b - 1.0))
    df["z_beta"] = zscore(beta_pen)

    # Weighted composite: momentum 22%, blowoff-avoidance 8%, quality 30%,
    # low-risk 30%, insider/valuation/value 10%. Built for: keep doing well,
    # minimize post-buy drawdown.
    df["base_score"] = (
        0.08 * df["z_6m"] + 0.06 * df["z_3m"] + 0.04 * df["z_ext"] + 0.04 * df["z_trend"]
        + 0.08 * df["z_blowoff"]
        + 0.10 * df["z_roe"] + 0.08 * df["z_margin"] + 0.07 * df["z_earn"] + 0.05 * df["z_fcf"]
        + 0.00 * df["z_vol"] + 0.00 * df["z_dd"] + 0.00 * df["z_beta"]
        + 0.05 * df["z_dte"]
        + 0.03 * df["z_fpe"] + 0.02 * df["z_ptb"]
    )
    # character: the Composure parts the expected-value estimate doesn't
    # already see — quality + entry timing + leverage/value. est uses ret_6m
    # and maxdd directly, so momentum/vol/drawdown z-scores are deliberately
    # excluded here (no double-counting). Used as a multiplier on the EV.
    df["character"] = (
        0.10 * df["z_roe"] + 0.08 * df["z_margin"] + 0.07 * df["z_earn"] + 0.05 * df["z_fcf"]
        + 0.08 * df["z_blowoff"] + 0.04 * df["z_ext"] + 0.04 * df["z_trend"]
        + 0.05 * df["z_dte"] + 0.03 * df["z_fpe"] + 0.02 * df["z_ptb"]
    ).fillna(0)
    return df.sort_values("base_score", ascending=False)


def _enrich_one(t, cache=None):
    """Insider net selling / market cap (90d) and days to next earnings.
    Returns (ticker, insider_ratio, earnings_in_days); None when unknown.

    EARNINGS-DATES TABLE SHARING (2026-12-02, download audit C-3): the
    raw earnings_dates table is read through / written through the
    per-ticker StepCache entry earn_dates_<TICKER> when a cache is
    supplied, so the earnings-gap step (_earnings_dates_one) reuses the
    table enrichment already fetched, and vice versa. Same-day table,
    same values; only the endpoint call is saved.

    POSITIVE-ONLY PERSISTENCE (2026-12-02, same rule as the IU cache):
    the fetch's failure return is None (a failed earnings_dates access
    raises — swallowed below, leaving ed None — or returns None), so
    None is NEVER persisted and the next call re-attempts the fetch.
    A successfully fetched table IS persisted even when it is empty
    (len 0 is a legitimate no-dates answer, distinguishable from the
    None failure return once stored, since StepCache.get returns None
    only on a miss); the earlier `len(ed)` write condition conflated
    the two and re-fetched legitimately empty tables on every call."""
    insider_ratio, earn_days = None, None
    try:
        tk = yf.Ticker(t)
        try:
            it = tk.insider_transactions
            if it is not None and not it.empty:
                d = it.copy()
                d["dt"] = pd.to_datetime(d["Start Date"], errors="coerce", utc=True)
                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=90)
                rec = d[d["dt"] >= cutoff]
                sells = rec[rec["Text"].str.startswith("Sale", na=False)]["Value"].fillna(0).sum()
                buys = rec[rec["Text"].str.contains("Purchase", na=False)]["Value"].fillna(0).sum()
                mcap = tk.info.get("marketCap") if isinstance(tk.info, dict) else None
                if mcap:
                    insider_ratio = float((sells - buys) / mcap)
        except Exception:
            pass
        try:
            ed = None
            if cache is not None:
                ed = cache.get(f"earn_dates_{t}")
            if ed is None:
                ed = tk.earnings_dates
                if cache is not None and ed is not None:
                    try:
                        cache.put(f"earn_dates_{t}", ed)
                    except Exception:
                        pass
            if ed is not None and len(ed):
                idx = ed.index
                try:
                    idx_utc = idx.tz_convert("UTC")
                except Exception:
                    try:
                        idx_utc = idx.tz_localize("UTC")
                    except Exception:
                        idx_utc = idx
                now = pd.Timestamp.now(tz="UTC")
                fut = idx_utc[idx_utc > now]
                if len(fut):
                    earn_days = int((fut[0] - now).total_seconds() // 86400)
        except Exception:
            pass
    except Exception:
        pass
    return t, insider_ratio, earn_days


def enrich_candidates(tickers, workers=6, cache=None):
    """Threaded insider + earnings enrichment for top candidates.

    PER-TICKER ENRICH CACHE (2026-12-02, download audit C-3): results
    are cached per ticker (enrich_<TICKER>) in the StepCache, so a
    ticker appearing in two enrichment sets in one day (the top-100
    enrich_* set and the whole-funnel fence_enrich_* set) is computed
    once; the callers' per-set blobs remain as the outer layer. The
    marketCap .info call inside _enrich_one is NOT replaced by the
    fundamentals record: _fence_screen_stocks receives only the scored
    frame (no infos dict, no market-cap column), so the record is not
    reliably available at every call site (audit C-3 part (iii),
    skipped 2026-12-02).

    POSITIVE-ONLY PERSISTENCE (2026-12-02, same rule as the IU cache):
    _enrich_one swallows every fetch exception, so an all-failure pass
    surfaces as insider_ratio=None AND earnings_in_days=None. That
    result is served to THIS call exactly as before but is NEVER
    persisted — the next set or run re-attempts it instead of freezing
    a transient failure as a confirmed no-insider/no-earnings answer.
    Any result carrying at least one real fetched component (either
    field non-None) IS persisted. Residual ambiguity, accepted: a
    genuinely data-less ticker (no insider trades in 90d and no future
    earnings date on a successfully fetched table) also yields
    (None, None) and so is re-fetched on later calls rather than
    cached — re-fetching is the safe direction under the rule."""
    from cache import StepCache
    from concurrent.futures import ThreadPoolExecutor
    if cache is None:
        cache = StepCache("cache", log=log, date_str=pipeline_today())
    out = {}
    todo = []
    for t in tickers:
        hit = None
        try:
            hit = cache.get(f"enrich_{t}")
        except Exception:
            hit = None
        if hit is not None:
            out[t] = hit
        else:
            todo.append(t)
    if out:
        log(f"enrichment: {len(out)}/{len(tickers)} from per-ticker cache")
    if todo:
        log(f"Enriching {len(todo)} candidates (insider + earnings)...")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            done = 0
            for t, ir, ed in ex.map(
                    lambda t: _enrich_one(t, cache), todo):
                done += 1
                if done % 25 == 0:
                    log(f"  enrichment {done}/{len(todo)}...")
                out[t] = {"insider_ratio": ir, "earnings_in_days": ed}
                if ir is not None or ed is not None:
                    try:
                        cache.put(f"enrich_{t}", out[t])
                    except Exception:
                        pass
    return out


def log_levers(args):
    """Every tunable of the pipeline with its current value and what it does.

    This is the lever panel for an auditor (human or LLM): to change what the
    pipeline selects, push/pull these. Values are read from the live args so
    this block can never go stale."""
    _eb = etf_benchmark(args)
    log("--- pipeline levers (tunables: push/pull these to change selection) ---")
    log(f"universe: yfinance screener, mcap>=${args.min_mcap:.0f}B, price>=${args.min_price:.0f}")
    log(f"benchmark={args.benchmark} (stocks must beat its 1y; 5pp slack on screener 52w%); "
        f"etf_benchmark={_eb} (ETFs must beat its 1y)")
    log("trash filters (hard, pre-scoring): history>=120 trading days; "
        "1y maxDD>=-70%; 10d avg dollar volume>=$2M; US-domiciled only; no religious themes")
    log(f"risk gates (hard, pre-research): ann. 60d vol<={args.max_vol:.0%}; "
        f"maxDD>={args.min_dd:.0%}  (--max-vol, --min-dd)")
    log(f"research pool: STOCKS — consolidated design (2026-11-23): the step-2 fence screen (implied upside >= 0, the four filing legs, price risk strikes; the price stability screen was removed 2026-11-24) runs over the whole scored funnel in Phase A, and the first {STOCK_RESEARCH_BUDGET} screen-passers in base_score order are admitted to research; the lane guarantees (core/persistence/overflow/offense/surge) no longer admit stocks. ETFs — top {args.n_etf_research} by the momentum composite (core), plus persistence seats (picked within {POOL_PERSIST_WINDOW_DAYS}d, max {POOL_PERSIST_MAX}/kind) and a ret_1y overflow lane ({POOL_OVERFLOW_N}/kind), unchanged")
    log(f"final_score = base_w - {args.w_down}*dep + {args.w_up}*cont "
        f"- {args.w_outlier}*excess*dep  (--w-down, --w-up, --w-outlier; "
        "base_w = base_score winsorized at p95, excess = amount above cap)")
    log("base_score(stocks) = 0.08*z_6m + 0.06*z_3m + 0.04*z_ext + 0.04*z_trend "
        "+ 0.08*z_blowoff + 0.10*z_roe + 0.08*z_margin + 0.07*z_earn + 0.05*z_fcf "
        "+ 0.00*z_vol + 0.00*z_dd + 0.00*z_beta + 0.05*z_dte + 0.03*z_fpe + 0.02*z_ptb")
    log("base_score(ETFs)   = 0.12*z_6m + 0.08*z_3m + 0.10*z_1m + 0.05*z_trend "
        "+ 0.05*z_blowoff + 0.00*z_vol + 0.00*z_dd + 0.10*z_dvol + 0.10*z_expense + 0.10*z_aum")
    log("  z glossary: z_6m/3m/1m = trailing returns; z_ext = not extended far below high; "
        "z_trend = above 50/200DMA; z_blowoff = penalizes 2-week vertical spikes (don't buy the top); "
        "z_roe/margin = profitability; z_earn = earnings growth; z_fcf = positive FCF; "
        "z_vol = low 60d vol; z_dd = shallow maxDD; z_beta = beta near 1.0; z_dte = low debt/equity; "
        "z_fpe/ptb = cheapness; z_expense = low fees; z_aum = large AUM (closure safety); "
        "z_dvol = liquidity. Higher z = better; bad metrics inverted.")
    log("stock expected return (v2, live since 2026-11-16) = "
        "(0.5 + 0.5*conf) * (BASE_STOCK 8.22% + 0.044*dividend_up "
        "+ 0.046*buyback - 0.071*big_acquisition "
        "+ 0.035*insider_buying_f4 - 0.050*exec_only) "
        "- uniform 2pp dep haircut; positive fact terms zeroed at "
        "dep_pick >= 0.50 (never binds: dep-blind dep_pick = 0.37 "
        "for every stock in every flow since 2026-12-04); coded dep "
        "is assessed/stored and read by the stability grade only")
    log("  character = Composure z-sum of quality/entry-timing/structure "
        "(excludes momentum+volatility, no double-count), clamped [-2,2]; "
        "computed and stamped for the record, NOT in the EV "
        "(multiplier removed 2026-12-01)")
    log("  character(stocks) = 0.10*z_roe + 0.08*z_margin + 0.07*z_earn + 0.05*z_fcf "
        "+ 0.08*z_blowoff + 0.04*z_ext + 0.04*z_trend + 0.05*z_dte + 0.03*z_fpe + 0.02*z_ptb")
    log("  character(ETFs)   = 0.05*z_blowoff + 0.05*z_trend + 0.10*z_expense "
        "+ 0.10*z_aum + 0.10*z_dvol")
    log("  (z_* are cross-sectional z-scores across the scored outperformer set; "
        "per-ticker character parts are in the 'character breakdown' section)")
    log(f"EV floor --min-est={args.min_est:+.1%}: every pick must earn its place; "
        "empty slots beat filler")
    log("ETF Score 0-100 (absolute grade: expense weight 2, blowoff "
        "calm weight 1, trailing realized vol weight 0.5, F8 "
        "completeness correction; size recorded, not graded); pick "
        "floor 50 (picks only); fund order is the Exp 5 ranker "
        "(predicted next-year relative return + blowup probability, "
        "order only); fund retention/top-seat guarantee removed "
        "2026-12-08 — live slate is the fresh ranker walk")
    log(f"ETF eligibility gate (2026-11-06 late, strike design): "
        f"strikes counted at 6m run > +{ETF_STRIKE_MAX_RUN:.0%}, "
        f"dep_used > {ETF_STRIKE_MAX_DEP:.2f}, maxdd < "
        f"{ETF_STRIKE_MIN_MAXDD:.0%}, dd_freq > "
        f"{ETF_STRIKE_MAX_DDFREQ:.2f}; 0 strikes = tier 1, 1 strike "
        f"= tier 2 (no slot cap), "
        f"{ETF_STRIKE_BAR}+ strikes = barred; barred names stay "
        f"honorable-mention eligible")
    log(f"stock eligibility gate (2026-11-06): implied upside >= 0 "
        f"(dep_used >= {STOCK_GATE_MAX_DEP:.2f} no longer bars since "
        f"2026-12-02: it takes a {DEP_GATE_HAIRCUT:.0%} expected-return "
        f"haircut in est_parts instead); EY band leg "
        f"(2026-11-21): mechanical earnings yield inside "
        f"[{EY_BAND_LO * 100:.2f}%, {EY_BAND_HI * 100:.2f}%] bars "
        f"(undetermined yield never bars); balance-sheet pocket legs "
        f"(2026-11-21): cash >= {BS_CASH_SHARE_MAX * 100:.2f}% of "
        f"assets bars, debt < {BS_LEVERAGE_MIN * 100:.2f}% of assets "
        f"bars (undetermined ratio never bars); net-income band leg "
        f"(2026-11-22): mechanical net income / enterprise value "
        f"inside [{NI_EV_BAND_LO * 100:.2f}%, {NI_EV_BAND_HI * 100:.2f}%] "
        f"bars (undetermined value never bars); barred names stay "
        f"honorable-mention eligible")
    log(f"event veto --veto-dep={args.veto_dep}: reads dep_pick "
        f"(dep-blind constant {DEP_BLIND_VALUE} for stocks), so it "
        "never binds since 2026-12-03")
    log(f"sector cap --max-per-sector={args.max_per_sector} (stocks); "
        f"--max-per-etf-category={args.max_per_etf_category} (ETFs); hard across both "
        "pick passes; cap ties broken by EV (highest-EV names survive)")
    log(f"--max-etf-overlap={args.max_etf_overlap:.0%}: pairwise top-10 holdings "
        f"overlap cap for ETFs, enforced on the SELECTED portfolio: when two "
        f"picks overlap above the cap the lower-EV one is evicted and the slot "
        f"refilled (redundancy is not diversification)")
    log(f"score floor --min-score={args.min_score}")
    log(f"final slots: --n-stocks={args.n_stocks} + --n-etfs={args.n_etfs}")
    log("--- end levers ---")


def apply_risk_gates(df, max_vol=0.80, min_dd=-0.40):
    """Absolute risk gates for the 'don't go negative' goal.

    Relative z-scores can't do this: in a parabolic universe, -40% DD can
    look 'average'. Gate absolutely before research/final selection.

    Fail-closed on missing data: a ticker whose volatility or drawdown can't
    be measured doesn't get the benefit of the doubt (NaN comparisons are
    False in pandas, which would otherwise let unmeasurable names through).
    """
    gated_vol = df["vol60"].fillna(float("inf")) > max_vol
    gated_dd = df["maxdd"].fillna(float("-inf")) < min_dd
    gated = df[gated_vol | gated_dd]
    kept = df[~(gated_vol | gated_dd)].copy()
    report = {"gated_vol_gt": f"{max_vol:.0%}", "n_gated_vol": int(gated_vol.sum()),
              "gated_dd_lt": f"{min_dd:.0%}", "n_gated_dd": int(gated_dd.sum()),
              "gated_total": len(gated), "kept": len(kept),
              "gated_tickers": gated["ticker"].tolist()}
    log(f"Risk gates: {report['gated_total']} excluded "
        f"(vol>{max_vol:.0%}: {report['n_gated_vol']}, dd<{min_dd:.0%}: {report['n_gated_dd']})")
    log(f"  risk-gated tickers: {report['gated_tickers']}")
    return kept, report


def stability_grade(row, dep=None):
    """A/B/C/D stability grade from vol, drawdown, event dependence.

    dep should be the merged research dep (same value the EV uses). A
    missing dep warns loudly — silently defaulting to 0.3 once printed
    an 'A' for a name the researcher had flagged at 0.40.
    """
    try:
        vol = float(row.get("vol60", 1))
    except Exception:
        vol = 1.0
    try:
        dd = float(row.get("maxdd", -1))
    except Exception:
        dd = -1.0
    if dep is None:
        dep = row.get("llm_event_dependence", row.get("news_penalty", 0.3))
    try:
        dep = float(dep)
    except (TypeError, ValueError):
        dep = 0.3
        log(f"WARNING: stability_grade dep missing for "
            f"{row.get('ticker', '?')} — defaulted to 0.3")
    if vol <= 0.35 and dd >= -0.20 and dep <= 0.35:
        return "A"
    if vol <= 0.55 and dd >= -0.30 and dep <= 0.55:
        return "B"
    if vol <= 0.80 and dd >= -0.45:
        return "C"
    return "D"


    if vol <= 0.80 and dd >= -0.45:
        return "C"
    return "D"


_STOCK_SCORE_GROUPS = {
    "mom": [(0.08, "z_6m"), (0.06, "z_3m"), (0.04, "z_ext"), (0.04, "z_trend")],
    "blowoff": [(0.08, "z_blowoff")],
    "qual": [(0.10, "z_roe"), (0.08, "z_margin"), (0.07, "z_earn"), (0.05, "z_fcf")],
    "risk": [(0.00, "z_vol"), (0.00, "z_dd"), (0.00, "z_beta")],
    "lev": [(0.05, "z_dte")],
    "val": [(0.03, "z_fpe"), (0.02, "z_ptb")],
}
_ETF_SCORE_GROUPS = {
    "mom": [(0.12, "z_6m"), (0.08, "z_3m"), (0.10, "z_1m"),
            (0.05, "z_trend"), (0.05, "z_blowoff")],
    "risk": [(0.00, "z_vol"), (0.00, "z_dd")],
    "liq": [(0.10, "z_dvol")],
    "struct": [(0.10, "z_expense"), (0.10, "z_aum")],
}


_CHAR_PARTS_STOCK = [("z_roe", 0.10), ("z_margin", 0.08), ("z_earn", 0.07),
                      ("z_fcf", 0.05), ("z_blowoff", 0.08), ("z_ext", 0.04),
                      ("z_trend", 0.04), ("z_dte", 0.05), ("z_fpe", 0.03),
                      ("z_ptb", 0.02)]
_CHAR_PARTS_ETF = [("z_blowoff", 0.05), ("z_trend", 0.05), ("z_expense", 0.10),
                   ("z_aum", 0.10), ("z_dvol", 0.10)]


def log_character_breakdown(df, label, parts):
    """Per-ticker Composure decomposition: which sub-components drive character.

    Lets an independent reviewer judge the scorer's construction, not just its
    output — e.g. whether z_earn is doing real work or just adding noise.
    """
    log(f"--- character breakdown: {label} ({len(df)} tickers) ---")
    for _, r in df.iterrows():
        try:
            comps = []
            for z, w in parts:
                v = r.get(z, float("nan"))
                try:
                    v = float(v)
                except Exception:
                    v = float("nan")
                if v != v:  # NaN -> 0, mirroring the .fillna(0) in scoring
                    v = 0.0
                comps.append(f"{z[2:]} {w * v:+.2f}")
            log(f"  {r['ticker']:6s} char={float(r['character']):+.2f} "
                f"({' | '.join(comps)})")
        except Exception:
            continue


def log_score_breakdown(df, label, groups):
    """Log per-ticker grouped score contributions, e.g.
    DAC base=+0.17 (mom +0.42 | qual -0.10 | risk +0.05 | ...).
    This is the scorer stage, fully exposed: each group's weighted
    contribution to base_score."""
    if df is None or df.empty:
        return
    log(f"--- score breakdown: {label} ({len(df)} tickers) ---")
    for _, r in df.sort_values("base_score", ascending=False).iterrows():
        parts = []
        for gname, terms in groups.items():
            v = 0.0
            for w, col in terms:
                try:
                    x = r.get(col)
                    v += w * float(x) if pd.notna(x) else 0.0
                except Exception:
                    pass
            parts.append(f"{gname} {v:+.2f}")
        try:
            bs = f"{float(r['base_score']):+.2f}"
        except Exception:
            bs = "n/a"
        log(f"  {r['ticker']:6s} base={bs} ({' | '.join(parts)})")


def log_research_assessments(ranked):
    """Log each ticker's research-stage assessment: verdict + full rationale +
    risks + the news the researcher based it on.

    This is the research stage, fully exposed: what the researcher decided
    about each name, why, what could go wrong, and what news it read — so an
    independent reviewer can re-judge every call from the log alone.
    """
    log("--- research assessments ---")
    today = __import__("datetime").date.today().isoformat()
    n_fresh, n_carried, n_unknown, n_stale, n_missing = 0, 0, 0, 0, 0
    for _, r in ranked.iterrows():
        try:
            dep = float(r.get("llm_event_dependence", float("nan")))
            cont = float(r.get("llm_continuation", float("nan")))
            conf = float(r.get("llm_confidence", float("nan")))
            dep_s, cont_s, conf_s = f"{dep:.2f}", f"{cont:.2f}", f"{conf:.2f}"
        except Exception:
            dep_s = cont_s = conf_s = "n/a"
        # provenance: fresh research vs carried-over from an earlier run
        ad = str(r.get("llm_assessed_date", "") or "")
        why = str(r.get("llm_rationale", "") or "").replace("\n", " ").strip()
        if ad == today:
            prov, n_fresh = "fresh", n_fresh + 1
        elif ad:
            n_carried += 1
            try:
                age = (__import__("datetime").date.today() -
                       __import__("datetime").date.fromisoformat(ad)).days
            except Exception:
                age = -1
            if age > 7:
                # stale: the 7-day refresh rule says this should have been
                # re-researched — flag it loudly rather than silently carrying
                prov, n_stale = f"carried({ad}) STALE>{age}d", n_stale + 1
            else:
                prov = f"carried({ad})"
        elif why:
            prov, n_unknown = "carried(?)", n_unknown + 1
        else:
            # no assessment at all: neutral defaults (dep 0.3/cont 0.5/conf
            # 0.7) were used silently by apply_llm_outputs — make it visible
            prov, n_missing = "NO-ASSESSMENT (neutral defaults)", n_missing + 1
        log(f"  {r['ticker']:6s} dep={dep_s} cont={cont_s} conf={conf_s} [{prov}]")
        if why:
            log(f"    rationale: {why}")
        risks = str(r.get("llm_risks", "") or "").strip()
        if risks:
            log(f"    risks: {risks}")
        try:
            headlines = [str(h).strip() for h in (r.get("headlines", []) or [])
                         if str(h).strip()]
        except Exception:
            headlines = []
        if headlines:
            log(f"    news seen ({len(headlines)}):")
            for h in headlines:
                log(f"      - {h[:220]}")
    log(f"research provenance: {n_fresh} fresh, {n_carried} carried-over, "
        f"{n_unknown} unknown (pre-dates date stamping), "
        f"{n_stale} STALE (>7d, should have been re-researched), "
        f"{n_missing} with NO assessment (neutral defaults used)")


def log_world_layer(outputs):
    """Log the researcher's world/market context: drivers + risk events.

    This is the macro layer every per-ticker assessment was conditioned on.
    An independent reviewer needs it to judge whether the researcher read
    the market right (e.g. did it register a freight-rate spike before
    judging a tanker stock?). If the researcher skipped it, the log says so
    — a missing world layer is itself audit signal.
    """
    w = (outputs or {}).get("world") or {}
    drivers = w.get("drivers") or []
    risk_events = w.get("risk_events") or []
    log("--- world/market context (researcher's macro layer) ---")
    if not drivers and not risk_events:
        log("  world layer: NOT PROVIDED by researcher "
            "(outputs.json has no 'world' key)")
        return
    for d in drivers:
        log(f"  driver: {str(d.get('title', ''))[:200]} | "
            f"{str(d.get('summary', ''))[:300]} | "
            f"sectors={d.get('affected_sectors', [])} | "
            f"direction={d.get('direction', '')}")
    for e in risk_events:
        log(f"  risk event: {str(e.get('title', ''))[:200]} | "
            f"{str(e.get('summary', ''))[:300]} | "
            f"sectors={e.get('affected_sectors', [])} | "
            f"severity={e.get('severity', '')}")


def winsorize_base(df):
    """Cap base_score at the 95th percentile for reranking.

    Addresses the SBLK problem: a statistical outlier (base +1.62 vs +0.6
    for #2) built on trailing stats can dominate the final ordering even
    when half its thesis is event-driven. The raw score stays for display;
    reranking uses base_w. Returns (df, cap)."""
    df = df.copy()
    if df.empty or "base_score" not in df.columns:
        df["base_w"] = df.get("base_score", pd.Series(dtype=float))
        df.attrs["base_cap"] = float("inf")
        return df, float("inf")
    cap = float(df["base_score"].quantile(0.95))
    df["base_w"] = df["base_score"].clip(upper=cap)
    df.attrs["base_cap"] = cap
    clipped = df[df["base_score"] > cap]["ticker"].tolist()
    log(f"winsorize: base_score p95 cap={cap:+.2f}"
        + (f"; clipped: {clipped}" if clipped else "; nothing clipped"))
    return df, cap


def est_parts(row, dep, cont, conf=1.0, dep_pick=None):
    """Decompose the expected-value heuristic into auditable components.

    Returns dict(r6, upside, dd, dd_freq, downside, character, dep, cont, conf, est).
    The log prints the components per ticker so any reviewer can
    re-derive every estimate
    from logged inputs alone.
    """
    try:
        r6 = float(row.get("ret_6m_skip1m", 0) or 0)
    except Exception:
        r6 = 0.0
    if not r6:
        # fallback for rows computed before ret_6m_skip1m existed
        try:
            log("WARNING: ret_6m_skip1m missing for %s — falling back to ret_6m "
                "(upside input includes the most recent month)" % row.get("ticker", "?"))
        except Exception:
            pass
        try:
            r6 = float(row.get("ret_6m", 0) or 0)
        except Exception:
            r6 = 0.0
    try:
        dd = float(row.get("maxdd", -0.2) or -0.2)
    except Exception:
        dd = -0.2
    try:
        dep = float(dep)
    except Exception:
        dep = 0.3
    # ER UNIFICATION (2026-12-04, Dan's directive — "the er
    # formula should be the same between pages"): for stocks, the
    # ER legs inside this function (fact zeroing, haircut trigger)
    # ALWAYS read DEP_BLIND_VALUE, in every flow and from every
    # caller. The dep_pick argument is accepted for signature
    # compatibility and ignored for stocks, so no caller or flow
    # flag can switch the formula. dep (the assessed value) still
    # drives the legacy charge below (recording only in live
    # mode) and every non-ER reader. Funds never consume dep_pick
    # here (their legs sit in the ETF branch below), so they keep
    # the caller's value.
    if str(row.get("kind") or "").lower() != "etf":
        dep_pick = DEP_BLIND_VALUE
    elif dep_pick is None:
        dep_pick = dep
    else:
        try:
            dep_pick = float(dep_pick)
        except Exception:
            dep_pick = dep
    try:
        cont = float(cont)
    except Exception:
        cont = 0.5
    try:
        conf = max(0.0, min(1.0, float(conf)))
    except Exception:
        conf = 1.0
    try:
        ddf = max(0.0, min(1.0, float(row.get("dd_freq", 0) or 0)))
    except Exception:
        ddf = 0.0
    try:
        char = max(-2.0, min(2.0, float(row.get("character", 0) or 0)))
    except Exception:
        char = 0.0
    if str(row.get("kind") or "").lower() == "etf":
        r6c = min(max(r6, 0.0), 0.50)
        upside = min(r6c, 0.25) + 0.5 * max(r6c - 0.25, 0.0)
    else:
        # STEEP UPSIDE DAMPENER FOR STOCKS (2026-11-06, variant V6 of
        # the stock test battery — Dan shipped): first 15% of the 6m
        # run at full weight, beyond at 1/3, run capped at 30%. The
        # legacy 25% / 1/2 / 50% shape let extended runs inflate EV;
        # V6 was the only EV variant whose ranking improved on BOTH
        # split halves of October (Spearman 0.11 -> 0.29 discovery,
        # 0.19 -> 0.30 validation), and it compresses EV levels toward
        # realized outcomes (Dan's calibration criterion). ETFs keep
        # the legacy momentum figure below (their EV upside is then
        # replaced by the C3 constant).
        r6c = min(max(r6, 0.0), STOCK_UP_CAP)
        upside = (min(r6c, STOCK_UP_T1)
                  + STOCK_UP_FACTOR * max(r6c - STOCK_UP_T1, 0.0))
    upside_momentum = upside
    # ETF NO-MOMENTUM EV (2026-11-06, calibration candidate C3 — see
    # ETF_EV_UPSIDE_CONST): for ETFs the upside term is the constant, so
    # the fund's own run cannot inflate its EV. Applies wherever est is
    # computed for an ETF row (selection, ledgers, watchlist ratings).
    is_etf = str(row.get("kind") or "").lower() == "etf"
    if is_etf:
        upside = ETF_EV_UPSIDE_CONST
    # downside: half the worst 1y drawdown, floored per kind, scaled by
    # how OFTEN pain arrives (dd_freq): frequent dippers hurt more than
    # rare ones. The STOCK floor rose 10% -> 15% on 2026-11-06: the
    # historical study (2021-2026) found stock realized forward
    # drawdowns ran 1.41x the formula at the median (n=5,887) — worst
    # exactly where the floor binds (dd_freq = 0: median realized
    # 16.0%, 88% drew down deeper than the 10% assumed). The same study
    # found the ETF formula already calibrated at the 10% floor
    # (median ratio 0.95; dd_freq = 0 realized exactly 10.0%), so ETFs
    # keep ETF_DOWNSIDE_FLOOR — the raise applies only where the
    # evidence lives.
    _dd_floor = ETF_DOWNSIDE_FLOOR if is_etf else DOWNSIDE_FLOOR
    downside_base = max(abs(dd) * 0.5, _dd_floor) * (1 + ddf)
    downside = downside_base
    # EARNINGS-GAP FLOOR (2026-10-30, Dan delegated judgment after the
    # October audit): backward-looking drawdowns do not price a scheduled
    # print. When earnings land within 30 days, the downside input is at
    # least half the ticker's typical earnings-day move (median absolute
    # close-to-close move on past announcement dates; fallback 12%, the
    # cross-sectional average from the audit's cited sample). This moves
    # the downside INPUT only — formula structure and weights unchanged.
    earn_gap_applied = False
    earn_move_typ = None
    earn_move_fallback = False
    earnings_in_days = None
    try:
        _ed = row.get("earnings_in_days")
        earnings_in_days = (None if _ed is None or _ed != _ed
                            else float(_ed))
    except Exception:
        earnings_in_days = None
    if earnings_in_days is not None and 0 <= earnings_in_days <= 30:
        try:
            _tm = row.get("earn_move_typ")
            earn_move_typ = (None if _tm is None or _tm != _tm
                             else float(_tm))
        except Exception:
            earn_move_typ = None
        if earn_move_typ is None:
            earn_move_typ = EARN_GAP_FALLBACK_MOVE
            earn_move_fallback = True
        if 0.5 * earn_move_typ > downside:
            downside = 0.5 * earn_move_typ
            earn_gap_applied = True
    # character: the Composure parts est doesn't already see (quality, entry
    # timing, structure/cost) adjust the whole estimate up/down by up to ~50%.
    # DIVERSIFIED-ETF DEP CHARGE — REMOVED (2026-11-06, Dan's delegated
    # judgment: "do your best recommendations so that the best naturally
    # get picked"). The -dep x 20% term prices single-name event risk:
    # the chance a thesis hangs on events outside the company's control.
    # A diversified basket has no single-name thesis — its event risk is
    # already fully inside its price history, which the downside term
    # charges from the same row — so diversified ETFs paid for the same
    # risk twice (~1.4 EV points at the 0.15 ceiling), pinning the whole
    # diversified complex just below the 0% floor (2026-11-06: XMHQ,
    # JQUA, COWZ at -0.2/-0.2/-0.3% with cont 0.65-0.70 and maxdd -7/-8%).
    # The charge is removed for diversified ETFs ONLY (classification
    # via category-or-sector: ETF rows carry the Morningstar category in
    # 'sector'). dep itself is unchanged and still drives the 0.7 veto,
    # the eligibility gates, and watchlist ratings. Concentrated,
    # sector, and theme funds keep the charge — their event risk is
    # real and not fully visible in a short drawdown window. Rehearsed
    # 2026-11-06 on the Nov 6 bundle: ETF slate 3 -> 6 picks, stock
    # slate identical, self-check 18/18. Judged by the Nov 30 audit
    # with the C3 constant (validation agenda item 2).
    dep_ev = dep
    if is_etf and classify_etf_category(
            row.get("category") or row.get("sector")) == "diversified":
        dep_ev = 0.0
    # BASE-ONLY EV CORE (2026-11-07; see EV_BASE_STOCK / EV_BASE_ETF):
    # the fitted price coefficients are zero, so the bracket is the
    # per-kind base rate less the dep charge; upside and downside
    # remain computed above and recorded below for the gates and the
    # audit trail.
    # EV V2 CONTINUATION TILT (2026-11-07, Dan's directive; see
    # EV_GAMMA_STOCK / EV_GAMMA_ETF): the bracket gains
    # GAMMA[kind] x (cont - 0.50). The ETF gamma is half the live
    # bucket estimate and survived the pre-ship robustness checks;
    # the stock gamma is 0.0 because the stock continuation effect is
    # not separately identified from dep on the live record, so the
    # stock bracket is exactly the base-only core. cont still drives
    # the gates and the watchlist ratings either way.
    base_rate = EV_BASE_ETF if is_etf else EV_BASE_STOCK
    gamma = EV_GAMMA_ETF if is_etf else EV_GAMMA_STOCK
    cont_tilt = gamma * (cont - 0.50)
    est = conf * (1 + 0.25 * char) * (base_rate + cont_tilt - dep_ev * 0.20)
    # RESEARCH REDESIGN v2 EV (stocks only; see the FACT_W_* block):
    # recorded in every mode; effective only when _EV_MODE == "live".
    est_v2 = None
    dep_haircut = 0.0
    fact_tilt, research_score, no_signal, dep_override = 0.0, None, None, False
    _f4_buy = None
    _exec_only = None
    conf_adj = conf
    conf_used = conf
    if not is_etf:
        _facts = _facts_of(row)
        try:
            _f4_raw = row.get("f4_buy")
        except Exception:
            _f4_raw = None
        _f4_buy = (int(_f4_raw) if _f4_raw in (0, 1, 0.0, 1.0, True, False)
                   else None)
        try:
            _exec_raw = row.get("exec_only")
        except Exception:
            _exec_raw = None
        _exec_only = (int(_exec_raw)
                      if _exec_raw in (0, 1, 0.0, 1.0, True, False)
                      else None)
        # ER UNIFICATION (2026-12-04): the fact zeroing inside
        # _fact_components reads dep_pick, which is DEP_BLIND_VALUE
        # for every stock in every flow (see the normalization at
        # the top of this function), so the zeroing never binds;
        # the legacy charge above keeps dep_ev (assessed) — it is
        # recording only in live mode.
        fact_tilt, research_score, no_signal, dep_override = \
            _fact_components(_facts, dep_pick, _f4_buy, _exec_only)
        conf_adj = 0.5 + 0.5 * conf
        # CHARACTER MULTIPLIER REMOVED (2026-12-01, Dan approved;
        # character_ev_test_2026-12-01): the (1 + 0.25 x character)
        # factor graded each stock against the run's own field, so
        # the same name printed a different expected return on the
        # daily page and the watchlist. Removal passed dominance on
        # the clean 57 bed (return +19.58% vs +17.13%, blowups
        # 19.65% vs 21.23%, losing slates equal). character is
        # still computed and stamped on every frame row for the
        # record; it no longer moves the stock EV. est_legacy and
        # the ETF flat form below keep the factor, exactly as before.
        est_v2 = conf_adj * (base_rate + cont_tilt + fact_tilt)
        # DEP GATE HAIRCUT (2026-12-02; see DEP_GATE_HAIRCUT): at or
        # above the 0.30 dependence line the stock is no longer
        # excluded — its expected return takes an additive 2-point
        # haircut here, inside the EV itself, so the figure printed
        # on both pages, the +5% floor, the EV ordering and the
        # watchlist ratings' ER leg all read the same haircut number
        # (the K1 construction exactly: EV reduced by 2pp for
        # dep >= 0.30, floor and ordering on the reduced figure).
        # ER UNIFICATION (2026-12-04): the trigger reads dep_pick,
        # which is DEP_BLIND_VALUE for every stock in every flow,
        # so the haircut lands uniformly on the daily page, the
        # watchlist page, and the ratings' ER leg alike — one
        # expected-return formula between the pages.
        if dep_pick >= STOCK_GATE_MAX_DEP:
            dep_haircut = DEP_GATE_HAIRCUT
            est_v2 = est_v2 - dep_haircut
    else:
        # ETF FLAT EV (2026-11-10, Dan approved; etf_redesign_2026-11-10):
        # the production form anti-sorted blowups (its top quartile blew
        # up MORE than its bottom quartile in both panel halves) because
        # the dep charge and the continuation tilt concentrate the
        # ranking on riskier funds. The flat stock-form (compressed conf,
        # base only, no tilt, no dep charge for ANY fund) flips blowup
        # discrimination positive (+0.150) and halves the level error.
        # est_v2 for ETFs = the flat form; effective in live mode via
        # the same switch as stocks. dep keeps its gate, tier, veto and
        # ratings jobs untouched.
        # ETF CONFIDENCE PIN (2026-11-11; see ETF_CONF_PIN): est_v2
        # uses the pinned 0.65 for every fund, not the assessed conf.
        conf_used = ETF_CONF_PIN
        conf_adj = 0.5 + 0.5 * conf_used
        est_v2 = conf_adj * (1 + 0.25 * char) * base_rate
    est_legacy = est
    if _EV_MODE == "live" and est_v2 is not None:
        est = est_v2
    return {"r6": r6, "upside": upside, "upside_momentum": upside_momentum,
            "etf_ev": is_etf, "dd": dd, "dd_freq": ddf,
            "downside": downside, "downside_base": downside_base,
            "earn_gap_applied": earn_gap_applied,
            "earn_move_typ": earn_move_typ,
            "earn_move_fallback": earn_move_fallback,
            "earnings_in_days": earnings_in_days,
            "character": char, "base_rate": base_rate,
            "cont_tilt": cont_tilt,
            "dep": dep, "dep_ev": dep_ev, "cont": cont, "conf": conf,
            "est": est, "est_legacy": est_legacy, "est_v2": est_v2,
            "dep_haircut": dep_haircut,
            "fact_tilt": fact_tilt, "research_score": research_score,
            "no_signal": no_signal, "dep_override": dep_override,
            "f4_buy": _f4_buy,
            "f4_evidence": (str(row.get("f4_evidence") or "")
                            if not is_etf else ""),
            "exec_only": _exec_only,
            "exec_evidence": (str(row.get("exec_evidence") or "")
                              if not is_etf else ""),
            "conf_used": conf_used,
            "conf_adj": conf_adj, "ev_mode": _EV_MODE}


# ---- Oct 30, 2026 changes (Dan delegated judgment; October audit) ----
# 1) Earnings-gap downside input: est_parts() floors the EV downside at
#    half the typical earnings-day move when earnings are within 30 days.
# 2) Two-strike risk gate in pick_final: candidates carrying >=2 of
#    {earnings <=14d, 6m run >=50%, implied_upside <0, dep >=0.40} are
#    honorable mentions only, never picks. Watchlist mode never applies it.
EARN_GAP_FALLBACK_MOVE = 0.12  # audit-cited cross-sectional average (§11.3)
EARN_GAP_WINDOW_DAYS = 30      # earnings proximity for the downside floor
RISK_GATE_MIN_STRIKES = 2

# 3) Diversified-ETF dep ceiling (Fix B, 2026-10-30, Dan approved after
#    the ETF-leg EV diagnosis): a diversified basket does not carry
#    single-name event risk, but researchers were scoring diversified
#    funds dep ~0.25 out of habit — a 5-point bracket charge that, with
#    the 10% downside floor and the confidence haircut, meant a
#    diversified fund needed a ~20% raw 6m run just to break even
#    (98 scored ETFs on 2026-10-30: median EV -2.8%, exactly 1 over the
#    +3% floor). For DIVERSIFIED ETFs only, the dep fed to every
#    decision (EV term, dep veto, risk-gate strike, watchlist rating,
#    stability grade) is capped at 0.15. Stocks and concentrated
#    (sector/thematic) ETFs are untouched. The EV formula itself,
#    the floor, the veto threshold and the caps are unchanged — this
#    corrects a mis-priced INPUT, like the earnings-gap downside.
DEP_CEILING_DIVERSIFIED = 0.15

# ---- Nov 6, 2026 changes (Dan's call after the special scorer/EV audit
# and the ETF winner-detection study; both studies in the project dir) ----
# 4) ETF EXTENSION/DEP ELIGIBILITY GATE (winner-detection rule R7,
#    REPLAY-VALIDATED): October ETF picks were the most extended names in
#    the evaluated universe (entry 6m run +32.2% vs winners' +12.7%) and
#    lost to the rejects (-5.99% vs -1.85%). Rules built on Oct 5-15
#    entries only and frozen beat both the actual picks and the full
#    cohort on Oct 16-30; the best was: pick-eligible ETFs must have
#    ret_6m_skip1m <= +15% AND dep_used <= 0.20 (validation mean -0.70%
#    vs picks -3.74%, VOO-rel +2.92%, zero -15% drawdowns; first-week
#    counterfactual +0.10% vs actual picks -10.04%). The gate removes
#    names instead of shrinking EVs, so it cannot reproduce the failed
#    dampener variants' zero-pick arithmetic. Barred ETFs keep their
#    EVs and can appear as honorable mentions. Judged by the Nov 30
#    audit (pre-registered: live ETF picks >= live evaluated cohort on
#    mean return with MAE-bad rate no higher, n >= 30 pick spells).
ETF_GATE_MAX_RUN = 0.15
ETF_GATE_MAX_DEP = 0.20
# 4b) TIER-2 "PROVEN STRENGTH" LANE (2026-11-06, Dan's directive after
#    VFLO/DIVB were barred: "winners should absolutely not be barred").
#    The flat R7 cap barred 440 October spells of which 87 were absolute
#    winners and 290 beat VOO; the damage concentrated above +35% runs
#    (0% positive, 48% blowups) and in deep-drawdown names. Tier 2 admits
#    run <= +35% / dep <= 0.30 when the fund's scar tissue is shallow
#    (maxdd >= -12%, dd_freq <= 0.05) — the exact profile of all 26
#    October winner tickers. Tier-2-only cohort, validation half:
#    -1.29% mean, +2.70% vs VOO, zero -15% drawdowns; the cohort still
#    barred under the tiered gate: -6.46%, -2.86% rel, 8.0% blowups.
#    Tier-2 picks are slot-capped so the page cannot refill with
#    extended names. Judged by the Nov 30 audit alongside the gate.
ETF_TIER2_MAX_RUN = 0.35
ETF_TIER2_MAX_DEP = 0.30
ETF_TIER2_MIN_MAXDD = -0.12
ETF_TIER2_MAX_DDFREQ = 0.05
# (ETF_TIER2_MAX_PICKS was 3 under the tiered gate; see 4c and 4d.)
# 4c) STRIKE GATE (2026-11-06 late, Dan's directive: "ship the strike
#    design using your best design" — shipped over Muse's stated
#    recommendation to wait for the Nov 30 audit). The tiered hard caps
#    of 4b are replaced by strikes, mirroring the stock two-strike
#    gate: each of the four tier-2 lines becomes a strike. Zero
#    strikes = tier 1 (clean, uncapped); exactly one strike = tier 2
#    (eligible; at ship it kept the old tier-2 slot cap of 3 picks,
#    REMOVED later the same evening at Dan's directive — see 4d);
#    two or more strikes = barred. The thresholds ARE the
#    tier-2 constants (aliased below) — no new fitted numbers; the
#    change is combinational only: any one line may fail, two may
#    not. Judged by the Nov 30 audit head-to-head against the
#    hard-tier design it replaced (agenda item 10).
# 4d) ONE-STRIKE SLOT CAP REMOVED (2026-11-06 late, Dan's directive:
#    "remove the limit of 3 picks with one strike"). None = no cap:
#    enforce_etf_tier2_cap() returns the selection unchanged and the
#    self-check's tier-2 count test is skipped. The constant is kept
#    (value None) so manifests record the uncapped state explicitly.
ETF_TIER2_MAX_PICKS = None
ETF_STRIKE_MAX_RUN = ETF_TIER2_MAX_RUN
ETF_STRIKE_MAX_DEP = ETF_TIER2_MAX_DEP
ETF_STRIKE_MIN_MAXDD = ETF_TIER2_MIN_MAXDD
ETF_STRIKE_MAX_DDFREQ = ETF_TIER2_MAX_DDFREQ
ETF_STRIKE_BAR = 2
# FUND RETENTION — R1 SCORE-BAND HOLDOVER (2026-11-22, Dan's ship
# directive after the frozen test in
# nightshade/fund_retention_2026-11-22): a fund pick keeps its seat
# while its current ETF Score stays within RETENTION_BAND points of
# the fresh walk's cutoff (the marginal pick's score). The frozen
# test raced this exact rule against re-picking from scratch on two
# beds and it was DOMINANT on both under the frozen clauses
# (per-entry accounting: monthly entries 286 -> 232, return
# +8.72% -> +8.91%, blowups 24 -> 19; quarterly return
# +8.59% -> +8.77%, blowups 16 -> 13). The band is in ETF Score
# points (the live-mode 0-100 scale); it is not a fitted threshold
# search — 5 is the single frozen parameter the test ran.
RETENTION_BAND = 5.0
# STOCK SELECTION (2026-11-06, Dan shipped on the stock test battery —
# stock_winner_detection_2026-11-06): eligibility gate (implied_upside
# >= 0 and dep_used < STOCK_GATE_MAX_DEP) and the steep upside dampener
# in est_parts (first STOCK_UP_T1 of the 6m run at full weight, beyond
# at STOCK_UP_FACTOR, run capped at STOCK_UP_CAP).
STOCK_GATE_MAX_DEP = 0.30
# DEP GATE HAIRCUT (2026-12-02, Dan's ship directive "do 1,2"; K1 of
# combined_program_2026-12-02): the dep leg of the stock eligibility
# gate is CONVERTED, not loosened. A stock at or above
# STOCK_GATE_MAX_DEP is no longer excluded from picks; instead its
# expected return (est_v2 in est_parts, the live stock EV) carries an
# additive haircut of DEP_GATE_HAIRCUT and the name competes normally
# — the +5% floor, EV ordering, sector cap, stability grade and
# two-strike gate all read the haircut figure. K1 raced the coded
# 2022-2025 record (840 rows / 169 names / 16 quarterly dates): the
# 0.30 exclusion's kept-out names returned +25.06% vs +10.17% for the
# admitted, and the 2pp haircut arm DOMINATED the current layer
# (return +18.84% vs +13.21% per pick, blowups 11.87% vs 14.07%,
# losing slates 6.25% vs 18.75%, chained 13.59x vs 6.68x; the safety
# standout of the four dominating arms). dep itself is unchanged
# everywhere else at the K1 ship: the fact-term zeroing at
# dep >= 0.50, the two-strike dep strike, the 0.70 event veto
# and the watchlist ratings (incl. the v3 dep >= 0.70 HOLD cap)
# all kept their rules. The zeroing, the dep strike and the
# pick veto have since moved to the blind constant (DEP-BLIND
# 2026-12-03; ER UNIFICATION 2026-12-04 — see DEP_BLIND_VALUE
# below); the ratings' own dep legs were retired 2026-12-04
# (see compute_rating).
DEP_GATE_HAIRCUT = 0.02
# DEP-BLIND PICKS (2026-12-03, Dan's ship directive; IQ-3 of
# input_quality_2026-12-03, verified in depblind_verify_2026-12-03):
# every stock's dependence is read as this one constant for pick
# decisions (the dep_pick column stamped by add_research_columns).
# 0.37 sits inside [0.30, 0.50), and because the pick-path dep
# rules are threshold rules (haircut at >= 0.30, fact zeroing at
# >= 0.50, veto at > 0.70, two-strike dep strike at >= 0.40 — the
# strike blinded too, Dan's Option A ruling 2026-12-03), ANY
# constant in that band is behaviorally identical: the 2pp
# haircut lands on every stock uniformly, and the zeroing, the
# veto and the dep strike never bind. 0.37 is the rounded
# long-run mean of assessed dep.
# ER UNIFICATION (2026-12-04, Dan's directive — "the er formula
# should be the same between pages"): the constant is no longer
# gated to the daily pick flow. est_parts reads it for the ER
# legs (haircut trigger, fact zeroing) for every stock in EVERY
# flow, and add_research_columns stamps dep_pick with it in
# every flow, so the daily page and the watchlist page print one
# expected return per name. Coded dep is unchanged everywhere
# else: the research store, the stability grade, the frame
# record (dep / dep_used), and add_ratings' fact components
# keep reading the assessed value. (The ratings' own dep legs
# were retired 2026-12-04 — see compute_rating.)
DEP_BLIND_VALUE = 0.37
# EY BAND GATE (2026-11-21, Dan's directive "verify, then ship into
# mint" after the frozen test in nightshade/mint_ey_band_2026-11-21):
# a third leg of the stock eligibility gate below. A stock cannot be
# picked when its mechanical point-in-time earnings yield (operating
# income / enterprise value, stamped by ey_feed.py from SEC filings)
# falls in the frozen slightly-negative band. Provenance: the band
# was spotted in the fence decomposition's D5 terciles, then tested
# frozen on Mint's mechanical core (93 monthly dates, 2018-2025):
# in-band picks blew up at 44.6% vs 27.5% for covered out-of-band
# picks (median forward return -2.2%), and excluding the band was
# DOMINANT — pooled return +71.73% vs +67.30%, blowups 24.52% vs
# 27.96%, negative slates 8.60% vs 11.83%, blowups better in all
# four eras. The bounds are the decomposition tercile's recorded
# observed min/max, frozen verbatim — never re-derive or re-tune
# them here. Fail-soft, matching the test: a name whose EY cannot
# be computed is never barred. Barred names keep their EVs and stay
# honorable-mention eligible, like every other gate leg. The Nov 30
# audit judges the leg on the live record like the other gate legs.
EY_BAND_LO = -0.026496711528710953
EY_BAND_HI = -0.0008823712366114762
# BALANCE-SHEET POCKET GATES (2026-11-21, Dan's directive "ship the
# two improvements" after the decomposition scan's frozen arm tests
# in nightshade/scan_arms_2026-11-21 and the combined-pair
# verification recorded there): two more legs of the stock
# eligibility gate below, both stamped by ey_feed.py from SEC
# filings with the scan's exact point-in-time constructions.
# (a) CASH POCKET: a stock cannot be picked when cash & equivalents
# are at least BS_CASH_SHARE_MAX of total assets (accruals-build
# construction). The scan's cell blew up at 46.1% vs a 29.7% covered
# base; the frozen arm against the EY-band baseline returned
# +73.06% vs +71.73% with blowups 21.61% vs 24.52% (a priced trade
# on the era-return clause alone; Dan accepted it for the pooled
# safety gain). The bound is the scan's recorded quintile edge,
# frozen verbatim; at-bound names are pocket members (>=).
# (b) LOW-DEBT POCKET: a stock cannot be picked when total debt is
# below BS_LEVERAGE_MIN of total assets (balance-sheet-build
# construction). The scan's cell blew up at 40.4% vs a 26.0% covered
# base; the frozen arm was DOMINANT against the EY-band baseline —
# return +74.77% vs +71.73%, blowups 24.19% vs 24.52%. The bound is
# the scan's recorded quintile edge, frozen verbatim, and the
# pocket is STRICT (<): the scan's rank rule placed at-bound names
# outside it. A name with no debt version on file has no leverage
# at all (not zero) and is never barred by this leg.
# The pair together (verified before this ship; it had never been
# run as an arm): DOMINANT vs the EY-band baseline — pooled return
# +75.29% vs +71.73%, blowups 21.18% vs 24.52% (better in all four
# eras), negative slates 5.38% vs 8.60%, 208 of 930 baseline picks
# displaced. Fail-soft throughout, matching the tests: a name whose
# ratio cannot be computed is never barred. Barred names keep their
# EVs and stay honorable-mention eligible, like every other gate
# leg. The Nov 30 audit judges the legs on the live record.
BS_CASH_SHARE_MAX = 0.3519357079857501
BS_LEVERAGE_MIN = 0.0407764726456614
# NET-INCOME NEAR-ZERO BAND GATE (2026-11-22, Dan's directive
# "if candidate 1 is good to ship then do it" after the
# worst-slate decomposition in nightshade/worst_slate_scan_
# 2026-11-22): a fourth filing-fact leg of the stock
# eligibility gate below. A stock cannot be picked when its
# mechanical point-in-time net income / enterprise value
# (stamped by ey_feed.py from SEC filings; net income per the
# balance-sheet build, EV identical to the EY leg's) falls in
# the frozen near-zero band. Provenance: the worst-slate scan
# found exactly one risk cell that was both bad on outcomes
# and concentrated in the worst slates — picks with ni_ev in
# the middle quintile of the pick set blew up at 40.0% vs a
# 21.9% covered base (median forward return -0.5%), and the
# same cell passed the outcome bar on the 93-date bed (blowup
# gap +16.1pp). The frozen arm on the clean bed (57 monthly
# dates, 2021+, A2wide baseline) was DOMINANT: return +54.90%
# vs +50.62%, blowups 21.40% vs 22.98% (worst era +1.8pp,
# inside the 2pp allowance), negative slates unchanged, 70 of
# 570 picks displaced. The bounds are the scan's recorded
# quintile edges, frozen verbatim — never re-derive or
# re-tune them here. The band sits beside the EY band (the
# same near-zero earnings zone read on the net-income
# numerator, extending slightly above zero). Fail-soft,
# matching the test: a name whose ni_ev cannot be computed
# is never barred. Barred names keep their EVs and stay
# honorable-mention eligible, like every other gate leg. The
# Nov 30 audit judges the leg on the live record.
NI_EV_BAND_LO = -0.039048959167093514
NI_EV_BAND_HI = 0.003104453524704764
STOCK_UP_T1 = 0.15
STOCK_UP_FACTOR = 1.0 / 3.0
STOCK_UP_CAP = 0.30
# 5) ETF NO-MOMENTUM EV (calibration candidate C3, the only variant with
#    positive EV->return correlation on both split halves in both
#    populations): for ETFs the EV upside term is a CONSTANT — the
#    discovery-half median dampened upside of gate-eligible ETFs — so a
#    fund's own 6-month run no longer enters its EV at all. Production
#    EV was REVERSED for ETFs (each +1pp of EV predicted -0.55pp of
#    realized return, C4 fit) because the momentum upside term pays for
#    exactly the extension the gate now excludes. ETF EV ranks on
#    cont/conf/character/dep/downside only. The constant is
#    regime-stamped (October 2026 falling tape); the monthly audit
#    re-derives it. Stocks are untouched.
ETF_EV_UPSIDE_CONST = 0.08
# Recalibrated 2026-11-06 (historical study, Jan 2021-Oct 2026): the
# original 0.1115 was the October-2026 discovery-half median and sits
# at ~p75 of historical per-snapshot medians (median-of-medians 0.079,
# pooled 0.088; by year 0.060-0.107 with 2026 the highest). 0.08 is
# the long-history central value. The Nov 30 audit re-derives it again
# from live data.
# 6) BASE-ONLY EV CORE (shipped 2026-11-07, Dan's directive; design
#    study: ev_formula_study_2026-11-07/results.md + formula_spec.md).
#    Sign-constrained fits of EV = base + b x upside - c x downside on
#    the 2021-2026 historical snapshots put BOTH price coefficients at
#    their zero bound, for both kinds, on both validation splits:
#    under the formula's own sign conventions the price terms carry
#    no supported level content (the unconstrained fits want upside
#    negative and downside positive — the survivor-population
#    artifact). The EV bracket is therefore the per-kind base rate
#    less the dep charge (see est_parts). These constants are the
#    study's DISCOVERY-window fits (2021-2023), the pair validated on
#    untouched 2024-2026 data (bucket MAE 13.9pp stocks / 13.8pp ETFs
#    vs the retired skeleton's 19.4 / 16.6pp). The full-window refits
#    (+12.56% / +9.34%) were NOT shipped: fitted partly on the
#    validation years, they carry the survivor population's flattery
#    at full strength. Constants are frozen between audits; the
#    monthly audit re-derives them from the extended snapshot
#    dataset and Dan approves any change (spec section 5 guardrail
#    governs any future nonzero price coefficient). Judged by the
#    Nov 30 audit, agenda item 13 (ADOPTED branch).
EV_BASE_STOCK = 0.0822
EV_BASE_ETF = 0.0620
# 7) EV V2 — CONTINUATION TILT (shipped 2026-11-07, Dan's directive:
#    "find the best v2 from the evidence and ship it now"). The bracket
#    gains a per-kind continuation term:
#      EV = conf x (1 + 0.25 x character)
#           x (BASE[kind] + GAMMA[kind] x (cont - 0.50) - dep_ev x 0.20)
#    Evidence basis (ev_smelltest_2026-11-07/results.md, v2_spec.md,
#    gamma_robustness.md — live record, PRELIMINARY, one falling
#    regime, horizons <= 24 trading days):
#    - ETFs: the live bucket estimate was +0.35pp realized per 0.10 of
#      cont, and the tilt SURVIVED the robustness checks that were run
#      before shipping (dep-controlled spell regression +0.71
#      [+0.43, +0.99]; per-name collapse +1.60 cont-only / +1.31
#      [+0.36, +2.25] dep-controlled). GAMMA_ETF = 0.0177 is HALF the
#      bucket estimate (the pre-registered v2 spec size): the
#      dep-controlled estimates were larger but noisier and rest on a
#      single observation window, so the conservative size stands.
#      Caveat on the record: the effect has been observed once, in
#      spells entered on or before Oct 31; November entries show zero
#      so far at much shorter horizons.
#    - Stocks: GAMMA_STOCK = 0.0. The stock continuation effect is
#      NOT separately identified from dep on the live record
#      (cont-dep correlation -0.56; dep-controlled gamma +0.05
#      [-0.52, +0.61]; per-name -0.28 cont-only / -0.85 dep-controlled
#      — a sign flip), so the coefficient the evidence supports for
#      stocks is zero. The tilt ships only where the evidence carries
#      it; the stock leg of EV is unchanged from the base-only core.
#    Judged by the Nov 30 audit, agenda item 14, under its
#    pre-registered adoption rule (this shipped state is what runs).
EV_GAMMA_STOCK = 0.0
EV_GAMMA_ETF = 0.0177
# 7b) ETF CONFIDENCE PIN (2026-11-11, Dan approved; FUND RESEARCH TRIM):
#    fund confidence is pinned at a flat 0.65 inside the ETF v2 score.
#    Evidence (etf_research_2026-11-10 + the overnight stage audit):
#    researcher confidence for FUNDS carries no 1y return signal, and
#    high-confidence funds blew up MORE often than low-confidence ones
#    (57.1% vs 43.5%) — yet as the only judgment inside the flat ETF
#    form it moved every fund's score. The pin removes that noise
#    term; fund ordering now comes from character (the composure
#    z-sum) alone. Research writes 0.65 for funds so the stored
#    record matches the computation; frames record both the assessed
#    "confidence" and the "conf_used" the EV actually used, mirroring
#    the dep/dep_used pair. Judged by the Nov 30 audit (item 16(c)).
ETF_CONF_PIN = 0.65
# 8) RESEARCH REDESIGN — FACT-BASED EV, STOCKS ONLY (approved by Dan
#    2026-11-10 after the research_backtest + research_redesign +
#    research_ultimate studies of 2026-11-10 and the verification
#    battery in research_redesign_2026-11-10/tests/). For stocks, the
#    v2 EV replaces the dep charge and the raw-conf multiplier with:
#      EV_v2 = (0.5 + 0.5 x conf) x (1 + 0.25 x character)
#              x (BASE_STOCK + fact_tilt)
#      fact_tilt = 0.044 x dividend_up + 0.046 x buyback
#                  - 0.071 x big_acquisition
#    Terms are 50% x the POOLED forward-1y return gaps from the
#    completed 240-name blinded reconstruction (design validated
#    out-of-sample on the 2024-2025 as-of half; final weights fitted
#    on all history once the design was chosen). DEPENDENCE OVERRIDE:
#    the positive terms (dividend/buyback) are zeroed when
#    dep_used >= 0.50 — inside high-dependence names the dividend gap
#    flips sign (windfall/event-linked payers; the tanker case) and
#    buyback turns into a risk marker, while the acquisition penalty
#    deepens (interaction test, tests/chosen_configuration.md). The
#    acquisition charge applies at every dependence level. dep itself
#    is unchanged everywhere else: the 0.30 line (an eligibility gate
#    until 2026-12-02, since then the DEP_GATE_HAIRCUT trigger in
#    est_parts), the two-strike dep strike, the 0.70 veto, watchlist
#    ratings.
#    A recorded research score (no EV weight) rides along:
#      0.499 x dividend_up + 0.172 x buyback + 0.081 x beat_streak
#        - 0.253 x big_acquisition   (beat_streak is a downside-only
#      graduate; it is deliberately NOT an EV return term).
#    Names whose facts were coded with every fact 0 get no_signal=True
#    (the research stage found nothing either way — never filled with
#    a judgment estimate). ETFs are untouched by this block.
#    MODES (--ev-mode): "legacy" = v2 computed and recorded only if
#    mode is shadow; "shadow" = v2 computed and recorded alongside the
#    production EV, production still decides (Nov 11-13 runs);
#    "live" = v2 IS the stock EV (from Mon 2026-11-16). In every mode
#    the non-effective variant is recorded in frames for the audit.
#    CHARACTER MULTIPLIER REMOVED (2026-12-01, Dan approved;
#    character_ev_test_2026-12-01/RESULTS.md): the stock v2 EV no
#    longer carries the (1 + 0.25 x character) factor, so the form
#    above now reads EV_v2 = (0.5 + 0.5 x conf) x (BASE_STOCK +
#    fact_tilt). character graded each name against the run's own
#    field, so one name printed different expected returns on the
#    daily and watchlist pages; removal passed dominance on the
#    clean 57 bed (return +19.58% vs +17.13%, blowups 19.65% vs
#    21.23%, losing slates equal, no era worse on blowups).
#    character is still computed and stamped on every frame row
#    for the record. est_legacy and the ETF flat form keep the
#    factor, exactly as before.
FACT_W_DIVIDEND = 0.044
FACT_W_BUYBACK = 0.046
FACT_W_ACQUISITION = -0.071
# FORM 4 INSIDER BUYING (2026-11-11, Dan approved adoption): the
# filing-based f4_buy_any fact graduated in form4_study_2026-11-11
# (pooled next-year return gap +7.0pp, same-sign in both panel halves),
# so it joins the positive EV terms at half the pooled gap.  It is
# stamped mechanically by form4_feed from SEC filings — never coded
# from headlines — and, as a positive term, the dep >= 0.50 tanker
# override zeroes it together with dividend_up and buyback (recorded
# judgment call, 2026-11-11).  It has NO watchlist-rating weight and
# does not enter the recorded research score.
FACT_W_FORM4 = 0.035
# BUYBACK EXECUTION (2026-11-11, Dan approved adoption at the
# conservative size): the filing-based exec_only marker graduated in
# buyback_execution_2026-11-11 — a company that spent cash
# repurchasing shares over the trailing twelve months while its
# weighted share count still rose year over year (the buyback
# entirely absorbed by issuance) carried a -17.0pp pooled return gap,
# same-sign in both panel halves, 37 companies.  It joins the EV
# terms at -0.050 rather than the -0.085 the house half-gap
# convention would imply, because the effect is validation-heavy
# (-4.8pp discovery vs -26.5pp validation); the Nov 30 audit
# re-sizes it on the live record.  It is stamped mechanically by
# exec_feed from SEC companyfacts — never coded from headlines —
# is independent of the announcement buyback fact (a name may carry
# both), and, as a NEGATIVE term, the dep >= 0.50 tanker override
# does NOT zero it (the override zeroes positive terms only;
# recorded judgment, 2026-11-11).  It has NO watchlist-rating
# weight and does not enter the recorded research score.
FACT_W_EXECONLY = -0.050
FACT_DEP_OVERRIDE = 0.50
RESEARCH_SCORE_W = {"dividend_up": 0.499, "buyback": 0.172,
                    "beat_streak": 0.081, "big_acquisition": -0.253}
_EV_MODE = "legacy"

# LOGGING PACKAGE (2026-11-13): how this run was started, from the
# optional --run-trigger CLI argument ("scheduled" / "chain" /
# "fallback" / "manual" as passed by the invoking cron body). The
# pipeline never guesses: unrecognized or absent means "unspecified".
# Stamped into every frame's meta block; selects nothing.
_RUN_TRIGGER = "unspecified"

# LOGGING PACKAGE (2026-11-13): outcome counts of the most recent
# frame written by _write_frame_manifest ({"picked": n, ...}), read by
# record_picks_ledger for the end-of-apply ledger reconciliation line.
_LAST_FRAME_OUTCOMES = None

# THEME RECORDING (2026-11-10): category -> theme entry, populated from
# the research store's "themes" block by _adapt_research_store_outputs
# whenever a store is adapted. Recording only: frame rows stamp these
# onto ETF rows; no EV, gate, or rating code reads them.
_THEME_FACTS = {}


def _facts_of(row):
    """Normalized 14-fact dict for a row, or None when facts were not
    coded for it. Reads the llm_facts column (JSON string set by
    llm_research.apply_llm_outputs) or a dict on the row."""
    raw = None
    try:
        raw = row.get("llm_facts")
    except Exception:
        raw = None
    if raw is None or (isinstance(raw, float) and raw != raw):
        return None
    if isinstance(raw, dict):
        nf = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            import json as _json
            nf = _json.loads(raw)
        except Exception:
            return None
    else:
        return None
    try:
        from llm_research import normalize_facts
        return normalize_facts(nf)
    except Exception:
        return nf if isinstance(nf, dict) else None


def _facts_evidence_of(row):
    """The evidence behind a row's coded facts — {fact: [{"title": ...,
    "date": ...}]} — or None when no evidence was recorded. Reads the
    llm_facts_evidence column (JSON string set by
    llm_research.apply_llm_outputs) or a dict on the row. Recording
    only (logging package, 2026-11-13): frames carry the evidence
    dates next to the facts so the audit can check coding discipline
    from frames alone."""
    raw = None
    try:
        raw = row.get("llm_facts_evidence")
    except Exception:
        raw = None
    if raw is None or (isinstance(raw, float) and raw != raw):
        return None
    if isinstance(raw, dict):
        return raw if raw else None
    if isinstance(raw, str) and raw.strip():
        try:
            import json as _json
            ev = _json.loads(raw)
            return ev if isinstance(ev, dict) and ev else None
        except Exception:
            return None
    return None


def _theme_entry_of(r):
    """The stored theme entry for this row's category, or None. ETF
    rows only; the category is the Morningstar category the row
    carries in its 'sector' field."""
    if str(r.get("kind", "")) != "etf":
        return None
    entry = _THEME_FACTS.get(str(r.get("sector") or ""))
    return entry if isinstance(entry, dict) else None


def _theme_facts_of(r):
    """The coded theme facts for this ETF row's category, or None
    (stocks, unknown categories, uncoded themes)."""
    entry = _theme_entry_of(r)
    if entry is None:
        return None
    facts = entry.get("facts")
    return facts if isinstance(facts, dict) else None


def _theme_coded_date_of(r):
    entry = _theme_entry_of(r)
    return entry.get("coded_date") if entry is not None else None


# ETF THEME CAP (2026-11-10, Dan's directive): the ETF pick cap binds
# per economic THEME, not per exact Morningstar category string. The
# Blend/Value/Growth splits inside one market-cap size are one theme:
# their holdings overlap heavily and they draw down together, so
# Large Blend + Large Value + Large Growth may hold at most
# --max-per-etf-category picks COMBINED. Every other category is its
# own theme. The raw category is still recorded on every row.
_ETF_STYLEBOX_THEMES = {
    "Large Blend": "Large-cap", "Large Value": "Large-cap",
    "Large Growth": "Large-cap",
    "Mid-Cap Blend": "Mid-cap", "Mid-Cap Value": "Mid-cap",
    "Mid-Cap Growth": "Mid-cap",
    "Small Blend": "Small-cap", "Small Value": "Small-cap",
    "Small Growth": "Small-cap",
    # DERIVATIVE INCOME MERGE (2026-11-11, Dan's directive): the
    # covered-call / option-overlay funds in this category hold broad
    # large-cap equity under the overlay, so for the theme cap they
    # ARE the Large-cap theme — left separate, the slate could stack
    # two of them on top of two large-cap funds, four slots riding
    # one underlying exposure. The raw category still records as
    # "Derivative Income" on every row; only the theme changes. The
    # Nov 30 audit verifies no swept-in fund lacks broad large-cap
    # equity as its underlying.
    "Derivative Income": "Large-cap",
}


def _etf_theme_of(category):
    """The economic theme a Morningstar category belongs to for the
    ETF theme cap; falls back to the category itself."""
    c = str(category or "")
    return _ETF_STYLEBOX_THEMES.get(c, c or "Unknown")


# Category fallback (2026-11-19, pool-audit item 4): a handful of
# funds' info records carry no category at all, even after the
# info-fetch retry/cache fallback. This map supplies the missing
# category BY TICKER at the point build_etf_scores assigns the row's
# category, and is consulted ONLY where the record's category is
# missing/Unknown. It is distinct from _ETF_CATEGORY_OVERRIDES
# below, which repairs cap grouping and frame theme recording for
# known-gap funds WITHOUT rewriting the row's raw category; this
# map instead supplies the row's category itself, so an unlabeled
# fund can never again win a pick out of the accidental "Unknown"
# theme bucket (the QLV accident class). Every entry is sourced;
# keep the map small and fully sourced.
_ETF_CATEGORY_FALLBACK = {
    "AMDY": "Derivative Income",  # YieldMax AMD option income; judgment - single-stock option-income family (cf. AAPY in the bed map)
    "COPP": "Natural Resources",  # Sprott Copper Miners; completed bed category map (listing source)
    "MRNY": "Derivative Income",  # YieldMax MRNA option income; judgment - same family as AMDY
    "TDVI": "Derivative Income",  # FT Vest Technology Dividend Target Income; completed bed category map (listing source)
    "XLEI": "Derivative Income",  # State Street Energy Select Sector Premium Income; Morningstar category (AAII/Robinhood listings)
}


# Category data fixes (2026-11-10): the metadata feed leaves a few
# well-known funds unclassified ('Unknown'), and a theme cap must not
# treat a data gap as a theme of its own. Applied ONLY where the raw
# category is missing/Unknown, and only for cap grouping and frame
# theme recording - the raw category on the row is never rewritten,
# so dependence classification and everything else sees the feed data.
_ETF_CATEGORY_OVERRIDES = {"VO": "Mid-Cap Blend",
                           "VTI": "Large Blend"}


def _etf_category_of(r):
    """The category used for theme grouping of an ETF row: the raw
    category, repaired from the override map when the feed left it
    Unknown."""
    cat = str(r.get("sector") or "")
    if cat in ("", "Unknown"):
        return _ETF_CATEGORY_OVERRIDES.get(str(r.get("ticker") or ""),
                                            cat)
    return cat


def _cap_key_of(r):
    """The grouping key the pick caps enforce for a row: the theme for
    ETF rows, the sector for stock rows."""
    if str(r.get("kind", "")) == "etf":
        return _etf_theme_of(_etf_category_of(r))
    sec = r.get("sector")
    return str(sec) if sec is not None else ""


def _fact_components(facts, dep_used, f4_buy=None, exec_only=None):
    """(fact_tilt, research_score, no_signal, dep_override) for a stock.

    facts=None (not coded) -> tilt 0.0, score None, no_signal None,
    unless a mechanical filing fact is available, in which case it
    alone supplies the tilt (the research score and no_signal remain
    None: both describe the headline-research layer only).  The
    exec_only term is negative, so the dep >= 0.50 tanker override
    (which zeroes the POSITIVE terms) never touches it.
    """
    f4 = 1.0 if f4_buy in (1, 1.0, True) else 0.0
    eo = 1.0 if exec_only in (1, 1.0, True) else 0.0
    if not isinstance(facts, dict):
        if not f4 and not eo:
            return 0.0, None, None, False
        override = False
        try:
            override = (dep_used is not None
                        and float(dep_used) >= FACT_DEP_OVERRIDE)
        except (TypeError, ValueError):
            pass
        return ((0.0 if override else FACT_W_FORM4 * f4)
                + FACT_W_EXECONLY * eo), None, None, override
    div = 1.0 if facts.get("dividend_up") else 0.0
    bb = 1.0 if facts.get("buyback") else 0.0
    acq = 1.0 if facts.get("big_acquisition") else 0.0
    beat = 1.0 if facts.get("beat_streak") else 0.0
    override = False
    pos = FACT_W_DIVIDEND * div + FACT_W_BUYBACK * bb + FACT_W_FORM4 * f4
    try:
        if dep_used is not None and float(dep_used) >= FACT_DEP_OVERRIDE:
            pos = 0.0
            override = (div or bb or f4)
    except (TypeError, ValueError):
        pass
    tilt = pos + FACT_W_ACQUISITION * acq + FACT_W_EXECONLY * eo
    score = (RESEARCH_SCORE_W["dividend_up"] * div
             + RESEARCH_SCORE_W["buyback"] * bb
             + RESEARCH_SCORE_W["beat_streak"] * beat
             + RESEARCH_SCORE_W["big_acquisition"] * acq)
    no_signal = not any(facts.get(k) for k in facts)
    return tilt, score, bool(no_signal), bool(override)


# F1 (runtime audit 2026-11-23, Dan approved): per-process stamp
# memoization. add_research_columns() runs the three stamp
# functions below at several call sites per run on the identical
# candidate set, and each stamp used to re-query its feed for every
# ticker every time (~11 min of pure recompute per daily run).
# The memos hold each ticker's SUCCESSFUL stamp result for the
# life of the process; the first call computes exactly as before,
# later calls reuse. Failures are never memoized (a feed failure
# leaves the same None the unmemoized code leaves, and a later
# call site retries the ticker, exactly as the old code did).
_F4_STAMP_MEMO = {}
_EXEC_STAMP_MEMO = {}
_EY_STAMP_MEMO = {}


def _stamp_form4_facts(recs):
    """Stamp the mechanical Form 4 fact onto stock row dicts in place.

    Mirrors the theme-facts pattern (a recorded input stamped onto the
    frame in the shared enrichment path), except this fact carries an
    EV term.  One feed call per distinct stock ticker; ETFs are never
    queried.  Any feed failure leaves f4_buy=None, which the EV treats
    exactly like an unavailable fact (no term, no override).
    """
    try:
        from form4_feed import insider_buying as _form4_insider_buying
    except Exception:
        _form4_insider_buying = None
    seen = {}
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            r["f4_buy"] = None
            r["f4_evidence"] = ""
            continue
        ticker = str(r.get("ticker") or "")
        if ticker not in seen:
            if ticker in _F4_STAMP_MEMO:
                seen[ticker] = _F4_STAMP_MEMO[ticker]
            else:
                result = None
                if _form4_insider_buying is not None:
                    try:
                        result = _form4_insider_buying(ticker)
                    except Exception:
                        result = None
                if isinstance(result, dict) and result.get("buy") in (0, 1):
                    evidence = result.get("evidence") or []
                    seen[ticker] = (
                        int(result["buy"]),
                        "; ".join(str(x) for x in evidence))
                    _F4_STAMP_MEMO[ticker] = seen[ticker]
                else:
                    seen[ticker] = (None, "")
        r["f4_buy"], r["f4_evidence"] = seen[ticker]
    return recs


def _stamp_exec_facts(recs):
    """Stamp the mechanical buyback-execution marker onto stock rows.

    Twin of _stamp_form4_facts: a recorded filing input stamped onto
    the frame in the shared enrichment path, carrying a (negative) EV
    term.  One feed call per distinct stock ticker; ETFs are never
    queried.  Any feed failure leaves exec_only=None, which the EV
    treats exactly like an unavailable fact (no term).
    """
    try:
        from exec_feed import exec_only_fact as _exec_feed_fact
    except Exception:
        _exec_feed_fact = None
    seen = {}
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            r["exec_only"] = None
            r["exec_evidence"] = ""
            continue
        ticker = str(r.get("ticker") or "")
        if ticker not in seen:
            if ticker in _EXEC_STAMP_MEMO:
                seen[ticker] = _EXEC_STAMP_MEMO[ticker]
            else:
                result = None
                if _exec_feed_fact is not None:
                    try:
                        result = _exec_feed_fact(ticker)
                    except Exception:
                        result = None
                if isinstance(result, dict) and result.get("exec_only") in (0, 1):
                    evidence = result.get("evidence") or []
                    seen[ticker] = (
                        int(result["exec_only"]),
                        "; ".join(str(x) for x in evidence))
                    _EXEC_STAMP_MEMO[ticker] = seen[ticker]
                else:
                    seen[ticker] = (None, "")
        r["exec_only"], r["exec_evidence"] = seen[ticker]
    return recs


def _stamp_ey_facts(recs):
    """Stamp the mechanical earnings yield onto stock row dicts.

    Third twin of the form4/exec stamps: a recorded filing input
    (ey_feed.py, SEC companyfacts) stamped onto the frame in the
    shared enrichment path. Unlike those two it carries no EV term —
    its only consumer is the stock eligibility gate's EY band leg
    in pick_final (and the frame record). One batched feed call for
    every distinct stock ticker in the batch; ETFs are never
    queried. Prices are the latest yfinance adjusted closes (the
    same series family the quant panels use, in today's share
    units). Any failure leaves ey=None, which the gate treats
    exactly like the test's uncovered names: never barred.

    The same feed call family also stamps the two balance-sheet
    ratios behind the gate's cash-pocket and low-debt legs
    (2026-11-21): cash_share and leverage, with their filing
    vintages and evidence. They share the EY extraction cache, so
    they cost no extra SEC requests; each ratio is None when it
    cannot be determined, and a None ratio never bars.

    And the same family stamps ni_ev (net income / enterprise
    value) behind the gate's net-income near-zero band leg
    (2026-11-22), with its filing vintage and evidence; it
    shares the EY computation's enterprise value and extraction
    cache, and a None value never bars.
    """
    try:
        from ey_feed import earnings_yields as _ey_feed_yields
        from ey_feed import balance_sheet_ratios as _bs_feed_ratios
        from ey_feed import net_income_evs as _ni_feed_evs
    except Exception:
        _ey_feed_yields = None
        _bs_feed_ratios = None
        _ni_feed_evs = None
    try:
        # F3 entry point (ey_feed.filing_facts): one traversal
        # computing all three families; imported separately so an
        # ey_feed without it falls back to the three legacy calls.
        from ey_feed import filing_facts as _filing_facts
    except Exception:
        _filing_facts = None
    tickers = []
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            r["ey"] = None
            r["ey_filed"] = None
            r["ey_bs_filed"] = None
            r["ey_evidence"] = ""
            r["cash_share"] = None
            r["cash_filed"] = None
            r["cash_bs_filed"] = None
            r["cash_evidence"] = ""
            r["leverage"] = None
            r["lev_debt_filed"] = None
            r["lev_bs_filed"] = None
            r["lev_evidence"] = ""
            r["ni_ev"] = None
            r["ni_filed"] = None
            r["ni_evidence"] = ""
            continue
        t = str(r.get("ticker") or "")
        if t and t not in tickers:
            tickers.append(t)
    # F1: tickers already stamped in this process are served from
    # _EY_STAMP_MEMO; only the rest ("todo") need prices and feeds.
    todo = [t for t in tickers if t not in _EY_STAMP_MEMO]
    prices = {}
    if todo:
        # PRICE CACHE (2026-12-02): routed through download_prices /
        # price_store with min_rows=1 — semantics preserved exactly:
        # last close per ticker, non-empty series only.
        try:
            _closes = download_prices(todo, period="5d", min_rows=1)
            for t in todo:
                _s = _closes.get(t)
                if _s is not None and len(_s.dropna()):
                    prices[t] = float(_s.dropna().iloc[-1])
        except Exception:
            prices = {}
    results = {}
    bs_results = {}
    ni_results = {}
    for _t in tickers:
        if _t in _EY_STAMP_MEMO:
            _e, _b, _n = _EY_STAMP_MEMO[_t]
            results[_t] = _e
            bs_results[_t] = _b
            ni_results[_t] = _n
    if todo:
        _facts_ok = False
        if _filing_facts is not None:
            try:
                _fam = _filing_facts(todo, prices) or {}
                results.update(_fam.get("ey") or {})
                bs_results.update(_fam.get("bs") or {})
                ni_results.update(_fam.get("ni") or {})
                _facts_ok = True
            except Exception:
                _facts_ok = False
        if not _facts_ok:
            # Legacy per-family calls for the unmemoized tickers,
            # each in its own try, exactly as before.
            if _ey_feed_yields is not None:
                try:
                    results.update(_ey_feed_yields(todo, prices) or {})
                except Exception:
                    pass
            if _bs_feed_ratios is not None:
                try:
                    bs_results.update(_bs_feed_ratios(todo) or {})
                except Exception:
                    pass
            if _ni_feed_evs is not None:
                try:
                    ni_results.update(_ni_feed_evs(todo, prices) or {})
                except Exception:
                    pass
        # Memoize only proven-complete stamps: the price was
        # present and the balance-sheet result carries its "cik"
        # marker (the extraction succeeded), and both other
        # families returned an entry for the ticker. Anything
        # less stays unmemoized and is retried at the next call
        # site, exactly as the unmemoized code behaved.
        for _t in todo:
            _b = bs_results.get(_t) or {}
            if (_t in prices and "cik" in _b
                    and _t in results and _t in ni_results):
                _EY_STAMP_MEMO[_t] = (
                    results[_t], _b, ni_results[_t])
    n_cov = 0
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            continue
        res = results.get(str(r.get("ticker") or "")) or {}
        ey = res.get("ey")
        if isinstance(ey, (int, float)) and ey == ey:
            r["ey"] = float(ey)
            r["ey_filed"] = res.get("oi_filed")
            r["ey_bs_filed"] = res.get("shares_filed")
            r["ey_evidence"] = (
                f"OI ${res.get('oi', 0):,.0f} (10-K filed "
                f"{res.get('oi_filed')}, FY ended "
                f"{res.get('oi_period_end')}); EV "
                f"${res.get('ev', 0):,.0f} = mcap "
                f"${res.get('market_cap', 0):,.0f} + debt "
                f"${res.get('debt', 0):,.0f}"
                f"{' (debt missing, treated as 0)' if res.get('debt_missing') else ''}"
                f" (BS filed {res.get('shares_filed')}); price "
                f"${res.get('price', 0):,.2f}")
            n_cov += 1
        else:
            r["ey"] = None
            r["ey_filed"] = None
            r["ey_bs_filed"] = None
            r["ey_evidence"] = ""
    if tickers:
        log(f"ey feed: earnings yield determined for {n_cov}/"
            f"{len(tickers)} stock candidates "
            f"({len(tickers) - n_cov} uncovered, never barred)")
    # Balance-sheet ratios (cash_share, leverage) for the gate's
    # two pocket legs; computed with the EY block above (memo /
    # filing_facts / legacy fallback) into bs_results.
    n_cash = n_lev = 0
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            continue
        res = bs_results.get(str(r.get("ticker") or "")) or {}
        cs = res.get("cash_share")
        if isinstance(cs, (int, float)) and cs == cs:
            r["cash_share"] = float(cs)
            r["cash_filed"] = res.get("cash_filed")
            r["cash_bs_filed"] = res.get("cash_assets_filed")
            r["cash_evidence"] = (
                f"cash ${res.get('cash', 0):,.0f} "
                f"({res.get('cash_source')}, 10-K filed "
                f"{res.get('cash_filed')}, FY ended "
                f"{res.get('cash_period_end')}); assets "
                f"${res.get('cash_assets', 0):,.0f} (filed "
                f"{res.get('cash_assets_filed')}); cash/assets "
                f"{float(cs) * 100:.2f}%")
            n_cash += 1
        else:
            r["cash_share"] = None
            r["cash_filed"] = None
            r["cash_bs_filed"] = None
            r["cash_evidence"] = ""
        lv = res.get("leverage")
        if isinstance(lv, (int, float)) and lv == lv:
            r["leverage"] = float(lv)
            r["lev_debt_filed"] = res.get("debt_filed")
            r["lev_bs_filed"] = res.get("lev_assets_filed")
            r["lev_evidence"] = (
                f"debt ${res.get('debt', 0):,.0f} "
                f"({res.get('debt_source')}, 10-K filed "
                f"{res.get('debt_filed')}, FY ended "
                f"{res.get('debt_period_end')}); assets "
                f"${res.get('lev_assets', 0):,.0f} (filed "
                f"{res.get('lev_assets_filed')}); debt/assets "
                f"{float(lv) * 100:.2f}%")
            n_lev += 1
        else:
            r["leverage"] = None
            r["lev_debt_filed"] = None
            r["lev_bs_filed"] = None
            r["lev_evidence"] = ""
    if tickers:
        log(f"bs feed: cash share determined for {n_cash}/"
            f"{len(tickers)} stock candidates, leverage for "
            f"{n_lev}/{len(tickers)} (undetermined never barred)")
    # Net income / enterprise value for the gate's net-income
    # band leg; computed with the EY block above into ni_results.
    n_ni = 0
    for r in recs:
        if str(r.get("kind") or "").lower() != "stock":
            continue
        res = ni_results.get(str(r.get("ticker") or "")) or {}
        nv = res.get("ni_ev")
        if isinstance(nv, (int, float)) and nv == nv:
            r["ni_ev"] = float(nv)
            r["ni_filed"] = res.get("ni_filed")
            r["ni_evidence"] = (
                f"NI ${res.get('ni', 0):,.0f} "
                f"({res.get('ni_source')}, 10-K filed "
                f"{res.get('ni_filed')}, FY ended "
                f"{res.get('ni_period_end')}); EV "
                f"${res.get('ev', 0):,.0f} = mcap "
                f"${res.get('market_cap', 0):,.0f} + debt "
                f"${res.get('debt', 0):,.0f}"
                f"{' (debt missing, treated as 0)' if res.get('debt_missing') else ''}"
                f" (BS filed {res.get('shares_filed')}); price "
                f"${res.get('price', 0):,.2f}")
            n_ni += 1
        else:
            r["ni_ev"] = None
            r["ni_filed"] = None
            r["ni_evidence"] = ""
    if tickers:
        log(f"ni feed: net income yield determined for {n_ni}/"
            f"{len(tickers)} stock candidates "
            f"({len(tickers) - n_ni} uncovered, never barred)")
    return recs


DOWNSIDE_FLOOR = 0.15       # stocks (raised from 0.10, see est_parts)
ETF_DOWNSIDE_FLOOR = 0.10   # ETFs: 10% already calibrated historically
_ETF_SECTOR_KEYWORDS = (
    "technology", "health", "biotech", "energy", "financial",
    "real estate", "materials", "industrials", "utilities", "consumer",
    "communication", "semiconductor", "cyber", "artificial", "robotics",
    "cannabis", "gaming", "airline", "transportation", "infrastructure",
    "water", "clean", "solar", "nuclear", "defense", "crypto",
    "blockchain", "gold", "silver", "mining", "oil", "gas", "bank",
    "insurance", "pharma", "media", "retail", "homebuild",
)
_ETF_SIZE_WORDS = ("large", "mid", "small")
_ETF_FACTOR_WORDS = ("value", "blend", "growth", "momentum", "quality",
                     "dividend")
# Evidence from the most recent add_research_columns() enrichment, for
# the dep_ceiling_applied self-check (a real recomputation, below).
_DEP_CEILING_BINDS = {}      # ticker -> (dep_raw, dep_used)
_DEP_CEILING_EVIDENCE = []   # per-row dicts from the latest enrichment


def classify_etf_category(category):
    """'diversified' | 'concentrated' for an ETF category string.

    Diversified requires a size band (Large/Mid/Small) + a factor word
    (Value/Blend/Growth/Momentum/Quality/Dividend) and NO sector/theme
    keyword. Anything else — single-sector/thematic categories, and
    ambiguous categories without the size+factor signature — is
    concentrated (fail-safe: no ceiling applied)."""
    c = str(category or "").lower()
    if any(k in c for k in _ETF_SECTOR_KEYWORDS):
        return "concentrated"
    if (any(w in c for w in _ETF_SIZE_WORDS)
            and any(w in c for w in _ETF_FACTOR_WORDS)):
        return "diversified"
    return "concentrated"


def effective_dep(ticker, kind, category, dep):
    """(dep_used, capped) — the ONE dep every decision consumes.

    Shared by the main Phase B ranking and watchlist-mode rating so the
    diversified-ETF ceiling can never diverge between flows. Only
    diversified ETFs are capped; everything else passes through."""
    try:
        d = float(dep)
    except Exception:
        d = 0.3
    if str(kind or "").lower() == "etf" \
            and classify_etf_category(category) == "diversified":
        used = min(d, DEP_CEILING_DIVERSIFIED)
        return used, used < d - 1e-12
    return d, False


def _dep_used_of(r):
    """dep_used for a frame row: the enriched column when present, else
    recomputed from the raw fields via effective_dep (ledger/control
    paths iterate the caller's unenriched ranked frame)."""
    v = _safe(r.get("dep_used")) if hasattr(r, "get") else None
    if v is not None:
        return v
    raw = _safe(r.get("llm_event_dependence"))
    used, _c = effective_dep(r.get("ticker"), r.get("kind"),
                             r.get("sector"),
                             raw if raw is not None else 0.3)
    return used


def _dep_event_of(r):
    """The researcher's named event/driver behind the dep score
    (DEP EVENT NAMING, 2026-12-08, Dan's directive): the llm_dep_event
    column when the assessment recorded one, else "". Re-sanitized
    here (no commas, semicolons, or parentheses — strike labels are
    comma/semicolon-joined downstream) so any caller can embed it
    in a strike label safely. Display/recording only."""
    try:
        v = r.get("llm_dep_event")
    except Exception:
        v = None
    if not isinstance(v, str):
        return ""
    v = " ".join(v.replace(",", " ").replace(";", " ")
                 .replace("(", " ").replace(")", " ").split())
    return v[:80].strip().rstrip(".")


def _dep_pick_of(r):
    """dep the PICK decisions consume for a frame row (DEP-BLIND,
    2026-12-03; ER UNIFICATION, 2026-12-04): the dep_pick column
    when present — DEP_BLIND_VALUE for stocks on every enriched
    frame in every flow, dep_used for funds — else dep_used via
    _dep_used_of."""
    v = _safe(r.get("dep_pick")) if hasattr(r, "get") else None
    if v is not None:
        return v
    return _dep_used_of(r)


# Scorer z-components (2026-11-06, Dan's call): the special audit could
# not replay scorer variants because no per-ticker z-scores were ever
# recorded ("no per-ticker z-scores" was a named data gap). The z's are
# computed in the Phase A scorer and now travel with each candidate
# (bundle dicts) into the frame snapshot, so future scorer tests are
# replayable end to end. Recording only — never read by selection.
ZCOLS = ["z_6m", "z_3m", "z_blowoff", "z_ext", "z_trend", "z_roe",
         "z_margin", "z_earn", "z_fcf", "z_dte", "z_fpe", "z_ptb",
         "z_vol", "z_dd", "z_beta"]


def _z_of(r):
    """The row's scorer z-components as a plain dict (from a nested 'z'
    dict when the row came through a research bundle, else from the
    z_* fields/columns of an in-process scored row)."""
    try:
        z = r.get("z")
    except Exception:
        z = None
    if isinstance(z, dict) and z:
        return {c: _safe(z.get(c)) for c in ZCOLS}
    return {c: _safe(r.get(c)) for c in ZCOLS}


def _offense_score_of(r):
    """Variant A offense score (2026-11-07): the scorer's momentum leg,
    0.08 * z_6m + 0.06 * z_3m, from the row's recorded z components (the
    exact production leg weights, recovered from build_scores via the
    historical study's replication). Returns None when either component
    is missing — an unscored name ranks below every scored name in
    Variant A selection and records no score in frames/ledgers."""
    z = _z_of(r)
    a, b = z.get("z_6m"), z.get("z_3m")
    if a is None or b is None:
        return None
    return 0.08 * float(a) + 0.06 * float(b)


# RESEARCH POOL LANES (2026-11-06 pool package — Dan shipped on the
# pool-gap diagnosis). The core pool stays top-N by base_score; the
# lanes below only decide what gets EVALUATED — every gate, the EV
# formula and the floors decide picks exactly as before.
POOL_SECTOR_CAP = 25        # stocks: max core seats per sector
POOL_OVERFLOW_N = 15        # seats per kind for top ret_1y non-core names
POOL_OFFENSE_N = 50         # offense-lane seats (stocks): top admitted names by 0.08*z_6m + 0.06*z_3m outside the other lanes (shipped 2026-11-16, Dan approved; reserve_lane_test_2026-11-16)
POOL_PERSIST_MAX = 20       # persistence seats per kind
POOL_PERSIST_WINDOW_DAYS = 7  # calendar days ≈ 5 trading days

# CONSOLIDATED DESIGN (2026-11-23, Dan's ship directive — the
# restoration of Mint's original architecture: "use the downloaded
# data to make scores, then enhance the scores with research, then
# come up with final selections"). For STOCKS, the lane guarantees
# above no longer admit anyone: Phase A computes the mechanical
# pick fences for the whole scored funnel (the step-2 screen, see
# _fence_screen_stocks) and admits to research by funnel score
# order among screen-passers, up to STOCK_RESEARCH_BUDGET seats.
# The budget freezes the stock research volume at the level the
# lanes produced on the ship date (175 stock candidates in the
# 2026-11-23 bundle), so the design change spends the same
# research budget — it just spends it on names the data stage has
# already cleared. Funds keep the lane pool above, unchanged.
STOCK_RESEARCH_BUDGET = 175

# --- ETF upgrade package (SHIPPED 2026-11-12, Dan approved) ---
# Change S: F8 completeness-corrected ETF Score (T1 winner; see
# etf_upgrade_plan_2026-11-12). Change P: momentum-composite ETF
# core pool at MOMPOOL_CORE_N seats. Both were rehearsed behind
# env switches (MINT_F8 / MINT_MOMPOOL) in sandbox_upgrade; per
# the rehearsal report's ship step they are hard-coded ON here.
_UPGRADE_F8 = True
_UPGRADE_MOMPOOL = True
# FUNNEL REDESIGN (2026-11-12, Dan's commission — screen study):
# _S3_FUNNEL replaces the stock funnel's pre-filter + precise-1y
# screen with the universe-level S3 relative-strength blend (see
# _s3_screen_universe). The incumbent block remains in main() as
# the fail-safe path: any data doubt runs it verbatim.
_S3_FUNNEL = True
_S3_FUNNEL_CAP = 1000       # post-screen valve, ranked by blend
_S3_MIN_COVERAGE = 0.90     # fail-safe: priced share of universe
_S3_MIN_POPULATION = 1000   # fail-safe: minimum z population
MOMPOOL_CORE_N = 150        # Change P core size (plan DECISION A)


def _persistence_tickers():
    """Tickers picked within the last POOL_PERSIST_WINDOW_DAYS days,
    most recent pick first (from thesis_ledger 'picked' events).

    A pool_exit exit deliberately does NOT cancel a seat: the pool
    exit is the cliff this lane fixes (VCTR's thesis was still intact
    when its Nov 6 exit was recorded as pool_exit), not a verdict.
    The window itself is the expiry — a name that stops being picked
    ages out within a week."""
    try:
        import datetime as _dt
        import json as _j
        cutoff = (_dt.date.today()
                  - _dt.timedelta(days=POOL_PERSIST_WINDOW_DAYS)).isoformat()
        last = {}
        with open(THESIS_LEDGER) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = _j.loads(line)
                except Exception:
                    continue
                if e.get("event") == "picked" \
                        and str(e.get("date", "")) >= cutoff:
                    t = str(e.get("ticker"))
                    if str(e["date"]) > last.get(t, ""):
                        last[t] = str(e["date"])
                elif e.get("event") == "superseded":
                    # SUPERSEDE (2026-11-20): a pick unpicked by the
                    # same day's final slate never held a seat. (The
                    # scan is in file order; a later re-pick restores
                    # the seat via the branch above.)
                    _t = str(e.get("ticker"))
                    _pd = str(e.get("pick_date") or e.get("date") or "")
                    if last.get(_t) == _pd:
                        del last[_t]
        return [t for t, _ in sorted(last.items(),
                                     key=lambda kv: kv[1], reverse=True)]
    except Exception:
        return []


def _build_pool(frame, n, kind, persist):
    """Assemble one kind's research pool from its full scored frame.

    Core: top-n by base_score (the frame arrives sorted), with a
    per-sector cap for stocks. Persistence: recently-picked names keep
    a seat even when their rank slips (the AAMI/NTAP cliff). Overflow:
    the strongest trailing-1y names outside the core get seats (the
    SNX/PR/XOM shape — big 1y benchmark-beaters whose cooled momentum
    sinks base_score). Returns (pool_df, tail_records) where the tail
    is core ranks n+1..n+100 that no lane seated — recorded so the
    monthly audit measures pool leakage instead of finding anecdotes.
    """
    if frame is None or frame.empty:
        return frame, []
    f = frame.copy()
    f["_pool_rank"] = range(1, len(f) + 1)
    f["_pool_lane"] = None
    taken = []
    if kind == "stock":
        counts = {}
        for i, r in f.iterrows():
            if len(taken) >= n:
                break
            sec = str(r.get("sector"))
            if counts.get(sec, 0) >= POOL_SECTOR_CAP:
                continue
            counts[sec] = counts.get(sec, 0) + 1
            taken.append(i)
    elif _UPGRADE_MOMPOOL:
        # Change P (momentum pool): core seats by the equal-weight
        # momentum composite — within-frame z-sum of ret_1y,
        # ret_6m_skip1m and ret_3m — at core size MOMPOOL_CORE_N.
        # Seat selection only: the persistence/overflow lanes, the
        # tail instrumentation and the returned ordering (by the
        # base-score _pool_rank) are unchanged, and base_score
        # itself is still computed and recorded exactly as before.
        _mc = (zscore(f["ret_1y"]) + zscore(f["ret_6m_skip1m"])
               + zscore(f["ret_3m"]))
        taken = list(_mc.sort_values(ascending=False,
                                     kind="mergesort")
                     .index[:MOMPOOL_CORE_N])
    else:
        taken = list(f.index[:n])
    if taken:
        f.loc[taken, "_pool_lane"] = "core"
    taken_set = set(f.loc[taken, "ticker"].astype(str)) if taken else set()
    by_ticker = {str(t): i for i, t in zip(f.index,
                                          f["ticker"].astype(str))}
    n_p = 0
    for t in persist:
        if n_p >= POOL_PERSIST_MAX:
            break
        if t in taken_set or t not in by_ticker:
            continue
        i = by_ticker[t]
        f.loc[i, "_pool_lane"] = "persistence"
        taken.append(i)
        taken_set.add(t)
        n_p += 1
    rest = f[~f.index.isin(taken)]
    if len(rest):
        for i in rest.sort_values("ret_1y", ascending=False) \
                .head(POOL_OVERFLOW_N).index:
            f.loc[i, "_pool_lane"] = "overflow"
            taken.append(i)
    if kind == "stock":
        rest2 = f[~f.index.isin(taken)]
        if len(rest2):
            _off = (0.08 * zscore(f["ret_6m_skip1m"])
                    + 0.06 * zscore(f["ret_3m"]))
            for i in rest2.assign(_o=_off.loc[rest2.index]) \
                    .sort_values("_o", ascending=False) \
                    .head(POOL_OFFENSE_N).index:
                f.loc[i, "_pool_lane"] = "offense"
                taken.append(i)
    pool = f.loc[sorted(taken,
                        key=lambda i: int(f.loc[i, "_pool_rank"]))].copy()
    tail = []
    for _, r in f.iterrows():
        if n < int(r["_pool_rank"]) <= n + 100 and r["_pool_lane"] is None:
            tail.append({"ticker": str(r["ticker"]), "kind": kind,
                         "rank": int(r["_pool_rank"]),
                         "base_score": _safe(r.get("base_score")),
                         "ret_1y": _safe(r.get("ret_1y")),
                         "sector": (str(r.get("sector"))
                                    if r.get("sector") is not None
                                    else None),
                         "z": _z_of(r)})
    return pool, tail


# Fence value fields the step-2 screen stamps onto stock rows and
# Phase B later reads back (see _apply_fence_screen). One list so
# the Phase A writer, the bundle candidate builder and the Phase B
# reader can never drift apart.
_FENCE_SCREEN_VALUE_FIELDS = [
    "ey", "ey_filed", "ey_bs_filed", "ey_evidence",
    "cash_share", "cash_filed", "cash_bs_filed", "cash_evidence",
    "leverage", "lev_debt_filed", "lev_bs_filed", "lev_evidence",
    "ni_ev", "ni_filed", "ni_evidence",
    "implied_upside", "earnings_in_days",
]


def _fence_screen_stocks(df, cache=None):
    """Step 2 of the consolidated design (2026-11-23, Dan's ship
    directive): compute the mechanical pick fences for EVERY stock
    in the scored funnel, before any research is spent.

    The fences are exactly the ones the pick walk used to check
    after research, computed on the same production code paths the
    pool-tail screen validated against the frame (2026-11-23):
    implied upside (attach_implied_upside /
    pick_checks), the four filing legs (_stamp_ey_facts), and the
    price-based risk strikes (compute_risk_strikes with dep forced
    to None — the dep strike is research-only and is judged in the
    research stage, never here). Fail-soft throughout, mirroring
    the walk: a leg that cannot be determined never bars and never
    blocks admission; only a determined FAIL does.

    The price stability screen that used to sit here (FAIL at
    vol60 > 0.80 or maxdd < -0.45; FAIL at vol60 > 0.55 or
    maxdd < -0.30) was REMOVED 2026-11-24 on Dan's directive,
    after the round-1/round-2 screen studies and the combined
    before/after measurement showed it cost far more return than
    the blowup protection it bought. No name is barred at this
    step for its price path. The research-stage stability GRADE
    is a different mechanism and is untouched.

    Stamps scr_* columns onto df (the step-2 record the bundle
    carries into Phase B) and refreshes earnings_in_days/earn_soon
    funnel-wide (Phase A used to enrich only the top 100). Returns
    (results, df): results[ticker] = {pass, fails, undetermined,
    strike_count} for the run record."""
    from cache import StepCache
    if df is None or df.empty:
        return {}, df
    df = df.copy()
    tickers = [str(t) for t in df["ticker"].tolist()]
    if cache is None:
        cache = StepCache("cache", log=log, date_str=pipeline_today())
    # earnings proximity for the whole funnel (production enrichment)
    enr_key = "fence_enrich_" + StepCache.tickers_key(tickers)
    enr = cache.get(enr_key) or {}
    missing = [t for t in tickers if t not in enr]
    if missing:
        log(f"fence screen: enriching {len(missing)} funnel stocks "
            f"(earnings dates)")
        enr.update(enrich_candidates(missing, cache=cache))
        cache.put(enr_key, enr)
    earn_days = {t: (enr.get(t) or {}).get("earnings_in_days")
                 for t in tickers}
    # implied upside for the whole funnel (production path, cached)
    _iu_frame = attach_implied_upside(
        pd.DataFrame({"ticker": tickers}), cache)
    iu = {str(r["ticker"]): _safe(r.get("implied_upside"))
          for _, r in _iu_frame.iterrows()}
    # the four filing legs (production stamp, batched)
    recs = _stamp_ey_facts([{"ticker": t, "kind": "stock"}
                            for t in tickers])
    stamps = {str(r["ticker"]): r for r in recs}
    # price-based risk strikes, dep unknown at this stage
    by_ticker = {str(r["ticker"]): r for _, r in df.iterrows()}
    mini = pd.DataFrame([{
        "ticker": t,
        "earnings_in_days": earn_days.get(t),
        "ret_6m_skip1m": _safe(by_ticker[t].get("ret_6m_skip1m")),
        "ret_6m": _safe(by_ticker[t].get("ret_6m")),
        "implied_upside": iu.get(t),
        "dep_used": None,
    } for t in tickers])
    mini = compute_risk_strikes(mini)
    strike_counts = {str(r["ticker"]): int(r["risk_strike_count"])
                     for _, r in mini.iterrows()}

    def _filing_verdicts(r):
        out = {}
        for leg, val, barred in [
                ("ey", r.get("ey"),
                 lambda v: EY_BAND_LO <= v <= EY_BAND_HI),
                ("cash", r.get("cash_share"),
                 lambda v: v >= BS_CASH_SHARE_MAX),
                ("lev", r.get("leverage"),
                 lambda v: v < BS_LEVERAGE_MIN),
                ("ni", r.get("ni_ev"),
                 lambda v: NI_EV_BAND_LO <= v <= NI_EV_BAND_HI)]:
            if val is None:
                out[leg] = "UNDETERMINED"
            elif barred(val):
                out[leg] = "FAIL"
            else:
                out[leg] = "PASS"
        return out

    results = {}
    for t in tickers:
        r = by_ticker[t]
        fv = _filing_verdicts(stamps.get(t) or {})
        iu_v = iu.get(t)
        iu_verdict = ("UNDETERMINED" if iu_v is None
                      else ("FAIL" if iu_v < 0 else "PASS"))
        sk_count = strike_counts.get(t, 0)
        fails = []
        if iu_verdict == "FAIL":
            fails.append("implied_upside")
        for leg in ("ey", "cash", "lev", "ni"):
            if fv[leg] == "FAIL":
                fails.append("filing:" + leg)
        if sk_count >= RISK_GATE_MIN_STRIKES:
            fails.append("risk_strikes")
        undetermined = []
        if iu_verdict == "UNDETERMINED":
            undetermined.append("implied_upside")
        for leg in ("ey", "cash", "lev", "ni"):
            if fv[leg] == "UNDETERMINED":
                undetermined.append("filing:" + leg)
        results[t] = {"pass": not fails, "fails": fails,
                      "undetermined": undetermined,
                      "strike_count": sk_count}
    # stamp the step-2 record onto the rows
    df["scr_screened"] = True
    df["scr_pass"] = [bool(results[t]["pass"]) for t in tickers]
    df["scr_fails"] = [list(results[t]["fails"]) for t in tickers]
    df["scr_strike_count"] = [int(results[t]["strike_count"])
                              for t in tickers]
    for field in _FENCE_SCREEN_VALUE_FIELDS:
        if field == "implied_upside":
            df["scr_implied_upside"] = [iu.get(t) for t in tickers]
        elif field == "earnings_in_days":
            df["scr_earnings_in_days"] = [earn_days.get(t)
                                         for t in tickers]
        else:
            df["scr_" + field] = [(stamps.get(t) or {}).get(field)
                                  for t in tickers]
    df["earnings_in_days"] = [earn_days.get(t) for t in tickers]
    df["earn_soon"] = [1.0 if (earn_days.get(t) is not None
                               and 0 <= earn_days[t] <= 14) else 0.0
                       for t in tickers]
    n_pass = sum(1 for v in results.values() if v["pass"])
    log(f"fence screen (step 2, consolidated design): {n_pass}/"
        f"{len(tickers)} funnel stocks pass every mechanical fence")
    return results, df


def _build_pool_screened(frame, budget):
    """Consolidated-design stock admission (2026-11-23): the
    research pool is the first `budget` screen-passers in funnel
    score order (the frame arrives sorted by base_score). No lane
    guarantees: a name enters on score plus screen, nothing else,
    and slots stay empty when fewer than `budget` names pass —
    the same empty-beats-filler rule as the pick floors.

    Returns (pool_df, tail_records). The tail records every
    screen-passer the budget did not reach (the leakage set the
    audit measures under this design) plus, for continuity with
    the retired lane record, the screen-failures inside the old
    ranks-101..200 window; each entry carries its screen verdict.
    """
    if frame is None or frame.empty:
        return frame, []
    f = frame.copy()
    f["_pool_rank"] = range(1, len(f) + 1)
    f["_pool_lane"] = None
    taken = []
    for i, r in f.iterrows():
        if len(taken) >= budget:
            break
        if bool(r.get("scr_pass")):
            taken.append(i)
    if taken:
        f.loc[taken, "_pool_lane"] = "screen"
    pool = f.loc[taken].copy() if taken else f.iloc[0:0].copy()
    taken_set = set(taken)
    tail = []
    for i, r in f.iterrows():
        if i in taken_set:
            continue
        rank = int(r["_pool_rank"])
        passed = bool(r.get("scr_pass"))
        if passed or 100 < rank <= 200:
            tail.append({"ticker": str(r["ticker"]), "kind": "stock",
                         "rank": rank,
                         "base_score": _safe(r.get("base_score")),
                         "ret_1y": _safe(r.get("ret_1y")),
                         "sector": (str(r.get("sector"))
                                    if r.get("sector") is not None
                                    else None),
                         "z": _z_of(r),
                         "screen_pass": passed,
                         "screen_fails": list(r.get("scr_fails") or [])})
    log(f"screen admission: {len(pool)} stocks admitted to research "
        f"(budget {budget}); {len(tail)} unseated names recorded "
        f"in the tail")
    return pool, tail


def _apply_fence_screen(adj):
    """Consolidated design, Phase B reader (2026-11-23, Dan's ship
    directive): the mechanical pick fences were decided by the
    step-2 screen in Phase A, before research, and are carried on
    the candidate rows as scr_* stamps. Overwrite the mechanical
    fence inputs on screened stock rows with the step-2 values, so
    the eligibility gate, the strike computation and the frame
    record all read the screen — the walk does not re-check the
    mechanical legs against this run's stamps. Research-dependent
    inputs (dep_used, the stability grade, the EV) are untouched:
    they are outputs of the research stage. Rows without screen
    stamps (funds, watchlist rows, pre-ship bundles) are untouched,
    exactly as before."""
    if adj is None or adj.empty or "scr_screened" not in adj.columns:
        return adj
    pairs = [(field, "scr_" + field)
             for field in _FENCE_SCREEN_VALUE_FIELDS]
    if not any(src in adj.columns for _, src in pairs):
        return adj
    adj = adj.copy()
    n = 0
    for i, r in adj.iterrows():
        if str(r.get("kind") or "") != "stock":
            continue
        sv = r.get("scr_screened")
        ok = (sv is True or (isinstance(sv, str)
                             and sv.strip().lower() in ("true", "1"))
              or (isinstance(sv, (int, float))
                  and not (isinstance(sv, float) and sv != sv)
                  and float(sv) == 1.0))
        if not ok:
            continue
        for dst, src in pairs:
            if src in adj.columns and dst in adj.columns:
                adj.at[i, dst] = r.get(src)
        n += 1
    if n:
        log(f"fence screen (step 2, consolidated design): mechanical "
            f"gate/strike inputs for {n} stock rows read the "
            f"pre-research screen stamps")
    return adj


def _etf_strikes_of(r):
    """Strike list for an ETF candidate row under the strike gate
    (2026-11-06 late). Returns (strikes, missing): strikes is a list of
    plain-language strike descriptions, one per failed proven-strength
    line; missing is True when any metric needed to count strikes is
    unavailable (fail-safe: unverifiable names are barred, as they
    were under the tiered gate)."""
    r6 = _safe(r.get("ret_6m_skip1m"))
    if r6 is None:
        r6 = _safe(r.get("ret_6m"))
    du = _safe(_dep_used_of(r))
    mdd = _safe(r.get("maxdd"))
    ddf = _safe(r.get("dd_freq"))
    if r6 is None or du is None or mdd is None or ddf is None:
        return [], True
    strikes = []
    if r6 > ETF_STRIKE_MAX_RUN:
        strikes.append(f"6m run {r6:+.0%} > +{ETF_STRIKE_MAX_RUN:.0%}")
    if du > ETF_STRIKE_MAX_DEP:
        _ev = _dep_event_of(r)
        strikes.append(f"dep {du:.2f} > {ETF_STRIKE_MAX_DEP:.2f}"
                       + (f" ({_ev})" if _ev else ""))
    if mdd < ETF_STRIKE_MIN_MAXDD:
        strikes.append(f"max drawdown {mdd:.0%} deeper than "
                       f"{ETF_STRIKE_MIN_MAXDD:.0%}")
    if ddf > ETF_STRIKE_MAX_DDFREQ:
        strikes.append(f"drawdown frequency {ddf:.2f} > "
                       f"{ETF_STRIKE_MAX_DDFREQ:.2f}")
    return strikes, False


def _etf_strike_count(r):
    """Strike count for frame recording: an int, or None when the
    strikes cannot be verified from the row's data."""
    try:
        strikes, missing = _etf_strikes_of(r)
    except Exception:
        return None
    return None if missing else len(strikes)


def _etf_tier_of(r):
    """ETF pick-eligibility tier for a candidate row (strike gate,
    2026-11-06 late — Dan's directive; replaces the tiered hard caps
    shipped earlier the same day).

    Strikes are counted against the four proven-strength lines (6m
    run +35%, dep_used 0.30, maxdd -12%, dd_freq 0.05 — the profile
    every October winner shared: all 26 winner tickers had dd_freq 0
    and maxdd >= -10.6%). Zero strikes = tier 1 (clean). Exactly one
    strike = tier 2 (eligible, no slot cap since 2026-11-06 late).
    Two or more strikes = barred, and the fail reason names the
    strikes. Mirrors the stock two-strike gate: one flaw warns, two
    flaws bar. Judged by the Nov 30 audit head-to-head against the
    hard-tier design (agenda item 10).
    Returns (tier, fail_reason): tier is 1, 2, or None (barred)."""
    strikes, missing = _etf_strikes_of(r)
    if missing:
        return None, "insufficient data for strike verification"
    if not strikes:
        return 1, None
    if len(strikes) < ETF_STRIKE_BAR:
        return 2, None
    return None, f"{len(strikes)} strikes: " + "; ".join(strikes)


def _earnings_dates_one(t, cache=None):
    """(ticker, [past earnings dates as naive Timestamps]) — never raises.

    EARNINGS-DATES TABLE SHARING (2026-12-02, download audit C-3): the
    raw table is read through / written through the same per-ticker
    StepCache entry (earn_dates_<TICKER>) _enrich_one uses, so whichever
    step runs first pays for the endpoint call and the other reuses the
    identical same-day table.

    POSITIVE-ONLY PERSISTENCE (2026-12-02, same rule as the IU cache,
    mirroring _enrich_one): the fetch's failure return is None (a
    failed access raises — caught by the outer fail-soft handler,
    which returns before any write — or returns None), so None is
    NEVER persisted and the next call re-attempts the fetch; a
    successfully fetched table IS persisted even when empty (len 0),
    a legitimate no-dates answer the earlier `len(ed)` write condition
    conflated with failure."""
    try:
        ed = None
        if cache is not None:
            ed = cache.get(f"earn_dates_{t}")
        if ed is None:
            ed = yf.Ticker(t).earnings_dates
            if cache is not None and ed is not None:
                try:
                    cache.put(f"earn_dates_{t}", ed)
                except Exception:
                    pass
        if ed is None or not len(ed):
            return t, []
        idx = ed.index
        try:
            idx = idx.tz_localize(None)
        except Exception:
            try:
                idx = idx.tz_convert("America/New_York").tz_localize(None)
            except Exception:
                pass
        today = pd.Timestamp.now().normalize()
        past = sorted(d for d in idx if d <= today + pd.Timedelta(days=1))
        return t, past
    except Exception:
        return t, []


def typical_earnings_move(closes, earn_dates):
    """Median absolute close-to-close move on past earnings dates.

    yfinance stamps earnings announcements at ~16:00 ET (after the
    close), so the reaction session is the first session AFTER the
    announcement date and the move is measured against the
    announcement-date session's close. Returns None when fewer than 2
    usable announcements exist (caller then applies the 12% fallback
    and logs it).
    """
    if closes is None or not earn_dates:
        return None
    try:
        s = closes.dropna()
        if len(s) < 60:
            return None
        idx = s.index
        if getattr(idx, "tz", None) is not None:
            s = s.copy()
            s.index = idx.tz_localize(None)
        moves = []
        for d in earn_dates:
            dd = pd.Timestamp(d).normalize()
            pos = int(s.index.searchsorted(dd, side="right"))
            if pos <= 0 or pos >= len(s):
                continue
            prev, cur = float(s.iloc[pos - 1]), float(s.iloc[pos])
            if prev > 0:
                moves.append(abs(cur / prev - 1.0))
        if len(moves) < 2:
            return None
        import statistics
        return float(statistics.median(moves))
    except Exception:
        return None


def attach_earnings_gap_inputs(df, cache=None):
    """Ensure every row with earnings within 30 days carries earn_move_typ
    (the ticker's typical earnings-day move), so est_parts can apply the
    earnings-gap downside floor. Cached per ticker-set in the StepCache,
    like the other per-ticker enrichment. Fail-soft throughout: rows whose
    history is unavailable get the 12% fallback value, flagged in the
    earn_move_fallback column, and the fallback use is logged."""
    from cache import StepCache
    if df is None or df.empty or "earnings_in_days" not in df.columns:
        return df
    df = df.copy()
    if "earn_move_typ" not in df.columns:
        df["earn_move_typ"] = None
    if "earn_move_fallback" not in df.columns:
        df["earn_move_fallback"] = False
    ed = pd.to_numeric(df["earnings_in_days"], errors="coerce")
    need_mask = ed.between(0, EARN_GAP_WINDOW_DAYS) & \
        pd.to_numeric(df["earn_move_typ"], errors="coerce").isna()
    need = sorted(df.loc[need_mask, "ticker"].astype(str).unique())
    if not need:
        return df
    if cache is None:
        cache = StepCache("cache", log=log, date_str=pipeline_today())
    key = "earn_moves_" + StepCache.tickers_key(need)
    moves = cache.get(key)
    if moves is None:
        log(f"earnings-gap inputs: computing typical earnings-day moves "
            f"for {len(need)} tickers (earnings within "
            f"{EARN_GAP_WINDOW_DAYS}d)")
        closes = download_prices(need, period="2y", min_rows=50)
        dates = {}
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            for t, ds in ex.map(
                    lambda t: _earnings_dates_one(t, cache), need):
                dates[t] = ds
        moves = {t: typical_earnings_move(closes.get(t), dates.get(t))
                 for t in need}
        cache.put(key, moves)
    fallback = []
    for t in need:
        mv = moves.get(t)
        m = df["ticker"].astype(str) == t
        if mv is None:
            df.loc[m, "earn_move_typ"] = EARN_GAP_FALLBACK_MOVE
            df.loc[m, "earn_move_fallback"] = True
            fallback.append(t)
        else:
            df.loc[m, "earn_move_typ"] = float(mv)
            _ed = ed[m].iloc[0] if m.any() else None
            log(f"  earnings-gap input {t}: typical earnings-day move "
                f"{mv:.1%} (earnings in {_ed:.0f}d)")
    if fallback:
        log(f"earnings-gap downside: fallback typical move "
            f"{EARN_GAP_FALLBACK_MOVE:.0%} used for {len(fallback)} "
            f"tickers (earnings-day history unavailable): {fallback}")
    return df


def attach_implied_upside(df, cache=None):
    """Attach an implied_upside column ((analyst mean target - price) /
    price) for every candidate, pre-selection, so the two-strike risk
    gate can count the valuation strike. Cached per ticker-set in the
    StepCache. Fail-soft: unavailable (no target — typical for ETFs —
    or a failed fetch) stays NaN and the strike is simply not counted."""
    from cache import StepCache
    if df is None or df.empty or "ticker" not in df.columns:
        return df
    df = df.copy()
    tickers = sorted(df["ticker"].astype(str).unique())
    if cache is None:
        cache = StepCache("cache", log=log, date_str=pipeline_today())
    key = "implied_upside_" + StepCache.tickers_key(tickers)
    # IU INPUTS (logging package, 2026-11-13): the detail map carries
    # the analyst inputs behind the percentage (mean target, analyst
    # count, observation date) from the SAME single info call per
    # ticker, cached under its own key so the plain map above keeps
    # its exact shape and cache. Recording only: the new columns ride
    # the frame rows; the strike still reads implied_upside alone.
    dkey = "implied_upside_detail_" + StepCache.tickers_key(tickers)
    detail = cache.get(dkey)
    if detail is None:
        # PER-TICKER IU CACHE (2026-12-02, download audit C-4;
        # positive-only amendment, 2026-12-02 download-fix rehearsal):
        # before fetching, assemble the detail map from per-ticker
        # entries (iu_<TICKER>) and fetch only the misses, so the pool
        # pass reuses the funnel pass's results for shared tickers
        # instead of re-calling .info under a second set-hash. RULE:
        # a per-ticker entry may only ever store a POSITIVE result (a
        # real detail record). implied_upside_detail_map returns None
        # for "unavailable", and None conflates "no analyst target"
        # with "fetch failed" (pick_checks' own docstring says so),
        # so a None result is served to THIS call as detail[t] = None
        # exactly as the original code served it, but is NEVER
        # persisted — the next set or run re-attempts it, which is
        # the original code's recovery property. WHY: the first C-4
        # build cached an empty-dict sentinel for every None, freezing
        # transient (rate-limited) fetch failures as confirmed
        # no-target; the 2026-12-02 rehearsal's Phase B then assembled
        # detail from those poisoned sentinels, fetched nothing, and
        # served iu_target/iu_analysts/iu_date for only 28/175 rows,
        # vs 174/175 for the control, whose per-set keys forced a
        # fresh Phase B fetch. (A pre-amendment sentinel entry — an
        # empty dict — is likewise treated as a miss on read, never
        # as a hit.) The record carries its own iu_date (the original
        # fetch date — same day, by the partition), so keying changes
        # nothing about what the values claim. A wholesale fetch
        # failure writes no per-ticker entries, mirroring the old
        # fail-soft behaviour.
        detail = {}
        fetch = []
        for t in tickers:
            ent = cache.get(f"iu_{t}")
            if not ent:
                fetch.append(t)
            else:
                detail[t] = ent
        if fetch:
            try:
                from pick_checks import implied_upside_detail_map
                fetched = implied_upside_detail_map(fetch) or {}
            except Exception as e:
                log(f"implied upside inputs: fetch failed ({e}) — iu "
                    f"input fields will be blank this run")
                fetched = {}
            if fetched:
                for t in fetch:
                    if t in fetched:
                        detail[t] = fetched[t]
                        if isinstance(fetched[t], dict) and fetched[t]:
                            cache.put(f"iu_{t}", fetched[t])
                    elif t not in detail:
                        detail[t] = None
            elif not detail:
                # Wholesale failure with nothing cached either: keep
                # the pre-C-4 behaviour — an empty detail map, so the
                # plain implied_upside_map below gets its own attempt.
                detail = {}
            else:
                for t in fetch:
                    detail.setdefault(t, None)
        cache.put(dkey, detail)
    m = cache.get(key)
    if m is None:
        if detail:
            m = {t: (detail.get(t) or {}).get("implied_upside")
                 for t in tickers}
        else:
            try:
                from pick_checks import implied_upside_map
                m = implied_upside_map(tickers) or {}
            except Exception as e:
                log(f"implied upside: fetch failed ({e}) — valuation "
                    f"strike will not be counted this run")
                m = {}
        cache.put(key, m)
    df["implied_upside"] = df["ticker"].astype(str).map(
        lambda t: m.get(t))
    df["iu_target"] = df["ticker"].astype(str).map(
        lambda t: (detail.get(t) or {}).get("iu_target"))
    df["iu_analysts"] = df["ticker"].astype(str).map(
        lambda t: (detail.get(t) or {}).get("iu_analysts"))
    df["iu_date"] = df["ticker"].astype(str).map(
        lambda t: (detail.get(t) or {}).get("iu_date"))
    n_ok = int(df["implied_upside"].notna().sum())
    log(f"implied upside: available for {n_ok}/{len(df)} candidates "
        f"(unavailable names simply don't take the valuation strike)")
    return df


def compute_risk_strikes(df, llm_path=True):
    """Two-strike risk gate inputs (2026-10-30): per candidate, count
    strikes from spell-start values —
      (a) earnings within 14 days (earnings_in_days in [0, 14]);
      (b) trailing 6m run (ret_6m_skip1m, the EV upside's series;
          ret_6m fallback, mirroring est_parts) >= 50%;
      (c) implied_upside < 0 (analyst mean target below price);
      (d) event_dependence (dep) >= 0.40.
    A missing field never counts as a strike (fail-soft, logged). Adds
    risk_strikes (list of human-readable strike labels) and
    risk_strike_count columns; pick_group enforces >=2 as HM-only."""
    df = df.copy()
    if "dep_pick" in df.columns:
        # DEP-BLIND (2026-12-03; ER UNIFICATION 2026-12-04): the
        # strike counts the dep the pick decisions consume — the
        # blind constant for stocks on every enriched frame (never
        # reaches 0.40, so strike (d) never binds for stocks),
        # dep_used for funds.
        dep_col = "dep_pick"
    elif "dep_used" in df.columns:
        # Fix B (2026-10-30): the strike must count the dep decisions
        # actually consume (diversified-ETF ceiling applied), not raw.
        dep_col = "dep_used"
    elif "llm_event_dependence" in df.columns:
        dep_col = "llm_event_dependence"
    elif "news_penalty" in df.columns:
        dep_col = "news_penalty"
    else:
        dep_col = None
        log("WARNING: risk-flag gate — no dep column; strike (d) not "
            "counted for any candidate")
    if "implied_upside" not in df.columns:
        log("WARNING: risk-flag gate — implied_upside unavailable; "
            "strike (c) not counted for any candidate")
    if "earnings_in_days" not in df.columns:
        log("WARNING: risk-flag gate — earnings_in_days unavailable; "
            "strike (a) not counted for any candidate")
    all_strikes, counts = [], []
    for _, r in df.iterrows():
        strikes = []
        ed = _safe(r.get("earnings_in_days"))
        if ed is not None and 0 <= ed <= 14:
            strikes.append(f"earnings in {ed:.0f}d")
        r6 = _safe(r.get("ret_6m_skip1m"))
        if r6 is None:
            r6 = _safe(r.get("ret_6m"))
        if r6 is not None and r6 >= 0.50:
            strikes.append(f"6m run {r6:+.0%}")
        iu = _safe(r.get("implied_upside"))
        if iu is not None and iu < 0:
            strikes.append(f"implied upside {iu:+.0%}")
        dep = _safe(r.get(dep_col)) if dep_col else None
        if dep is not None and dep >= 0.40:
            _ev = _dep_event_of(r)
            strikes.append(f"dep {dep:.2f}"
                           + (f" ({_ev})" if _ev else ""))
        all_strikes.append(strikes)
        counts.append(len(strikes))
        if strikes:
            log(f"  risk strikes {r['ticker']}: {len(strikes)} — "
                f"{', '.join(strikes)}")
    df["risk_strikes"] = all_strikes
    df["risk_strike_count"] = counts
    n2 = sum(1 for c in counts if c >= RISK_GATE_MIN_STRIKES)
    log(f"risk-flag gate inputs: {len(df)} candidates, "
        f"{sum(1 for c in counts if c >= 1)} with >=1 strike, "
        f"{n2} with >={RISK_GATE_MIN_STRIKES} strikes (barred from picks)")
    return df


def watchlist_quality_summary(ratings, evs, tickers=None):
    """One-sentence verdict on the watchlist as a whole — computed, not
    written. Keys the quality word off the buy/sell mix (ratings are
    literal since 2026-11-06, no longer keyed to expected value), names
    the drag when sells pull the average expected value below zero, and
    calls out the leader and
    the biggest drag by name."""
    n = len(ratings)
    if not n:
        return ""
    b = sum(1 for x in ratings if x == "BUY")
    h = sum(1 for x in ratings if x == "HOLD")
    s = n - b - h
    try:
        evf = [float(e) for e in evs]
    except Exception:
        evf = []
    # ETF SCORE (2026-11-12): fund rows carry a 0-100 score, not a
    # percent expected value. The percent average and the leader/drag
    # callout run on the percent-scale rows (stocks) only; the fund
    # leader is named on its own scale, so a score can never swamp
    # a percent average or print as a percent.
    _pct_i = [i for i, e in enumerate(evf) if abs(e) <= 1.5]
    _scr_i = [i for i, e in enumerate(evf) if abs(e) > 1.5]
    avg = (sum(evf[i] for i in _pct_i) / len(_pct_i)) if _pct_i else 0.0
    score = b - s
    if score >= 5:
        q = "strong"
    elif score >= 2:
        q = "solid"
    elif score >= 0:
        q = "decent"
    elif score >= -3:
        q = "mixed"
    else:
        q = "weak"

    def _pl(k, w):
        return f"{k} {w}" if k == 1 else f"{k} {w}s"
    out = (f"A {q} list: {_pl(b, 'buy')}, {_pl(h, 'hold')}, {_pl(s, 'sell')}, "
           f"averaging {avg:+.1%} expected value")
    if s and avg < 0.0:
        out += ("; the sell drags the average expected value below zero"
                if s == 1 else
                "; the sells drag the average expected value below zero")
    if tickers and evf and n > 1:
        try:
            if len(_pct_i) > 1:
                order = sorted(_pct_i, key=lambda i: evf[i],
                               reverse=True)
                lead, drag = order[0], order[-1]
                out += (f"; {tickers[lead]} ({evf[lead]:+.1%}) leads, "
                        f"{tickers[drag]} ({evf[drag]:+.1%}) drags")
            if _scr_i:
                _top = max(_scr_i, key=lambda i: evf[i])
                out += (f"; {tickers[_top]} (ETF score {evf[_top]:.1f}) "
                        f"leads the funds")
        except Exception:
            pass
    return out + "."


def _prior_watchlist_er():
    """{ticker: est_next_1y} from the most recent prior published
    watchlist frames, newest first, per ticker.

    Backed the ratings v3 ER floor leg's persistence guard: the
    leg fired only when a stock's expected return was also below
    the floor in the prior published watchlist frame. The leg was
    retired 2026-12-04 (see compute_rating); this helper and the
    er_prior plumbing in add_ratings are retained in place, no
    longer read by the rating (the ER BUY BAR reads the current
    print only), pending a separate cleanup decision.
    Frames live in the
    frames/ directory beside this file, so a sandbox replica (which
    carries a copy of the production frames) behaves identically to
    production. At rating time the current run's own frame has not
    been written yet, so every frame found here is from an earlier
    run. Any failure returns what was gathered (possibly {}), which
    leaves the leg inert — a missing prior can never manufacture a
    SELL.
    """
    import glob as _glob
    import json as _json
    import os as _os
    out = {}
    try:
        fdir = _os.path.join(
            _os.path.dirname(_os.path.abspath(__file__)), "frames")
        paths = sorted(_glob.glob(
            _os.path.join(fdir, "frame_*_watchlist.json")), reverse=True)
    except Exception:
        return out
    for p in paths[:12]:
        try:
            with open(p) as f:
                frame = _json.load(f)
        except Exception:
            continue
        for r in frame.get("rows") or []:
            t = r.get("ticker")
            if not t or str(t) in out:
                continue
            try:
                v = float(r.get("est_next_1y"))
            except Exception:
                continue
            out[str(t)] = v
        if len(out) >= 25:
            break
    return out


def _prior_watchlist_ratings():
    """{ticker: rating} from the most recent prior watchlist frame
    (newest frame dated before today), for OP-6 rating-change
    stamps. Recording only; any failure returns {} and the stamps
    read as unknown, never as a fabricated change."""
    import glob as _glob
    import json as _json
    import os as _os
    try:
        fdir = _os.path.join(
            _os.path.dirname(_os.path.abspath(__file__)), "frames")
        paths = sorted(_glob.glob(
            _os.path.join(fdir, "frame_*_watchlist.json")), reverse=True)
    except Exception:
        return {}
    for p in paths[:12]:
        try:
            with open(p) as f:
                frame = _json.load(f)
        except Exception:
            continue
        if str(frame.get("date") or "") >= run_date():
            continue
        out = {}
        for r in frame.get("rows") or []:
            t, rt = r.get("ticker"), r.get("rating")
            if t and rt:
                out[str(t)] = str(rt)
        if out:
            return out
    return {}


VERIFIED_EVENT_PHRASES = {
    "liquidation_or_bankruptcy_filing":
        "a liquidation or bankruptcy filing",
    "going_concern_disclosure":
        "a going-concern disclosure from its auditor",
    "exposed_fraud": "exposed fraud",
    "regulator_seizure": "a regulator seizure",
}


def _stamp_rating_extras(final, raw_path):
    """Stamp the two ratings-only inputs the 2026-12-04 corrections
    read onto the watchlist frame: each name's verified
    thesis-breaking event (read from the raw research file's
    assessments — the store adapter's field whitelist does not
    carry it, so it is read from the source document here) and
    each stock's trailing P/E (for the valuation veto's
    within-run quintile). Both fail safe: any read or fetch
    failure leaves the input absent, and an absent event means
    no event, an absent P/E means no veto."""
    import json as _json
    _ve = {}
    try:
        with open(raw_path) as f:
            _raw = _json.load(f)
        _entries = {}
        if isinstance(_raw, dict) and isinstance(
                _raw.get("tickers"), dict):
            _entries = {str(t).upper():
                        ((_e or {}).get("assessment") or {})
                        for t, _e in _raw["tickers"].items()}
        elif isinstance(_raw, dict) and isinstance(
                _raw.get("stocks"), dict):
            _entries = {str(t).upper(): (_e or {})
                        for t, _e in _raw["stocks"].items()}
        for _t, _a in _entries.items():
            _v = _a.get("verified_event")
            if isinstance(_v, str) and _v in VERIFIED_EVENT_PHRASES:
                _ve[_t] = _v
    except Exception as e:
        log(f"verified events: unavailable ({e}); none stamped")
    final["verified_event"] = [_ve.get(str(t), "")
                               for t in final["ticker"]]
    _tpe = {}
    _stocks = [str(t) for t in
               final.loc[final["kind"] == "stock", "ticker"]]

    def _fetch_tpe(t):
        try:
            _info = yf.Ticker(t).info or {}
            _v = _info.get("trailingPE")
            return t, (float(_v) if isinstance(_v, (int, float))
                       else None)
        except Exception:
            return t, None

    if _stocks:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            for _t, _v in ex.map(_fetch_tpe, _stocks):
                if _v is not None:
                    _tpe[_t] = _v
    final["tpe"] = [_tpe.get(str(t)) for t in final["ticker"]]
    log(f"rating extras: trailing P/E for {len(_tpe)} of "
        f"{len(_stocks)} stocks; verified events on "
        f"{len(_ve)} assessments")



# ------------------------------------------------------------------
# PROSPECTIVE RATINGS LOGGING (2026-12-05, Dan's blanket directive;
# plan: nightshade/chatgpt_consult_parked_2026-12-05, revised plan
# sections 6-8 and 10). Three recording-only blocks ride the
# watchlist manifest alongside ratings_shadow: (1) the frozen v4
# candidate's shadow ratings, (2) leave-one-fact-out fragility
# labels for stock BUYs, (3) a conformal calibration record for
# BUYs. Nothing reads these blocks; no rating, pick, or page byte
# depends on them. add_ratings stashes the built blocks in
# _PROSPECTIVE_LOG and _write_frame_manifest splices them into the
# watchlist manifest only (the daily manifest is untouched, and a
# process that never rated -- a rerender -- splices nothing).
_PROSPECTIVE_LOG = {"ratings_v4_shadow": None,
                    "ratings_fragility": None,
                    "ratings_conformal": None}

# CONFORMAL HALF-WIDTH (frozen 2026-12-05; never re-derived per
# run): the 90th percentile of |realized fwd252 benchmark-relative
# return minus coded ER| over the 159 BUYs of wave-1 architecture A
# (the then-production formula) on the coded panel (840
# assessments, 16 quarterly dates 2022-2025; panel as enriched in
# wave 2). Empirical coverage on the panel at this half-width:
# 89.9%. Provenance and the derivation script's numbers are in the
# ship record (prospective_logging_ship_2026-12-05/SHIP.md and
# conformal_constant.json in the same folder).
_CONFORMAL_HALF_WIDTH = 0.5885066513461756
_CONFORMAL_VERSION = "conf-v1-2026-12-05"

# The four coded ER facts the fragility pass removes in turn (the
# accuracy program's ER fact set; insider_buying's ER channel in
# production is the mechanical f4_buy stamp, so removing it zeroes
# both the coded key and the stamp -- see _plog_fragility_one).
_PLOG_ER_FACTS = ("dividend_up", "buyback", "big_acquisition",
                  "insider_buying")


def _plog_num(x):
    """float(x) or None (NaN and unparseable both become None)."""
    try:
        v = float(x)
    except Exception:
        return None
    return None if v != v else v


def _v4_tercile_labels(values):
    """{key: 0/1/2} within-run tercile labels -- wave 3's tercile()
    (ratings_v4_wave3_2026-12-04/run_wave3.py) over a {key: value}
    mapping: quantile cuts, rank-based fallback when the edges
    degenerate. Keys with missing values are dropped first, exactly
    as the wave-3 panel code dropped NaN rows before cutting."""
    import numpy as _np
    s = pd.Series({k: v for k, v in values.items()
                   if v is not None}, dtype=float)
    v = s.dropna()
    if len(v) < 3:
        return {}
    q = v.quantile([0, 1 / 3, 2 / 3, 1]).values
    if len(_np.unique(q)) < 4:
        r = v.rank(method="first")
        lab = pd.qcut(r, 3, labels=[0, 1, 2]).astype(float)
        return {k: int(x) for k, x in lab.items()}
    q[0] -= 1e-12
    q[-1] += 1e-12
    lab = pd.cut(v, q, labels=[0, 1, 2]).astype(float)
    return {k: (None if x != x else int(x))
            for k, x in lab.items()}


def _v4_momentum_rel(tickers):
    """Trailing 12-1 momentum vs VGT per ticker, wave 2's
    definition: the return from session j-252 to j-21 on each
    series' own trading days (j = its last session), stock minus
    VGT. Read from the price cache pickles only -- never a fetch,
    never an approximation. Returns {ticker: {"mom", "asof",
    "missing"}}; a series with fewer than 253 sessions, an
    unreadable cache, or a last bar more than 14 days older than
    the freshest last bar in the set is unavailable, with the
    reason named in "missing"."""
    import os as _os
    base = _os.path.join(_os.path.dirname(
        _os.path.abspath(__file__)), "price_cache")

    def _load(t):
        p = _os.path.join(base, f"{t}.pkl")
        if not _os.path.exists(p):
            return None, f"no price cache file for {t}"
        try:
            s = pd.read_pickle(p)
        except Exception as e:
            return None, f"price cache unreadable for {t} ({e})"
        if hasattr(s, "columns"):
            if not s.shape[1]:
                return None, f"price cache for {t} has no columns"
            s = s.iloc[:, 0]
        try:
            s = s.dropna()
            s = s[~s.index.duplicated(keep="last")].sort_index()
        except Exception as e:
            return None, f"price cache for {t} unusable ({e})"
        return s, None

    series, errs = {}, {}
    for t in list(tickers) + ["VGT"]:
        s, err = _load(t)
        if err is not None:
            errs[t] = err
        else:
            series[t] = s
    lasts = {t: s.index[-1] for t, s in series.items() if len(s)}
    freshest = max(lasts.values()) if lasts else None

    def _mom(t):
        s = series.get(t)
        if s is None:
            return None, None, errs.get(t, "no price history")
        asof = str(s.index[-1].date()) if len(s) else None
        if len(s) < 253:
            return None, asof, (f"only {len(s)} sessions of price "
                                f"history; a 12-1 window needs 253")
        if freshest is not None and (freshest - s.index[-1]).days > 14:
            return None, asof, (f"price history stale (last bar "
                                f"{asof}, freshest in set "
                                f"{freshest.date()})")
        j = len(s) - 1
        try:
            return float(s.iloc[j - 21] / s.iloc[j - 252] - 1.0), asof, None
        except Exception as e:
            return None, asof, f"momentum computation failed ({e})"

    vgt_mom, _va, vgt_err = _mom("VGT")
    out = {}
    for t in tickers:
        if vgt_mom is None:
            out[t] = {"mom": None, "asof": None,
                      "missing": (f"VGT 12-1 momentum unavailable "
                                  f"({vgt_err})")}
            continue
        m, asof, err = _mom(t)
        out[t] = {"mom": (None if m is None else m - vgt_mom),
                  "asof": asof, "missing": err}
    return out


def _plog_v4_block(recs):
    """The frozen v4 candidate's shadow ratings for this run's rated
    names (ratings_v4_wave3_2026-12-04: BUY = top-tercile 12-1
    momentum vs VGT AND coded ER >= +5% AND grade not D AND
    drawdown depth not in the deepest tercile; SELL = continuation
    < 0.40 OR bottom-tercile momentum with deepest-tercile
    drawdown; SELL checked first; a missing value never satisfies a
    condition that reads it). An input the live flow cannot supply
    leaves the rating null with the input named -- never
    approximated (the wave-3 live board's SPCX treatment). The one
    exception is the continuation SELL leg itself: continuation
    < 0.40 determines SELL without reading momentum or drawdown,
    exactly as the frozen rule reads it."""
    stocks = [r for r in recs if r["kind"] == "stock"]
    try:
        moms = _v4_momentum_rel([r["ticker"] for r in stocks]) \
            if stocks else {}
    except Exception as e:
        moms = {r["ticker"]: {"mom": None, "asof": None,
                              "missing": f"momentum pass failed ({e})"}
                for r in stocks}
    mom_vals, dd_vals = {}, {}
    for r in stocks:
        mom_vals[r["ticker"]] = moms.get(r["ticker"], {}).get("mom")
        dd = _plog_num(r["row"].get("maxdd"))
        dd_vals[r["ticker"]] = (None if dd is None else -dd)
    mom_t = _v4_tercile_labels(mom_vals)
    dd_t = _v4_tercile_labels(dd_vals)
    rows = []
    for r in recs:
        t = r["ticker"]
        if r["kind"] != "stock":
            rows.append({
                "ticker": t, "kind": r["kind"],
                "production_rating": r["rating"],
                "v4_rating": None, "status": "not_applicable",
                "agree": None, "inputs": None,
                "missing_inputs": ["coded continuation and expected "
                                   "return (v4 is a stock rule; "
                                   "funds carry neither)"]})
            continue
        cont = _plog_num(r["cont"])
        er = _plog_num(r["er"])
        grade = (r["stability"] if isinstance(r["stability"], str)
                 else None)
        mi = moms.get(t, {})
        mom = mi.get("mom")
        mt = mom_t.get(t)
        dt = dd_t.get(t)
        blocking, missing = [], []
        if cont is None:
            blocking.append("continuation")
        if mom is None:
            blocking.append(f"mom12_1_rel "
                            f"({mi.get('missing') or 'unavailable'})")
        elif mt is None:
            blocking.append("mom12_1_rel tercile (fewer than 3 "
                            "rated stocks with momentum)")
        if dd_vals.get(t) is None:
            blocking.append("maxdd")
        elif dt is None:
            blocking.append("drawdown tercile (fewer than 3 rated "
                            "stocks with a drawdown)")
        missing.extend(blocking)
        if er is None:
            missing.append("est_next_1y")
        if grade is None:
            missing.append("stability grade")
        v4, status = None, "rated"
        if cont is not None and cont < 0.40:
            v4 = "SELL"
        elif blocking:
            status = "insufficient_inputs"
        elif mt == 0 and dt == 2:
            v4 = "SELL"
        elif (mt == 2 and er is not None and er >= 0.05
                and grade in ("A", "B", "C") and dt != 2):
            v4 = "BUY"
        else:
            v4 = "HOLD"
        rows.append({
            "ticker": t, "kind": "stock",
            "production_rating": r["rating"],
            "v4_rating": v4, "status": status,
            "agree": (None if v4 is None
                      else bool(v4 == r["rating"])),
            "inputs": {"continuation": cont, "er": er,
                       "grade": grade, "mom12_1_rel": mom,
                       "mom_tercile": mt,
                       "dd_depth": dd_vals.get(t), "dd_tercile": dt,
                       "mom_asof": mi.get("asof")},
            "missing_inputs": missing})
    return {
        "recording_only": True,
        "purpose": ("shadow ratings of the frozen v4 candidate of "
                    "record (ratings_v4_wave3_2026-12-04) beside "
                    "every live rating, per the revised parked plan "
                    "2026-12-05 section 6; decision horizon: four "
                    "non-overlapping annual vintages, one extension "
                    "to five if inconclusive; failing the safety "
                    "clause again retires v4"),
        "rules": ("BUY: mom12_1_rel top within-run tercile AND "
                  "coded ER >= +5% AND grade in {A,B,C} AND "
                  "dd_depth not in deepest within-run tercile. "
                  "SELL: continuation < 0.40 OR (bottom-tercile "
                  "momentum AND deepest-tercile drawdown). SELL "
                  "checked first; terciles over the run's rated "
                  "stocks; a missing value never satisfies a "
                  "condition that reads it"),
        "rows": rows}


def _plog_fragility_one(rec):
    """Leave-one-fact-out for one stock BUY: remove each active ER
    fact in turn and recompute the expected return (est_parts on
    the stored assessment, the production function itself) and the
    rating (compute_rating on the same inputs production consumed,
    with the recomputed ER / research score / no-signal). The
    original decision is preserved untouched; the labels are
    informational only (revised parked plan section 8): Robust =
    no single removal changes the rating or the ER; Sensitive = a
    removal moves the ER but not the rating; Single-anchor = a
    removal changes the rating."""
    row = rec["row"]
    facts = rec["facts"] if isinstance(rec["facts"], dict) else None
    f4 = row.get("f4_buy")
    f4 = int(f4) if f4 in (0, 1, 0.0, 1.0, True, False) else None
    active = []
    if facts is not None:
        for f in ("dividend_up", "buyback", "big_acquisition"):
            if facts.get(f) == 1:
                active.append(f)
        if facts.get("insider_buying") == 1 or f4 == 1:
            active.append("insider_buying")
    elif f4 == 1:
        active.append("insider_buying")
    # The filled cont/conf add_research_columns fed est_parts (its
    # cont series is fillna(0.5); the confidence column itself was
    # overwritten with the filled series before add_ratings ran).
    cont_f = _plog_num(rec["cont"])
    cont_f = 0.5 if cont_f is None else cont_f
    conf_f = _plog_num(rec["conf"])
    conf_f = 0.7 if conf_f is None else conf_f
    dep_pick = _plog_num(row.get("dep_pick"))
    removals = []
    for fact in active:
        try:
            row2 = dict(row)
            if facts is not None:
                f2 = dict(facts)
                f2[fact] = 0
                row2["llm_facts"] = f2
            if fact == "insider_buying":
                row2["f4_buy"] = 0
            parts = est_parts(row2, rec["dep"], cont_f, conf_f,
                              dep_pick=dep_pick)
            er2 = parts["est"]
            rating2 = compute_rating(
                rec["dep"], rec["cont"], rec["conf"],
                rec["stability"], rec["strikes"], False,
                rec["check_status"],
                research_score=parts["research_score"],
                no_signal=parts["no_signal"], is_etf=False,
                er_now=er2, pe_veto=rec["pe_veto"],
                verified_event=rec["verified_event"])[0]
            removals.append({
                "fact": fact, "er_without": er2,
                "rating_without": rating2,
                "rating_changed": bool(rating2 != rec["rating"]),
                "er_delta": (None if rec["er"] is None or er2 is None
                             else er2 - rec["er"])})
        except Exception as e:
            removals.append({"fact": fact, "error": str(e)})
    decisive = [x["fact"] for x in removals if x.get("rating_changed")]
    if decisive:
        label = "Single-anchor"
    elif any(x.get("er_delta") is not None
             and abs(x["er_delta"]) > 1e-12 for x in removals):
        label = "Sensitive"
    else:
        label = "Robust"
    out = {"ticker": rec["ticker"], "rating": rec["rating"],
           "er": rec["er"], "active_er_facts": active,
           "removals": removals, "decisive_facts": decisive,
           "label": label}
    if not active:
        out["note"] = "no active ER facts to remove"
    return out


def _plog_fragility_block(recs):
    rows = []
    for r in recs:
        if r["kind"] != "stock" or r["rating"] != "BUY":
            continue
        try:
            rows.append(_plog_fragility_one(r))
        except Exception as e:
            rows.append({"ticker": r["ticker"],
                         "rating": r["rating"], "error": str(e)})
    return {
        "recording_only": True,
        "purpose": ("leave-one-fact-out sensitivity for every stock "
                    "BUY (revised parked plan 2026-12-05 section "
                    "8): labels Robust / Sensitive / Single-anchor "
                    "are informational only -- no gate, no score, "
                    "no two-fact rule; outcomes judged "
                    "prospectively"),
        "er_facts": list(_PLOG_ER_FACTS),
        "rows": rows}


def _plog_conformal_block(recs):
    rows = []
    for r in recs:
        if r["rating"] != "BUY":
            continue
        if r["kind"] == "stock":
            er = _plog_num(r["er"])
            rows.append({
                "ticker": r["ticker"], "kind": "stock",
                "rating": "BUY", "prediction": er,
                "interval": (None if er is None else
                             [er - _CONFORMAL_HALF_WIDTH,
                              er + _CONFORMAL_HALF_WIDTH]),
                "half_width": _CONFORMAL_HALF_WIDTH,
                "outcome_rel_fwd252": None, "covered": None,
                "matured_on": None})
        else:
            rows.append({
                "ticker": r["ticker"], "kind": r["kind"],
                "rating": "BUY", "prediction": None,
                "interval": None, "half_width": None,
                "note": ("rating only -- no interval; the frozen "
                         "calibration target covers stock BUYs "
                         "only"),
                "outcome_rel_fwd252": None, "covered": None,
                "matured_on": None})
    return {
        "recording_only": True,
        "purpose": ("conformal calibration record for BUYs "
                    "(revised parked plan 2026-12-05 section 10): "
                    "90% marginal coverage target on stock BUYs' "
                    "forward-252-day benchmark-relative return vs "
                    "VGT; recording only -- no adaptive updating "
                    "yet, and the calibration is never fed into "
                    "BUY/HOLD/SELL decisions; outcome fields are "
                    "filled by future audits at maturity"),
        "target": ("stock BUYs' fwd252 benchmark-relative return "
                   "vs VGT"),
        "coverage_target": 0.90,
        "half_width": _CONFORMAL_HALF_WIDTH,
        "calibration_version": _CONFORMAL_VERSION,
        "half_width_provenance": (
            "90th percentile of |realized rel minus coded ER| "
            "over the 159 BUYs of wave-1 architecture A on the "
            "coded panel (840 assessments, 16 quarterly dates "
            "2022-2025; empirical coverage 89.9%); frozen "
            "2026-12-05, never re-derived per run"),
        "rows": rows}


def _prospective_log_build(recs):
    """Build the three prospective blocks from the per-row rating
    records add_ratings captured and stash them for the manifest
    splice. Recording only; the caller wraps this fail-soft so a
    logging failure can never touch a rating."""
    global _PROSPECTIVE_LOG
    _PROSPECTIVE_LOG = {
        "ratings_v4_shadow": _plog_v4_block(recs),
        "ratings_fragility": _plog_fragility_block(recs),
        "ratings_conformal": _plog_conformal_block(recs)}


def add_ratings(df):
    """Attach literal Buy/Hold/Sell columns ('what Mint would do').

    Ratings come from compute_rating() — the pick test, not the expected
    value (Dan's design, 2026-11-06). Gathers the inputs the verdict
    keys off: dep_used, continuation, confidence, stability, risk
    strikes, ETF gate eligibility, and the latest thesis-check status
    per ticker from the ledger (same source the spell-exit logic uses).
    Since ratings v3 (2026-11-24) it also gathers, for stocks, the
    current expected return and the prior published frame's (the ER
    floor leg and its persistence guard). Since the ratings
    corrections (2026-12-04) it also gathers the valuation veto's
    within-run P/E set (the tpe column the apply path stamps), any
    verified thesis-breaking event recorded on the assessment, and
    the funds' closure_notice / sponsor_trouble facts (the
    lifecycle leg). Logs each rating for the audit trail.
    """
    import json as _json
    latest_check = {}
    try:
        with open(THESIS_LEDGER) as f:
            for line in f:
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if e.get("event") == "check" and e.get("ticker"):
                    latest_check[e["ticker"]] = e.get("status")
    except FileNotFoundError:
        pass
    _plog_recs = []
    for _pk in _PROSPECTIVE_LOG:
        _PROSPECTIVE_LOG[_pk] = None
    prior_er = _prior_watchlist_er()
    sub = df.copy()
    # VALUATION VETO set (ratings corrections, 2026-12-04): the
    # top-quintile trailing P/E line over this run's rated stocks,
    # mirroring the P1 study's rule exactly — positive values
    # only, pandas quantile(0.80), the veto inert when fewer than
    # 10 stocks carry a measurable P/E. The tpe column is stamped
    # by the watchlist apply path; absent the column, no vetoes.
    _pe_set = {}
    if "tpe" in sub.columns:
        for _, r in sub.iterrows():
            if str(r.get("kind")) != "stock":
                continue
            try:
                _v = float(r.get("tpe"))
            except Exception:
                continue
            if _v == _v and _v > 0:
                _pe_set[str(r.get("ticker"))] = _v
    _pe_line = None
    if len(_pe_set) >= 10:
        _pe_line = float(pd.Series(sorted(_pe_set.values())
                                   ).quantile(0.80))
        log(f"  valuation veto: trailing P/E line {_pe_line:.1f} "
            f"(top quintile of {len(_pe_set)} rated stocks: "
            + ", ".join(f"{t} {v:.0f}" for t, v in
                        sorted(_pe_set.items(),
                               key=lambda kv: kv[1])) + ")")
    else:
        log(f"  valuation veto: inert ({len(_pe_set)} rated "
            f"stocks with a positive trailing P/E, need 10)")
    _rats = []
    for _, r in sub.iterrows():
        etf_barred = False
        if str(r.get("kind")) == "etf":
            try:
                etf_barred = _etf_tier_of(r)[0] is None
            except Exception:
                etf_barred = False
        _score, _nosig = None, None
        _is_etf = str(r.get("kind")) == "etf"
        _inf = None
        _closure_f = _sponsor_f = None
        if str(r.get("kind")) == "stock":
            _fc = _fact_components(_facts_of(r), _dep_used_of(r))
            _score, _nosig = _fc[1], _fc[2]
        elif _is_etf:
            _ef = _facts_of(r)
            if _ef is not None:
                _inf = bool(_ef.get("big_inflows"))
                _closure_f = bool(_ef.get("closure_notice"))
                _sponsor_f = bool(_ef.get("sponsor_trouble"))
        _veto = (_pe_line is not None
                 and _pe_set.get(str(r.get("ticker"))) is not None
                 and _pe_set[str(r.get("ticker"))] >= _pe_line)
        _plog_recs.append({
            "ticker": str(r.get("ticker")),
            "kind": str(r.get("kind")),
            "row": dict(r),
            "dep": _dep_used_of(r),
            "cont": r.get("llm_continuation"),
            "conf": r.get("llm_confidence"),
            "stability": r.get("stability"),
            "strikes": r.get("risk_strike_count"),
            "check_status": latest_check.get(str(r.get("ticker"))),
            "score": _score, "nosig": _nosig,
            "er": (None if _is_etf else r.get("est_next_1y")),
            "pe_veto": _veto,
            "verified_event": r.get("verified_event"),
            "facts": (None if _is_etf else _facts_of(r)),
            "rating": None})
        _rats.append(compute_rating(
            _dep_used_of(r), r.get("llm_continuation"),
            r.get("llm_confidence"), r.get("stability"),
            r.get("risk_strike_count"), etf_barred,
            latest_check.get(str(r.get("ticker"))),
            research_score=_score, no_signal=_nosig,
            is_etf=_is_etf, big_inflows=_inf,
            er_now=(None if _is_etf else r.get("est_next_1y")),
            er_prior=(None if _is_etf else
                      prior_er.get(str(r.get("ticker")))),
            pe_veto=_veto,
            verified_event=r.get("verified_event"),
            closure_notice=_closure_f,
            sponsor_trouble=_sponsor_f))
    for _rec, _rt in zip(_plog_recs, _rats):
        _rec["rating"] = _rt[0]
    try:
        _prospective_log_build(_plog_recs)
    except Exception as _plog_e:
        log(f"prospective ratings logging: FAILED ({_plog_e}) -- "
            f"recording only, ratings unaffected")
    sub["rating"] = [x[0] for x in _rats]
    sub["rating_reason"] = [x[1] for x in _rats]
    for _, r in sub.iterrows():
        log(f"  rating {r['ticker']:6s}: {r['rating']} — {r['rating_reason']}")
    return sub


def compute_rating(dep, cont, conf, stability, strike_count,
                   etf_barred=False, check_status=None,
                   research_score=None, no_signal=None,
                   is_etf=False, big_inflows=None,
                   er_now=None, er_prior=None,
                   pe_veto=False, verified_event=None,
                   closure_notice=None, sponsor_trouble=None):
    """Literal Buy/Hold/Sell — 'what Mint would do' (Dan's design,
    shipped 2026-11-06; replaces the EV-threshold design).

    The verdict is built from plain tests, not EV thresholds: EV
    units change when the formula is recalibrated, and thresholds
    denominated in them silently broke (2026-11-06: every watchlist
    name rated SELL under the legacy +3%/+8% cutoffs in V6/C3
    units). Instead the rating applies the same plain tests a Mint
    pick must pass:

    - SELL: any hard fail — the thesis is broken on the record
      (latest ledger check) or the researcher thinks the run is
      over (continuation < 0.40, under the near-line governance
      of the 2026-12-04 corrections — see RATINGS CORRECTIONS
      below). (A third v3 leg, the ER floor leg, was retired
      2026-12-04 — see ER FLOOR LEG RETIRED below.)
    - BUY: passes the pick test — stability A/B, at most one risk
      strike, ETFs gate-eligible, and no open watch/broken thesis
      flag — plus, for stocks whose facts have been coded, the fact
      screen below, (ER BUY BAR, 2026-12-04, below) the stock's
      expected return clearing the +5% floor on the current print,
      and (RATINGS CORRECTIONS, 2026-12-04, below) a trailing P/E
      outside the run's top quintile. The confidence >= 0.60
      condition the pick test once carried was removed by the same
      corrections.
    - HOLD: everything between — story intact, but something (a watch
      flag, stacked strikes, a C grade, an event lean, a below-floor
      expected return, a middling outlook) says don't add, and
      nothing says get out.

    RATINGS V2 (2026-11-10, Dan approved; evidence in
    research_redesign_2026-11-10/tests/chosen_configuration.md):
    continuation >= 0.60 is NO LONGER a BUY bar — it never validated
    (1y correlation +0.03 stocks / -0.15 funds; a facts-only design
    beat every judgment design in the ultimate study); it remains a
    SELL fail below 0.40 and a HOLD reason below 0.60. In its place,
    stocks carry two fact legs driven by the recorded research score:
    a negative score (a big acquisition not offset by a dividend
    raise — the battery's score block cut the BUY cohort's blowup
    rate from 62.5% to 55.9%) caps the rating at HOLD, and a coded
    checklist that fired nothing (no_signal — silent names blew up
    more often than signaled ones) also caps at HOLD. Both legs are
    inert when facts were never coded (score None).

    ETF PACKAGE (2026-11-10, Dan approved; evidence in
    etf_redesign_2026-11-10/results.md): two ETF-only legs change.
    (1) The confidence >= 0.60 BUY bar is DROPPED for ETFs — in the
    fund panel, high-confidence funds blew up MORE often than the rest
    (57.1% vs 43.5%); the bar survives for stocks, where it is a
    research-quality guard, a different claim. (2) A fund whose coded
    flow facts carry big_inflows is capped at HOLD: inside the
    BUY-eligible core its carriers blew up 61.5% vs 45.0% for
    non-carriers. That finding is the program's most fragile
    (permutation p=0.055 on the parent study), so it is sized as a
    cap, never a price term or a SELL leg, and the Nov 30 audit
    judges it on the live record. Inert when flows were never coded.

    DEP DEMOTION (2026-11-23, Dan approved): dep >= 0.70 is no longer
    a SELL fail. In both blinded judgment diagnostics (2026-11-21 and
    2026-11-23; the second run coded 480 packets with a 210-name
    not-recognized read) the 0.70 dependence line failed to separate
    future blowups among the names coders did not recognize, while
    continuation below 0.40 validated cleanly in the second run.
    Dependence at 0.70 or above now caps the rating at HOLD, with the
    dependence named as the blocker; the 0.50 line still bars BUY.
    The pick-side 0.70 dep veto is a separate mechanism and is
    unchanged.

    DEP LEGS RETIRED (2026-12-04, Dan's ship directive; evidence in
    ratings_v4_wave1_2026-12-04/RESULTS.md): both ratings dependence
    legs are gone — the 0.50 line no longer bars BUY and the 0.70
    line no longer caps at HOLD. On the coded panel dependence
    pointed the wrong way (the 0.50-0.69 band was the pool's best
    bucket, and the input's name-specific content measured at zero
    in the December input-quality program), and removing both legs
    changed exactly zero panel ratings. The dep >= 0.50 line in the
    HOLD section below survives as a reason-namer only: it can
    label a HOLD another leg already decided, never create one.
    Coded dep is still assessed, stored and stamped; the pick
    flow's dep-blind reads, the stability grade's dep input and
    add_ratings' fact components are unchanged.

    RATINGS V3 (2026-11-24, Dan approved; verification in
    ratings_v3_tests_2026-11-24/): two changes. (1) STABILITY
    DEMOTION: stability grade D is no longer a SELL fail — it caps
    the rating at HOLD, with the fragility named as the blocker,
    parallel to the dep demotion above. The blinded diagnostics
    never coded stability, the coded-gates test found the grade
    adding ~0.4 points once dependence was counted, and its
    mechanical cousin (the price stability screen) failed in
    reverse and was removed the same morning. Thesis broken and
    continuation < 0.40 remain the judgment SELL fails. (2) ER
    FLOOR LEG (stocks only): a stock whose expected return is
    below the +5% pick floor in this run AND was below it in the
    most recent prior published watchlist frame is a SELL — the
    system does not call a name a hold when its own return model
    prices it under the line it refuses to buy at. The
    back-to-back requirement is a persistence guard: the frame
    replay showed a bare cliff at +5% would roughly double rating
    flips, because a single ER re-read can cross the line on
    wobble (WDC crossed it three times in four days), while names
    far below the floor (VCTR) are steady under the leg. The leg
    only demotes — a high expected return never lifts a rating —
    and it is inert when either reading is missing. Funds are
    untouched (they carry a grade, not a return). The Nov 30 audit
    judges both changes on the live record.

    ER FLOOR LEG RETIRED / ER BUY BAR (2026-12-04, Dan's ship
    directives; evidence in ratings_v4_wave1_2026-12-04/RESULTS.md,
    ratings_v4_wave2_2026-12-04/RESULTS.md and
    ratings_er_buy_bar_test_2026-12-04/RESULTS.md): the v3 ER
    floor leg above is gone — a below-floor expected return on
    back-to-back runs no longer rates a stock SELL. Wave 1 rebuilt
    the ratings leg by leg on the coded panel: removing the leg
    halved the SELLs (33 to 16) and raised their precision (39% to
    50%), with nothing lost on return or blowups. Wave 2 settled
    the one open question: the two-print rule itself shows no
    blowup benefit, and the 17 names the leg actually sold on the
    live record returned +42.6% on average with a blowup rate
    below the pool's. In the leg's place, the one-print signal
    moves to the BUY side as a bar: a stock's expected return must
    clear the +5% floor on the current print to rate BUY, and a
    name failing only that bar rates HOLD with the print named as
    the blocker. Dan directed a standalone test of the bar against
    the post-retirement formula: on the panel it demoted 14 of 160
    BUYs, and the demoted names blew up at 50.0% against 13.8% for
    the BUYs that stayed (development dates; the untouched final
    period did not contradict it). The bar is supported as a
    blowup screen, not a return forecast — wave 1's calibration
    result stands (ER does not rank returns), so a high print
    never lifts a rating and the bar never demotes below HOLD. It
    is inert when the print is missing. _prior_watchlist_er and
    the er plumbing in add_ratings are retained in place;
    er_prior is no longer read by this function (the bar reads
    the current print only), pending a separate cleanup decision.
    Coded ER still drives the pick flow and the +5% pick floor
    exactly as before.

    RATINGS CORRECTIONS (2026-12-04, Dan's ship directive;
    evidence in ratings_correction_program_2026-12-04/): four
    changes. (1) VALUATION VETO (stocks): a stock whose trailing
    P/E sits in the top quintile of the run's rated stock set
    cannot rate BUY (P1: the veto cut the panel BUY pool's
    blowup rate from 13.8% to 11.7% on development dates and
    from 16.2% to 12.9% on the untouched final period, returns
    flat to better, robust to removing any single name; the set
    and line are computed in add_ratings and arrive here as
    pe_veto — positive P/Es only, inert when fewer than 10
    rated stocks carry one, and a name with no measurable P/E
    is never vetoed on an absent number). (2) CONFIDENCE GATE
    REMOVED: the >= 0.60 BUY condition is gone (P5 ablation: it
    bound on about 6% of candidates and predicted nothing; the
    removal is a simplification on the dependence-gates
    precedent, and confidence's shrink role inside the
    expected-return model is untouched). The conf < 0.60 line
    in the HOLD section survives as a reason-namer only,
    parallel to the dep >= 0.50 line: it can label a HOLD
    another leg already decided, never create one. (3)
    NEAR-LINE SELL GOVERNANCE (stocks): continuation below
    0.30 keeps automatic SELL authority (P4's blinded recoding
    found independent coders agreeing to within about 0.01 at
    that tail); continuation in [0.30, 0.40) rates SELL only
    when the assessment records a verified thesis-breaking
    event (verified_event, one of the VERIFIED_EVENT_PHRASES
    keys — a filed liquidation or bankruptcy, a going-concern
    disclosure, exposed fraud, a regulator seizure), and
    otherwise the name is capped at HOLD with the missing
    event named, because in that band the leg is coding noise
    (14 of 16 panel SELLs flip under plausible re-codings).
    Funds keep the plain continuation leg, which the fund work
    did not study. (4) FUND LIFECYCLE: the coded closure_notice
    fact graduates — an announced liquidation caps the fund at
    HOLD while the payout comes, and with sponsor_trouble also
    coded it rates SELL (P2's census of 475 closures: holding
    to liquidation beat selling at the announcement in about
    two-thirds of priced closures, median about +97 bps, so
    HOLD is the default and SELL is reserved for the
    bad-process case). Every other fund event fact stays
    recording-only.

    Returns (rating, reason), the reason in plain words naming the
    deciding factor.
    """
    import math

    def _f(x, default=None):
        try:
            v = float(x)
        except Exception:
            return default
        return default if math.isnan(v) else v

    dep = _f(dep, 0.3)
    cont = _f(cont)
    conf = _f(conf)
    strikes = _f(strike_count, 0)
    stab = stability if isinstance(stability, str) else None
    _closure = bool(is_etf and closure_notice)

    # SELL — hard fails first.
    if check_status == "broken":
        return ("SELL", "thesis broken on the record, the story that "
                "justified holding it no longer holds")
    if _closure and sponsor_trouble:
        # FUND LIFECYCLE (2026-12-04): an announced liquidation
        # with a troubled sponsor is the one fund event pattern
        # that rates SELL — the bad-process case of the P2 census.
        return ("SELL", "the fund has announced it will close and "
                "return cash to holders, and its sponsor is in "
                "trouble")
    if cont is not None and cont < 0.40:
        if is_etf or cont < 0.30:
            return ("SELL", "the run looks over, the researcher no "
                    "longer expects it to keep doing well")
        # NEAR-LINE GOVERNANCE (2026-12-04, stocks): a coded
        # continuation in [0.30, 0.40) is inside the coding-noise
        # band, so it sells only with a verified thesis-breaking
        # event on the record; without one the name is capped at
        # HOLD here (it can never reach the BUY test below).
        _ev = VERIFIED_EVENT_PHRASES.get(verified_event)
        if _ev is not None:
            return ("SELL", "the run looks over, and " + _ev +
                    " is on the record")
        return ("HOLD", "the researcher thinks the run may be "
                "over, but no verified thesis-breaking event is "
                "on the record, so it holds rather than sells")
    # BUY — the full pick test (v2: no continuation bar; the stock
    # fact legs stand in for it when facts are coded). ER BUY BAR
    # (2026-12-04): a stock must also clear the +5% floor on the
    # current print — among otherwise-qualifying BUYs, the
    # below-floor names carried the blowups (see the docstring).
    # Inert when the print is missing; funds carry a grade, not a
    # return, so the bar is stocks-only. RATINGS CORRECTIONS
    # (2026-12-04): the confidence >= 0.60 condition is removed
    # (P5 found it inert), a top-quintile trailing P/E vetoes a
    # stock BUY (pe_veto, set in add_ratings), and a fund with an
    # announced liquidation (_closure) cannot rate BUY.
    _er_print = _f(er_now)
    er_ok = True if is_etf else (_er_print is None
                                 or _er_print >= 0.05)
    pick_test = (stab in ("A", "B", None)
            and strikes <= 1
            and not etf_barred
            and check_status != "watch"
            and not (research_score is not None and research_score < 0)
            and not no_signal
            and not (is_etf and big_inflows)
            and not _closure)
    if pick_test and er_ok and not pe_veto:
        return ("BUY", "passes the pick test: durable thesis, trusted "
                "read, clean risk profile")

    # HOLD — name the main blocker.
    if pick_test and not er_ok:
        # ER BUY BAR (2026-12-04): every other part of the pick test
        # passes; only the below-floor print holds the name back.
        return ("HOLD", "story intact, but the expected return sits "
                "below the system's floor, too little upside to "
                "justify buying it")
    if pick_test and pe_veto:
        # VALUATION VETO (2026-12-04): every other part of the pick
        # test passes; only the top-quintile price holds it back.
        return ("HOLD", "story intact, but it trades at one of the "
                "richest prices on the list for the earnings behind "
                "it, too expensive to justify buying it")
    if _closure:
        # FUND LIFECYCLE (2026-12-04): an announced liquidation
        # caps the fund at HOLD while the payout comes (the
        # sponsor-trouble case already sold above).
        return ("HOLD", "the fund has announced it will close and "
                "return cash to holders, so it is held while the "
                "payout comes, not bought")
    if check_status == "watch":
        return ("HOLD", "story intact, but on watch, a warning flag "
                "is open")
    if stab == "D":
        # RATINGS V3 STABILITY DEMOTION (2026-11-24): D caps at HOLD,
        # the fragility named as the blocker — parallel to the dep
        # demotion below. Placed here so a demoted row's reason names
        # the demoted factor; non-D HOLD rows can never reach it, so
        # no existing HOLD reason changes.
        return ("HOLD", "story intact, but it has shown it can fall "
                "hard and fast, hold, don't add")
    if etf_barred:
        return ("HOLD", "story intact, but the fund is beyond its "
                "proven-strength limits right now")
    if strikes >= 2:
        return ("HOLD", "story intact, but risk flags are stacked "
                "against it")
    if stab == "C":
        return ("HOLD", "story intact, but the name is fragile, "
                "hold, don't add")
    if dep >= 0.50:
        return ("HOLD", "story intact, but it leans on outside events")
    if research_score is not None and research_score < 0:
        return ("HOLD", "story intact, but a big acquisition outweighs "
                "the hard positives on its record")
    if no_signal:
        return ("HOLD", "story intact, but the research checklist "
                "turned up no supporting facts")
    if is_etf and big_inflows:
        return ("HOLD", "story intact, but money has been pouring in, "
                "and heavily bought funds have tended to stumble")
    if cont is not None and cont < 0.60:
        return ("HOLD", "story intact, but the outlook is only middling")
    if conf is not None and conf < 0.60:
        return ("HOLD", "story intact, but confidence in the read is low")
    return ("HOLD", "story intact, hold")


# ---------------- ETF pipeline ----------------
# ETFs have no ROE/margins/P-E; score on momentum + risk + structure/cost.
# Same goal: likely to continue, minimize going negative after buying.

US_ETF_EXCHANGES = {"NMS", "NYQ", "ASE", "ARC", "BAT", "NGM", "PCX", "BTS"}
# NOTE 2026-10-03: "PCX" is how Yahoo's ETF screener labels NYSE Arca (it never
# emits "ARC" there). It was missing, silently excluding every Arca-listed ETF
# — including SPMO — from the candidate universe. Arca is a US exchange, so
# this is a bug fix, not a methodology change.
# 2026-10-03, same bug class again: "BTS" is Yahoo's code for CBOE BZX (BATS),
# also a US exchange. It was missing too, silently dropping ~90 hot-band ETFs
# including VLUE (+57% 52w%) and DIVB. Exchange skips are now counted+logged
# below so a missing code can never go silent again.
LEVERAGE_PAT = None  # compiled lazily (re module import at top)


def _leverage_pat():
    global LEVERAGE_PAT
    if LEVERAGE_PAT is None:
        import re as _re
        LEVERAGE_PAT = _re.compile(
            r"2X|3X|LEVERAG|ULTRA|DIREXION|MICROSECTORS|INVERSE|\bSHORT\b|HEDGE"
            r"|BEAR\s*\d|BULL\s*\d|DAILY\s*(BULL|BEAR)", _re.IGNORECASE)
    return LEVERAGE_PAT


def get_etf_universe(target=2000, min_price=5.0, min_52w=None):
    """Top 52-week gaining US-listed, unleveraged ETFs via yfinance ETF screener.

    Tiles 52w% bands top-down (API caps page size). Leveraged/inverse and
    non-US listings are excluded up front — structural decay and closure
    risk are the opposite of 'don't go negative'.

    When min_52w is given (benchmark-relative mode), bands are tiled until
    the band range sits entirely below min_52w — the cutoff is 'better than
    the benchmark', not an arbitrary headcount. `target` remains only as a
    hard work bound (raised 2026-10-04: 500 silently truncated the universe
    mid-band in hot years, dropping 57 eligible ETFs — the same bug class as
    the old fixed-200 cap). If the bound ever binds before the bar is
    reached, it logs a WARNING so the truncation is visible, not silent.
    """
    from yfinance import ETFQuery, screen
    bands = [(150, None), (100, 150), (70, 100), (50, 70), (35, 50),
             (25, 35), (15, 25), (8, 15), (0, 8)]
    pat = _leverage_pat()
    seen, out = set(), []
    _ex_skipped = {}
    for lo, hi in bands:
        if min_52w is not None and hi is not None and hi <= min_52w:
            break  # band entirely below the bar; lower bands are too
        ops = [ETFQuery("gt", ["fiftytwowkpercentchange", lo]),
               ETFQuery("gt", ["intradayprice", min_price])]
        if hi is not None:
            ops.append(ETFQuery("lt", ["fiftytwowkpercentchange", hi]))
        qq = ETFQuery("and", ops)
        off = 0
        while True:
            try:
                r = screen(qq, sortField="fiftytwowkpercentchange",
                           sortAsc=False, size=250, offset=off)
            except Exception as e:
                log(f"ETF screener band {lo}-{hi} offset {off} failed: {e}")
                break
            qs = r.get("quotes", []) or []
            if not qs:
                break
            for x in qs:
                sym = x.get("symbol")
                if not sym or sym in seen:
                    continue
                seen.add(sym)
                if x.get("exchange") not in US_ETF_EXCHANGES:
                    _ex_skipped[x.get("exchange")] = \
                        _ex_skipped.get(x.get("exchange"), 0) + 1
                    continue
                name = str(x.get("shortName") or x.get("longName") or "")
                if pat.search(name) or pat.search(sym):
                    continue
                out.append({
                    "ticker": sym, "name": name,
                    "pct_52w": x.get("fiftyTwoWeekChangePercent"),
                    "screener_aum": x.get("netAssets"),
                    "screener_vol10": x.get("averageDailyVolume10Day"),
                })
                if len(out) >= target:
                    break
            if len(out) >= target or len(qs) < 250:
                break
            off += 250
            time.sleep(0.3)
        log(f"ETF universe: {len(out)} so far (band {lo}-{hi})")
        if len(out) >= target:
            break
    log(f"ETF universe final: {len(out)} US unleveraged ETFs"
        + (f" (52w% > {min_52w:.0f}%)" if min_52w is not None else ""))
    if len(out) >= target and min_52w is not None:
        log(f"WARNING: ETF work bound ({target}) hit before reaching the "
            f"{min_52w:.0f}% bar — universe is TRUNCATED, not complete. "
            f"Raise target.")
    if _ex_skipped:
        log(f"ETF universe: skipped exchanges (not in allow-list): "
            f"{dict(sorted(_ex_skipped.items(), key=lambda kv: -kv[1]))}")
    return out


def etf_facts(info):
    """Expense ratio, AUM, category from yfinance info (defensive)."""
    info = info or {}
    exp = info.get("expenseRatio")
    if exp is None:
        exp = info.get("annualReportNetExpenseRatio")
    aum = info.get("totalAssets")
    if aum is None:
        aum = info.get("netAssets")
    return {"expense_ratio": exp, "aum": aum,
            "category": info.get("category") or "Unknown",
            "family": info.get("fundFamily") or ""}


# Religious-themed securities (faith-based screens, religious mandates or
# issuers). Dan's rule: no religious stocks, ETFs, or similar, ever.
# Word-boundary matching; "church" deliberately excluded (Church & Dwight).
_RELIGIOUS_THEME_PAT = re.compile(
    r"\b(shariah|sharia|islamic|halal|wahed|biblical|bible|christian|"
    r"catholic|gospel|torah|kosher|faith)\b", re.IGNORECASE)
_RELIGIOUS_TICKERS = {"hlal", "spus", "bibl"}  # known faith-based ETFs whose
# names don't carry keywords (e.g. Inspire 100)


def _religious_theme(name, ticker=""):
    """True if a stock/ETF name or ticker is religious-themed."""
    if _RELIGIOUS_THEME_PAT.search(str(name or "")):
        return True
    return str(ticker or "").lower() in _RELIGIOUS_TICKERS


def _foreign_focus(info, name):
    """True if an ETF's focus is non-US (foreign/emerging/global mandate).

    Checks the Morningstar-style category first (reliable), falling back to
    the fund name for strong foreign keywords when the category is missing.
    """
    cat = str(etf_facts(info)["category"] or "")
    foreign_words = ("foreign", "emerging", "international", "global", "world",
                     "europe", "european", "asia", "asian", "pacific", "japan",
                     "japanese", "china", "chinese", "india", "latin", "canada",
                     "canadian", "frontier", "mexico", "brazil", "korea",
                     "taiwan", "ex-us")
    cl = cat.lower()
    if cat and cat.lower() != "unknown" and any(w in cl for w in foreign_words):
        return True
    # category missing/unknown: only strong name keywords count
    nl = str(name or "").lower()
    strong = ("emerging", "international", "foreign", "europe", "asia",
              "japan", "china", "msci eafe")
    return any(w in nl for w in strong)


def etf_trash_filter(rows, closes, infos, us_only=True):
    """Hard filters for ETFs: history, liquidity, scale, no blowups.
    Returns (kept_rows, report) with dropped ticker names per reason (audit:
    every silent exclusion must be named, same as the stock filter)."""
    kept = []
    dropped = {"short_history": [], "illiquid": [], "tiny_aum": [],
               "blown_up": [], "leveraged_name": [], "foreign_focus": [],
               "religious_theme": []}
    pat = _leverage_pat()
    for r in rows:
        t = r["ticker"]
        px = closes.get(t)
        if px is None or len(px) < 120:
            dropped["short_history"].append(t)
            continue
        info = infos.get(t, {})
        name = str(info.get("longName") or r["name"] or "")
        if pat.search(name) or pat.search(t):
            dropped["leveraged_name"].append(t)
            continue
        if _religious_theme(name, t):
            dropped["religious_theme"].append(t)
            continue
        if us_only and _foreign_focus(info, name):
            dropped["foreign_focus"].append(t)
            continue
        try:
            adv = (info.get("averageDailyVolume10Day")
                   or info.get("averageVolume")
                   or r.get("screener_vol10") or 0)
            lastpx = info.get("regularMarketPrice") or px.iloc[-1]
            if float(adv) * float(lastpx) < 2_000_000:
                dropped["illiquid"].append(t)
                continue
        except Exception as e:
            # Fail-closed: unverifiable liquidity doesn't pass (was: pass).
            log(f"etf trash: {t} liquidity check failed ({e}) — dropped")
            dropped["illiquid"].append(t)
            continue
        aum = (etf_facts(info)["aum"] or r.get("screener_aum") or 0)
        try:
            aum_f = float(aum) if aum else 0.0
        except Exception:
            aum_f = 0.0
        # Fail-closed on unknown AUM: scale can't be verified (was: kept).
        if aum_f < 100_000_000:
            dropped["tiny_aum"].append(t)
            continue
        dd = max_drawdown(px)
        if dd < -0.70:
            dropped["blown_up"].append(t)
            continue
        kept.append(r)
    report = {"kept": len(kept),
              "dropped_total": sum(len(v) for v in dropped.values())}
    for reason, names in dropped.items():
        report[reason] = len(names)
        if names:
            log(f"etf trash[{reason}]: {names}")
    return kept, report


def _etf_prescreen(rows, closes):
    """Pre-fetch screen for the ETF leg (C-2, shipped 2026-12-03):
    applies the listing-figure counterparts of the etf_trash_filter
    tests BEFORE the .info fetch, so names that cannot pass never
    cost a fetch. Test order and thresholds mirror the filter:
    short_history, leveraged_name (listing name/ticker), illiquid
    (screener_vol10 x last close vs $2M), tiny_aum (screener_aum
    vs $100M), blown_up. FETCH-ON-MISSING: a figure test is skipped
    when its listing figure is absent or zero, so the name survives
    to the fetch and the post-fetch filter decides on the fetched
    record. religious_theme and foreign_focus are NOT screened
    here (they need the fetched record); etf_trash_filter runs
    unchanged on the survivors."""
    pat = _leverage_pat()
    kept = []
    dropped = {"short_history": [], "illiquid": [], "tiny_aum": [],
               "blown_up": [], "leveraged_name": []}
    for r in rows:
        t = r["ticker"]
        px = closes.get(t)
        if px is None or len(px) < 120:
            dropped["short_history"].append(t)
            continue
        name = str(r["name"] or "")
        if pat.search(name) or pat.search(t):
            dropped["leveraged_name"].append(t)
            continue
        vol10 = r.get("screener_vol10")
        if vol10:
            try:
                if float(vol10) * float(px.iloc[-1]) < 2_000_000:
                    dropped["illiquid"].append(t)
                    continue
            except Exception:
                pass
        aum = r.get("screener_aum")
        if aum:
            try:
                if float(aum) < 100_000_000:
                    dropped["tiny_aum"].append(t)
                    continue
            except Exception:
                pass
        dd = max_drawdown(px)
        if dd < -0.70:
            dropped["blown_up"].append(t)
            continue
        kept.append(r)
    for reason, names in dropped.items():
        if names:
            log(f"etf trash[{reason}]: {names}")
    log(f"etf prescreen: "
        f"{sum(len(v) for v in dropped.values())} dropped pre-fetch, "
        f"{len(kept)} survive to fetch")
    return kept


def build_etf_scores(closes, infos):
    """Score ETFs: momentum 40%, low-risk/liquidity 40%, cost/scale 20%."""
    rows = []
    _cat_fallback_used = []
    for t, px in closes.items():
        info = infos.get(t, {})
        if px is None or len(px) < 120:
            continue
        facts = etf_facts(info)
        if facts["category"] in ("", "Unknown"):
            _fb = _ETF_CATEGORY_FALLBACK.get(t)
            if _fb:
                facts["category"] = _fb
                _cat_fallback_used.append(t)
        row = {"ticker": t,
               "name": str(info.get("longName") or info.get("shortName") or t),
               "sector": facts["category"], "kind": "etf",
               "expense_ratio": facts["expense_ratio"], "aum": facts["aum"]}
        row["ret_1y"] = calc_return(px)
        row["ret_6m"] = calc_return(px, 126)
        # momentum skip: 6m run EXCLUDING the most recent month (21 trading
        # days) — standard academic treatment for short-term reversal.
        # The upside component of EV uses this, not ret_6m.
        row["ret_6m_skip1m"] = (calc_return(px.iloc[:-21], 126)
                               if px is not None and len(px.dropna()) > 21
                               else np.nan)
        row["ret_3m"] = calc_return(px, 63)
        row["ret_1m"] = calc_return(px, 21)
        row["ret_2w"] = calc_return(px, 10)
        sma50 = px.rolling(50).mean().iloc[-1] if len(px) >= 50 else np.nan
        sma200 = px.rolling(200).mean().iloc[-1] if len(px) >= 200 else np.nan
        sma20 = px.rolling(20).mean().iloc[-1] if len(px) >= 20 else np.nan
        last = px.iloc[-1]
        row["above50"] = 1.0 if not pd.isna(sma50) and last > sma50 else 0.0
        row["above200"] = 1.0 if not pd.isna(sma200) and last > sma200 else 0.0
        row["dist_20dma"] = float(last / sma20 - 1) if sma20 and not pd.isna(sma20) and sma20 > 0 else 0.0
        rets = px.pct_change().dropna()
        row["vol60"] = float(rets.tail(60).std() * np.sqrt(252)) if len(rets) >= 60 else np.nan
        row["maxdd"] = max_drawdown(px)
        row["dd_freq"] = drawdown_frequency(px)
        try:
            adv = info.get("averageDailyVolume10Day") or info.get("averageVolume") or 0
            lastpx = info.get("regularMarketPrice") or last
            row["dollar_vol10"] = float(adv) * float(lastpx)
        except Exception:
            row["dollar_vol10"] = 0.0
        rows.append(row)
    if _cat_fallback_used:
        log(f"etf category fallback: {len(_cat_fallback_used)} fund(s) "
            f"with no category in their info record assigned from the "
            f"static fallback map: "
            + ", ".join(sorted(_cat_fallback_used)))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # EXPENSE FEED (SEC prospectus filings; expense_feed.py): yfinance
    # returns no expenseRatio for essentially any researched fund,
    # which left z_expense a filled constant.  The filings feed (the
    # ETF rank audit's Phase 2 construction, productionized) supplies
    # the prospectus ratio where it can determine one; funds it cannot
    # determine keep the yfinance value if any, else the median /
    # constant fill at the z_expense line below — exactly today's
    # behaviour.  Fail-safe by construction: the feed never raises,
    # and any import or batch failure skips the override entirely.
    try:
        from expense_feed import expense_ratios as _expense_feed_ratios
    except Exception:
        _expense_feed_ratios = None
    if _expense_feed_ratios is not None:
        try:
            _feed_exp = _expense_feed_ratios(
                [str(t) for t in df["ticker"]],
                names={str(r["ticker"]): r["name"]
                       for _, r in df.iterrows()})
        except Exception:
            _feed_exp = {}
        _n_feed_exp = 0
        for _i, _r in df.iterrows():
            _v = (_feed_exp or {}).get(str(_r["ticker"]))
            if _v is not None:
                df.at[_i, "expense_ratio"] = float(_v)
                _n_feed_exp += 1
        if _n_feed_exp:
            log(f"expense feed: {_n_feed_exp}/{len(df)} expense ratios "
                f"from SEC prospectus filings")
    df["z_6m"] = zscore(df["ret_6m"].fillna(0))
    df["z_3m"] = zscore(df["ret_3m"].fillna(0))
    df["z_1m"] = zscore(df["ret_1m"].fillna(0))
    df["z_trend"] = zscore(df["above50"].fillna(0) + df["above200"].fillna(0))
    spike = (df["ret_2w"].fillna(0) - 0.15).clip(lower=0) + \
            (df["dist_20dma"].fillna(0) - 0.10).clip(lower=0)
    df["z_blowoff"] = zscore(-spike)
    # The raw spike rides along unstandardized: the absolute ETF grade
    # grades the blowoff leg from this value, never from z_blowoff
    # (which is relative to the day's field by construction).
    df["spike"] = spike
    df["z_vol"] = zscore(-df["vol60"].fillna(1.0))
    df["z_dd"] = zscore(-df["maxdd"].fillna(-0.5).abs())
    df["z_dvol"] = zscore(np.log1p(df["dollar_vol10"].fillna(0)))
    # lower expense ratio is better; missing -> neutral-ish (median)
    exp = pd.to_numeric(df["expense_ratio"], errors="coerce")
    df["z_expense"] = zscore(-exp.fillna(exp.median() if not exp.isna().all() else 0.005))
    aum = pd.to_numeric(df["aum"], errors="coerce")
    df["z_aum"] = zscore(np.log1p(aum.fillna(aum.median() if not aum.isna().all() else 1e8)))
    df["base_score"] = (
        0.12 * df["z_6m"] + 0.08 * df["z_3m"] + 0.10 * df["z_1m"]
        + 0.05 * df["z_trend"] + 0.05 * df["z_blowoff"]
        + 0.00 * df["z_vol"] + 0.00 * df["z_dd"] + 0.10 * df["z_dvol"]
        + 0.10 * df["z_expense"] + 0.10 * df["z_aum"]
    )
    # character: the ETF parts the EV doesn't already see — structure/cost/
    # liquidity + entry timing. Excludes momentum and risk z-scores (est uses
    # ret_6m/maxdd directly; no double-counting). EV multiplier.
    df["character"] = (
        0.05 * df["z_blowoff"] + 0.05 * df["z_trend"]
        + 0.10 * df["z_expense"] + 0.10 * df["z_aum"] + 0.10 * df["z_dvol"]
    ).fillna(0)
    return df.sort_values("base_score", ascending=False)



def ensure_fuse_record_today():
    """Record today's Fuse picks before a final Mint page renders.

    Dan, 2026-12-25: the published Mint page must carry the same
    day's Fuse picks, with no separate Fuse job or notification.
    The daily final Phase B calls this after the 1:00pm PT close;
    provisional pre-run renders set MINT_NO_LEDGER=1 and never call
    it. Idempotent: an existing same-day record is reused.
    """
    now = datetime.now()
    if (now.hour, now.minute) < (13, 0):
        log("fuse: before 1:00pm PT close; same-day record not "
            "generated yet")
        return False
    try:
        import fuse_shadow as _fuse
        existing = _fuse.existing_record(now.strftime("%Y-%m-%d"))
        if existing is not None:
            log("fuse: today's record already exists; page will "
                "carry today's Fuse picks")
            return True
        _fuse.main(if_missing=True)
        existing = _fuse.existing_record(now.strftime("%Y-%m-%d"))
        if existing is None:
            raise RuntimeError("Fuse run produced no same-day record")
        picks = [p.get("ticker") for p in existing.get("picks", [])]
        log(f"fuse: recorded today's picks {picks}; page will "
            "carry today's Fuse picks")
        return True
    except Exception as e:
        log_error(f"fuse: same-day record failed ({e}); page will "
                  "omit Fuse rather than show a stale section")
        return False


def make_chart_html(stocks_df, etfs_df, path, meta, titles=None,
                  honorable=None, market_chat=None, watchlist_chat=None):
    """HTML chart: stocks + ETFs with 1y return, expected value, confidence.

    Columns: 1-year performance %, sector, and expected value %
    (continuation-vs-downside expected value heuristic). `titles` optionally
    overrides the two section headings. `honorable` is a list of dicts (ticker, kind, name, sector,
    ret_1y, est_next_1y, confidence, reason) rendered as the Honorable
    mentions table. Rows carrying a non-US `country`
    get a small flag. Pick tables are sortable client-side by expected value
    or 1-year return (descending).
    """
    import html as _html

    def pct(x):
        try:
            return f"{float(x):+.1%}"
        except Exception:
            return "n/a"

    def conf_pct(x):
        try:
            return f"{float(x):.0%}"
        except Exception:
            return "n/a"

    def disp_sector(sec, ticker, kind):
        # DISPLAY FIX (2026-11-12): the metadata feed leaves a few
        # well-known funds (VO, VTI) with category 'Unknown'; selection
        # already repairs those via _ETF_CATEGORY_OVERRIDES for theme
        # grouping (see _etf_category_of). Print the same repaired
        # category the system actually used. Display only: recorded
        # frame data and every decision keep the raw feed value.
        s = str(sec or "")
        if s in ("", "Unknown") and str(kind or "") == "etf":
            return _ETF_CATEGORY_OVERRIDES.get(str(ticker or ""), s)
        return s

    sections = [(titles[0] if titles else "Top 10 stocks (most confident)", stocks_df),
                (titles[1] if titles else "Top 10 ETFs (most confident)", etfs_df)]
    # Bar scales: the 1y-return bar keeps a FIXED reference (full bar =
    # +150%, a monster year) so return bars stay comparable across days.
    # The EV bar scale is DYNAMIC (Dan's directives, 2026-11-06 late —
    # this reverses the fixed +20% EV scale): in V6/C3 units the
    # strongest expected values run only a few percent, so a fixed
    # +20% scale left every EV bar a sliver, while a pure page-relative
    # scale crowns the top pick with a full bar even at +4.4%, which
    # Dan rejected. The full-bar mark is therefore the page's
    # strongest expected value stretched by EV_BAR_STRETCH (1.5x),
    # generated from the day's own EVs rather than a hardcoded level:
    # the strongest bar fills two-thirds of its track, never all of
    # it, and the scale adapts across EV eras (if top EVs run at +14%
    # again, the mark becomes +21% and nothing saturates). A brief
    # hardcoded +10% anchor shipped first the same evening and was
    # replaced within the hour at Dan's direction. The printed
    # percentage beside each bar carries the absolute value. The
    # scale is two-sided where a page carries negative EVs (the
    # watchlist), each side stretched from its own strongest value,
    # so one outlier on one side cannot squash the other side's bars.
    # The scale is SHARED across kinds (one page, one mark for stocks
    # and ETFs alike): per-kind scaling shipped 2026-11-11 with the
    # "Expected return" / "ETF score" renames and was reverted the
    # same day at Dan's direction — a top ETF bar filling two-thirds
    # of its track beside an equal-length top stock bar invited the
    # misreading that a +5 fund score matches a +15 stock return.
    # The renames stay; only the scaling reverted.
    REF_1Y = 1.50
    EV_BAR_STRETCH = 1.5
    _ev_signed = []
    # ETF SCORE (2026-11-12): fund bars scale on their own 0-100
    # score (full bar = 100), so fund values no longer enter the
    # shared stock scale below.
    for _df in (stocks_df,):
        if _df is not None and "est_next_1y" in getattr(_df, "columns", []):
            for _v in _df["est_next_1y"]:
                try:
                    _ev_signed.append(float(_v))
                except Exception:
                    pass
    if honorable:
        for _h in honorable:
            if str(_h.get("kind", "")).strip().lower() == "etf":
                continue  # ETF SCORE: fund scores stay off the stock scale
            try:
                _ev_signed.append(float(_h.get("est_next_1y")))
            except Exception:
                pass
    _pos = [v for v in _ev_signed if v > 0]
    _neg = [-v for v in _ev_signed if v < 0]
    REF_EV_POS = EV_BAR_STRETCH * max(_pos) if _pos else 0.10
    REF_EV_NEG = EV_BAR_STRETCH * max(_neg) if _neg else 0.10

    def bar(val, gold=False):
        try:
            v = float(val)
        except Exception:
            return ""
        if gold:
            ref = REF_EV_NEG if v < 0 else REF_EV_POS
        else:
            ref = REF_1Y
        w = max(2, min(100, abs(v) / ref * 100))
        cls = "neg" if v < 0 else ("est" if gold else "pos")
        return (f'<div class="track"><div class="bar {cls}" style="width:{w:.1f}%">'
                f"</div></div>")

    def ev_bar(val, is_etf):
        # ETF SCORE (2026-11-12): fund score bars. SCALE CHANGED
        # 2026-11-16 late (Dan's directive): full bar = 200, so a
        # perfect 100 fills exactly half the track and no fund can
        # look like a complete bar; the printed number is unchanged.
        if is_etf:
            try:
                v = float(val)
            except Exception:
                return ""
            w = max(2, min(100, v / 2.0))
            return (f'<div class="track"><div class="bar est" '
                    f'style="width:{w:.1f}%"></div></div>')
        return bar(val, gold=True)

    def idx_bar(idx):
        # EXPECTED RANKED RETURN BAR (2026-12-06, Dan's
        # directive): the index fills its track at index / 400,
        # so the average fund (100) sits exactly a quarter full,
        # better funds fill more, worse funds less. Same gold
        # bar component as the other headline figures.
        try:
            v = float(idx)
        except Exception:
            return ""
        w = max(2, min(100, v / 4.0))
        return (f'<div class="track"><div class="bar est" '
                f'style="width:{w:.1f}%"></div></div>')

    def ev_fmt(val, is_etf):
        # ETF SCORE (2026-11-12): the fund figure prints as a plain
        # 0-100 number (no % sign, no leading +); stocks keep percent.
        # ONE DECIMAL (2026-12-02, Dan's directive): fund scores print
        # with one decimal place (88.15 -> "88.2", 82 -> "82.0"); the
        # whole-number rendering hid real differences between funds
        # once the volatility leg spread the scores out.
        if is_etf:
            try:
                return f"{float(val):.1f}"
            except Exception:
                return ""
        return pct(val)

    def lbl(val, base):
        """Label div class: green 1y / gold est / red when negative."""
        try:
            neg = float(val) < 0
        except Exception:
            neg = False
        return f"lbl {base} neg" if neg else f"lbl {base}"

    # --- Blurb maps: ticker -> story, rendered INSIDE the pick row and
    # revealed by clicking it (expand, not flip — a flip would hide the
    # stats the row exists to show). Main page: market_chat sector tickers
    # (what/why). Watchlist: blurb + rating chip. The market-chat section
    # below keeps only the sector paragraphs; the watchlist's "About these
    # names" section is gone (its summary stays).
    _bmap = {}
    if market_chat and market_chat.get("sectors"):
        for _sec in market_chat["sectors"]:
            for _t in _sec.get("tickers", []):
                _bmap[str(_t.get("ticker", "")).upper()] = (
                    "mc", str(_t.get("what", "")), str(_t.get("why", "")))
    if market_chat and market_chat.get("tickers"):
        for _t in market_chat["tickers"]:
            _bmap[str(_t.get("ticker", "")).upper()] = (
                "mc", str(_t.get("what", "")), str(_t.get("why", "")))
    if watchlist_chat and watchlist_chat.get("tickers"):
        for _t in watchlist_chat["tickers"]:
            _bmap[str(_t.get("ticker", "")).upper()] = (
                "wl", str(_t.get("blurb", "")),
                str(_t.get("rating", "HOLD")).upper(),
                str(_t.get("rating_reason", "")))
    if market_chat and market_chat.get("honorable"):
        for _t in market_chat["honorable"]:
            _bmap[str(_t.get("ticker", "")).upper()] = (
                "hm", str(_t.get("what", "")), str(_t.get("why", "")))
    def _header(ev_label, show_conf=True, conf_label="Confidence"):
        # FUND CONFIDENCE COLUMN (2026-12-03, Dan's directive):
        # fund confidence is pinned at 0.65, so the fund section
        # drops the column; stock sections keep it. CARD LAYOUT
        # (2026-12-06): on a prediction bake the fund section
        # shows the column again, labeled "ETF score", because
        # the swapped fund rows carry the score in the
        # Confidence slot (see the swap branch below).
        _conf = f"<div>{conf_label}</div>" if show_conf else ""
        _cls = "" if show_conf else " nocf"
        return f"""
<div class="row head{_cls}">
  <div># / Ticker / Name</div><div>Sector / Category</div>
  <div>1-year return</div><div>{ev_label}</div>
  {_conf}<div>Stability</div>
</div>
"""
    rows_html = ""
    try:
        import portfolio_alloc as _pfcss
        rows_html += f"<style>{_pfcss._CSS}</style>"
    except Exception:
        pass
    _is_wl = str(meta.get("mode", "")).lower() == "watchlist"
    for si, (title, df) in enumerate(sections):
        ev_label = "ETF score" if si == 1 else "Expected return"
        rows_html += f'<h2>{_html.escape(title)}</h2>\n'
        # Watchlist only (2026-11-13, Dan's directive): a Rating sort
        # button in both sections, and Rating is the page's DEFAULT
        # sort: the button ships active and the page script clicks it
        # on load (see _wl_sort_js). Ratings live only on the
        # watchlist; the main page's picks are recommendations by
        # construction and keep expected return as the default.
        _rate_btn = ('<button class="sbtn on" data-k="rate">Rating</button>'
                     if _is_wl else '')
        _ev_on = '' if _is_wl else ' on'
        # TOP-SEAT DISPLAY (2026-12-06, Dan's directive): when the
        # fund list was baked in predicted-relative-return order
        # (a ranker-active daily run — the prediction rides the
        # rows, including through a render-only re-bake), the
        # figure button must not ship marked as the current sort:
        # the list is ordered by expected return, not by score.
        # The buttons still sort on click, exactly as today, and
        # score-ordered bakes (fallback days) are unchanged.
        _fund_pred = (si == 1 and not _is_wl
                      and "ranker_pred_ret" in df.columns
                      and df["ranker_pred_ret"].notna().any())
        if _fund_pred:
            _ev_on = ''
        # EXPECTED-RETURN DISPLAY (2026-12-06, Dan's directive):
        # on a prediction bake the fund picks gain an "Expected
        # return" sort button, pre-marked as the current sort (it
        # is the printed order), beside the ETF score button; the
        # rows carry the prediction as data-exp for the sort
        # script. Other bakes render exactly as today.
        _exp_btn = ('<button class="sbtn on" data-k="exp">'
                    'Expected ranked return</button>' if _fund_pred else '')
        if _fund_pred:
            # FRAMING LINE (2026-12-06, Dan approved the design):
            # one line under the fund picks title saying how this
            # list is ordered and what the score is, so the
            # headline index is never mistaken for the score.
            # Prediction bakes only. Copy follows
            # COPY_PHILOSOPHY.md.
            rows_html += (
                '<p class="framing">These funds are ranked by '
                'expected return over the next year, shown on '
                'each row as the Expected Ranked Return. The ETF '
                'Score is a quality grade: a fund needs 50 or '
                'more to be eligible, but the score does not set '
                'the order.</p>\n')
        # PICKS TABLE (2026-12-18, Dan approved mockup): Fuse-style
        # card table replaces pick cards. Display only.
        _ev_head = ("Expected ranked return" if _fund_pred else ev_label)
        _conf_head = ("ETF score" if _fund_pred else
                      "Confidence" if si == 0 else None)
        # NAME COLUMN (2026-12-19, Dan directive): company/fund
        # name gets its own column right of Ticker, replacing the
        # under-ticker name. Display only.
        _cols = ["Rank", "Ticker", "Name"]
        if _is_wl:
            _cols.append("Rating")
        _cols += ["Sector", "Past year", _ev_head]
        if _conf_head:
            _cols.append(_conf_head)
        _cols.append("Stability")
        _kind_cls = "stock" if si == 0 else "etf"
        rows_html += (
            '<div class="pf-wrap"><div class="pf-card">'
            '<div class="pf-scroll">'
            f'<table class="pf-table mint-table {_kind_cls}" id="pl{si}">'
            '<tr>' + "".join(
                f'<th data-best="{"asc" if c in ("Rank", "Ticker", "Name", "Sector", "Stability") else "desc"}">{c}</th>'
                for c in _cols) + '</tr>\n')
        _iter_rows = list(df.iterrows())
        if _is_wl:
            def _wl_key(item):
                _r = item[1]
                _b = _bmap.get(str(_r["ticker"]).upper())
                _rate = ({"BUY": 3, "HOLD": 2, "SELL": 1}.get(_b[2], 0)
                         if _b and _b[0] == "wl" else 0)
                try:
                    _ev = float(_r.get("est_next_1y"))
                except Exception:
                    _ev = float("-inf")
                return (-_rate, -_ev)
            _iter_rows = sorted(_iter_rows, key=_wl_key)
        for i, (_, r) in enumerate(_iter_rows, 1):
            est = r.get("est_next_1y")
            ctry = str(r.get("country") or "")
            # Dan 2026-12-27: no non-US tag on watchlist page.
            nonus = "" if _is_wl else (f' <span class="nonus" title="Domiciled in {_html.escape(ctry)}">'
                     f"non-US</span>" if ctry and ctry != "United States" else "")
            try:
                _evf = float(est)
            except Exception:
                _evf = float("nan")
            try:
                _r1yf = float(r.get("ret_1y"))
            except Exception:
                _r1yf = float("nan")
            _kk = str(r.get("kind", "")).strip().lower()
            if _kk not in ("stock", "etf"):
                _kk = "stock" if si == 0 else "etf"
            _cap = "ETF score" if _kk == "etf" else "Expected return"
            _b = _bmap.get(str(r["ticker"]).upper())
            _blurb_html, _chev, _hasb, _wchip, _rate = "", "", "", "", 0
            if _b:
                _hasb = " has-blurb"
                _chev = '<span class="chev" title="Tap to expand">▸</span>'
                if _b[0] in ("mc", "hm"):
                    _blurb_html = (
                        f'<div class="blurb"><div class="mc-what">'
                        f'{_html.escape(_b[1])}</div>'
                        f'<div class="mc-why">{_html.escape(_b[2])}</div></div>')
                else:
                    # watchlist: the rating chip lives on the row itself, not
                    # hidden in the expansion — the call should be visible
                    _rcls = {"BUY": "buy", "HOLD": "hold",
                             "SELL": "sell"}.get(_b[2], "hold")
                    _rate = {"BUY": 3, "HOLD": 2, "SELL": 1}.get(_b[2], 0)
                    _wchip = f' <span class="rchip {_rcls}">{_b[2]}</span>'
                    _blurb_html = (
                        f'<div class="blurb">'
                        f'<span class="mc-why">{_html.escape(_b[1])}</span>'
                        + (f'<br><span class="wl-rate-why">{_b[2].title()}: '
                           f'{_html.escape(_b[3])}</span>' if _b[3] else '')
                        + '</div>')
            _rate_attr = f' data-rate="{_rate}"' if _is_wl else ''
            _pred = None
            if _kk == "etf":
                try:
                    _pv = float(r.get("ranker_pred_ret"))
                    if _pv == _pv:
                        _pred = _pv
                except Exception:
                    _pred = None
            _exp_attr = (f' data-exp="{_pred}"'
                         if _pred is not None else '')
            _exp_line = (f'<div class="exp">Expected Ranked Return '
                         f'{100.0 * (1.0 + _pred):.1f}</div>'
                         if _pred is not None else '')
            # EXPECTED RANKED RETURN (2026-12-06, Dan's naming and
            # design): on a prediction bake a fund row headlines
            # the index (100 x (1 + prediction); 100 is the
            # average fund in the group, so no minus sign ever
            # prints), the score bar is dropped, and the rank span
            # takes the frank class so the sort script never
            # renumbers it: the rank belongs to the fund, not to
            # the display position. CARD LAYOUT (2026-12-06):
            # the score no longer rides inside this cell as a
            # stat line; it renders in its own .cf cell in the
            # Confidence slot (see _score_cell below), yellow
            # and bold like a stock's confidence value, with
            # Stability in the final slot, so the fund card
            # mirrors the stock cards on desktop and mobile.
            # Every other row renders its cell exactly as before.
            _swap = (_fund_pred and _kk == "etf"
                     and _pred is not None)
            if _swap:
                _idx = 100.0 * (1.0 + _pred)
                _rank_cls = "frank"
                _ev_cell = (
                    '<div class="cell" '
                    'data-cap="Expected Ranked Return">'
                    f'<div class="{lbl(_idx, "est")}">'
                    f'{_idx:.1f}</div>'
                    f'{idx_bar(_idx)}</div>')
            else:
                _rank_cls = "rank"
                _ev_cell = (
                    f'<div class="cell" data-cap="{_cap}">'
                    f'<div class="{lbl(est, "est")}">'
                    f'{ev_fmt(est, _kk == "etf")}</div>'
                    f'{ev_bar(est, _kk == "etf")}{_exp_line}</div>')
            _row_swap = " err" if _swap else ""
            _cf_cell = ("" if _kk == "etf" else
                        f'  <div class="cf" data-cap="Confidence">'
                        f'{conf_pct(r.get("llm_confidence"))}</div>\n')
            # CARD LAYOUT (2026-12-06): a swapped fund row's score
            # gets the Confidence slot — a .cf cell of its own,
            # yellow and bold like a stock's confidence value,
            # captioned "ETF score" on mobile.
            _score_cell = (
                f'  <div class="cf" data-cap="ETF score">'
                f'{ev_fmt(est, True)}</div>\n' if _swap else "")
            _nocf = " nocf" if _kk == "etf" else ""
            _past = pct(r["ret_1y"])
            _past_cls = "pf-neg" if str(_past).startswith("-") else "pf-pos"
            if _swap:
                _ev_disp = f"{100.0 * (1.0 + _pred):.1f}"
                _conf_disp = ev_fmt(est, True)
            elif _kk == "etf":
                _ev_disp = ev_fmt(est, True)
                _conf_disp = None
            else:
                _ev_disp = ev_fmt(est, False)
                _conf_disp = conf_pct(r.get("llm_confidence"))
            _rating_cell = f"<td>{_wchip.strip()}</td>" if _is_wl else ""
            _conf_cell = (f"<td>{_conf_disp}</td>"
                          if _conf_disp is not None else "")
            _detail = ""
            if _b:
                if _b[0] in ("mc", "hm"):
                    _detail_body = (f'{_html.escape(_b[1])}<br>'
                                    f'{_html.escape(_b[2])}')
                else:
                    _detail_body = _html.escape(_b[1]) + (
                        f'<br>{_b[2].title()}: {_html.escape(_b[3])}'
                        if _b[3] else '')
                _detail = (
                    f'<tr class="detail" style="display:none">'
                    f'<td colspan="{len(_cols)}">'
                    f'<b class="detail-name">'
                    f'{_html.escape(str(r["name"]))}</b><br>'
                    f'{_detail_body}</td></tr>\n')
            rows_html += (
                f'<tr class="pick">'
                f'<td class="c-rank">{i}</td>'
                f'<td class="c-tick">{_html.escape(str(r["ticker"]))}{nonus}</td>'
                f'<td class="c-name" data-sort="{_html.escape(str(r.get("name") or ""), quote=True)}">'
                + (_html.escape(str(r["name"]))
                   if str(r.get("name") or "").strip()
                   and str(r["name"]).strip() != str(r["ticker"]).strip()
                   else '')
                + '</td>'
                f'{_rating_cell}'
                f'<td class="c-sec">{_html.escape(str(disp_sector(r["sector"], r["ticker"], _kk))[:26])}</td>'
                f'<td class="{_past_cls}">{_past}</td>'
                f'<td class="c-ev">{_ev_disp}</td>'
                f'{_conf_cell}'
                f'<td>{_html.escape(str(r.get("stability", "?")))}</td>'
                f'</tr>\n' + _detail)
        rows_html += ('</table></div>'
                      '<p class="pf-sub mint-hint">Tap a row to expand its thesis. Click a column name to sort.</p>'
                      '</div></div>\n')
        # Expected Ranked Return explainer note removed
        # 2026-12-17 (Dan's directive); the framing line above
        # the fund picks still names the figure.
        if _is_wl and si == 1:
            # TERMINATING FUNDS (2026-12-04, Dan's directive): the
            # fund lifecycle rating, explained where the ratings
            # live. A fund that has announced it is closing is
            # marked TERMINATING instead of BUY on this page; the
            # concept does not belong in About Mint, because a
            # closing fund is never a pick on the main page. Copy
            # follows COPY_PHILOSOPHY.md.
            rows_html += (
                '<div class="note"><p><b>Closing funds.</b> A fund '
                'that has announced it is closing is marked '
                'terminating instead of a buy: it will hand its cash '
                'back to holders within about a month, and holders '
                'usually do at least as well waiting for that payout '
                'as selling right away.</p></div>\n')
    # YOUR PORTFOLIO (2026-12-14, Dan's directive): watchlist page
    # only. portfolio_alloc.py reads holdings.json, tests other
    # spreads of the same money across the same names on past
    # formations, and recommends exact-dollar moves. Display only:
    # it feeds no pick, rating, or gate, and it fails soft to ""
    # (missing holdings file, stale prices) so it can never break
    # a run. The daily page never enters this branch.
    if meta.get("mode") == "watchlist":
        try:
            import portfolio_alloc as _pf
            _pf_rows = []
            for _df in (stocks_df, etfs_df):
                if _df is not None and hasattr(_df, "to_dict"):
                    _pf_rows.extend(_df.to_dict("records"))
            _pf_html = _pf.render_portfolio_section(
                os.path.dirname(os.path.abspath(__file__)), _pf_rows)
        except Exception:
            _pf_html = ""
        if _pf_html:
            _pf_anchor = '<div class="note"><p><b>Closing funds.</b>'
            if _pf_anchor in rows_html:
                rows_html = rows_html.replace(
                    _pf_anchor, _pf_html + _pf_anchor, 1)
            else:
                rows_html += _pf_html
    # FUSE (2026-12-17, Dan's directive): daily page only. Separate
    # explosive-return experiment, record-only shadow picks from
    # fuse_shadow.jsonl (written by fuse_shadow.py). Display only:
    # feeds no pick, rating, or gate; fails soft to "".
    if meta.get("mode") != "watchlist":
        try:
            import json as _json
            _fuse_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "fuse_shadow.jsonl")
            _fuse_lines = [ln for ln in open(_fuse_path) if ln.strip()]
            _fuse_records = [_json.loads(ln) for ln in _fuse_lines]
            # Same-day Fuse only (Dan, 2026-12-25): the published
            # Mint page must carry that day's Fuse picks, never a
            # stale prior-day section. The daily final stage runs
            # fuse_shadow.py --if-missing before Phase B renders.
            _page_date = str(meta.get("asof") or "")[:10]
            _fuse = None
            for _rec in _fuse_records:
                if _rec.get("date") == _page_date:
                    _fuse = _rec
            if _fuse is None:
                raise ValueError(
                    f"no Fuse record for page date {_page_date}")
            _flags = {}
            try:
                _flags = _json.load(open(os.path.join(
                    os.path.dirname(os.path.abspath(__file__)),
                    "fuse_flags.json")))
            except Exception:
                _flags = {}
            # TEN PICKS, FIVE SHOWN (2026-12-18, Dan directive):
            # shortlist carries ten names; rows 6-10 sit behind a
            # show-more control, and every row taps open into its
            # thesis. Display only; shadow top-2 unchanged.
            _short = (_fuse.get("shortlist")
                      or _fuse.get("picks", []))[:10]
            _rows = []
            for _i, _p in enumerate(_short, 1):
                _flag = _flags.get(str(_p["ticker"]), "")
                # Dan 2026-12-21: no foreign-domicile tag in Fuse
                # display (selection/record and Mint gates unchanged).
                if "foreign-domiciled" in str(_flag).lower():
                    _flag = ""
                _flag_html = (
                    f'<br><span style="color:#f59e0b;font-size:12px">'
                    f'\u2691 {_html.escape(str(_flag))}</span>'
                    if _flag else "")
                _thesis = str(_p.get("thesis") or "").strip()
                if not _thesis:
                    try:
                        from fuse_shadow import thesis_text as _tt
                        _thesis = _tt(
                            str(_p["ticker"]),
                            float(_p["growth"]),
                            float(_p["ret1y"]),
                            float(_p.get("ret6m", 0)),
                            str(_p.get("sector", "?")))
                    except Exception:
                        _thesis = ""
                if _flag and _flag not in _thesis:
                    _thesis = (_thesis + " Note: " + str(_flag)
                               + ".").strip()
                _extra = " fuse-extra" if _i > 5 else ""
                _name = str(_p.get("name") or "").strip()
                _biz = str(_p.get("business") or "").strip()
                _gate = _p.get("mint_gate") or {}
                _gate_pass = _gate.get("pass")
                # Dan 2026-12-18: green badge/box on names
                # passing Mint gates (pass only, no fail badge),
                # plus the green row highlight.
                _badge = ""
                _row_style = ""
                if _gate_pass is True:
                    _badge = (
                        ' <span style="display:inline-block;'
                        'background:rgba(74,222,128,0.15);'
                        'border:1px solid #4ade80;'
                        'border-radius:6px;color:#4ade80;'
                        'font-size:11px;font-weight:600;'
                        'padding:1px 6px;vertical-align:middle;'
                        'white-space:nowrap">'
                        '\u2713 Mint gates</span>')
                    _row_style = ('background:rgba(74,222,128,'
                                  '0.08);box-shadow:inset 3px 0 0 '
                                  '#4ade80')
                if _i > 5:
                    _row_style = ((_row_style + ";") if _row_style
                                  else "") + "display:none"
                _rows.append(
                    f'<tr class="fuse-pick{_extra}"'
                    + (f' style="{_row_style}"' if _row_style else '')
                    + f'><td data-sort="{_html.escape(str(_p["ticker"]), quote=True)}">{_html.escape(str(_p["ticker"]))}'
                    f'{_badge}{_flag_html}</td>'
                    f'<td class="c-name" data-sort="{_html.escape(_name, quote=True)}">'
                    + (_html.escape(_name)
                       if _name and _name != str(_p["ticker"]) else "")
                    + '</td>'
                    f'<td data-sort="{float(_p["price"])}">${float(_p["price"]):,.2f}</td>'
                    f'<td class="pf-pos" data-sort="{float(_p["growth"])}">{float(_p["growth"]) * 100:+.0f}%</td>'
                    f'<td class="pf-pos" data-sort="{float(_p["ret1y"])}">{float(_p["ret1y"]) * 100:+.0f}%</td>'
                    f'<td class="{"pf-pos" if float(_p.get("ret6m", 0)) >= 0 else "pf-neg"}" '
                    f'data-sort="{float(_p.get("ret6m", 0))}">{float(_p.get("ret6m", 0)) * 100:+.0f}%</td></tr>')
                if _thesis or _biz:
                    _head = str(_p["ticker"]) + (
                        f' · {_name}' if _name
                        and _name != str(_p["ticker"]) else "")
                    _biz_html = (
                        f'{_html.escape(_biz)}<br><br>' if _biz
                        else "")
                    _gate_reason = str(
                        _gate.get("reason") or "").strip()
                    # Display only: drop foreign-domicile clause.
                    if "foreign-domiciled" in _gate_reason.lower():
                        _parts = [x.strip() for x in
                                  _gate_reason.split(";")
                                  if "foreign-domiciled"
                                  not in x.lower()]
                        _gate_reason = "; ".join(_parts)
                        if (_gate_reason and "gates today"
                                not in _gate_reason):
                            _gate_reason = (
                                "Would not pass Mint's gates "
                                "today: " + _gate_reason)
                        _gate_reason = _gate_reason.replace(
                            "gates today: ;", "gates today:")
                    _gate_html = (
                        f'<span style="color:'
                        f'{"#4ade80" if _gate_pass is True else "#9ca3af"}">'
                        f'{_html.escape(_gate_reason)}</span>'
                        f'<br><br>' if _gate_reason else "")
                    _rows.append(
                        f'<tr class="fuse-detail{_extra}" '
                        f'style="display:none">'
                        f'<td colspan="6" style="text-align:left;'
                        f'white-space:normal;line-height:1.55">'
                        f'<b style="color:#ffd54f">'
                        f'{_html.escape(_head)}</b><br>'
                        f'{_biz_html}{_gate_html}'
                        f'{_html.escape(_thesis)}</td></tr>')
            if _rows:
                import portfolio_alloc as _pfmod
                _n = len(_short)
                _toggle = ""
                if _n > 5:
                    _toggle = (
                        '<button class="fuse-toggle" type="button" '
                        'style="margin-top:10px;background:none;'
                        'border:1px solid rgba(255,255,255,0.25);'
                        'border-radius:8px;color:#ffd54f;'
                        'padding:6px 14px;font-size:13px;'
                        'cursor:pointer">'
                        f'Show all {_n} \u2193</button>')
                rows_html += (
                    '<h2>Light the Fuse</h2>'
                    f'<style>{_pfmod._CSS}'
                    '.fuse-pick{cursor:pointer}.fuse-table th{cursor:pointer}'
                    '.fuse-pick:hover td{'
                    'background:rgba(255,213,79,0.05)}</style>'
                    '<div class="pf-wrap"><div class="pf-card">'
                    '<p class="pf-sub">An experiment separate from Mint, '
                    'chasing explosive returns: earnings more than '
                    'doubled, three straight quarters of earnings '
                    'gains, strongest price run. A shortlist of ten '
                    'to choose from; the top two are the shadow '
                    'record, held a year on paper. Far riskier than '
                    'Mint picks; shadow record started Dec 17, 2026, '
                    'not a recommendation. A green row and badge '
                    'mark names that would also pass Mint stock '
                    'gates today. Tap a row to expand its '
                    'thesis.</p>'
                    '<div class="pf-scroll"><table class="pf-table fuse-table">'
                    '<tr><th data-best="asc">Ticker</th>'
                    '<th data-best="asc">Name</th><th>Price</th>'
                    '<th>Earnings growth</th><th>Past year</th>'
                    '<th>Past 6 months</th></tr>'
                    + "".join(_rows)
                    + '</table></div>'
                    + _toggle
                    + '</div></div>\n'
                    '<script>(function(){'
                    'var tbl=document.querySelector(".fuse-table");'
                    'if(!tbl)return;'
                    'tbl.addEventListener("click",function(e){'
                    'var row=e.target.closest?e.target.closest('
                    '"tr.fuse-pick"):null;'
                    'if(!row||!tbl.contains(row))return;'
                    'var d=row.nextElementSibling;'
                    'if(d&&d.classList.contains("fuse-detail")){'
                    'd.style.display=d.style.display==="table-row"'
                    '?"none":"table-row";}});'
                    'function applyFuseLimit(){'
                    'var open=tbl.classList.contains("showall");'
                    'tbl.querySelectorAll("tr.fuse-pick")'
                    '.forEach(function(r,i){'
                    'var hide=!open&&i>=5;'
                    'r.style.display=hide?"none":"table-row";'
                    'var d=r.nextElementSibling;'
                    'if(d&&d.classList.contains("fuse-detail")&&hide)'
                    'd.style.display="none";});}'
                    'var ths=tbl.querySelectorAll("tr:first-child th");'
                    'ths.forEach(function(th,ci){'
                    'th.addEventListener("click",function(){'
                    'var bestAsc=th.getAttribute("data-best")==="asc";'
                    'var asc=th.dataset.asc===undefined?bestAsc'
                    ':th.dataset.asc==="0";'
                    'ths.forEach(function(o){delete o.dataset.asc;'
                    'o.textContent=o.textContent.replace('
                    '/ [\u25b2\u25bc]$/,"");});'
                    'th.dataset.asc=asc?"1":"0";'
                    'th.textContent+=asc?" \u25b2":" \u25bc";'
                    'var pairs=[];'
                    'tbl.querySelectorAll("tr.fuse-pick")'
                    '.forEach(function(r){var d=r.nextElementSibling;'
                    'pairs.push([r,d&&d.classList.contains('
                    '"fuse-detail")?d:null]);});'
                    'function val(r){var c=r.children[ci];'
                    'var t=c.getAttribute("data-sort");'
                    'if(t===null)t=c.textContent.trim();'
                    'var n=parseFloat(t);'
                    'return isNaN(n)?String(t).toLowerCase():n;}'
                    'pairs.sort(function(a,b){'
                    'var x=val(a[0]),y=val(b[0]);'
                    'var c=(typeof x==="number"&&typeof y==="number")'
                    '?x-y:String(x).localeCompare(String(y));'
                    'return asc?c:-c;});'
                    'pairs.forEach(function(pr){'
                    'tbl.appendChild(pr[0]);'
                    'if(pr[1])tbl.appendChild(pr[1]);});'
                    'applyFuseLimit();});});'
                    'var btn=document.querySelector(".fuse-toggle");'
                    'if(btn){btn.addEventListener("click",function(){'
                    'var open=tbl.classList.toggle("showall");'
                    'applyFuseLimit();'
                    'btn.textContent=open?"Show fewer \u2191"'
                    f':"Show all {_n} \u2193";'
                    '});}'
                    '})();</script>\n')
        except Exception:
            pass
    now = meta.get("asof", "")
    bench = meta.get("benchmark", "")
    etf_bench = meta.get("etf_benchmark", bench)
    bench_label = (f"{bench} (stocks) / {etf_bench} (ETFs)"
                   if etf_bench != bench else bench)
    # --- Honorable mentions: cleared the EV floor, didn't make the cut.
    # The near-miss table Dan asked for — alternatives worth a look, with the
    # reason each missed (cap, overlap, or final-score order).
    hm_html = ""
    # --- Market today: single reader-facing section (market pulse line +
    # themed blocks with colored bold leads). Content is written by the
    # researcher into market_chat.json as "market_status": {"direction":
    # "up"|"down"|"mixed", "summary": "..."} and "market_today": [{"tone":
    # "good"|"bad"|"verdict", "lead": "...", "body": "..."}]; the chart only
    # renders it.
    _TONE_COLORS = {"good": "#4ade80", "bad": "#f87171",
                    "verdict": "#ffd54f"}
    mc_html = ""
    _mt = market_chat.get("market_today") if market_chat else None
    if _mt:
        _parts = ['<h2>Market today</h2>', '<div class="note mc-today">']
        # Market pulse: one-line up/down/mixed verdict + single-sentence
        # summary, written by the researcher as market_status: {"direction":
        # "up"|"down"|"mixed", "summary": "..."}. Always first.
        _ms = market_chat.get("market_status") if market_chat else None
        if isinstance(_ms, dict):
            _mdir = str(_ms.get("direction", "")).strip().lower()
            _mcolor = {"up": "#4ade80", "down": "#f87171",
                       "mixed": "#ffd54f"}.get(_mdir, "#cfd6cf")
            _mlabel = {"up": "Market's up.", "down": "Market's down.",
                       "mixed": "Market's mixed."}.get(_mdir, "Market update.")
            _msum = str(_ms.get("summary", "")).strip()
            if _msum:
                _parts.append(
                    f'<p><b style="color:{_mcolor}">{_mlabel}</b>'
                    f' {_html.escape(_msum)}</p>')
        for _b in _mt:
            _tone = str(_b.get("tone", "")).strip().lower()
            _color = _TONE_COLORS.get(_tone, "#cfd6cf")
            _lead = str(_b.get("lead", "")).strip()
            _body = str(_b.get("body", "")).strip()
            if not _lead and not _body:
                continue
            _parts.append(
                f'<p><b style="color:{_color}">{_html.escape(_lead)}</b>'
                + (f' {_html.escape(_body)}' if _body else '') + '</p>')
        _parts.append(
            '<p class="fineprint">As of ' +
            _html.escape(str(market_chat.get("asof", ""))) + '.</p></div>')
        mc_html = "\n".join(_parts)
    elif market_chat and market_chat.get("sectors"):
        # legacy fallback: overview + per-sector expandables
        _parts = ['<h2>Market chat</h2>']
        _ov = str(market_chat.get("overview") or "").strip()
        if _ov:
            _parts.append(
                '<div class="note mc-overview"><p>' + _html.escape(_ov) + '</p>'
                '<p class="fineprint">As of ' +
                _html.escape(str(market_chat.get("asof", ""))) + '.</p></div>')
        for _sec in market_chat["sectors"]:
            # per-ticker what/why now lives inside the pick rows (click to
            # expand); the sector block keeps only its "why it's doing well"
            _parts.append(
                f'<details class="mc-sec"><summary>'
                f'{_html.escape(str(_sec.get("name", "")))}</summary>'
                f'<div class="mc-body"><p>'
                f'{_html.escape(str(_sec.get("blurb", "")))}</p>'
                f'</div></details>')
        mc_html = "\n".join(_parts)
    # --- Watchlist today: themed blocks with colored bold leads (same
    # format as Market today). Content is written by the researcher into
    # watchlist_chat.json as "watchlist_today": [{"tone": "good"|"bad"|
    # "verdict", "lead": "...", "body": "..."}]; the roast's voice lives
    # in the bodies. The chart only renders it.
    wl_html = ""
    if watchlist_chat:
        _wt = watchlist_chat.get("watchlist_today")
        if _wt:
            _wparts = ['<h2>Watchlist today</h2>', '<div class="note wl-today">']
            for _b in _wt:
                _wtone = str(_b.get("tone", "")).strip().lower()
                _wcolor = _TONE_COLORS.get(_wtone, "#cfd6cf")
                _wlead = str(_b.get("lead", "")).strip()
                _wbody = str(_b.get("body", "")).strip()
                if not _wlead and not _wbody:
                    continue
                _wparts.append(
                    f'<p><b style="color:{_wcolor}">{_html.escape(_wlead)}</b>'
                    + (f' {_html.escape(_wbody)}' if _wbody else '') + '</p>')
            _wparts.append(
                '<p class="fineprint">As of ' +
                _html.escape(str(watchlist_chat.get("asof", ""))) + '.</p></div>')
            wl_html = "\n".join(_wparts)
        else:
            # legacy fallback: summary + roast paragraph
            _wsum = str(watchlist_chat.get("summary") or "").strip()
            _wcolor = str(watchlist_chat.get("summary_color") or "").strip()
            if _wsum or _wcolor:
                _wtxt = _wsum + (" " + _wcolor if _wcolor else "")
                wl_html = (f'<p class="note wl-summary">{_html.escape(_wtxt)}</p>')
    # --- Fresh Off the Mint: suggested moves for the watchlist page.
    # Replaces the About Mint explainer in watchlist mode. Content is written
    # by the researcher into watchlist_chat.json as "suggested_moves":
    # [{"tone": "good"|"bad"|"verdict", "lead": "...", "body": "..."}] —
    # good = moves to consider making (adds), bad = trims/exits,
    # verdict = bottom line. Same tone/color system as the other sections.
    sm_html = ""
    if watchlist_chat:
        _sm = watchlist_chat.get("suggested_moves")
        if _sm:
            _smparts = ['<h2>Fresh Off the Mint</h2>',
                        '<div class="note sm-moves">']
            for _b in _sm:
                _stone = str(_b.get("tone", "")).strip().lower()
                _scolor = _TONE_COLORS.get(_stone, "#cfd6cf")
                _slead = str(_b.get("lead", "")).strip()
                _sbody = str(_b.get("body", "")).strip()
                if not _slead and not _sbody:
                    continue
                _smparts.append(
                    f'<p><b style="color:{_scolor}">{_html.escape(_slead)}</b>'
                    + (f' {_html.escape(_sbody)}' if _sbody else '') + '</p>')
            _smparts.append(
                '<p class="fineprint">Ideas, not orders &mdash; '
                'Mint suggests, Dan decides.</p></div>')
            sm_html = "\n".join(_smparts)
    # --- About Mint explainer. Shown on the main page; on the watchlist
    # page it is replaced by Fresh Off the Mint (sm_html), falling back to
    # this only if the researcher didn't write suggested_moves.
    _wl_para = ("<p>Watchlist mode: every ticker you supplied is researched "
                "and rated BUY, HOLD or SELL, shown in rating order by "
                "default, with no benchmark and no picking.</p>"
                if meta.get("mode") == "watchlist" else "")
    if meta.get("mode") != "watchlist" or not sm_html:
        about_html = ("<div class=\"note\">\n"
"<p><b>About Mint.</b> Mint looks for American stocks and funds that have\n"
"already proven themselves over the past year and in the most recent\n"
"months, then asks which are most likely to keep doing well over the next\n"
"year, even if the market dips along the way. The philosophy: guard\n"
"against big losses, judge each pick by the year ahead rather than a rough\n"
"month, and look past recent gains to whether the business is built to\n"
"last. If nothing clears the bar, the slot stays empty: every pick earns\n"
"its place.</p>\n"
+ _wl_para +
"<p class=\"stages-head\">How it works, in three stages:</p>\n"
"<p><b>Find strength.</b> Hard checks on the raw numbers come first: names\n"
"whose price has run past what analysts think they are worth, or whose own\n"
"filings show warning patterns, are barred before research starts. The\n"
"rest are screened for strength over the past year and recent months, and\n"
"scored on the quality of the business and the steadiness of the ride.</p>\n"
"<p><b>Question the story.</b> Survivors get researched: the news behind\n"
"each name, not just the numbers. How much of the story depends on things\n"
"outside the company&apos;s control, like wars, hype, or one-time\n"
"windfalls? That dependence is researched and recorded for every name. Either\n"
"way, how likely is the strength to continue, and how much do we\n"
"trust our read?</p>\n"
"<p><b>Weigh the odds.</b> Each stock gets one honest number: its expected\n"
"return, what we think it might gain over the next year, good signs weighed\n"
"against warning signs. It is a judgment, not a promise; its job is\n"
"comparison, so only the best odds make the cut. Funds are ranked by\n"
"their Expected Ranked Return, an index where 100 is the average fund\n"
"in its group. Each fund also gets a grade, the ETF Score, based\n"
"mostly on cost, and partly on how calmly and steadily the fund has\n"
"behaved, and a fund needs a score of 50 or more to be eligible.</p>\n"
"<p>Mint is built around a simple idea: find strength, question the story,\n"
"weigh the odds, and only make room for what earns it.</p>\n"
"<p class=\"fineprint\">Not financial advice. Past performance doesn&apos;t\n"
"predict future returns. Also: there are gremlins that have control over\n"
"the markets. They hate you personally, and they do the exact opposite of\n"
"your buys and sells purely to spite you. Invest accordingly.</p>\n"
"</div>")
    else:
        about_html = ""

    if honorable:
        # HM TABLES (2026-12-18, Dan directive): honorable mentions
        # render as the same Fuse-style card tables as Mint picks.
        # Display only; exact why-not-picked text preserved in the
        # expandable detail row.
        def _hm_table(rows, title, plid, toggle_id, ev_word):
            if not rows:
                return ""
            _g_etf = str(rows[0].get("kind", "")).strip().lower() == "etf"
            _g_pred = (_g_etf and any(
                isinstance(h.get("ranker_pred_ret"), (int, float))
                and h.get("ranker_pred_ret") == h.get("ranker_pred_ret")
                and not _is_wl for h in rows))
            _ev_head = "Expected ranked return" if _g_pred else ev_word
            _conf_head = "ETF score" if _g_pred else (
                None if _g_etf else "Confidence")
            _cols = ["Rank", "Ticker", "Name", "Sector", "Past year", _ev_head]
            if _conf_head:
                _cols.append(_conf_head)
            _cols.append("Stability")
            _kind_cls = "etf" if _g_etf else "stock"
            _out = [f'<h3 class="hm-sub">{title}</h3>']
            _out.append(
                '<div class="pf-wrap"><div class="pf-card">'
                '<div class="pf-scroll">'
                f'<table class="pf-table mint-table {_kind_cls}" id="{plid}">'
                '<tr>' + "".join(
                    f'<th data-best="{"asc" if c in ("Rank", "Ticker", "Name", "Sector", "Stability") else "desc"}">{c}</th>'
                    for c in _cols) + '</tr>')
            for i, h in enumerate(rows, 1):
                _hk = "etf" if _g_etf else "stock"
                _hb = _bmap.get(str(h.get("ticker", "")).upper())
                _hreason = _reader_reason(str(h.get('reason', '')), _hk)
                _parts = ""
                if _hb and _hb[0] == "hm" and (_hb[1] or _hb[2]):
                    _parts += (f'{_html.escape(_hb[1])}<br>'
                               f'{_html.escape(_hb[2])}')
                if _hreason:
                    _parts += (('<br>' if _parts else '')
                               + f'<b>Why not picked:</b> '
                               f'{_html.escape(_hreason)}')
                _pred = None
                if _g_pred:
                    try:
                        _pv = float(h.get("ranker_pred_ret"))
                        if _pv == _pv:
                            _pred = _pv
                    except Exception:
                        _pred = None
                if _pred is not None:
                    _ev_disp = f"{100.0 * (1.0 + _pred):.1f}"
                    _conf_disp = ev_fmt(h.get("est_next_1y"), True)
                elif _g_etf:
                    _ev_disp = ev_fmt(h.get("est_next_1y"), True)
                    _conf_disp = None
                else:
                    _ev_disp = ev_fmt(h.get("est_next_1y"), False)
                    _conf_disp = conf_pct(h.get("confidence"))
                _past = pct(h.get("ret_1y"))
                _past_cls = "pf-neg" if str(_past).startswith("-") else "pf-pos"
                _extra = " hm-extra" if i > 5 else ""
                _conf_cell = (f"<td>{_conf_disp}</td>"
                              if _conf_disp is not None else "")
                _out.append(
                    f'<tr class="pick{_extra}">'
                    f'<td class="c-rank">{i}</td>'
                    f'<td class="c-tick">{_html.escape(str(h.get("ticker", "")))}</td>'
                    f'<td class="c-name">'
                    + (_html.escape(str(h.get("name", "")))
                       if str(h.get("name") or "").strip()
                       and str(h.get("name")).strip()
                       != str(h.get("ticker", "")).strip() else '')
                    + '</td>'
                    f'<td class="c-sec">{_html.escape(str(disp_sector(h.get("sector", ""), h.get("ticker", ""), _hk))[:26])}</td>'
                    f'<td class="{_past_cls}">{_past}</td>'
                    f'<td class="c-ev">{_ev_disp}</td>'
                    f'{_conf_cell}'
                    f'<td>{_html.escape(str(h.get("stability", "?")))}</td>'
                    f'</tr>')
                if _parts:
                    _out.append(
                        f'<tr class="detail{_extra}" style="display:none">'
                        f'<td colspan="{len(_cols)}">'
                        f'<b class="detail-name">'
                        f'{_html.escape(str(h.get("name", "")))}</b><br>'
                        f'{_parts}</td></tr>')
            _out.append('</table></div>')
            if len(rows) > 5:
                _out.append(
                    f'<div class="hm-more"><button class="sbtn hm-toggle" '
                    f'id="{toggle_id}" data-pl="{plid}" '
                    f'data-n="{len(rows)}">Show all {len(rows)} \u2193'
                    f'</button></div>')
            _out.append(
                '<p class="pf-sub mint-hint">Tap a row to expand its '
                'thesis and why it was not picked. Click a column name '
                'to sort.</p></div></div>')
            return "\n".join(_out) + "\n"

        _hm_stocks = [h for h in honorable
                      if str(h.get("kind", "")).strip().lower() != "etf"]
        _hm_etfs = [h for h in honorable
                    if str(h.get("kind", "")).strip().lower() == "etf"]
        hm_html = (
            '<h2>Honorable mentions: strong names that didn\u2019t make the cut</h2>\n'
            + _hm_table(_hm_stocks, "Stocks, by expected return",
                        "pl2", "hm-toggle", "Expected return")
            + _hm_table(_hm_etfs, "Funds",
                        "pl3", "hm-toggle-3", "ETF score"))
    # Watchlist default sort (Dan's directive, 2026-11-13): on load,
    # click each section's Rating button, reusing the exact manual-tap
    # path (stable sort, BUY first, expected-return order inside a
    # rating, ranks renumbered). Empty on the main page, whose bytes
    # stay unchanged.
    _wl_sort_js = ((
        "// Watchlist default sort: Rating, via the manual-tap path.\n"
        "document.querySelectorAll('.sortctl-none').forEach(function(ctl){\n"
        "  var b = ctl.querySelector('[data-k=\"rate\"]');\n"
        "  if(b) b.click();\n"
        "});\n")
        if str(meta.get("mode", "")).lower() == "watchlist" else "")
    # Watchlist page identity (Dan's directive, 2026-12-01): the watchlist
    # page names itself in the tab title and the main heading. The daily
    # page's title and heading stay exactly as they were.
    _is_wl = str(meta.get("mode", "")).lower() == "watchlist"
    _page_title = "Mint (Chip) Watchlist" if _is_wl else "Mint (Chip)"
    _h1_suffix = " <span>Watchlist</span>" if _is_wl else ""
    html_doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{_page_title}</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🌱</text></svg>">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Jost:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root {{ color-scheme: dark;
  --green: #4ade80; --green-deep: #22c55e; --gold: #ffd54f; --gold-deep: #f59e0b;
  --red: #f87171; }}
body {{ font-family: 'Jost', -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif;
  max-width: 980px; margin: 24px auto; padding: 0 16px 40px; color: #f2f5f1;
  background:
    radial-gradient(1000px 420px at 50% -8%, rgba(125,211,252,0.10), transparent 60%),
    radial-gradient(900px 500px at 12% -4%, rgba(34,197,94,0.14), transparent 60%),
    radial-gradient(800px 520px at 88% 108%, rgba(245,158,11,0.12), transparent 60%),
    radial-gradient(600px 400px at 55% 45%, rgba(74,222,128,0.05), transparent 65%),
    #070b09; background-attachment: fixed; }}
h1 {{ font-size: 26px; font-weight: 700; letter-spacing: 0.05em;
  color: #a7f3c7;
  text-shadow: 0 2px 24px rgba(74,222,128,0.25); margin-bottom: 4px; }}
h1 span.chip {{ -webkit-text-fill-color: var(--gold); color: var(--gold); }}
.tagline {{ font-size: 15px; font-style: italic; letter-spacing: 0.06em;
  color: var(--gold); margin: 2px 0 2px; text-shadow: 0 0 14px rgba(255,213,79,0.3); }}
.subhead {{ font-size: 16px; color: #8a938a; margin-bottom: 18px; letter-spacing: 0.04em; }}
h1 span {{ -webkit-text-fill-color: #8a938a; color: #8a938a; }}
h2 {{ font-size: 15px; font-weight: 600; letter-spacing: 0.14em;
  text-transform: uppercase; margin: 30px 0 12px; color: var(--green);
  text-shadow: 0 0 18px rgba(74,222,128,0.35); }}
.row {{ display: grid; grid-template-columns: 290px 160px 1fr 1fr 80px 70px;
  gap: 10px; align-items: center; padding: 12px 16px; margin-bottom: 10px;
  position: relative; overflow: hidden;
  background: rgba(255,255,255,0.028);
  -webkit-backdrop-filter: blur(8px) saturate(1.5);
  backdrop-filter: blur(8px) saturate(1.5);
  border: 1px solid rgba(255,255,255,0.14); border-radius: 16px;
  box-shadow: 0 8px 28px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.18); }}
.row::before {{ content: ""; position: absolute; inset: 0; border-radius: inherit;
  pointer-events: none;
  background: linear-gradient(115deg, var(--sheen, rgba(255,255,255,0.08)) 0%,
    var(--sheen2, rgba(255,255,255,0.03)) 30%, transparent 58%); }}
/* Fund rows drop the Confidence cell (2026-12-03, Dan: fund
   confidence is pinned, so the column said nothing); they use
   this five-track grid instead. */
.row.nocf {{ grid-template-columns: 290px 160px 1fr 1fr 70px; }}
.row.head::before {{ display: none; }}
.row.k-stock {{ --sheen: rgba(125,211,252,0.22); --sheen2: rgba(125,211,252,0.07); }}
.row.k-etf {{ --sheen: rgba(196,181,253,0.22); --sheen2: rgba(196,181,253,0.07); }}
.row.head {{ background: none; border: none; box-shadow: none;
  -webkit-backdrop-filter: none; backdrop-filter: none;
  font-size: 11px; text-transform: uppercase; letter-spacing: 0.10em;
  color: #93a093; padding: 4px 16px 8px; margin-bottom: 2px; }}
.row > div {{ min-width: 0; overflow: hidden; }}
.row.head > div {{ overflow: visible; }}
@media (hover: hover) {{
  .row {{ transition: border-color 0.25s ease, box-shadow 0.25s ease; }}
  .row:hover {{ border-color: rgba(255,255,255,0.22);
    box-shadow: 0 8px 28px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.24); }}
}}
.id {{ display: flex; align-items: center; min-width: 0; }}
.id .nm {{ flex: 1 1 auto; min-width: 0; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }}
.id .rank, .id .tick, .id .rchip, .id .chev {{ flex: 0 0 auto; }}
.sec {{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.id .rank {{ display:inline-block; width:22px; color: var(--gold); font-weight: 600; }}
.id .tick {{ font-weight: 700; margin-right: 8px; letter-spacing: 0.03em; color: #ffffff; }}
.id .nm {{ color:#a8b3a8; font-size: 16px; }}
.sec {{ font-size: 16px; color:#a8b3a8; }}
.lbl {{ font-size: 16px; margin-bottom: 4px; color: #93a093; }}
.exp {{ font-size: 13px; margin-top: 5px; color: #a8b3a8; }}
.scorestat {{ font-size: 13px; margin-top: 5px; color: #a8b3a8; }}
.id .frank {{ display:inline-block; width:22px; color: var(--gold); font-weight: 600; flex: 0 0 auto; }}
.framing {{ font-size: 15px; color: #a8b3a8; line-height: 1.55; margin: 0 0 12px; }}
/* Fund rows on a prediction bake (2026-12-06 realign,
   extended by the card-layout ship): top-align the cells so
   both figure columns share one label line and one bar line,
   and the rank sits on the first line. The swapped fund row
   now carries the same six cells as a stock row (the ETF
   Score sits in the Confidence slot, Stability last), so it
   takes the stock cards' six-track grid outright; on mobile
   the media query below collapses it with every other row,
   and its four stat cells pair exactly like a stock's. */
.row.err {{ grid-template-columns: 290px 160px 1fr 1fr 80px 70px;
  align-items: start; }}
.lbl.r1y {{ color: var(--green); font-weight: 600; }}
.lbl.est {{ color: var(--gold); font-weight: 700; }}
.lbl.neg {{ color: var(--red) !important; }}
.track {{ background: rgba(255,255,255,0.07); height: 10px; border-radius: 6px;
  box-shadow: inset 0 1px 3px rgba(0,0,0,0.5); overflow: hidden; }}
.bar {{ height: 10px; border-radius: 6px; position: relative; overflow: hidden; }}
.bar::after {{ content: ""; position: absolute; inset: 0; border-radius: inherit;
  background: linear-gradient(180deg, rgba(255,255,255,0.55) 0%,
    rgba(255,255,255,0.14) 42%, rgba(255,255,255,0) 62%);
  pointer-events: none; }}
.bar.pos {{ background: linear-gradient(90deg, var(--green-deep), var(--green));
  box-shadow: 0 0 12px rgba(74,222,128,0.55); }}
.bar.est {{ background: linear-gradient(90deg, var(--gold-deep), var(--gold));
  box-shadow: 0 0 12px rgba(255,213,79,0.55); }}
.bar.neg {{ background: linear-gradient(90deg, #dc2626, var(--red));
  box-shadow: 0 0 12px rgba(248,113,113,0.5); }}
.stab {{ font-size: 16px; color:#a8b3a8; text-align: right; }}
.cf {{ font-size: 16px; font-weight: 600; text-align: right; color: var(--gold); }}
.nonus {{ display: inline-block; font-size: 10px; font-weight: 600; color: #ffd54f;
  background: rgba(245,158,11,0.16); border: 1px solid rgba(255,213,79,0.35);
  border-radius: 8px; padding: 1px 7px; margin-left: 6px; vertical-align: 1px; }}
.note {{ position: relative; overflow: hidden; margin-top: 26px; font-size: 16px;
  color: #9aa79a; line-height: 1.6; padding: 16px 20px;
  background: rgba(255,255,255,0.025);
  -webkit-backdrop-filter: blur(8px) saturate(1.5);
  backdrop-filter: blur(8px) saturate(1.5);
  border: 1px solid rgba(255,255,255,0.14); border-radius: 16px;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.18), 0 8px 28px rgba(0,0,0,0.38); }}
.note::before {{ content: ""; position: absolute; inset: 0; pointer-events: none;
  background: linear-gradient(115deg, rgba(255,213,79,0.16) 0%,
    rgba(255,213,79,0.05) 30%, transparent 58%); }}
.note b {{ color: var(--gold); }}
.note p {{ margin: 0 0 13px; }}
.note p:last-child {{ margin-bottom: 0; }}
.note .stages-head {{ font-weight: 700; color: #cfd6cf;
  margin-top: 18px; }}
.note .fineprint {{ font-size: 11px; color: #7d887d; }}

.tledger a {{ color: #9aa79a; font-size: 16px;
  text-decoration: underline; text-underline-offset: 2px; }}
.sortctl {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 2px 0 10px;
  font-size: 12px; color: #93a093; letter-spacing: 0.06em; }}
.sbtn {{ flex: 0 0 auto; font-family: inherit; font-size: 16px; letter-spacing: 0.04em;
  color: #cfd6cf;
  background:
    linear-gradient(180deg, rgba(255,255,255,0.24) 0%, rgba(255,255,255,0.06) 52%,
      rgba(255,255,255,0) 100%),
    rgba(255,255,255,0.06);
  border: 1px solid rgba(255,255,255,0.16); border-radius: 999px;
  padding: 4px 14px; cursor: pointer;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.22), 0 2px 10px rgba(0,0,0,0.4); }}
.sbtn.on {{ color: #0a0f0c; font-weight: 700;
  background:
    linear-gradient(180deg, rgba(255,255,255,0.5) 0%, rgba(255,255,255,0.10) 52%,
      rgba(0,0,0,0.14) 100%),
    linear-gradient(90deg, var(--gold-deep), var(--gold));
  border-color: rgba(255,213,79,0.8);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.5), 0 0 14px rgba(255,213,79,0.45); }}
.why {{ font-size: 16px; color: #a8b3a8; text-align: right; line-height: 1.4; }}
.row.hm {{ opacity: 0.88; }}
.hm-extra {{ display: none; }}
#pl2.showall .hm-extra {{ display: grid; }}
#pl3.showall .hm-extra {{ display: grid; }}
.hm-sub {{ font-size: 15px; font-weight: 600; letter-spacing: 0.14em;
  text-transform: uppercase; margin: 24px 0 10px; color: #d9f2e2; }}
.hm-more {{ margin: 4px 0 6px; }}
.row.k-stock .tick {{ color: #7dd3fc; }}
.row.k-etf .tick {{ color: #c4b5fd; }}
.kchip {{ display: inline-block; font-size: 10px; font-weight: 700;
  letter-spacing: 0.08em; border-radius: 8px; padding: 1px 7px;
  margin-left: 6px; vertical-align: 1px; white-space: nowrap; }}
.kchip.stock {{ color: #7dd3fc; background: rgba(125,211,252,0.12);
  border: 1px solid rgba(125,211,252,0.35); }}
.kchip.etf {{ color: #c4b5fd; background: rgba(196,181,253,0.12);
  border: 1px solid rgba(196,181,253,0.35); }}
.mc-sec {{ position: relative; overflow: hidden; margin-bottom: 10px;
  border: 1px solid rgba(255,255,255,0.14); border-radius: 16px;
  background: rgba(255,255,255,0.028);
  -webkit-backdrop-filter: blur(8px) saturate(1.5);
  backdrop-filter: blur(8px) saturate(1.5);
  box-shadow: 0 8px 28px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.18); }}
.mc-sec::before {{ content: ""; position: absolute; inset: 0; border-radius: inherit;
  pointer-events: none;
  background: linear-gradient(115deg, rgba(255,255,255,0.07) 0%, transparent 48%); }}
.mc-sec > summary {{ position: relative; cursor: pointer; padding: 13px 18px;
  font-size: 14px; font-weight: 600; letter-spacing: 0.08em; color: #cfd6cf;
  list-style: none; }}
.mc-sec > summary::-webkit-details-marker {{ display: none; }}
.mc-sec > summary::before {{ content: "▸  "; color: var(--gold); }}
.mc-sec[open] > summary::before {{ content: "▾  "; }}
.mc-body {{ position: relative; padding: 0 18px 14px; font-size: 16px;
  color: #a8b3a8; line-height: 1.65; }}
.mc-body p {{ margin: 0 0 12px; }}
.mc-item {{ margin: 12px 0; }}
.mc-tick {{ font-weight: 700; letter-spacing: 0.03em; }}
.mc-tick.stock {{ color: #7dd3fc; }}
.mc-tick.etf {{ color: #c4b5fd; }}
.note.mc-overview {{ font-size: 16px; margin-bottom: 14px; }}
.rchip {{ display: inline-block; font-size: 10px; font-weight: 700;
  letter-spacing: 0.08em; padding: 2px 9px; border-radius: 999px;
  border: 1px solid; vertical-align: 2px; margin-right: 7px; }}
.rchip.buy {{ color: #4ade80; border-color: rgba(74,222,128,0.40);
  background: rgba(74,222,128,0.10); }}
.row.has-blurb {{ cursor: pointer; }}
.row .blurb {{ display: none; grid-column: 1 / -1;
  font-size: 16px;
  border-top: 1px solid rgba(255,255,255,0.07);
  margin-top: 8px; padding: 8px 4px 6px 34px; }}
.row.open .blurb {{ display: block; }}
.row .blurb .mc-what {{ margin-bottom: 5px; }}
.row .blurb .mc-notpicked {{ margin-top: 6px; color: #a8b3a8; }}
.row .blurb .mc-notpicked b {{ color: #e6efe6; font-weight: 600; }}
.chev {{ display: inline-flex; align-items: center; justify-content: center;
  width: 24px; height: 24px; font-size: 13px; line-height: 1; color: #cfd6cf;
  border: 1px solid rgba(255,255,255,0.22); border-radius: 50%;
  margin-left: 9px; vertical-align: 1px;
  transition: transform 0.18s ease, background 0.18s ease; }}
.row.open .chev {{ transform: rotate(90deg);
  background: rgba(255,255,255,0.09); }}
@media (min-width: 701px) {{
  /* EXPAND BUTTON AT THE CARD'S RIGHT END (2026-11-13, Dan's
     directive): on desktop the chevron used to sit right after the
     name, landing mid-card; the conventional trailing spot is the
     far right edge, level with the row's first line. The extra
     right padding keeps the last column clear of the button, and
     the header rows share it so the columns stay aligned. */
  .row {{ padding-right: 54px; }}
  .row .chev {{ position: absolute; right: 15px; top: 27px;
    margin-left: 0; transform: translateY(-50%); }}
  .row.open .chev {{ transform: translateY(-50%) rotate(90deg); }}
}}
.rchip.hold {{ color: #ffd54f; border-color: rgba(255,213,79,0.40);
  background: rgba(255,213,79,0.10); }}
.rchip.sell {{ color: #f87171; border-color: rgba(248,113,113,0.40);
  background: rgba(248,113,113,0.10); }}
.wl-blurb {{ margin: 14px 0; }}
.wl-rate-why {{ color: #8a938a; font-style: italic; }}
.navwrap {{ text-align: center; margin: 2px 0 14px; }}
a.navbtn {{ display: inline-block; font-size: 16px; letter-spacing: 0.05em;
  font-weight: 600; color: #ffd54f; text-decoration: none;
  background:
    linear-gradient(180deg, rgba(255,255,255,0.24) 0%, rgba(255,255,255,0.06) 52%,
      rgba(255,255,255,0) 100%),
    rgba(255,213,79,0.08);
  border: 1px solid rgba(255,213,79,0.35); border-radius: 999px;
  padding: 6px 18px;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.22), 0 2px 10px rgba(0,0,0,0.4); }}
a.navbtn:hover {{ background:
    linear-gradient(180deg, rgba(255,255,255,0.32) 0%, rgba(255,255,255,0.10) 52%,
      rgba(255,255,255,0) 100%),
    rgba(255,213,79,0.14); }}
.mc-nm {{ color: #cfd6cf; font-weight: 600; }}
.mc-what {{ color: #8a938a; }}
.mc-why {{ color: #a8b3a8; }}
@media (max-width: 700px) {{
  h1 {{ font-size: 20px; }}
  .row {{ grid-template-columns: 1fr 1fr; row-gap: 10px; padding: 14px; }}
  /* .row.nocf outranks the plain .row rule above on specificity, so
     fund rows need their own line here or they keep the desktop
     five-track grid on phones (2026-12-04 fix). */
  .row.nocf {{ grid-template-columns: 1fr 1fr; }}
  .row.err {{ grid-template-columns: 1fr 1fr; }}
  .row.head {{ display: none; }}
  .id, .sec {{ grid-column: 1 / -1; }}
  .cell::before, .cf::before, .stab::before {{
    content: attr(data-cap); display: block;
    font-size: 10px; text-transform: uppercase; letter-spacing: 0.08em;
    color: #93a093; margin-bottom: 3px; }}
  /* The Confidence caption is a label, not the value: it must
     not inherit the value's 600 weight (2026-12-06, Dan's
     directive). Every other caption's cell is weight 400
     already, so this one line unboldens only the .cf labels
     (Confidence on stock cards, ETF score on fund cards). */
  .cf::before {{ font-weight: 400; }}
  .cf, .stab {{ text-align: left; font-size: 16px; }}
}}
.mint-table th, .mint-table td {{ text-align: right !important; }}
.mint-table th {{ cursor: pointer; }}
.mint-table tr.pick {{ cursor: pointer; }}
.mint-table tr.pick:hover td {{ background: rgba(255,213,79,0.05); }}
.mint-table .c-rank {{ color: #ffd54f; font-weight: 600; }}
.mint-table.stock .c-tick {{ color: #7dd3fc; font-weight: 700; letter-spacing: 0.03em; }}
.mint-table.etf .c-tick {{ color: #c4b5fd; font-weight: 700; letter-spacing: 0.03em; }}
.mint-table .c-sec {{ color: #a8b3a8; }}
.mint-table td.c-name, .fuse-table td.c-name {{ color: #9ca3af; font-size: 13px;
  font-weight: 400; text-align: right !important; white-space: normal;
  min-width: 110px; max-width: 240px; }}
.mint-table th:nth-child(3), .fuse-table th:nth-child(2) {{
  text-align: right !important; }}
.mint-table .c-ev {{ color: #ffd54f; font-weight: 700; }}
.mint-table tr.detail td {{ text-align: left !important; white-space: normal;
  line-height: 1.55; color: #cfd6cf; }}
.mint-table .detail-name {{ color: #ffd54f; }}
.mint-hint {{ margin: 10px 0 0; }}
.mint-table tr.hm-extra {{ display: none !important; }}
</style></head>
<body>
<h1>Mint <span class="chip">(Chip)</span>{_h1_suffix}</h1>
<div class="tagline">Straight from the Mint.</div>
<div class="subhead">{ _html.escape(meta.get("heading") or "Top picks") }, { _html.escape(now) }</div>
{ '<div class="navwrap"><a class="navbtn" href="index.html">&larr; Mint picks</a></div>' if meta.get("mode") == "watchlist" else '<div class="navwrap"><a class="navbtn" href="watchlist.html">Dan&apos;s watchlist &rarr;</a></div>' }
{rows_html}
{wl_html}
{mc_html}
{hm_html}
{sm_html if meta.get("mode") == "watchlist" else ""}
{about_html}
<script>
document.querySelectorAll('.sortctl').forEach(function(ctl){{
  var pl = document.getElementById(ctl.getAttribute('data-pl'));
  if(!pl) return;
  ctl.querySelectorAll('.sbtn').forEach(function(btn){{
    btn.addEventListener('click', function(){{
      ctl.querySelectorAll('.sbtn').forEach(function(b){{ b.classList.remove('on'); }});
      btn.classList.add('on');
      var k = btn.getAttribute('data-k');
      var rows = Array.prototype.slice.call(pl.querySelectorAll('.row'));
      rows.sort(function(a, b){{
        var va = parseFloat(a.getAttribute('data-' + k));
        var vb = parseFloat(b.getAttribute('data-' + k));
        va = isNaN(va) ? -Infinity : va;
        vb = isNaN(vb) ? -Infinity : vb;
        return vb - va;
      }});
      rows.forEach(function(r, i){{
        pl.appendChild(r);
        var rk = r.querySelector('.rank');
        if(rk) rk.textContent = i + 1;
      }});
      if(pl.id === 'pl2' || pl.id === 'pl3'){{ applyHmLimit(); }}
    }});
  }});
}});
{_wl_sort_js}function applyHmLimit(){{
  ['pl2', 'pl3'].forEach(function(pid){{
    var pl = document.getElementById(pid);
    if(!pl) return;
    var open = pl.classList.contains('showall');
    Array.prototype.forEach.call(pl.querySelectorAll('tr.pick'), function(r, i){{
      var hide = !open && i >= 5;
      r.classList.toggle('hm-extra', hide);
      var d = r.nextElementSibling;
      if(d && d.classList.contains('detail')){{
        d.classList.toggle('hm-extra', hide);
        if(hide) d.style.display = 'none';
      }}
    }});
  }});
}}
applyHmLimit();
document.querySelectorAll('.hm-toggle').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    var pl = document.getElementById(btn.getAttribute('data-pl'));
    if(!pl) return;
    var open = pl.classList.toggle('showall');
    applyHmLimit();
    btn.textContent = open ? 'Show fewer \u2191'
      : 'Show all ' + btn.getAttribute('data-n') + ' \u2193';
  }});
}});
// Expandable pick rows: tap a row to reveal its blurb (delegated, so it
// survives re-sorting). Only rows with a story get the affordance.
document.querySelectorAll('.picklist').forEach(function(pl){{
  pl.addEventListener('click', function(e){{
    var row = e.target.closest ? e.target.closest('.row.has-blurb') : null;
    if(!row || !pl.contains(row)) return;
    row.classList.toggle('open');
  }});
}});
// Picks tables (2026-12-18): tap row expands thesis; header click
// sorts best-first, second click flips; detail rows travel.
document.querySelectorAll('table.mint-table').forEach(function(tbl){{
  tbl.addEventListener('click', function(e){{
    var row = e.target.closest ? e.target.closest('tr.pick') : null;
    if(!row || !tbl.contains(row)) return;
    var d = row.nextElementSibling;
    if(d && d.classList.contains('detail')){{
      d.style.display = d.style.display === 'table-row' ? 'none' : 'table-row';
    }}
  }});
  var ths = tbl.querySelectorAll('tr:first-child th');
  ths.forEach(function(th, ci){{
    th.addEventListener('click', function(){{
      var bestAsc = th.getAttribute('data-best') === 'asc';
      var asc = th.dataset.asc === undefined ? bestAsc : th.dataset.asc === '0';
      ths.forEach(function(o){{ delete o.dataset.asc;
        o.textContent = o.textContent.replace(/ [\u25b2\u25bc]$/, ''); }});
      th.dataset.asc = asc ? '1' : '0';
      th.textContent += asc ? ' \u25b2' : ' \u25bc';
      var pairs = [];
      tbl.querySelectorAll('tr.pick').forEach(function(r){{
        var d = r.nextElementSibling;
        pairs.push([r, d && d.classList.contains('detail') ? d : null]);
      }});
      function val(r){{
        var t = r.children[ci].textContent.trim();
        var rates = {{BUY: 3, HOLD: 2, SELL: 1, TERMINATING: 0}};
        if(t in rates) return rates[t];
        var n = parseFloat(t.replace(/[%$,+]/g, ''));
        return isNaN(n) ? t.toLowerCase() : n;
      }}
      pairs.sort(function(a, b){{
        var x = val(a[0]), y = val(b[0]);
        var c = (typeof x === 'number' && typeof y === 'number')
          ? x - y : String(x).localeCompare(String(y));
        return asc ? c : -c;
      }});
      pairs.forEach(function(p){{
        tbl.appendChild(p[0]);
        if(p[1]) tbl.appendChild(p[1]);
      }});
      if(tbl.id === 'pl2' || tbl.id === 'pl3') applyHmLimit();
    }});
  }});
}});

</script>
</body></html>
"""
    with open(path, "w") as f:
        f.write(html_doc)
    log(f"Chart written: {path}")


# ---------------- News layer: dynamic risk discovery ----------------

def fetch_rss_headlines(query, max_items=30, max_age_days=7):
    """Google News RSS titles for a query, dropping items older than max_age_days.

    Stale items (e.g. a 2025 headline in a 2026 bundle) are worse than useless
    for the world layer — they read as current context."""
    url = f"https://news.google.com/rss/search?q={requests.utils.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    try:
        # requests with a timeout first: feedparser.parse(url) hangs forever
        # on a stalled connection (a hang is not an exception), which can
        # burn the whole cron budget on one query.
        resp = requests.get(url, timeout=15,
                            headers={"User-Agent": "Mozilla/5.0"})
        feed = feedparser.parse(resp.content)
    except Exception:
        return []
    now = datetime.now(timezone.utc)
    out = []
    for e in feed.entries[:max_items]:
        if not hasattr(e, "title"):
            continue
        try:
            pub = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
            if (now - pub).days > max_age_days:
                continue
        except Exception:
            pass  # keep items with unparseable dates
        out.append(e.title)
    return out


def fetch_market_headlines():
    """Recent market headlines from free RSS (shared by rules + LLM layers).

    Generic queries catch whatever is loudest; topical queries guarantee
    coverage of geopolitics, energy, and rates — the things that move markets
    even when they aren't the top story (a 7-month war once surfaced as 4
    vague mentions out of 80 and was missed entirely)."""
    queries = ["stock market", "global economy markets", "wall street",
               "middle east war oil", "oil prices opec",
               "federal reserve interest rates", "inflation cpi report",
               "treasury yields bonds"]
    headlines = []
    for q in queries:
        headlines += fetch_rss_headlines(q, 20)
        time.sleep(0.5)
    # dedupe, keep order
    seen, out = set(), []
    for h in headlines:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out[:120]


def fetch_market_internals(cache=None):
    """Fear/rate gauges for the world layer: VIX and 10Y yield, latest values.

    Gives the researcher a numeric read on market fear and borrowing costs
    every run, independent of what the headlines happen to emphasize.
    Date-partitioned cache: same-day reruns reuse, a new day refetches."""
    if cache is not None:
        hit = cache.get("market_internals")
        if hit:
            return hit
    out = {}
    try:
        # PRICE CACHE (2026-12-02): deliberately NOT routed through
        # price_store. Symbols are indices (^VIX, ^TNX): Stooq does not
        # cover them, the call is Ticker.history (not yf.download), and
        # routing through download_prices would change failure/rounding
        # semantics for two symbols fetched once per run. Left as-is.
        for sym, key in [("^VIX", "vix"), ("^TNX", "tnx_10y")]:
            hist = yf.Ticker(sym).history(period="5d")
            if len(hist):
                out[key] = round(float(hist["Close"].iloc[-1]), 2)
        if out:
            log(f"market internals: {out}")
    except Exception as e:
        log(f"market internals unavailable ({e})")
    if out and cache is not None:
        cache.put("market_internals", out)
    return out


def discover_risk_themes(cache=None):
    """Dynamically discover what's spiking in market news right now.

    No hardcoded events. We look at frequent non-trivial words in recent
    market headlines — whatever is being talked about a lot *right now*
    becomes the risk theme set.
    """
    log("Discovering dynamic risk themes from recent market news...")
    headlines = None
    if cache is not None:
        headlines = cache.get("market_headlines")
    if headlines is None:
        headlines = fetch_market_headlines()
        if cache is not None:
            cache.put("market_headlines", headlines)
    if not headlines:
        log("  no market headlines fetched, skipping theme discovery")
        return []

    words = []
    for h in headlines:
        toks = re.findall(r"[a-z]{4,}", h.lower())
        words += [w for w in toks if w not in STOPWORDS]
    freq = Counter(words)
    # Top frequent unusual words = what's dominating news right now
    themes = [w for w, _ in freq.most_common(25)]
    log(f"  discovered themes: {', '.join(themes[:12])}...")
    return themes


# Foreign exchange tags used to spot ticker collisions across markets.
# IEX = IDEX Corp (NYSE) AND Indian Energy Exchange (NSEI) — headlines about
# the wrong company used to pollute the research evidence.
_FOREIGN_XTAGS = ("NSEI", "NSE", "BSE", "SGX", "HKEX", "LSE", "TSE", "ASX")


def _entity_mismatch(headline, ticker):
    """True if the headline's ticker tag points at a foreign listing.

    Tickers collide across exchanges, so a headline like 'Indian Energy
    Exchange (NSEI:IEX)' is evidence about a different company than the US
    stock with the same ticker. Only fires when the foreign tag actually
    references our ticker, so US headlines are never dropped.
    """
    if not headline or not ticker:
        return False
    hl = str(headline).upper()
    t = str(ticker).upper()
    return any(f"{x}:{t}" in hl for x in _FOREIGN_XTAGS)


def fetch_stock_headlines(ticker, name):
    headlines = []
    # yfinance news (free)
    try:
        news = yf.Ticker(ticker).news or []
        for n in news:
            t = n.get("title") if isinstance(n, dict) else None
            if t:
                headlines.append(t)
    except Exception:
        pass
    # Google News RSS: ticker query AND company-name query. The name query was
    # added because ticker-only search conflates same-ticker foreign companies
    # (e.g. IEX -> Indian Energy Exchange headlines).
    headlines += fetch_rss_headlines(f"{ticker} stock", 12)
    if name:
        headlines += fetch_rss_headlines(f'"{name}" stock', 12)
    # drop foreign-entity mismatches, then dedupe, keep order
    dropped = [h for h in headlines if _entity_mismatch(h, ticker)]
    if dropped:
        log(f"news: entity filter dropped {len(dropped)} foreign-ticker "
            f"headlines for {ticker}")
    seen, out = set(), []
    for h in headlines:
        if h not in seen and h not in dropped:
            seen.add(h)
            out.append(h)
    return out[:20]


def news_risk_penalty(headlines, risk_themes):
    """0..1 penalty: higher = more event/negative-news exposure right now."""
    if not headlines:
        return 0.3  # unknown = mild penalty, don't blindly trust
    text = " ".join(headlines).lower()
    # 1) overlap with dynamically discovered market themes
    overlap = sum(1 for th in risk_themes if th in text)
    theme_score = min(overlap / 5.0, 1.0)  # 5+ theme hits = max
    # 2) negative tone ratio (generic words, not event-specific)
    neg_hits = sum(1 for h in headlines if any(w in h.lower() for w in NEGATIVE_WORDS))
    neg_ratio = neg_hits / max(len(headlines), 1)
    return float(0.5 * theme_score + 0.5 * min(neg_ratio * 2, 1.0))


def positive_news_score(headlines):
    """0..1 score: higher = more fundamental good-news in today's headlines.

    Mirrors news_risk_penalty but for upgrades: only counts POSITIVE_WORDS
    (earnings beats, raised guidance, contract wins, approvals) — not
    analyst chatter. Used to invalidate a stale carried assessment when
    real good news breaks, so the researcher re-evaluates promptly.
    """
    if not headlines:
        return 0.0
    pos_hits = sum(1 for h in headlines
                   if any(w in h.lower() for w in POSITIVE_WORDS))
    pos_ratio = pos_hits / max(len(headlines), 1)
    return float(min(pos_ratio * 2, 1.0))


def fetch_headlines_threaded(tickers_names, cache=None, workers=6,
                             label="headlines"):
    """Fetch headlines for (ticker, name) pairs concurrently.

    Cache hits skip the network entirely. 6 workers keeps us friendly to
    Yahoo/RSS (each RSS call has its own 15s timeout; a hung feed can't
    stall the pool). Cache puts are atomic per-key, so concurrent writes
    are safe. Returns dict ticker -> headlines list.
    """
    from concurrent.futures import ThreadPoolExecutor
    out, todo = {}, []
    for t, name in tickers_names:
        h = cache.get(f"news_{t}") if cache is not None else None
        if h is not None:
            out[t] = h
        else:
            todo.append((t, name))
    if not todo:
        return out
    log(f"Fetching {label} for {len(todo)} tickers "
        f"({workers} threads, {len(tickers_names) - len(todo)} cached)...")

    def _fetch(tn):
        t, name = tn
        try:
            h = fetch_stock_headlines(t, name)
        except Exception as e:
            log(f"headlines: {t} fetch failed ({e})")
            h = []
        if cache is not None:
            try:
                cache.put(f"news_{t}", h)
            except Exception as e:
                log(f"headlines: cache put {t} failed ({e})")
        return t, h

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for t, h in ex.map(_fetch, todo):
            done += 1
            if done % 25 == 0:
                log(f"  {label} {done}/{len(todo)}...")
            out[t] = h
    return out


def apply_news_adjustment(df, risk_themes, top_k=50, cache=None, w_outlier=1.0):
    log(f"Fetching stock news for top {min(top_k, len(df))} scorers...")
    candidates = df.head(top_k)
    _hl = fetch_headlines_threaded(
        [(r["ticker"], r["name"]) for _, r in candidates.iterrows()],
        cache=cache, label="news")
    penalties, news_counts, samples = [], [], []
    for _, r in candidates.iterrows():
        headlines = _hl.get(r["ticker"], [])
        pen = news_risk_penalty(headlines, risk_themes)
        penalties.append(pen)
        news_counts.append(len(headlines))
        samples.append("; ".join(headlines[:2]))
    candidates = candidates.copy()
    candidates["news_penalty"] = penalties
    candidates["news_count"] = news_counts
    candidates["news_sample"] = samples
    # Adjust: penalize high news-risk names; winsorized base + outlier*event
    # interaction (same SBLK logic as the LLM path, news_penalty as dep proxy)
    base = candidates["base_w"] if "base_w" in candidates.columns else candidates["base_score"]
    if "base_cap" in candidates.columns:
        cap = pd.to_numeric(candidates["base_cap"], errors="coerce")
    else:
        cap = pd.Series(candidates.attrs.get("base_cap", float("inf")), index=candidates.index)
    excess = (candidates["base_score"] - cap).clip(lower=0).fillna(0)
    candidates["adj_score"] = (base - 1.2 * candidates["news_penalty"]
                               - w_outlier * excess * candidates["news_penalty"])
    return candidates.sort_values("adj_score", ascending=False)


def _ev_of(r):
    """Expected value as a float; NaN sorts as -inf so it never wins a tiebreak."""
    try:
        v = float(r.get("est_next_1y", float("nan")))
        return v if v == v else float("-inf")
    except Exception:
        return float("-inf")


# ---------------- ETF holdings-overlap dedupe ----------------
# A second wrapper on the same theme is redundancy, not diversification.
# The category cap can't see this (CIBR and BUG are both "Technology" but the
# real issue is they hold the same stocks). Pairwise top-10 holdings overlap
# above --max-etf-overlap keeps only the higher-EV fund.
_ETF_HOLDINGS_CACHE = "etf_holdings_cache.json"
_ETF_HOLDINGS_TTL_DAYS = 7


def _etf_holdings_cache_load():
    import json as _json
    try:
        return _json.load(open(_ETF_HOLDINGS_CACHE))
    except Exception:
        return {}


def etf_top_holdings(ticker):
    """Top-10 holdings {symbol: weight} for an ETF, 7-day file-cached."""
    import json as _json
    cache = _etf_holdings_cache_load()
    today = datetime.now().date().isoformat()
    hit = cache.get(ticker)
    if hit:
        try:
            age = (datetime.now().date() -
                   datetime.fromisoformat(hit["date"]).date()).days
            if age <= _ETF_HOLDINGS_TTL_DAYS:
                return {k: float(v) for k, v in hit["holdings"].items()}
        except Exception:
            pass
    try:
        th = yf.Ticker(ticker).funds_data.top_holdings
        if th is None or not len(th):
            log(f"etf overlap: holdings unavailable for {ticker} "
                f"(no data) — pair skipped")
            return {}
        col = ("Holding Percent" if "Holding Percent" in th.columns
               else th.columns[-1])
        holds = {str(s).upper(): float(w)
                 for s, w in zip(th.index, th[col])}
    except Exception as e:
        log(f"etf overlap: holdings unavailable for {ticker} ({e}) — "
            f"pair skipped")
        return {}
    cache[ticker] = {"date": today, "holdings": holds}
    try:
        _json.dump(cache, open(_ETF_HOLDINGS_CACHE, "w"))
    except Exception:
        pass
    return holds


def holdings_overlap(h1, h2):
    """Sum of min weights over common holdings (0..~1)."""
    return sum(min(h1[s], h2[s]) for s in set(h1) & set(h2))


def repair_etf_overlap(selected, pool, max_overlap=0.30, cap=2,
                       min_score=0.0, veto_dep=None, order_key=None):
    """Enforce the holdings-overlap cap on the SELECTED ETF portfolio.

    While any two picks overlap above max_overlap (top-10 holdings), evict
    the lower-EV one and refill the slot from eligible candidates that
    neither breach the category cap nor overlap a survivor. A pre-selection
    filter can't do this correctly: it drops funds for overlapping a
    'winner' that may never make the chart (e.g. SOXQ/TTEQ were excluded
    for overlapping SMH, which then lost the Technology cap).

    order_key (ETF RANKER, 2026-12-06): when given, a row -> float
    function (higher = stronger) used INSTEAD of est_next_1y for the
    eviction choice, and the refill walks the pool by its ranker_order
    column. The daily fund walk passes it when the ranker is active;
    every other caller gets the historical EV behavior and wording.
    """
    global _LAST_OVERLAP_DROPS, _ETF_OVERLAP_KEYED
    _LAST_OVERLAP_DROPS = {}
    _ETF_OVERLAP_KEYED = order_key is not None
    sel = selected.copy().reset_index(drop=True)
    if len(sel) < 2:
        return sel

    def _ev(r):
        if order_key is not None:
            try:
                return float(order_key(r))
            except Exception:
                return float("-inf")
        try:
            return float(r["est_next_1y"])
        except Exception:
            return float("-inf")

    def _dep_ok(v):
        if veto_dep is None:
            return True
        try:
            return not (float(v) > veto_dep)
        except Exception:
            return True

    evicted = set()
    while len(sel) >= 2:
        tickers = list(sel["ticker"])
        holds = {t: etf_top_holdings(t) for t in tickers}
        ev = {t: _ev(sel.loc[sel["ticker"] == t].iloc[0]) for t in tickers}
        pairs = []
        for i in range(len(tickers)):
            for j in range(i + 1, len(tickers)):
                a, b = tickers[i], tickers[j]
                if not holds[a] or not holds[b]:
                    continue
                ov = holdings_overlap(holds[a], holds[b])
                if ov > max_overlap:
                    pairs.append((ov, a, b))
        if not pairs:
            break
        pairs.sort(reverse=True)
        ov, a, b = pairs[0]
        loser = a if ev[a] < ev[b] else b
        winner = b if loser == a else a
        lrow = sel.loc[sel["ticker"] == loser].iloc[0]
        _LAST_OVERLAP_DROPS[loser] = (winner, ov)
        if order_key is not None:
            log(f"etf overlap repair: {loser} overlaps selected {winner} {ov:.0%} "
                f"(top-10 holdings) > {max_overlap:.0%} — evicting lower "
                f"ranker priority ({ev[loser]:+.2f} vs {ev[winner]:+.2f})")
        else:
            log(f"etf overlap repair: {loser} overlaps selected {winner} {ov:.0%} "
                f"(top-10 holdings) > {max_overlap:.0%} — evicting lower EV "
                f"({ev[loser]:+.1%} vs {ev[winner]:+.1%})")
        # idempotent: the two-pass Phase B reruns this repair, so skip
        # losers already recorded today
        if loser not in _ledger_seen_today(REJECTED_LEDGER, "rejected"):
            _rev = {
                "event": "rejected", "ticker": loser, "kind": "etf",
                "name": str(lrow.get("name", "")),
                # W-3 PRICE (wiring audit, 2026-12-05): the run's
                # own last close from the price store, as in
                # record_picks_ledger -- was a hard-coded None.
                "price": _run_close_price(loser),
                "reason": (f"etf holdings overlap {ov:.0%} with selected {winner} "
                           f"> {max_overlap:.0%} "
                           f"({'lower ranker priority' if order_key is not None else 'lower EV'})"),
                "est_next_1y": round(ev[loser], 4),
                "dep": _safe(lrow.get("llm_event_dependence")),
                "cont": _safe(lrow.get("llm_continuation")),
                "conf": _safe(lrow.get("llm_confidence")),
            }
            if bool(lrow.get("dep_capped")):
                _rev["dep_capped"] = True
            ledger_append(REJECTED_LEDGER, _rev)
        evicted.add(loser)
        sel = sel[sel["ticker"] != loser].reset_index(drop=True)
        # refill the freed slot: same hard gates as selection, plus the
        # category cap against survivors and no overlap with survivors
        counts = (Counter(_etf_theme_of(_etf_category_of(r))
                          for _, r in sel.iterrows())
                  if len(sel) else Counter())
        cands = pool[~pool["ticker"].isin(set(sel["ticker"]) | evicted)].copy()
        cands = cands[cands["final_score"] >= min_score]
        if "llm_event_dependence" in cands.columns or "dep_used" in cands.columns:
            # astype(bool): an empty map() yields an object-dtype Series,
            # which pandas would read as a (zero-width) column selector
            cands = cands[cands.apply(
                lambda r: _dep_ok(_dep_used_of(r)), axis=1).astype(bool)]
        cands = cands[cands.apply(
            lambda r: counts.get(_etf_theme_of(_etf_category_of(r)), 0) < cap,
            axis=1).astype(bool)]
        surv_holds = {t: etf_top_holdings(t) for t in sel["ticker"]}

        def _clear(r):
            hh = etf_top_holdings(str(r["ticker"]))
            if not hh:
                return True
            return all(holdings_overlap(hh, surv_holds[t]) <= max_overlap
                       for t in surv_holds if surv_holds[t])

        if not cands.empty:
            cands = cands[cands.apply(_clear, axis=1)]
        if cands.empty:
            log("etf overlap repair: no eligible refill — slot left empty")
            continue
        cands = cands.copy()
        cands["_newcat"] = (~cands["sector"].isin(set(counts))).astype(int)
        if order_key is not None and "ranker_order" in cands.columns:
            cands = cands.sort_values(["_newcat", "ranker_order"],
                                      ascending=[False, True],
                                      na_position="last")
        else:
            cands = cands.sort_values(["_newcat", "est_next_1y"],
                                      ascending=[False, False])
        add = cands.iloc[0:1].copy()
        add["pick_pass"] = 3
        if order_key is not None:
            log(f"etf overlap repair: refill +{add['ticker'].tolist()} "
                f"(rank {int(_safe(add.iloc[0].get('ranker_order')) or 0)})")
        else:
            log(f"etf overlap repair: refill +{add['ticker'].tolist()} "
                f"(ev={_ev(add.iloc[0]):+.1%})")
        sel = pd.concat([sel, add.drop(columns=["_newcat"], errors="ignore")],
                        ignore_index=True)
    return sel


def fetch_pick_summaries(tickers, path="business_summaries.json", workers=6):
    """One-line business descriptions for picks (market-chat grounding).

    Fetches longBusinessSummary via yfinance (threaded); the researcher
    condenses each to one plain line. Failures leave that ticker blank
    (never fatal). Already-cached tickers are skipped, so reruns are free."""
    import json as _json
    from concurrent.futures import ThreadPoolExecutor
    out = {}
    try:
        out = _json.load(open(path))
    except Exception:
        out = {}
    missing = [t for t in tickers if not out.get(t, {}).get("summary")]
    if not missing:
        return

    def fetch(t):
        try:
            info = yf.Ticker(str(t)).info or {}
            s = info.get("longBusinessSummary") or ""
            return t, {"name": info.get("longName") or info.get("shortName") or t,
                       "summary": s[:700]}
        except Exception as e:
            log(f"pick summaries: {t} unavailable ({e})")
            return t, {"name": t, "summary": ""}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for t, entry in ex.map(fetch, missing):
            out[t] = entry
    # Locked read-merge-write with atomic replace: the daily and watchlist
    # runs can overlap (14:16 vs 14:45 crons) and both update this file —
    # without a lock the last writer silently drops the other's additions;
    # without atomic replace a crash mid-write corrupts it for everyone.
    try:
        import fcntl
        lock_path = path + ".lock"
        with open(lock_path, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                with open(path) as f:
                    current = _json.load(f)
            except Exception:
                current = {}
            current.update(out)
            tmp = path + f".tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                _json.dump(current, f, indent=1)
            os.replace(tmp, path)
        log(f"pick summaries: {path} ({len(current)} tickers)")
    except Exception as e:
        log(f"pick summaries: could not write ({e})")


def enforce_etf_tier2_cap(selected, pool, cap=2, min_score=0.0,
                          veto_dep=None, max_tier2=ETF_TIER2_MAX_PICKS):
    """Cap tier-2 (proven-strength lane) names in the SELECTED ETF
    portfolio at max_tier2: evict the lowest-EV excess tier-2 picks and
    refill from tier-1 candidates that respect the category cap and the
    holdings-overlap cap against survivors. Evicted names are recorded
    in _ETF_TIER2_CAPPED so frames/ledgers state the real reason.
    Since 2026-11-06 late max_tier2 is None (Dan removed the one-strike
    slot cap): the function then returns the selection unchanged."""
    sel = selected.copy().reset_index(drop=True)
    if not len(sel) or max_tier2 is None:
        return sel

    def _tier(r):
        t, _w = _etf_tier_of(r)
        return t

    def _ev(r):
        try:
            return float(r["est_next_1y"])
        except Exception:
            return float("-inf")

    tier2_picks = [str(r["ticker"]) for _, r in sel.iterrows()
                   if str(r["ticker"]) in _ETF_TIER2]
    if len(tier2_picks) <= max_tier2:
        return sel
    ev_of = {str(r["ticker"]): _ev(r) for _, r in sel.iterrows()}
    excess = sorted(tier2_picks, key=lambda t: ev_of[t],
                    reverse=True)[max_tier2:]
    for t in excess:
        _ETF_TIER2_CAPPED[t] = (
            f"tier-2 slot cap ({max_tier2} proven-strength picks max)")
        log(f"etf tier-2 cap: evicting {t} (EV {ev_of[t]:+.1%}) — "
            f"{len(tier2_picks)} tier-2 picks > cap {max_tier2}")
    sel = sel[~sel["ticker"].astype(str).isin(set(excess))]
    sel = sel.reset_index(drop=True)
    # refill from tier-1 pool candidates, category cap + overlap safe
    need = len(selected) - len(sel)
    if need > 0 and pool is not None and len(pool):
        taken = set(sel["ticker"].astype(str)) | set(excess)
        counts = Counter(sel["sector"]) if len(sel) else Counter()
        surv_holds = {str(r["ticker"]): etf_top_holdings(str(r["ticker"]))
                      for _, r in sel.iterrows()}
        cand = []
        for _, r in pool.iterrows():
            t = str(r["ticker"])
            if t in taken or _tier(r) != 1:
                continue
            if counts.get(str(r.get("sector", "")), 0) >= cap:
                continue
            h = etf_top_holdings(t)
            if h and any(sv and holdings_overlap(h, sv) > 0.30
                         for sv in surv_holds.values()):
                continue
            cand.append(r)
        if cand:
            cdf = pd.DataFrame(cand)
            fill = pick_top_with_sector_cap(
                cdf, n=need, max_per_sector=cap, min_score=min_score,
                veto_dep=veto_dep, initial_counts=counts)
            if len(fill):
                fill = fill.copy()
                fill["pick_pass"] = 3
                log(f"etf tier-2 cap refill: "
                    f"{fill['ticker'].astype(str).tolist()}")
                sel = pd.concat([sel, fill], ignore_index=True)
    return sel


def _reader_strike(s):
    """One internal risk-strike label in plain words for a new reader."""
    s = str(s).strip()
    m = re.match(r"earnings in (\d+)d$", s)
    if m:
        d = int(m.group(1))
        if d <= 0:
            return "earnings report due today"
        if d == 1:
            return "earnings report due tomorrow"
        return f"earnings report due in {d} days"
    m = re.match(r"6m run ([+-]?\d+)%", s)
    if m:
        return f"up {m.group(1)}% in six months"
    if s.startswith("implied upside"):
        return "analyst price targets sit below today's price"
    m = re.match(r"dep [\d.]+(?: > [\d.]+)?(?: \((.+)\))?$", s)
    if m:
        if m.group(1):
            return f"its outlook leans heavily on {m.group(1)}"
        return "its outlook leans heavily on a single event"
    m = re.match(r"max drawdown (-?\d+)%", s)
    if m:
        return f"a past slide of {m.group(1).lstrip('-')}%"
    if s.startswith("drawdown frequency"):
        return "deep slides happen often"
    return s


def _ranker_active_now():
    """True when this process's fund selection ran on the ETF ranker
    ordering (2026-12-06). Reader-reason wording only: a fund that lost
    on ranker order must not be told it lost on score."""
    try:
        return bool(_ETF_RANKER_RUN
                    and _ETF_RANKER_RUN.get("ranker_status") == "active")
    except Exception:
        return False


def _reader_reason(raw, kind=""):
    """Translate an internal honorable-mention reason into plain words
    a first-time reader understands (2026-11-13, Dan's directive: the
    'Why not picked' line on the page must not read like system logs).
    The generation sites keep their precise internal strings for the
    run log; this renders the reader version. It is applied when the
    mentions are built AND again when the chart is baked, so a
    rerender of an older frame also reads plainly. Anything
    unrecognized passes through unchanged; never raises."""
    try:
        s = str(raw or "").strip()
        if not s:
            return s
        m = re.match(r"risk-flag gate \((\d+) strikes: (.+)\)$", s)
        if m:
            bits = [_reader_strike(x) for x in m.group(2).split(", ")]
            return (f"Kept out by {m.group(1)} risk flags "
                    f"({'; '.join(bits)}). "
                    f"A pick may carry at most one.")
        m = re.match(r"stability ([^,]+), below the B-or-better pick "
                     r"bar$", s)
        if m:
            return (f"Its record is too uneven for a pick (stability "
                    f"grade {m.group(1)}). Picks need a steadier "
                    f"record, grade B or better.")
        m = re.match(r"expected-return rank (\d+) of (\d+) eligible", s)
        if m:
            return (f"Passed every quality and risk check, but the "
                    f"pick slots go to the highest expected returns, "
                    f"and this one ranked {m.group(1)} of "
                    f"{m.group(2)} on that measure.")
        m = re.match(r"offense rank (\d+) of (\d+) eligible", s)
        if m:
            return (f"Passed every quality and risk check, but the "
                    f"pick slots go to the strongest recent price "
                    f"runs, and this one ranked {m.group(1)} of "
                    f"{m.group(2)} on that run.")
        m = re.match(r"stock eligibility gate \((.+)\)$", s)
        if m:
            bits = []
            for part in m.group(1).split(", "):
                if part.startswith("implied upside"):
                    bits.append("analyst price targets sit below "
                                "today's price")
                elif part.startswith("dep "):
                    _dm = re.match(r"dep [\d.]+(?: \((.+)\))?$", part)
                    if _dm and _dm.group(1):
                        bits.append("too much of its outlook rides on "
                                    f"{_dm.group(1)}")
                    else:
                        bits.append("too much of its outlook rides on a "
                                    "single event")
                elif part.startswith("earnings yield"):
                    bits.append("its earnings are slightly negative "
                                "for its size, a pattern that has "
                                "historically flagged fragile picks")
                elif part.startswith("cash "):
                    bits.append("it keeps an unusually large share "
                                "of its assets in cash, a pattern "
                                "that has historically flagged "
                                "fragile picks")
                elif part.startswith("debt "):
                    bits.append("it carries almost no debt, a "
                                "pattern that has historically "
                                "flagged fragile picks")
                elif part.startswith("net income yield"):
                    bits.append("its bottom-line profit is near "
                                "zero for its size, a pattern that "
                                "has historically flagged fragile "
                                "picks")
                else:
                    bits.append(part)
            return "Not eligible for a pick: " + "; ".join(bits) + "."
        m = re.match(r"etf eligibility gate \((.+)\)$", s)
        if m:
            w = m.group(1)
            if w.startswith("benchmark fund"):
                bm = re.search(r"benchmark fund (\S+)", w)
                return (f"{bm.group(1) if bm else 'This fund'} is the "
                        f"benchmark the funds are measured against, "
                        f"so it is never itself a pick.")
            if w.startswith("insufficient data"):
                return ("There is not enough data to confirm it "
                        "passes the risk checks, so it is not picked.")
            if w.startswith("liquidation announced"):
                return ("This fund has announced it will close "
                        "and return its cash to holders, so it is "
                        "not picked.")
            mm = re.match(r"(\d+) strikes: (.+)$", w)
            if mm:
                bits = [_reader_strike(x)
                        for x in mm.group(2).split("; ")]
                return (f"Barred by {mm.group(1)} risk flags "
                        f"({'; '.join(bits)}). A fund with two or "
                        f"more flags is not picked.")
            return "Not eligible for a pick under the fund safety rules."
        if s.startswith("volatility budget"):
            return ("Its price swings are among the wildest of the "
                    "finalists, and the pick rules leave the wildest "
                    "movers out.")
        m = re.match(r"tier-2 slot cap \((\d+)", s)
        if m:
            return (f"It carries one risk flag, and the "
                    f"{m.group(1)} pick slots allowed for one-flag "
                    f"funds were taken by higher-ranked funds.")
        m = re.match(r"overlaps (\S+) \((\d+)%\)", s)
        if m:
            if "higher-ranked" in s:
                return (f"It holds much the same stocks as {m.group(1)} "
                        f"({m.group(2)}% overlap), so the fund ranked "
                        f"ahead of it was kept.")
            return (f"It holds much the same stocks as {m.group(1)} "
                    f"({m.group(2)}% overlap), so the higher-ranked "
                    f"fund was kept.")
        m = re.match(r"(.+) cap full$", s)
        if m:
            return (f"The list already holds 2 picks in its group "
                    f"({m.group(1)}), which is the limit.")
        m = re.match(r"etf score floor \(score ([\d.]+) below the "
                     r"50 pick minimum\)$", s)
        if m:
            return (f"Its ETF Score is {m.group(1)}, below the 50 "
                    f"a fund needs to be picked.")
        m = re.match(r"quality floor \(final score ([+-][\d.]+) "
                     r"below the pick minimum\)$", s)
        if m:
            return ("It cleared the return bar, but a pick also "
                    "needs a minimum combined quality score, and "
                    "this one scored below that line.")
        m = re.match(r"fund rank (\d+) of (\d+) eligible", s)
        if m:
            if _ranker_active_now():
                return (f"Passed every quality and risk check, but "
                        f"the pick slots go to the funds ranked "
                        f"highest on expected return and blowup "
                        f"risk, and this one ranked {m.group(1)} of "
                        f"{m.group(2)} on that ranking.")
            return (f"Passed every quality and risk check, but the "
                    f"pick slots go to the highest ETF Scores, and "
                    f"this one ranked {m.group(1)} of {m.group(2)} "
                    f"on score.")
        if s == "lower expected value than picks":
            if str(kind) == "etf":
                if _ranker_active_now():
                    return ("Passed the checks, but the pick slots "
                            "went to funds ranked ahead of it on "
                            "expected return and blowup risk.")
                return ("A solid score, but other funds scored higher "
                        "for the pick slots.")
            return ("Passed the checks, but other finalists ranked "
                    "ahead of it for the pick slots.")
        return s
    except Exception:
        return str(raw or "")


# HM REASON ENRICHMENT (2026-12-09, Dan's expanded standard): every
# honorable-mention 'Why not picked' must state the exact binding
# reason WITH its numbers -- the named event/driver behind an
# event-risk flag with the dependence score vs its 0.30 line and the
# exact past-slide %, a score/floor figure vs its threshold, the
# actual picks holding capped sector/theme slots, and for outranked
# names the rank, the name's own figure, and the ticker + figure of
# the lowest pick that beat it. _reader_reason translates the
# internal reason string but cannot invent numbers it does not
# carry; this enrichment pass runs after it, with the row's own
# frame numbers and the pick slate in hand, in BOTH places reasons
# are baked: honorable_mentions() at generation time and
# run_rerender() (which rebuilds the ctx from the frame rows).
# Display only: it rewrites reason text and nothing else, and any
# number it cannot source from the row/slate is left unstated
# rather than invented (fail-soft, never raises).

def _hm_ctx_from_picks(pick_rows, preds=None):
    """Enrichment ctx from the pick slate: cap holders per
    (kind, group), the lowest stock pick by expected return, and
    the lowest fund pick by ranker predicted index."""
    cap_holders = {}
    stock_cut = None
    fund_cut = None
    for r in pick_rows:
        try:
            kind = str(r.get("kind", ""))
            t = str(r.get("ticker"))
            est = _safe(r.get("est_next_1y"))
            try:
                group = _cap_key_of(r)
            except Exception:
                group = str(r.get("sector") or "")
            if kind == "etf":
                fig = (f"ETF Score {est:.1f}" if est is not None
                       else "")
            else:
                fig = f"{est:+.2%}" if est is not None else ""
            cap_holders.setdefault((kind, group), []).append((t, fig))
            if kind != "etf" and est is not None and (
                    stock_cut is None or est < stock_cut[1]):
                stock_cut = (t, est)
            if kind == "etf":
                pred = _safe(r.get("ranker_pred_ret"))
                if pred is None and preds:
                    _p = preds.get(t)
                    pred = (_safe(_p.get("pred_rel_ret"))
                            if isinstance(_p, dict) else _safe(_p))
                if pred is not None:
                    _idx = 100.0 * (1.0 + float(pred))
                    if fund_cut is None or _idx < fund_cut[1]:
                        fund_cut = (t, _idx)
        except Exception:
            continue
    return {"cap_holders": cap_holders, "stock_cutoff": stock_cut,
            "fund_cutoff": fund_cut, "score_floor_min": None}


def _hm_row_ctx(r, preds=None):
    """The per-mention numbers the enrichment may print, sourced
    from the mention's own row (generation DataFrame row or frame
    row dict -- both carry these fields)."""
    t = str(r.get("ticker") or "")
    pred = _safe(r.get("ranker_pred_ret"))
    if pred is None and preds:
        _p = preds.get(t)
        pred = (_safe(_p.get("pred_rel_ret"))
                if isinstance(_p, dict) else _safe(_p))
    dep = _safe(r.get("dep_used"))
    if dep is None:
        dep = _safe(r.get("dep"))
    if dep is None:
        dep = _safe(r.get("llm_event_dependence"))
    if not _dep_event_of(r):
        _raw_de = r.get("dep_event")
        if isinstance(_raw_de, str) and _raw_de.strip():
            _de_override = _dep_event_of({"llm_dep_event": _raw_de})
        else:
            _de_override = ""
    else:
        _de_override = _dep_event_of(r)
    return {"kind": str(r.get("kind", "")),
            "est_next_1y": _safe(r.get("est_next_1y")),
            "ranker_pred_ret": pred,
            "dep": dep,
            "dep_event": _de_override,
            "maxdd": _safe(r.get("maxdd")),
            "vol60": _safe(r.get("vol60")),
            "dd_freq": _safe(r.get("dd_freq")),
            "implied_upside": _safe(r.get("implied_upside")),
            "final_score": _safe(r.get("final_score"))}


def _hm_enrich_reason(text, row, ctx):
    """Rewrite one reader reason to Dan's expanded standard using
    the row + slate ctx. Unrecognized or already-exact text passes
    through unchanged; never raises."""
    try:
        s = str(text or "").strip()
        if not s or not isinstance(row, dict) or not isinstance(ctx, dict):
            return s
        kind = row.get("kind", "")
        # Normalize cap reasons baked by older rerenders, which used
        # em dashes against reader-copy style.
        s = re.sub(r"(\([^)]+\)) \u2014 (.+) \u2014 which is the limit\.$",
                   r"\1: \2, which is the limit.", s)
        # --- sector / theme cap: name the picks holding the slots ---
        m = re.match(r"The list already holds 2 picks in its group "
                     r"\((.+)\), which is the limit\.$", s)
        if m:
            holders = (ctx.get("cap_holders") or {}).get(
                (kind, m.group(1))) or []
            if holders:
                _names = " and ".join(
                    f"{t} ({fig})" if fig else t for t, fig in holders)
                return (f"The list already holds 2 picks in its group "
                        f"({m.group(1)}): {_names}, which "
                        f"is the limit.")
            return s
        # --- outranked stocks: rank + own figure + cutoff pick ---
        m = re.match(r"(Passed every quality and risk check, but the "
                     r"pick slots go to the highest expected returns, "
                     r"and this one ranked \d+ of \d+ on that "
                     r"measure\.)$", s)
        if m:
            own, cut = row.get("est_next_1y"), ctx.get("stock_cutoff")
            if own is not None and cut:
                return (f"{m.group(1)} Its expected return is "
                        f"{own:+.2%}; the lowest pick, {cut[0]}, came "
                        f"in at {cut[1]:+.2%}.")
            return s
        # --- outranked funds: rank + own index + cutoff pick ---
        m = re.match(r"(Passed every quality and risk check, but the "
                     r"pick slots go to the funds ranked highest on "
                     r"expected return and blowup risk, and this one "
                     r"ranked \d+ of \d+ on that ranking\.)$", s)
        if m:
            pred, cut = row.get("ranker_pred_ret"), ctx.get("fund_cutoff")
            if pred is not None and cut:
                return (f"{m.group(1)} Its ranked-return index is "
                        f"{100.0 * (1.0 + float(pred)):.1f}; the "
                        f"lowest pick, {cut[0]}, came in at "
                        f"{cut[1]:.1f}.")
            return s
        # --- risk flags (fund gate + stock gate wrappers) ---
        m = re.match(r"(Barred by|Kept out by) (\d+) risk flags "
                     r"\((.*)\)\. (.+)$", s)
        if m:
            dep, ev = row.get("dep"), row.get("dep_event")
            mdd, ddf = row.get("maxdd"), row.get("dd_freq")
            iu = row.get("implied_upside")
            bits = []
            for bit in m.group(3).split("; "):
                if bit.startswith("its outlook leans heavily on"):
                    if dep is not None and ev:
                        bit = (f"its outlook leans heavily on {ev} "
                               f"(dependence {dep:.2f}, above the "
                               f"0.30 line)")
                    elif dep is not None:
                        bit = (f"{bit} (dependence {dep:.2f}, above "
                               f"the 0.30 line)")
                elif bit.startswith("a past slide of") and mdd is not None:
                    bit = f"a past slide of {abs(float(mdd)):.2%}"
                elif bit.startswith("deep slides happen often") \
                        and ddf is not None:
                    bit = (f"deep slides happen often (frequency "
                           f"{float(ddf):.2f}, above the 0.05 line)")
                elif bit.startswith("analyst price targets sit below") \
                        and iu is not None:
                    bit = f"{bit} ({float(iu):+.1%})"
                bits.append(bit)
            return (f"{m.group(1)} {m.group(2)} risk flags "
                    f"({'; '.join(bits)}). {m.group(4)}")
        # --- stock eligibility gate dep bit ---
        if "too much of its outlook rides on a single event" in s:
            dep, ev = row.get("dep"), row.get("dep_event")
            if ev:
                s = s.replace(
                    "too much of its outlook rides on a single event",
                    f"too much of its outlook rides on {ev}"
                    + (f" (dependence {dep:.2f})" if dep is not None
                       else ""))
            elif dep is not None:
                s = s.replace(
                    "too much of its outlook rides on a single event",
                    f"too much of its outlook rides on a single event "
                    f"(dependence {dep:.2f})")
            return s
        # --- stability bar: grade + the numbers driving it ---
        m = re.match(r"Its record is too uneven for a pick \(stability "
                     r"grade (\w+)\)\. Picks need a steadier record, "
                     r"grade B or better\.$", s)
        if m:
            vol, mdd = row.get("vol60"), row.get("maxdd")
            if vol is not None and mdd is not None:
                return (f"Its record is too uneven for a pick "
                        f"(stability grade {m.group(1)}: volatility "
                        f"{float(vol):.1%}, worst past slide "
                        f"{abs(float(mdd)):.1%}). Picks need a "
                        f"steadier record, grade B or better.")
            return s
        # --- quality floor: the name's score vs the minimum ---
        if s.startswith("It cleared the return bar, but a pick also "
                        "needs a minimum combined quality score"):
            fs = row.get("final_score")
            if fs is not None:
                _min = ctx.get("score_floor_min")
                _tail = (f", below the pick minimum of {_min:+.2f}."
                         if _min is not None else
                         ", below the pick minimum.")
                return ("It cleared the return bar, but a pick also "
                        "needs a minimum combined quality score, and "
                        f"this one scored {fs:+.2f}{_tail}")
            return s
        return s
    except Exception:
        return str(text or "")


def honorable_mentions(ranked, final, args, top_k=10):
    """Near-miss table: researched names that cleared the EV floor but didn't
    make the chart — alternatives worth a look, each with the reason it
    missed (overlap, cap, or final-score order). Selected PER KIND
    (2026-11-11 split): the top top_k stocks by expected return and
    the top top_k funds by ETF score, stocks first, each sorted by
    EV descending — one combined list under the redesigned scales
    was all stocks, so no fund could ever appear.
    HM SECTOR CAP (2026-11-23, Dan's directive): top_k drops 15 -> 10
    per kind, and each kind's mention list is walked down the EV
    ranking under the same per-group cap the picks use (2 per sector
    for stocks, 2 per theme for funds, grouped by _cap_key_of): a
    name takes a mention seat only while its group holds fewer than
    2 seats in the mention list itself. The uncapped lists were
    dominated by a few sectors/themes. If the cap leaves fewer than
    top_k names, seats stay empty — the cap is never broken to
    fill."""
    if ranked is None or ranked.empty or final is None:
        return []
    if "est_next_1y" not in ranked.columns:
        # pick_final enriches a copy via add_research_columns; the caller's
        # frame lacks est_next_1y — enrich here so near-misses can be ranked
        # DEP-BLIND (2026-12-03): the HM veto reads dep_pick, the
        # blind dep every enrichment now stamps for stocks.
        ranked = add_research_columns(ranked, llm_path=True)
    picked = set(final["ticker"]) if len(final) else set()
    veto = getattr(args, "veto_dep", 0.7) or 0.7
    floor = getattr(args, "min_est", 0.03)
    # ETF SCORE (2026-11-12): honorable mentions carry no fund floor
    # (the score floor of 50 binds picks only, in pick_group).
    floor_etf = (float("-inf") if _EV_MODE == "live"
                 else getattr(args, "min_est_etf", 0.0))
    contenders = []
    for _, r in ranked.iterrows():
        t = str(r["ticker"])
        if t in picked or bool(r.get("llm_excluded")):
            continue
        try:
            ev = float(r["est_next_1y"])
        except Exception:
            continue
        if ev < (floor_etf if str(r.get("kind", "")) == "etf" else floor):
            continue
        try:
            if float(_dep_pick_of(r)) > veto:
                continue
        except Exception:
            pass
        contenders.append(r)
    caps = {"stock": getattr(args, "max_per_sector", 2),
            "etf": getattr(args, "max_per_etf_category", 2)}
    sec_counts = {}
    for _, r in final.iterrows():
        k = (str(r.get("kind", "")), _cap_key_of(r))
        sec_counts[k] = sec_counts.get(k, 0) + 1
    _by_ev = sorted(contenders, key=lambda r: float(r["est_next_1y"]),
                    reverse=True)
    # ETF RANKER (2026-12-06): when the ranker ordered this run's fund
    # selection, the fund mentions walk in ranker order too (mapped
    # funds first, by (tier, key); unmapped funds keep EV order after
    # them). Stocks always walk _by_ev, unchanged.
    _fund_seq = _by_ev
    if _ETF_RANKER_MAP:
        _mapped = [r for r in contenders
                   if str(r.get("kind", "")) == "etf"
                   and str(r["ticker"]) in _ETF_RANKER_MAP]
        _mapped.sort(key=lambda r: (*_ETF_RANKER_MAP[str(r["ticker"])],
                                    str(r["ticker"])))
        _unmapped = [r for r in _by_ev
                     if str(r.get("kind", "")) == "etf"
                     and str(r["ticker"]) not in _ETF_RANKER_MAP]
        _fund_seq = _mapped + _unmapped
    # HM SECTOR CAP (2026-11-23): per kind, walk the EV ranking and
    # admit a name only while its _cap_key_of group holds fewer than
    # caps[kind] seats in the mention list itself. Counts are of
    # mention seats only; the pick counts in sec_counts below still
    # drive the "cap full" why-not-picked reasons, unchanged.
    _selected = []
    for _want_etf in (False, True):
        _kind = "etf" if _want_etf else "stock"
        _hm_counts = {}
        _n = 0
        for r in (_fund_seq if _want_etf else _by_ev):
            if _n >= top_k:
                break
            if (str(r.get("kind", "stock")) == "etf") != _want_etf:
                continue
            _ck = _cap_key_of(r)
            if _hm_counts.get(_ck, 0) >= caps.get(_kind, 2):
                continue
            _hm_counts[_ck] = _hm_counts.get(_ck, 0) + 1
            _selected.append(r)
            _n += 1
    out = []
    for r in _selected:
        t = str(r["ticker"])
        kind, sec = str(r.get("kind", "stock")), str(r.get("sector", ""))
        ckey = _cap_key_of(r)
        if t in _RISK_GATED:
            _rg = _RISK_GATED[t]
            reason = (f"risk-flag gate ({_rg['count']} strikes: "
                      f"{', '.join(_rg['strikes'])})")
        elif t in _STABILITY_GATED:
            reason = (f"stability {_STABILITY_GATED[t]}, below the "
                      f"B-or-better pick bar")
        elif t in _ETF_GATED:
            reason = _ETF_GATED[t]
        elif t in _ETF_FLOOR_GATED:
            reason = (f"etf score floor (score "
                      f"{_ETF_FLOOR_GATED[t]:.1f} below the 50 "
                      f"pick minimum)")
        elif t in _STOCK_GATED:
            reason = _STOCK_GATED[t]
        elif t in _SCORE_FLOOR_GATED:
            reason = (f"quality floor (final score "
                      f"{_SCORE_FLOOR_GATED[t]:+.2f} below the "
                      f"pick minimum)")
        elif t in _OFFENSE_BUDGET:
            reason = _OFFENSE_BUDGET[t]
        elif t in _ETF_TIER2_CAPPED:
            reason = _ETF_TIER2_CAPPED[t]
        elif t in _LAST_OVERLAP_DROPS:
            w, ov = _LAST_OVERLAP_DROPS[t]
            reason = (f"overlaps {w} ({ov:.0%}) — kept the "
                      f"{'higher-ranked' if _ETF_OVERLAP_KEYED else 'higher-EV'} fund")
        elif sec_counts.get((kind, ckey), 0) >= caps.get(kind, 2):
            reason = f"{ckey} cap full"
        elif t in _FUND_RANKED:
            _rk, _n = _FUND_RANKED[t]
            reason = (f"fund rank {_rk} of {_n} eligible — "
                      f"below the pick line (selection order)")
        elif t in _EV_RANKED:
            _rk, _n = _EV_RANKED[t]
            reason = (f"expected-return rank {_rk} of {_n} eligible — "
                      f"below the pick line (EV-ranked selection)")
        else:
            reason = "lower expected value than picks"
        try:
            conf = float(r.get("llm_confidence"))
        except Exception:
            conf = None
        # STABILITY ON THE MENTION (2026-11-13): the page's mention row
        # shows the stability grade where the reason used to sit. The
        # caller's ranked may not carry the column (add_research_columns
        # stamps it on its own copy), so fall back to the same canonical
        # grade the enrichment computes.
        _stab = r.get("stability")
        if _stab is None or (isinstance(_stab, float) and _stab != _stab):
            try:
                _stab = stability_grade(r, _dep_used_of(r))
            except Exception:
                _stab = None
        if "_hm_ctx" not in dir():
            _preds = ((_ETF_RANKER_RUN or {}).get("predictions") or {})
            _hm_ctx = _hm_ctx_from_picks(
                [r for _, r in final.iterrows()], _preds)
            _hm_ctx["score_floor_min"] = _safe(
                getattr(args, "min_score", None))
        _hm_rec = {"ticker": t, "kind": kind,
                   "name": str(r.get("name", "")),
                   "sector": sec, "ret_1y": r.get("ret_1y"),
                   "est_next_1y": float(r["est_next_1y"]),
                   "confidence": conf,
                   "stability": (None if _stab is None else str(_stab)),
                   "reason": _hm_enrich_reason(
                       _reader_reason(reason, kind),
                       _hm_row_ctx(r, _preds), _hm_ctx)}
        # PREDICTION ON THE MENTION (2026-12-06, Dan's directive —
        # display only): a fund mention also carries the ranker's
        # predicted relative return when this run's ranker produced
        # one, so the page can print it and sort by it. The source
        # is the run record's full prediction dict (not the
        # manifest's top 25). The key is present only when a
        # prediction exists — fallback runs, the shadow walk (the
        # run record is cleared for its duration), and stocks keep
        # byte-identical mention dicts, and selection is untouched.
        if kind == "etf":
            _run_preds = ((_ETF_RANKER_RUN or {}).get("predictions")
                          or {})
            _pr = _run_preds.get(t)
            if (isinstance(_pr, dict)
                    and _pr.get("pred_rel_ret") is not None):
                try:
                    _hm_rec["ranker_pred_ret"] = float(
                        _pr["pred_rel_ret"])
                except Exception:
                    pass
        out.append(_hm_rec)
    if out:
        log(f"honorable mentions: {len(out)} near-misses "
            f"({', '.join(h['ticker'] for h in out)})")
    return out


def pick_top_with_sector_cap(df, n=10, max_per_sector=2, min_score=0.0,
                             veto_dep=None, initial_counts=None,
                             tiebreak_key=None):
    """Pick top n with sector cap. Never fills slots with sub-floor or
    vetoed stocks: fewer strong picks beats 10 diluted ones.
    Grouping is by _cap_key_of: sector for stocks, economic theme for
    ETFs (the 2026-11-10 theme cap), so the cap binds the same way in
    every pass that calls this.
    EV tiebreak: when the cap forces a choice inside a sector, the
    highest-expected-value names survive — a hard cap should cut the
    lowest-EV name, not whichever final_score happened to order last.
    initial_counts seeds the per-sector tally (used by the fill pass so the
    cap stays hard across both passes).
    tiebreak_key (ETF RANKER, 2026-12-06): when given, a row -> float
    function used INSTEAD of _ev_of for the cap tiebreak and the
    post-walk reconciliation sweep (higher wins). The daily fund walk
    passes the ranker key so the per-theme top-cap is by ranker order —
    the tested construction. Every other caller leaves it None and gets
    the historical EV tiebreak with identical log wording."""
    picked, skipped = [], Counter()
    _key = tiebreak_key if tiebreak_key is not None else _ev_of
    _klab = "ev" if tiebreak_key is None else "ranker"

    def _kfmt(v):
        return f"{v:+.1%}" if tiebreak_key is None else f"{v:+.2f}"
    skipped_names = {}
    sector_counts = Counter(initial_counts) if initial_counts else Counter()
    picked_by_sector = {}  # sec -> list of picked rows (enables the EV tiebreak)
    for _, r in df.iterrows():
        if r["final_score"] < min_score:
            skipped["below_floor"] += 1
            skipped_names.setdefault("below_floor", []).append(r["ticker"])
            continue
        if veto_dep is not None and ("llm_event_dependence" in df.columns
                                     or "dep_used" in df.columns
                                     or "dep_pick" in df.columns):
            try:
                if float(_dep_pick_of(r)) > veto_dep:
                    skipped["vetoed_event_dep"] += 1
                    skipped_names.setdefault("vetoed_event_dep", []).append(r["ticker"])
                    continue
            except Exception:
                pass
        sec = _cap_key_of(r)
        if sector_counts[sec] >= max_per_sector:
            cur_ev = _key(r)
            incumbents = picked_by_sector.get(sec, [])
            if incumbents:
                weakest = min(incumbents, key=_key)
                if cur_ev > _key(weakest):
                    # tiebreak: swap the weakest picked name in this sector out
                    picked = [x for x in picked if x is not weakest]
                    picked_by_sector[sec] = [x for x in incumbents if x is not weakest]
                    skipped["sector_cap"] += 1
                    skipped_names.setdefault("sector_cap", []).append(
                        f"{weakest['ticker']}({sec},{_klab}={_kfmt(_key(weakest))})")
                    log(f"  {_klab}_tiebreak: {r['ticker']} ({_kfmt(cur_ev)}) replaces "
                        f"{weakest['ticker']} ({_kfmt(_key(weakest))}) in {sec}")
                    picked.append(r)
                    picked_by_sector[sec].append(r)
                    # sector_counts unchanged: still at cap
                    if len(picked) >= n:
                        break
                    continue
            skipped["sector_cap"] += 1
            skipped_names.setdefault("sector_cap", []).append(
                f"{r['ticker']}({sec})")
            continue
        picked.append(r)
        picked_by_sector.setdefault(sec, []).append(r)
        sector_counts[sec] += 1
        if len(picked) >= n:
            break
    # EV TIEBREAK RECONCILIATION (2026-11-16, Dan's directive): the walk
    # stops the moment the slate fills, so a high-EV name late in the
    # walk order never gets the bump comparison earlier names got
    # (live case: CNXN at +16.6% with flat momentum sat behind the 10th
    # pick while ALRM held a Technology slot at +6.7%). Dan's rule is
    # that a hard cap cuts the sector's lowest-EV name, full stop, so
    # after the walk, sweep every unpicked floor-passing, non-vetoed
    # row in walk order and apply the same swap. Repeat until a full
    # sweep swaps nothing: each swap strictly raises the picked set's
    # total EV, and a swapped-out name sits below its sector's new
    # minimum, so this terminates and cannot cycle.
    if picked_by_sector:
        _picked_tickers = {str(x["ticker"]) for x in picked}
        _changed = True
        while _changed:
            _changed = False
            for _, r in df.iterrows():
                if str(r["ticker"]) in _picked_tickers:
                    continue
                if r["final_score"] < min_score:
                    continue
                if veto_dep is not None and ("llm_event_dependence" in df.columns
                                             or "dep_used" in df.columns
                                             or "dep_pick" in df.columns):
                    try:
                        if float(_dep_pick_of(r)) > veto_dep:
                            continue
                    except Exception:
                        pass
                sec = _cap_key_of(r)
                if sector_counts[sec] < max_per_sector:
                    continue
                incumbents = picked_by_sector.get(sec, [])
                if not incumbents:
                    continue
                weakest = min(incumbents, key=_key)
                cur_ev = _key(r)
                if cur_ev > _key(weakest):
                    picked = [x for x in picked if x is not weakest]
                    picked_by_sector[sec] = [x for x in incumbents
                                             if x is not weakest]
                    skipped["sector_cap"] += 1
                    skipped_names.setdefault("sector_cap", []).append(
                        f"{weakest['ticker']}({sec},{_klab}={_kfmt(_key(weakest))})")
                    _plain = f"{r['ticker']}({sec})"
                    if _plain in skipped_names.get("sector_cap", []):
                        skipped_names["sector_cap"].remove(_plain)
                        skipped["sector_cap"] -= 1
                    log(f"  {_klab}_tiebreak: {r['ticker']} ({_kfmt(cur_ev)}) replaces "
                        f"{weakest['ticker']} ({_kfmt(_key(weakest))}) in {sec} "
                        f"(post-walk)")
                    picked.append(r)
                    picked_by_sector[sec].append(r)
                    _picked_tickers.discard(str(weakest["ticker"]))
                    _picked_tickers.add(str(r["ticker"]))
                    _changed = True
    log(f"pick_top: {len(picked)} selected (floor={min_score}, veto_dep={veto_dep}), "
        f"skipped={dict(skipped)}")
    for reason, names in skipped_names.items():
        log(f"  skipped[{reason}]: {names}")
    return pd.DataFrame(picked)



# ---------------- Auditability: full-frame snapshot + run manifest --------
# (2026-10-30, Dan approved. INSTRUMENTATION ONLY: these functions read the
# frames selection already produced and write JSON evidence files; nothing
# here feeds back into selection. The monthly audit replays from the frame
# snapshots; the manifests pin the exact code (sha256) that produced them.)

def _mirror_risk_strikes(r, dep_used):
    """Strike labels identical to compute_risk_strikes, computed inline for
    rows/flows that function never saw (pre-selection-gate drops) or where
    its 'barred from picks' summary would be false (watchlist mode).
    The implied-upside strike is skipped when implied_upside is
    unavailable, mirroring compute_risk_strikes' fail-soft rule."""
    strikes = []
    ed = _safe(r.get("earnings_in_days"))
    if ed is not None and 0 <= ed <= 14:
        strikes.append(f"earnings in {ed:.0f}d")
    r6 = _safe(r.get("ret_6m_skip1m"))
    if r6 is None:
        r6 = _safe(r.get("ret_6m"))
    if r6 is not None and r6 >= 0.50:
        strikes.append(f"6m run {r6:+.0%}")
    iu = _safe(r.get("implied_upside"))
    if iu is not None and iu < 0:
        strikes.append(f"implied upside {iu:+.0%}")
    if dep_used is not None and dep_used >= 0.40:
        _ev = _dep_event_of(r)
        strikes.append(f"dep {dep_used:.2f}"
                       + (f" ({_ev})" if _ev else ""))
    return strikes


def _chart_record(r):
    """One row exactly as make_chart_html consumes it (ticker, name,
    sector, country, kind, ret_1y, est_next_1y, llm_confidence,
    stability), serialized for the frame's chart block so a later
    render-only pass can rebuild the identical chart without
    recomputing anything. Recording only — selects nothing."""
    ctry = r.get("country")
    name = r.get("name")
    sector = r.get("sector")
    stab = r.get("stability")
    _rec = {
        "ticker": str(r.get("ticker")),
        "kind": (str(r.get("kind")) if r.get("kind") is not None
                 else None),
        "name": (name if isinstance(name, str)
                 else (None if name is None else str(name))),
        "sector": (sector if isinstance(sector, str)
                   else (None if sector is None else str(sector))),
        "country": ctry if isinstance(ctry, str) else None,
        "ret_1y": _safe(r.get("ret_1y")),
        "est_next_1y": _safe(r.get("est_next_1y")),
        "llm_confidence": _safe(r.get("llm_confidence")),
        "stability": stab if isinstance(stab, str) else None,
    }
    # TOP-SEAT DISPLAY (2026-12-06, Dan's directive): carry the
    # ranker's prediction on a record only when one exists, so a
    # render-only re-bake can tell a prediction-ordered fund list
    # from a score-ordered one. Records without a prediction
    # (watchlist rows, fallback days, stocks) stay byte-identical.
    _pr = _safe(r.get("ranker_pred_ret"))
    if _pr is not None:
        _rec["ranker_pred_ret"] = _pr
    return _rec


def _frame_row(r, outcome, reason):
    dep_raw = _safe(r.get("llm_event_dependence"))
    dep_used = _safe(r.get("dep_used"))
    if dep_used is None and dep_raw is not None:
        dep_used, _dcap = effective_dep(str(r.get("ticker")), r.get("kind"),
                                        r.get("sector"), dep_raw)
    dep_pick = _safe(r.get("dep_pick"))
    if dep_pick is None:
        dep_pick = dep_used
    strikes = r.get("risk_strikes")
    if isinstance(strikes, (list, tuple)):
        strikes = [str(s) for s in strikes]
    else:
        strikes = _mirror_risk_strikes(r, dep_pick)
    scount = _safe(r.get("risk_strike_count"))
    _dc = r.get("dep_capped")
    dep_capped = (bool(_dc) if _dc is not None
                  and not (isinstance(_dc, float) and _dc != _dc) else False)
    return {
        "ticker": str(r.get("ticker")),
        "kind": (str(r.get("kind")) if r.get("kind") is not None else None),
        "category": (str(r.get("sector"))
                     if r.get("sector") is not None else None),
        # ETF THEME CAP (2026-11-10): the theme the pick cap grouped
        # this fund under (style-box families merged); None for stocks.
        "etf_theme": (_etf_theme_of(_etf_category_of(r))
                      if str(r.get("kind", "")) == "etf" else None),
        "base_score": _safe(r.get("base_score")),
        "final_score": _safe(r.get("final_score")),
        "est_next_1y": _safe(r.get("est_next_1y")),
        "base_rate": _safe(r.get("base_rate")),
        "cont_tilt": _safe(r.get("cont_tilt")),
        # RESEARCH REDESIGN recording (2026-11-10): the shadow/live v2
        # EV, its fact components, and the coded facts themselves, so
        # the Nov 30 audit can score the redesign from frames alone.
        "est_legacy": _safe(r.get("est_legacy")),
        "est_v2": _safe(r.get("est_v2")),
        "fact_tilt": _safe(r.get("fact_tilt")),
        "research_score": _safe(r.get("research_score")),
        "no_signal": (bool(r.get("no_signal"))
                      if r.get("no_signal") is not None else None),
        "dep_override": bool(r.get("dep_override") or False),
        # DEP HAIRCUT RECORDING (2026-12-02): the additive EV haircut
        # the dep >= 0.30 line applied to this row (0.02 stocks at or
        # above the line, else 0; None for ETFs), so any printed
        # expected return is re-derivable from the frame alone.
        "dep_haircut": (_safe(r.get("dep_haircut"))
                        if str(r.get("kind", "")) == "stock" else None),
        # FORM 4 RECORDING (2026-11-11): the mechanical filing fact
        # and its compact evidence ride every stock frame row; None
        # when the feed could not determine the fact, None for ETFs.
        "f4_buy": ((int(_safe(r.get("f4_buy")))
                    if _safe(r.get("f4_buy")) in (0, 1) else None)
                   if str(r.get("kind", "")) == "stock" else None),
        "f4_evidence": (str(r.get("f4_evidence") or "")
                        if str(r.get("kind", "")) == "stock" else None),
        # EXEC-ONLY RECORDING (2026-11-11): the mechanical filing
        # marker and its compact evidence ride every stock frame row;
        # None when the feed could not determine it, None for ETFs.
        "exec_only": ((int(_safe(r.get("exec_only")))
                       if _safe(r.get("exec_only")) in (0, 1) else None)
                      if str(r.get("kind", "")) == "stock" else None),
        "exec_evidence": (str(r.get("exec_evidence") or "")
                          if str(r.get("kind", "")) == "stock" else None),
        # EY RECORDING (2026-11-21): the mechanical earnings yield
        # (ey_feed, SEC filings), its filing vintages, and its
        # compact evidence ride every stock frame row, so any gate
        # bar can be re-derived from the frame alone. None when the
        # feed could not determine the yield (never barred), None
        # for ETFs.
        "ey": (_safe(r.get("ey"))
               if str(r.get("kind", "")) == "stock" else None),
        "ey_filed": (str(r.get("ey_filed"))
                     if isinstance(r.get("ey_filed"), str)
                     and r.get("ey_filed")
                     and str(r.get("kind", "")) == "stock" else None),
        "ey_bs_filed": (str(r.get("ey_bs_filed"))
                        if isinstance(r.get("ey_bs_filed"), str)
                        and r.get("ey_bs_filed")
                        and str(r.get("kind", "")) == "stock" else None),
        "ey_evidence": (str(r.get("ey_evidence") or "")
                        if str(r.get("kind", "")) == "stock" else None),
        # BALANCE-SHEET POCKET RECORDING (2026-11-21): the two
        # mechanical ratios behind the gate's cash-pocket and
        # low-debt legs (ey_feed, SEC filings), their filing
        # vintages, and their compact evidence ride every stock
        # frame row, so any bar can be re-derived from the frame
        # alone. None when the feed could not determine the ratio
        # (never barred), None for ETFs.
        "cash_share": (_safe(r.get("cash_share"))
                       if str(r.get("kind", "")) == "stock" else None),
        "cash_filed": (str(r.get("cash_filed"))
                       if isinstance(r.get("cash_filed"), str)
                       and r.get("cash_filed")
                       and str(r.get("kind", "")) == "stock" else None),
        "cash_bs_filed": (str(r.get("cash_bs_filed"))
                          if isinstance(r.get("cash_bs_filed"), str)
                          and r.get("cash_bs_filed")
                          and str(r.get("kind", "")) == "stock"
                          else None),
        "cash_evidence": (str(r.get("cash_evidence") or "")
                          if str(r.get("kind", "")) == "stock"
                          else None),
        "leverage": (_safe(r.get("leverage"))
                     if str(r.get("kind", "")) == "stock" else None),
        "lev_debt_filed": (str(r.get("lev_debt_filed"))
                           if isinstance(r.get("lev_debt_filed"), str)
                           and r.get("lev_debt_filed")
                           and str(r.get("kind", "")) == "stock"
                           else None),
        "lev_bs_filed": (str(r.get("lev_bs_filed"))
                         if isinstance(r.get("lev_bs_filed"), str)
                         and r.get("lev_bs_filed")
                         and str(r.get("kind", "")) == "stock"
                         else None),
        "lev_evidence": (str(r.get("lev_evidence") or "")
                         if str(r.get("kind", "")) == "stock"
                         else None),
        # NET-INCOME BAND RECORDING (2026-11-22): the mechanical
        # net income / enterprise value behind the gate's
        # net-income near-zero band leg (ey_feed, SEC filings),
        # its filing vintage, and its compact evidence ride every
        # stock frame row, so any bar can be re-derived from the
        # frame alone. None when the feed could not determine
        # the value (never barred), None for ETFs.
        "ni_ev": (_safe(r.get("ni_ev"))
                  if str(r.get("kind", "")) == "stock" else None),
        "ni_filed": (str(r.get("ni_filed"))
                     if isinstance(r.get("ni_filed"), str)
                     and r.get("ni_filed")
                     and str(r.get("kind", "")) == "stock" else None),
        "ni_evidence": (str(r.get("ni_evidence") or "")
                        if str(r.get("kind", "")) == "stock"
                        else None),
        "ev_mode": _EV_MODE,
        "facts": _facts_of(r),
        # JUDGMENT RECORD (logging package, 2026-11-13): the evidence
        # behind the coded facts and the assessment's provenance ride
        # every researched row, so a frame alone shows who judged the
        # name, when, and on what dated evidence. None when the name
        # carries no assessment. Recording only.
        "facts_evidence": _facts_evidence_of(r),
        "assessed_date": (str(r.get("llm_assessed_date"))
                          if isinstance(r.get("llm_assessed_date"), str)
                          and r.get("llm_assessed_date") else None),
        "coder": (str(r.get("llm_coder"))
                  if isinstance(r.get("llm_coder"), str)
                  and r.get("llm_coder") else None),
        # THEME RECORDING (2026-11-10): this ETF row's category theme
        # facts, stamped for the audit's live record (the February
        # 2027 audit judges them; sunset if nothing graduates).
        # Nothing computes with these; None for stocks and for
        # categories with no coding in the store.
        "theme_facts": _theme_facts_of(r),
        "theme_coded_date": _theme_coded_date_of(r),
        "offense_score": (_offense_score_of(r)
                          if str(r.get("kind", "")) == "stock" else None),
        "dep": dep_raw,
        "dep_used": dep_used,
        # DEP-BLIND RECORDING (2026-12-03; ER UNIFICATION
        # 2026-12-04): the dep the pick decisions and the ER
        # formula consumed (DEP_BLIND_VALUE for stocks on every
        # frame, dep_used for funds), so any pick bar is
        # re-derivable from the frame alone.
        "dep_pick": dep_pick,
        "dep_capped": dep_capped,
        # DEP EVENT NAMING (2026-12-08): the researcher's named
        # event/driver behind the dep score, recorded so a
        # why-not-picked reason that names it is re-derivable from
        # the frame alone. None when no event was recorded.
        "dep_event": (_dep_event_of(r) or None),
        "continuation": _safe(r.get("llm_continuation")),
        "confidence": _safe(r.get("llm_confidence")),
        # ETF CONF PIN (2026-11-11): the confidence the EV actually
        # used — a flat 0.65 for ETFs, the assessed value for stocks —
        # mirroring dep/dep_used so frames replay the pin exactly.
        "conf_used": _safe(r.get("conf_used")),
        "character": _safe(r.get("character")),
        # Scorer z-components (2026-11-06): recorded so future scorer
        # variants are replayable from frames alone (the special audit
        # listed their absence as a data gap). Recording only.
        "z": _z_of(r),
        "stability": (str(r.get("stability"))
                      if isinstance(r.get("stability"), str) else None),
        "risk_strikes": strikes,
        "risk_strike_count": (int(scount) if scount is not None
                              else len(strikes)),
        "implied_upside": _safe(r.get("implied_upside")),
        # IU INPUTS (logging package, 2026-11-13): the analyst inputs
        # behind implied_upside — mean target price, analyst count,
        # and the date they were observed (yfinance carries no as-of
        # date for the target itself). None when unavailable (no
        # target — typical for ETFs — or a failed fetch).
        "iu_target": _safe(r.get("iu_target")),
        "iu_analysts": (int(_safe(r.get("iu_analysts")))
                        if _safe(r.get("iu_analysts")) is not None
                        else None),
        "iu_date": (str(r.get("iu_date"))
                    if isinstance(r.get("iu_date"), str)
                    and r.get("iu_date") else None),
        "earnings_in_days": _safe(r.get("earnings_in_days")),
        # Instrumentation (2026-11-06): the quant fields the October
        # ETF tests needed but frames never recorded (vol/AUM/expense
        # existed in the bundle; the 6m run and drawdown are the gate
        # and downside inputs). Recorded for every evaluated row.
        "ret_6m_skip1m": _safe(r.get("ret_6m_skip1m")),
        "maxdd": _safe(r.get("maxdd")),
        "vol60": _safe(r.get("vol60")),
        "aum": _safe(r.get("aum")),
        "expense_ratio": _safe(r.get("expense_ratio")),
        "etf_tier": (("tier2" if str(r.get("ticker")) in _ETF_TIER2 else
                      "barred" if str(r.get("ticker")) in _ETF_GATED
                      else "tier1")
                     if str(r.get("kind", "")) == "etf" else None),
        "dd_freq": _safe(r.get("dd_freq")),
        "etf_strikes": (_etf_strike_count(r)
                        if str(r.get("kind", "")) == "etf" else None),
        # ETF SCORE (2026-11-12): the composite's own audit record:
        # the score, how many legs it stands on, and whether it is
        # the no-leg fallback (exactly 50.0). None for stocks.
        "etf_r2_score": (_safe(r.get("etf_r2_score"))
                         if str(r.get("kind", "")) == "etf" else None),
        "etf_r2_legs": ((int(_safe(r.get("etf_r2_legs")))
                         if _safe(r.get("etf_r2_legs")) is not None
                         else None)
                        if str(r.get("kind", "")) == "etf" else None),
        # ETF ABSOLUTE GRADE (2026-11-12): the grade the fund figure
        # now is, and its per-leg grades (a leg is None when its
        # input was absent). The percentile record above is
        # audit-only. None for stocks.
        "etf_abs_score": (_safe(r.get("etf_abs_score"))
                          if str(r.get("kind", "")) == "etf" else None),
        "etf_abs_legs": ((r.get("etf_abs_legs")
                          if isinstance(r.get("etf_abs_legs"), dict)
                          else None)
                         if str(r.get("kind", "")) == "etf" else None),
        # ETF F8 (upgrade package): how many legs the grade stands
        # on, and the neutral fill the F8 completion applied per
        # missing leg ({} when no leg was filled). Audit trail only;
        # nothing on the page reads it. None for stocks.
        "etf_legs_used": ((int(_safe(r.get("etf_legs_used")))
                           if _safe(r.get("etf_legs_used")) is not None
                           else None)
                          if str(r.get("kind", "")) == "etf" else None),
        "etf_abs_fill": ((r.get("etf_abs_fill")
                          if isinstance(r.get("etf_abs_fill"), dict)
                          else None)
                         if str(r.get("kind", "")) == "etf" else None),
        # ETF VOL LEG (2026-12-02): the raw trailing realized vol
        # the grade's vol leg percentile-ranked within the run's
        # ranking set (None when the fund had fewer than 252 closes
        # to compute one from) — so any printed grade can be
        # re-derived from the frame alone. None for stocks.
        "etf_trail_vol": (_safe(r.get("etf_trail_vol"))
                          if str(r.get("kind", "")) == "etf" else None),
        # The size value the ETF Score's size leg was graded from
        # (aum_feed ship, 2026-11-12): the value itself, its source
        # ("nport" = the fund's own SEC N-PORT filing, "row" = the
        # row's aum, "screener" = the listing's screener_aum), and
        # for filings the report period end and filing date — so
        # any printed grade can be re-derived. None for stocks.
        "aum_graded": (_safe(r.get("aum_graded"))
                       if str(r.get("kind", "")) == "etf" else None),
        "aum_source": (r.get("aum_source")
                       if str(r.get("kind", "")) == "etf" else None),
        "aum_period_end": (r.get("aum_period_end")
                           if str(r.get("kind", "")) == "etf" else None),
        "aum_filing_date": (r.get("aum_filing_date")
                            if str(r.get("kind", "")) == "etf" else None),
        "score_fallback": (bool(r.get("score_fallback"))
                           if str(r.get("kind", "")) == "etf" else None),
        "outcome": outcome,
        "outcome_reason": reason,
        "rating": None,
    }


def _write_screen_snapshot(admitted, benchmark, universe_n, priced_n):
    """LOGGING PACKAGE (2026-11-13): persist the S3 screen's full
    admitted set (ticker + blend score) to snapshots/screen_<date>.json
    so the audit can replay what the funnel let through, not just what
    research picked up. Recording only; never raises — a snapshot
    failure must not turn a healthy screen into a fallback."""
    try:
        import json as _json
        _base = os.path.dirname(os.path.abspath(__file__))
        _dir = os.path.join(_base, "snapshots")
        os.makedirs(_dir, exist_ok=True)
        _path = os.path.join(_dir, f"screen_{run_date()}.json")
        _doc = {"date": run_date(), "benchmark": benchmark,
                "universe": universe_n, "priced": priced_n,
                "admitted": [{"ticker": str(c.get("ticker")),
                              "s3_blend": _safe(c.get("s3_blend")),
                              "ret_1y": _safe(c.get("ret_1y"))}
                             for c in admitted]}
        with open(_path, "w") as f:
            _json.dump(_doc, f, indent=1, default=str)
        log(f"screen snapshot: {_path} ({len(admitted)} admitted)")
    except Exception as e:
        log(f"screen snapshot: FAILED ({e}) — recording only, "
            f"continuing")


def _write_universe_snapshot(rows, benchmark, universe_n, priced_n,
                             admitted_n, mode):
    """UNIVERSE SNAPSHOT (2026-11-14): persist ONE ROW PER PRICED
    NAME from the stock screen (relative windows, z-scores, S3
    blend, admitted flag) to snapshots/universe_<date>.json, so the
    audit can study the names the funnel did NOT let through —
    winner capture is measured against the full universe, not the
    admitted set. Written on both screen paths: mode "s3" carries
    the full S3 record; mode "fallback" carries only what the
    incumbent funnel computes (the 1y relative return; the other
    window/z/blend fields are null). Recording only; never raises —
    the same fail-soft contract as the screen snapshot."""
    try:
        import json as _json
        _base = os.path.dirname(os.path.abspath(__file__))
        _dir = os.path.join(_base, "snapshots")
        os.makedirs(_dir, exist_ok=True)
        _path = os.path.join(_dir, f"universe_{run_date()}.json")
        _doc = {"date": run_date(), "mode": mode,
                "benchmark": benchmark, "universe": universe_n,
                "priced": priced_n, "admitted": admitted_n,
                "rows": rows}
        with open(_path, "w") as f:
            _json.dump(_doc, f, indent=1, default=str)
        log(f"universe snapshot: {_path} ({len(rows)} rows, "
            f"mode {mode})")
    except Exception as e:
        log(f"universe snapshot: FAILED ({e}) — recording only, "
            f"continuing")


def _write_eligible_snapshot(rows):
    """LOGGING PACKAGE (2026-11-13): persist the day's eligible-stock
    set (every name that cleared the gates and floors, with its
    offense score, vol60, and whether the Variant A volatility budget
    barred it; the budget was removed 2026-11-24, so the flag is
    always False now) to snapshots/eligible_<date>.json. Recording
    only; never raises."""
    try:
        import json as _json
        _base = os.path.dirname(os.path.abspath(__file__))
        _dir = os.path.join(_base, "snapshots")
        os.makedirs(_dir, exist_ok=True)
        _path = os.path.join(_dir, f"eligible_{run_date()}.json")
        with open(_path, "w") as f:
            _json.dump({"date": run_date(), "count": len(rows),
                        "rows": rows}, f, indent=1, default=str)
        log(f"eligible snapshot: {_path} ({len(rows)} eligible "
            f"stocks)")
    except Exception as e:
        log(f"eligible snapshot: FAILED ({e}) — recording only, "
            f"continuing")


# RATINGS SHADOW SCORING (2026-12-04, Dan's directive): the two BUY
# distinctions the accuracy program deferred to the live record --
# (a) continuation in the study's third-quartile band and (b) exactly
# one coded fact -- are recorded for every rated stock in the
# watchlist manifest, so the February 2027 audit can judge them on
# live ratings. Recording only, on the offense-shadow precedent:
# nothing reads this block; no rating, pick, or page byte depends on
# it. Definitions are the accuracy study's own
# (ratings_accuracy_program_2026-12-04, study B): the band is the dev
# BUY continuation Q3, 0.65 < cont <= 0.70 (0.65 itself falls in Q2,
# 0.70 itself in Q3), and the fact count behind exactly_one_fact is
# over the four coded ER facts (dividend_up, buyback, big_acquisition,
# insider_buying) -- the study's fact_count (work/build_shared.py).
# The all-14-fact count rides alongside for the record.
_SHADOW_ER_FACTS = ("dividend_up", "buyback", "big_acquisition",
                    "insider_buying")


def _ratings_shadow_block(rows):
    """Build the watchlist manifest's ratings_shadow block from the
    frame rows (stocks only). Pure function of the rows; a malformed
    row records nulls rather than failing the manifest write."""
    try:
        from llm_research import FACT_KEYS as _fact_keys
    except Exception:
        _fact_keys = ()
    out = []
    for row in rows:
        try:
            if str(row.get("kind")) != "stock":
                continue
            cont = row.get("continuation")
            if isinstance(cont, float) and cont != cont:
                cont = None
            facts = row.get("facts")
            if isinstance(facts, dict):
                if _fact_keys:
                    n_all = sum(1 for k in _fact_keys
                                if facts.get(k) == 1)
                else:
                    n_all = sum(1 for v in facts.values() if v == 1)
                n_er = sum(1 for k in _SHADOW_ER_FACTS
                           if facts.get(k) == 1)
            else:
                n_all = None
                n_er = None
            out.append({
                "ticker": str(row.get("ticker")),
                "rating": row.get("rating"),
                "continuation": cont,
                "fact_count": n_all,
                "fact_count_er": n_er,
                "in_cont_band": (None if cont is None else bool(
                    0.65 < float(cont) <= 0.70)),
                "exactly_one_fact": (None if n_er is None
                                      else bool(n_er == 1)),
            })
        except Exception:
            continue
    return {
        "recording_only": True,
        "purpose": ("live record for the two ratings distinctions "
                    "deferred by the 2026-12-04 accuracy program "
                    "(continuation band, exactly one fact); judged "
                    "at the February 2027 audit"),
        "continuation_band": {"lower_exclusive": 0.65,
                              "upper_inclusive": 0.70},
        "fact_count_er_keys": list(_SHADOW_ER_FACTS),
        "rows": out,
    }



# ETF RATINGS SHADOW (2026-12-06, Dan commissioned -- "run both"):
# the ETF Score adjusted by the full fund BUY-rating metrics,
# recorded in the watchlist manifest only so the idea can be
# judged on the live record at the February 2027 audit. Recording
# only -- nothing reads this block; no pick, rating, printed
# figure, or page depends on it. Frozen design:
# nightshade/etf_ratings_shadow_ship_2026-12-06/SPEC.md.
_ETF_RATINGS_SHADOW_VERSION = "etf-ratings-shadow-v1-2026-12-06"


def _etf_ratings_shadow_block(rows):
    """Build the watchlist manifest's etf_ratings_shadow block
    from the frame rows (funds only). Pure function of the rows;
    a malformed row is skipped rather than failing the manifest
    write. Recording only.

    Frozen formula (SPEC.md in the ship folder):
      shadow_score = etf_abs_score + 20 x (continuation - 0.5)
                     + clamp(10 x research_score, -10, +10)
    A missing input leaves the shadow_score null with the input
    named -- never filled or guessed. In the current system the
    coded research score is stocks-only (production passes None
    for every fund), so fund shadow scores record null until a
    fund research score exists; the recorded inputs still let
    the February 2027 audit judge the continuation term alone.
    """
    def _flag(facts, key):
        v = facts.get(key)
        return None if v is None else bool(v)

    out = []
    for row in rows:
        try:
            if str(row.get("kind")) != "etf":
                continue
            if not row.get("ticker"):
                continue
            score = _plog_num(row.get("etf_abs_score"))
            cont = _plog_num(row.get("continuation"))
            rs = _plog_num(row.get("research_score"))
            facts = row.get("facts")
            if not isinstance(facts, dict):
                facts = {}
            missing = []
            if score is None:
                missing.append("etf_abs_score")
            if cont is None:
                missing.append("continuation")
            if rs is None:
                missing.append("research_score")
            if missing:
                shadow = None
                note = ("shadow_score null -- missing input(s): "
                        + ", ".join(missing)
                        + " (never filled or guessed)")
            else:
                adj = max(-10.0, min(10.0, 10.0 * rs))
                shadow = score + 20.0 * (cont - 0.5) + adj
                note = None
            out.append({
                "ticker": str(row.get("ticker")),
                "etf_abs_score": score,
                "continuation": cont,
                "research_score": rs,
                "stability": row.get("stability"),
                "big_inflows": _flag(facts, "big_inflows"),
                "closure_notice": _flag(facts, "closure_notice"),
                "lifecycle": row.get("lifecycle"),
                "shadow_score": shadow,
                "shadow_rank": None,
                "shadow_note": note})
        except Exception:
            continue
    scored = sorted((r for r in out if r["shadow_score"] is not None),
                    key=lambda r: (-r["shadow_score"], r["ticker"]))
    for i, r in enumerate(scored):
        r["shadow_rank"] = i + 1
    return {
        "recording_only": True,
        "version": _ETF_RATINGS_SHADOW_VERSION,
        "purpose": ("live record for Dan's 2026-12-06 question -- "
                    "the ETF Score adjusted by the full fund "
                    "BUY-rating metrics (continuation and the "
                    "coded research score), shadow-ranked beside "
                    "the production slate; judged at the "
                    "February 2027 audit; recording only -- no "
                    "pick, rating, printed figure, or page reads "
                    "this block"),
        "formula": ("shadow_score = etf_abs_score + 20 x "
                    "(continuation - 0.5) + clamp(10 x "
                    "research_score, -10, +10); null when any "
                    "input is missing, with the missing input "
                    "named"),
        "research_score_note": ("the coded research score is "
                    "stocks-only in production (a fact-weighted "
                    "sum on [-0.253, +0.752]; funds carry no "
                    "coded research score -- the ratings pass "
                    "None for every fund), so fund shadow "
                    "scores record null until a fund research "
                    "score exists; the per-row inputs are "
                    "recorded so the audit can still judge the "
                    "continuation term from this block alone"),
        "shadow_top": [r["ticker"] for r in scored[:3]],
        "rows": out}

def _write_frame_manifest(rows, flow, bundle_path, counts,
                          expected_candidates, chart=None):
    """Write frames/frame_<stamp>_<flow>.json and
    manifests/manifest_<stamp>_<flow>.json (same stamp) under the project
    dir and record _FRAME_SNAPSHOT for verification. Returns
    (frame_path, manifest_path)."""
    import hashlib
    import json as _json
    global _FRAME_SNAPSHOT, _LAST_FRAME_OUTCOMES
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    _base = os.path.dirname(os.path.abspath(__file__))
    fdir = os.path.join(_base, "frames")
    mdir = os.path.join(_base, "manifests")
    os.makedirs(fdir, exist_ok=True)
    os.makedirs(mdir, exist_ok=True)
    frame_path = os.path.join(fdir, f"frame_{stamp}_{flow}.json")
    manifest_path = os.path.join(mdir, f"manifest_{stamp}_{flow}.json")
    bundle_name = (os.path.basename(str(bundle_path))
                   if bundle_path else None)
    # Pool tail (2026-11-06): the scored-but-unseated ranks recorded by
    # Phase A in the bundle meta — republished in the manifest so the
    # monthly audit can measure pool leakage from the manifest alone.
    _pool_tail = None
    _bundle_mi = None
    _bundle_regime = None
    try:
        if bundle_path and os.path.exists(str(bundle_path)):
            with open(str(bundle_path)) as _bf:
                _bdoc = _json.load(_bf)
            _pool_tail = (_bdoc.get("meta") or {}).get("pool_tail")
            # LOGGING PACKAGE (2026-11-13): regime inputs ride the
            # bundle — market_internals (VIX, 10Y) at its top level and
            # the benchmark trailing returns Phase A stamped into
            # meta.regime.
            _bundle_mi = _bdoc.get("market_internals")
            _bundle_regime = (_bdoc.get("meta") or {}).get("regime")
    except Exception:
        _pool_tail = None
    # FRAME PROVENANCE (logging package, 2026-11-13): every frame
    # carries a top-level meta block — the exact code that produced it,
    # the EV mode, the flow, when it was generated, how the run was
    # triggered (the --run-trigger argument, never a guess), and the
    # market regime the run saw. Recording only; additive — older
    # frames without meta still rerender.
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
    except Exception:
        sha = None
    _meta = {"screener_sha256": sha,
             "ev_mode": _EV_MODE,
             "flow": flow,
             "generated_at": datetime.now().isoformat(timespec="seconds"),
             "run_trigger": _RUN_TRIGGER}
    _regime = {}
    if isinstance(_bundle_regime, dict):
        for _k in ("benchmark", "bench_ret_1y", "bench_ret_6m_skip1m",
                   "bench_ret_3m"):
            if _bundle_regime.get(_k) is not None:
                _regime[_k] = _bundle_regime[_k]
    if isinstance(_bundle_mi, dict):
        if _bundle_mi.get("vix") is not None:
            _regime["vix"] = _bundle_mi["vix"]
        if _bundle_mi.get("tnx_10y") is not None:
            _regime["tnx_10y"] = _bundle_mi["tnx_10y"]
    if _regime:
        _meta["regime"] = _regime
    _LAST_FRAME_OUTCOMES = {}
    for _row in rows:
        _o = _row.get("outcome")
        _LAST_FRAME_OUTCOMES[_o] = _LAST_FRAME_OUTCOMES.get(_o, 0) + 1
    _frame_doc = {"date": run_date(), "flow": flow,
                  "bundle": bundle_name, "meta": _meta, "rows": rows}
    if chart is not None:
        # RERENDER BLOCK (2026-11-11 runtime package): the exact chart
        # inputs the apply is about to render with, so passes 2-3 can
        # re-bake new chat text via --rerender / --watchlist-rerender
        # instead of a full re-apply. Recording only.
        _frame_doc["chart"] = chart
    with open(frame_path, "w") as f:
        _json.dump(_frame_doc, f, indent=1, default=str)
    # FUND RETENTION (2026-11-22): the run's retention summary rides
    # the daily manifest's etf_selection block; the watchlist
    # manifest is left byte-for-byte as before (retention has no
    # slate there and never runs).
    _etf_selection_extra = {}
    if flow == "daily":
        _etf_selection_extra["retention"] = (
            _ETF_RETENTION_RUN
            or {"engaged": False, "reason": "retention did not run"})
    # RATINGS SHADOW SCORING (2026-12-04): the watchlist manifest
    # carries the shadow block; the daily manifest is untouched.
    _ratings_shadow_extra = {}
    if flow == "watchlist":
        _ratings_shadow_extra["ratings_shadow"] = (
            _ratings_shadow_block(rows))
        # PROSPECTIVE RATINGS LOGGING (2026-12-05): the v4
        # shadow, fragility, and conformal blocks add_ratings
        # stashed ride alongside ratings_shadow; a process that
        # never rated (a rerender) has no stash and splices
        # nothing, exactly as the daily manifest never carries
        # them.
        for _pk, _pv in _PROSPECTIVE_LOG.items():
            if _pv is not None:
                _ratings_shadow_extra[_pk] = _pv
        # ETF RATINGS SHADOW (2026-12-06): built
        # from the frame rows like ratings_shadow;
        # recording only.
        _ratings_shadow_extra["etf_ratings_shadow"] = (
            _etf_ratings_shadow_block(rows))
    # ETF RANKER (2026-12-06): the daily manifest carries the
    # recording-only etf_ranker block (including the old-production
    # shadow slate); the watchlist manifest is untouched — the
    # ranker never runs there.
    _etf_ranker_extra = {}
    if flow == "daily":
        _etf_ranker_extra["etf_ranker"] = _etf_ranker_manifest_block(rows)
    with open(manifest_path, "w") as f:
        _json.dump({"date": run_date(), "flow": flow,
                    "bundle": bundle_name,
                    "screener_sha256": sha,
                    "self_check": None,
                    "counts": counts,
                    "etf_selection": {
                        "gate_design": "strikes",
                        "strike_max_run": ETF_STRIKE_MAX_RUN,
                        "strike_max_dep": ETF_STRIKE_MAX_DEP,
                        "strike_min_maxdd": ETF_STRIKE_MIN_MAXDD,
                        "strike_max_ddfreq": ETF_STRIKE_MAX_DDFREQ,
                        "strike_bar": ETF_STRIKE_BAR,
                        "gate_max_run": ETF_GATE_MAX_RUN,
                        "gate_max_dep": ETF_GATE_MAX_DEP,
                        "tier2_max_run": ETF_TIER2_MAX_RUN,
                        "tier2_max_dep": ETF_TIER2_MAX_DEP,
                        "tier2_min_maxdd": ETF_TIER2_MIN_MAXDD,
                        "tier2_max_ddfreq": ETF_TIER2_MAX_DDFREQ,
                        "tier2_max_picks": ETF_TIER2_MAX_PICKS,
                        "ev_upside_const": ETF_EV_UPSIDE_CONST,
                        **_etf_selection_extra},
                    "stock_selection": {
                        "gate_max_dep": STOCK_GATE_MAX_DEP,
                        "dep_haircut": DEP_GATE_HAIRCUT,
                        "dep_blind_value": DEP_BLIND_VALUE,
                        "dep_blind": ("every flow reads every "
                                      "stock's dep as the blind "
                                      "constant for pick decisions "
                                      "since 2026-12-03 (dep-blind "
                                      "ship) and for the expected-"
                                      "return formula since "
                                      "2026-12-04 (ER unification); "
                                      "coded dep still drives the "
                                      "stability grade only; the "
                                      "ratings' dep legs were "
                                      "retired 2026-12-04"),
                        "dep_gate_role": ("expected-return haircut "
                                          "trigger since 2026-12-02 "
                                          "(K1 ship); no longer an "
                                          "exclusion from picks"),
                        "gate_implied_upside_min": 0.0,
                        "gate_ey_band_lo": EY_BAND_LO,
                        "gate_ey_band_hi": EY_BAND_HI,
                        "gate_ey_band": ("exclude from picks when the "
                                         "mechanical EY (ey_feed) is "
                                         "determined and in band; "
                                         "fail-soft (2026-11-21)"),
                        "gate_cash_share_max": BS_CASH_SHARE_MAX,
                        "gate_cash_pocket": ("exclude from picks when "
                                             "cash & equivalents are "
                                             ">= the bound as a share "
                                             "of total assets (ey_feed, "
                                             "accruals construction); "
                                             "fail-soft (2026-11-21)"),
                        "gate_leverage_min": BS_LEVERAGE_MIN,
                        "gate_low_debt_pocket": ("exclude from picks "
                                                 "when total debt is "
                                                 "strictly below the "
                                                 "bound as a share of "
                                                 "total assets "
                                                 "(ey_feed, balance-"
                                                 "sheet construction); "
                                                 "no leverage on file "
                                                 "never bars; fail-soft "
                                                 "(2026-11-21)"),
                        "gate_ni_ev_band_lo": NI_EV_BAND_LO,
                        "gate_ni_ev_band_hi": NI_EV_BAND_HI,
                        "gate_ni_ev_band": ("exclude from picks when "
                                            "the mechanical net "
                                            "income / enterprise "
                                            "value (ey_feed) is "
                                            "determined and in the "
                                            "near-zero band; "
                                            "fail-soft (2026-11-22)"),
                        "ranking": "est_next_1y (EV ordering; Dan directive 2026-11-16, supersedes Variant A offense ordering of 2026-11-07)",
                        "offense_z_weights": {"z_6m": 0.08, "z_3m": 0.06},
                        "shadow_offense_picks": list(_SHADOW_OFFENSE_PICKS),
                        "vol_budget_eligible_pct": None,  # budget removed 2026-11-24
                        "up_t1": STOCK_UP_T1,
                        "up_factor": STOCK_UP_FACTOR,
                        "up_cap": STOCK_UP_CAP},
                    "pool_tail": _pool_tail,
                    "git_commit_of_pages_at_publish": None,
                    **_ratings_shadow_extra,
                    **_etf_ranker_extra},
                   f, indent=1)
    _FRAME_SNAPSHOT = {"frame_path": frame_path,
                       "manifest_path": manifest_path,
                       "candidates": expected_candidates}
    log(f"frame snapshot: {frame_path} ({len(rows)} rows); "
        f"manifest: {manifest_path}")
    # ETF RANKER PANEL APPEND (2026-12-06): the daily run appends its
    # staged fund pool snapshot + published picks to the versioned
    # training panel, here at the publication point (frame and
    # manifest are on disk). The append is inert data for future
    # fits; any failure is logged and never fails the run.
    if flow == "daily" and _ETF_RANKER_APPEND:
        try:
            import etf_ranker as _rk_mod
            _app_ok = _rk_mod.append_snapshot(
                os.path.dirname(os.path.abspath(__file__)),
                _ETF_RANKER_APPEND["date"],
                _ETF_RANKER_APPEND["rows"],
                _ETF_RANKER_APPEND["picks"])
            log(f"etf ranker: panel append "
                f"{'ok' if _app_ok else 'FAILED (run unaffected)'} "
                f"for {_ETF_RANKER_APPEND['date']} "
                f"({len(_ETF_RANKER_APPEND['rows'])} pool rows, "
                f"{len(_ETF_RANKER_APPEND['picks'])} picks)")
        except Exception as _app_e:
            log(f"etf ranker: panel append failed ({_app_e}) — "
                f"run unaffected")
    return frame_path, manifest_path


def _verify_frame_snapshot(expected_candidates):
    """Read the frame + manifest back from disk: frame exists, its row
    count equals the candidates evaluated this run, and the manifest's
    screener_sha256 matches the running file."""
    import hashlib
    import json as _json
    if not _FRAME_SNAPSHOT or _FRAME_SNAPSHOT.get("error"):
        return False
    try:
        with open(_FRAME_SNAPSHOT["frame_path"]) as f:
            fr = _json.load(f)
        with open(_FRAME_SNAPSHOT["manifest_path"]) as f:
            mf = _json.load(f)
        with open(os.path.abspath(__file__), "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        return (len(fr.get("rows", [])) == expected_candidates
                and mf.get("screener_sha256") == sha)
    except Exception:
        return False


def _mark_frame_failed(expected_candidates):
    """Record a failed frame write so the self-check assert fails honestly
    instead of being skipped."""
    global _FRAME_SNAPSHOT
    _FRAME_SNAPSHOT = {"frame_path": "", "manifest_path": "",
                       "candidates": expected_candidates, "error": True}


def _patch_manifest_self_check(result):
    """Fill the manifest's self_check field once the run's checks are
    known (the manifest is written before the self-check runs)."""
    import json as _json
    if not _FRAME_SNAPSHOT or _FRAME_SNAPSHOT.get("error"):
        return
    try:
        mp = _FRAME_SNAPSHOT["manifest_path"]
        with open(mp) as f:
            m = _json.load(f)
        m["self_check"] = result
        with open(mp, "w") as f:
            _json.dump(m, f, indent=1)
    except Exception as e:
        log(f"manifest: could not record self-check result ({e})")


def write_frame_snapshot_daily(ranked, pre_gate, final, hm, bundle_path,
                               args, gate_report):
    """Daily-flow frame snapshot: one row per bundle candidate (the
    pre-selection-gate universe), each with the outcome and reason
    selection actually produced. Reasons mirror, in order, the chart's
    honorable-mention chain and the rejected-ledger chain. Reads frames
    and globals only — selects nothing."""
    veto = getattr(args, "veto_dep", 0.7) or 0.7
    floor = getattr(args, "min_est", 0.03)
    # ETF SCORE (2026-11-12): the contender test mirrors honorable
    # mentions (no fund floor in live mode); the pick floor of 50 is
    # applied in the floor-reason branch below.
    floor_etf = (float("-inf") if _EV_MODE == "live"
                 else getattr(args, "min_est_etf", 0.0))
    picked = (set(final["ticker"])
              if final is not None and len(final) else set())
    hm_map = {str(h.get("ticker")): str(h.get("reason", ""))
              for h in (hm or []) if h.get("ticker")}
    gated_tickers = set((gate_report or {}).get("gated_tickers") or [])
    # selection-true enrichment for post-gate rows (mirrors pick_final's
    # own add_research_columns + compute_risk_strikes on the same inputs)
    enriched = add_research_columns(ranked, llm_path=True)
    enriched = _apply_fence_screen(enriched)
    enriched = compute_risk_strikes(enriched, llm_path=True)
    by_ticker = {str(r["ticker"]): r for _, r in enriched.iterrows()}
    # pre-selection-gate drops were never enriched/attached; enrich them
    # separately (implied upside unavailable -> strike (c) fail-soft off)
    pre_only = pre_gate[~pre_gate["ticker"].isin(set(by_ticker))]
    if len(pre_only):
        pre_enriched = add_research_columns(pre_only, llm_path=True)
        pre_enriched = _apply_fence_screen(pre_enriched)
        for _, r in pre_enriched.iterrows():
            by_ticker[str(r["ticker"])] = r
    sec_counts = {}
    if final is not None and len(final):
        for _, r in final.iterrows():
            k = (str(r.get("kind", "")), str(r.get("sector", "")))
            sec_counts[k] = sec_counts.get(k, 0) + 1
    caps = {"stock": getattr(args, "max_per_sector", 2),
            "etf": getattr(args, "max_per_etf_category", 2)}
    rows = []
    for _, r0 in pre_gate.iterrows():
        t = str(r0["ticker"])
        r = by_ticker.get(t, r0)
        est = _safe(r.get("est_next_1y"))
        dep_used = _safe(r.get("dep_used"))
        # DEP-BLIND (2026-12-03): contender/veto attribution reads
        # the dep the pick decisions consumed (dep_pick), not the
        # assessed dep_used, so the record mirrors the walk that
        # actually ran.
        dep_pick = _safe(r.get("dep_pick"))
        if dep_pick is None:
            dep_pick = dep_used
        _fl = (floor_etf if str(r.get("kind", "")) == "etf" else floor)
        contender = (est is not None and est >= _fl
                     and not (dep_pick is not None and dep_pick > veto))
        if t in picked:
            outcome, reason = "picked", "picked"
        elif t in hm_map:
            outcome, reason = "honorable", hm_map[t]
        elif bool(r.get("llm_excluded")):
            outcome = "rejected"
            reason = (f"research exclusion: "
                      f"{str(r.get('llm_exclude_reason', ''))[:200]}")
        elif t in _RISK_GATED:
            _rg = _RISK_GATED[t]
            outcome = "honorable" if contender else "rejected"
            reason = (f"risk-flag gate ({_rg['count']} strikes: "
                      f"{', '.join(_rg['strikes'])})")
        elif t in _STABILITY_GATED:
            outcome = "honorable" if contender else "rejected"
            reason = (f"stability {_STABILITY_GATED[t]}, below the "
                      f"B-or-better pick bar")
        elif t in _ETF_GATED:
            outcome = "honorable" if contender else "rejected"
            reason = _ETF_GATED[t]
        elif t in _STOCK_GATED:
            outcome = "honorable" if contender else "rejected"
            reason = _STOCK_GATED[t]
        elif t in _SCORE_FLOOR_GATED:
            outcome = "rejected"
            reason = (f"quality floor (final score "
                      f"{_SCORE_FLOOR_GATED[t]:+.2f} below the "
                      f"pick minimum)")
        elif t in _ETF_TIER2_CAPPED:
            outcome = "honorable" if contender else "rejected"
            reason = _ETF_TIER2_CAPPED[t]
        elif t in _OFFENSE_BUDGET:
            outcome = "honorable" if contender else "rejected"
            reason = _OFFENSE_BUDGET[t]
        elif t in _LAST_OVERLAP_DROPS:
            _w, _ov = _LAST_OVERLAP_DROPS[t]
            outcome = "honorable" if contender else "rejected"
            reason = (f"overlaps {_w} ({_ov:.0%}) — kept the "
                      f"{'higher-ranked' if _ETF_OVERLAP_KEYED else 'higher-EV'} fund")
        elif t in _FRAME_DEDUPE_DROPS:
            outcome, reason = "rejected", _FRAME_DEDUPE_DROPS[t]
        elif t in gated_tickers:
            outcome = "rejected"
            bits = []
            _v = _safe(r.get("vol60"))
            _dd = _safe(r.get("maxdd"))
            if _v is not None and _v > args.max_vol:
                bits.append(f"vol {_v:.0%} > {args.max_vol:.0%}")
            if _dd is not None and _dd < args.min_dd:
                bits.append(f"max drawdown {_dd:.0%} < {args.min_dd:.0%}")
            reason = ("pre-selection risk gate"
                      + (f" ({'; '.join(bits)})" if bits else ""))
        elif dep_pick is not None and dep_pick > veto:
            outcome = "rejected"
            reason = f"event-dependence veto (dep={dep_pick:.2f} > {veto})"
        elif est is not None and ((str(r.get("kind", "")) == "etf"
                                   and _EV_MODE == "live" and est < 50.0)
                                  or est < _fl):
            outcome = "rejected"
            if str(r.get("kind", "")) == "etf" and _EV_MODE == "live":
                reason = f"ETF score floor (score={est:.0f} < 50)"
            else:
                reason = (f"expected-value floor (est={est:+.1%} "
                          f"< {_fl:+.0%})")
        else:
            _k = (str(r.get("kind", "")), str(r.get("sector", "")))
            if sec_counts.get(_k, 0) >= caps.get(str(r.get("kind",
                                                          "stock")), 2):
                outcome = "rejected"
                reason = f"{r.get('sector', '')} cap full"
            elif t in _EV_RANKED:
                _rk, _n = _EV_RANKED[t]
                outcome = "rejected"
                reason = (f"expected-return rank {_rk} of {_n} eligible "
                          f"— below the pick line (EV-ranked selection)")
            elif t in _FUND_RANKED:
                _rk, _n = _FUND_RANKED[t]
                outcome = "rejected"
                reason = (f"fund rank {_rk} of {_n} eligible "
                          f"— below the pick line (selection order)")
            else:
                outcome = "rejected"
                reason = "lower expected value than picks"
        _row = _frame_row(r, outcome, reason)
        if _row.get("kind") == "etf":
            # FUND RETENTION RECORDING (2026-11-22): whether this
            # fund holds its seat via the R1 score-band holdover,
            # the date its current consecutive run of daily slates
            # began, and how many consecutive slates it has held
            # counting this run. Recording only — the audit reads
            # retention from frames alone; False/None when the rule
            # did not seat the fund. Daily writer only: watchlist
            # rows are built in their own writer and stay untouched.
            _ret = _ETF_RETENTION.get(t)
            _row["retained"] = bool(_ret)
            _row["entered_date"] = (_ret or {}).get("entered_date")
            _row["slates_held"] = (_ret or {}).get("slates_held")
        rows.append(_row)
    counts = {
        "candidates": len(rows),
        "picks": len(picked),
        "gate_bars": len(_RISK_GATED),
        "stability_bars": len(_STABILITY_GATED),
        "etf_gate_bars": len(_ETF_GATED),
        "stock_gate_bars": len(_STOCK_GATED),
        "etf_tier2_candidates": len(_ETF_TIER2),
        "etf_tier2_capped": len(_ETF_TIER2_CAPPED),
        "dep_binds": sum(1 for row in rows if row["dep_capped"]),
        "vetoes": sum(1 for row in rows
                      if row["outcome"] != "picked"
                      and row["dep_pick"] is not None
                      and row["dep_pick"] > veto),
    }
    # RERENDER BLOCK (2026-11-11 runtime package): the chart inputs
    # for this run — the pick rows in chart order (final is the concat
    # of the two pick tables, so kind-filtering preserves each table's
    # order) and the honorable-mention dicts exactly as they will be
    # passed to make_chart_html. Recording only — selects nothing.
    def _hm_chart_rec(h):
        rec = {"ticker": str(h.get("ticker")),
               "kind": h.get("kind"),
               "name": h.get("name"),
               "sector": h.get("sector"),
               "ret_1y": _safe(h.get("ret_1y")),
               "est_next_1y": _safe(h.get("est_next_1y")),
               "confidence": _safe(h.get("confidence")),
               "reason": h.get("reason"),
               "stability": h.get("stability")}
        # Same present-only convention as _chart_record: the
        # ranker prediction rides the mention record only when
        # one exists, so prediction-less bakes stay byte-identical
        # and a render-only re-bake can print and sort by it.
        _pr = _safe(h.get("ranker_pred_ret"))
        if _pr is not None:
            rec["ranker_pred_ret"] = _pr
        return rec

    chart = None
    try:
        if final is not None and len(final):
            chart = {
                "version": 1, "mode": "daily",
                "benchmark": getattr(args, "benchmark", ""),
                "etf_benchmark": etf_benchmark(args),
                "stocks": [_chart_record(r) for _, r in final.iterrows()
                           if str(r.get("kind")) == "stock"],
                "etfs": [_chart_record(r) for _, r in final.iterrows()
                         if str(r.get("kind")) == "etf"],
                "honorable": [_hm_chart_rec(h) for h in (hm or [])
                              if h.get("ticker")],
            }
    except Exception as e:
        log(f"frame snapshot: chart block skipped ({e}) — rerender "
            f"will be unavailable for this run")
        chart = None
    return _write_frame_manifest(rows, "daily", bundle_path, counts,
                                 expected_candidates=len(pre_gate),
                                 chart=chart)


def write_frame_snapshot_watchlist(final, bundle_path, args):
    """Watchlist-flow frame snapshot: one row per rated ticker. Outcome
    maps BUY -> picked, HOLD -> honorable, SELL -> rejected, with
    compute_rating's reason string. The two-strike gate does NOT apply in
    watchlist mode, so strikes are mirrored inline for analysis only."""
    veto = getattr(args, "veto_dep", 0.7) or 0.7
    _prior_ratings = _prior_watchlist_ratings()
    rows = []
    for _, r in final.iterrows():
        rating = str(r.get("rating") or "")
        outcome = {"BUY": "picked", "HOLD": "honorable",
                   "SELL": "rejected"}.get(rating, "rejected")
        row = _frame_row(r, outcome, str(r.get("rating_reason") or ""))
        row["rating"] = rating or None
        # OP-6 (Dec 2026 audit, shipped 2026-12-31): rating-change
        # stamp, so rating cohorts start at the change, not at
        # first sight. rating_prev is the prior published frame's
        # rating (None when unknown); rating_changed is True/False
        # against it, None when there is no prior to compare;
        # rating_price is the run's last close, so a change event
        # carries its entry price. Recording only.
        _prev = _prior_ratings.get(str(r.get("ticker")))
        row["rating_prev"] = _prev
        row["rating_changed"] = (bool(rating and rating != _prev)
                                 if _prev else None)
        row["rating_price"] = _run_close_price(r.get("ticker"))
        # RATING-INPUT RECORDING (wiring audit W-4, 2026-12-05):
        # the inputs behind the rating ride the frame row, so a
        # frame-only replay can re-derive the call: the verified
        # thesis-breaking event and the trailing P/E the apply path
        # stamped on the frame (the band-SELL and valuation-veto
        # inputs), and the fund lifecycle state the rating consumed
        # (closure_notice coded -> "terminating"; the facts
        # themselves already ride the row's facts dict). Additive
        # recording only -- no rating reads these fields.
        _ve = r.get("verified_event")
        row["verified_event"] = (_ve if isinstance(_ve, str)
                                 and _ve in VERIFIED_EVENT_PHRASES
                                 else None)
        row["tpe"] = _safe(r.get("tpe"))
        _lf = _facts_of(r)
        row["lifecycle"] = ("terminating"
                            if str(r.get("kind", "")) == "etf"
                            and isinstance(_lf, dict)
                            and _lf.get("closure_notice") else None)
        rows.append(row)
    counts = {
        "candidates": len(rows),
        "picks": sum(1 for row in rows if row["outcome"] == "picked"),
        "gate_bars": 0,
        "stability_bars": 0,
        "dep_binds": sum(1 for row in rows if row["dep_capped"]),
        "vetoes": sum(1 for row in rows
                      if row["outcome"] != "picked"
                      and row["dep_used"] is not None
                      and row["dep_used"] > veto),
    }
    # RERENDER BLOCK (2026-11-11 runtime package): every rated row in
    # final order, carrying the computed rating the apply injects into
    # watchlist_chat, so --watchlist-rerender can rebuild the identical
    # chart. Recording only — selects nothing.
    chart = None
    try:
        chart = {
            "version": 1, "mode": "watchlist",
            "rows": [dict(_chart_record(r),
                          rating=(str(r.get("rating"))
                                  if r.get("rating") is not None
                                  else None),
                          rating_reason=str(r.get("rating_reason")
                                            or ""))
                     for _, r in final.iterrows()],
        }
    except Exception as e:
        log(f"frame snapshot (watchlist): chart block skipped ({e}) — "
            f"rerender will be unavailable for this run")
        chart = None
    return _write_frame_manifest(rows, "watchlist", bundle_path, counts,
                                 expected_candidates=len(final),
                                 chart=chart)



# HYGIENE PREFLIGHT (2026-12-19, Dan approved): cache completeness is
# checked and logged loudly before selection. Missing caches do not
# abort (live fetch warms them, slower), EXCEPT the ETF ranker panel:
# its absence silently degrades fund order to score order, which the
# etf_ranker_active self-check now blocks before ledger/chart.
_HYGIENE_REQUIRED_CACHES = [
    "expense_cache.json", "expense_map_cache.json", "aum_cache.json",
    "dividends_cache.json", "etf_holdings_cache.json", "ey_cache.json",
    "ey_cik_cache.json", "form4_cache.json", "form4_cik_cache.json",
    "exec_cache.json", "exec_cik_cache.json",
    "etf_ranker_panel_v1.csv.gz",
    "etf_rank_audit_2026-11-11/ticker_category.csv",
]
_HYGIENE_PREFLIGHT = None

def hygiene_preflight(root=None):
    """Log cache completeness; return {present, missing}. Never raises."""
    global _HYGIENE_PREFLIGHT
    root = root or os.path.dirname(os.path.abspath(__file__))
    present, missing = [], []
    for rel in _HYGIENE_REQUIRED_CACHES:
        p = os.path.join(root, rel)
        try:
            ok = os.path.exists(p) and os.path.getsize(p) > 0
        except Exception:
            ok = False
        (present if ok else missing).append(rel)
    for d in ("cache", "ey_value_cache"):
        p = os.path.join(root, d)
        (present if os.path.isdir(p) else missing).append(d + "/")
    _HYGIENE_PREFLIGHT = {"present": present, "missing": missing}
    if missing:
        log(f"HYGIENE PREFLIGHT: {len(missing)} cache item(s) missing "
            f"{missing} — live fetch will warm them (slower run); "
            f"ranker panel absence blocks publish via self-check")
    else:
        log(f"HYGIENE PREFLIGHT: all {len(present)} cache items present")
    return _HYGIENE_PREFLIGHT

def run_self_check(final, args, out_csv):
    """Automatic post-run validation. Returns list of failures (alert!)."""
    import os
    checks = []

    def check(name, ok, detail=""):
        ok = bool(ok)
        checks.append({"name": name, "ok": ok, "detail": str(detail)})
        log(f"SELF-CHECK {'PASS' if ok else 'FAIL'}: {name} {detail}")

    check("csv_written", os.path.exists(out_csv), out_csv)
    check("nonempty_final", len(final) > 0, f"{len(final)} picks")
    if len(final):
        check("no_dupes", not final["ticker"].duplicated().any(),
              f"{final['ticker'].duplicated().sum()} duplicate tickers")
        # research coverage: every pick must have an actual assessment —
        # a pick on neutral defaults (no rationale) is a research miss
        if "llm_rationale" in final.columns:
            n_cov = int(final["llm_rationale"].astype(str).str.strip().ne("").sum())
            check("research_coverage", n_cov == len(final),
                  f"{n_cov}/{len(final)} picks with assessments")
        check("no_nan_final_score", not final["final_score"].isna().any())
        check("no_nan_base_score", not final["base_score"].isna().any())
        check("floor_respected",
              bool((final["final_score"] >= args.min_score - 1e-9).all()),
              f"min_score={args.min_score}")
        if "kind" in final.columns:
            for kind, cap in (("stock", args.max_per_sector),
                              ("etf", args.max_per_etf_category)):
                sub = final[final["kind"] == kind]
                if len(sub):
                    # the cap is hard across both pick passes; for ETFs
                    # it binds per theme (2026-11-10), not per raw
                    # category, so the check counts themes there
                    if kind == "etf":
                        sc = sub.apply(
                            lambda r: _etf_theme_of(_etf_category_of(r)),
                            axis=1).value_counts()
                    else:
                        sc = sub["sector"].value_counts()
                    check(f"sector_cap_{kind}",
                          bool((sc <= cap).all()), f"max/{kind}={sc.max()}")
        else:
            sc = final["sector"].value_counts()
            check("sector_cap", bool((sc <= args.max_per_sector).all()),
                  f"max/sector={sc.max()}")
        if "vol60" in final.columns:
            check("risk_gates",
                  bool(((final["vol60"] <= args.max_vol + 1e-9) &
                        (final["maxdd"] >= args.min_dd - 1e-9)).all()))
        _dep_veto_col = ("dep_pick" if "dep_pick" in final.columns
                         else "dep_used" if "dep_used" in final.columns
                         else "llm_event_dependence")
        if _dep_veto_col in final.columns and args.veto_dep is not None:
            check("dep_veto",
                  bool((final[_dep_veto_col] <= args.veto_dep + 1e-9).all()),
                  f"veto_dep={args.veto_dep} (on {_dep_veto_col})")
        if "dep_pick" in final.columns and "kind" in final.columns:
            # ER UNIFICATION guard (2026-12-04, Dan's directive):
            # every stock row must carry the blind constant the one
            # ER formula reads — est_parts forces the same constant
            # internally, so the est is computed from it by
            # construction. A future change that reintroduces a
            # flow-dependent dep_pick fails the run here instead of
            # reaching the page with two ER formulas.
            _stk = final[final["kind"] == "stock"]
            _bad = []
            for _t, _v in zip(_stk["ticker"], _stk["dep_pick"]):
                try:
                    _fv = float(_v)
                except Exception:
                    _fv = None
                if _fv is None or _fv != _fv \
                        or abs(_fv - DEP_BLIND_VALUE) > 1e-9:
                    _bad.append(str(_t))
            check("dep_pick_unified", not _bad,
                  f"{len(_stk)} stock rows at dep_pick="
                  f"{DEP_BLIND_VALUE}"
                  + (f"; offenders: {_bad[:5]}" if _bad else ""))
        if "dep_used" in final.columns and _DEP_CEILING_EVIDENCE:
            # Fix B recomputation check (2026-10-30): re-derive every
            # enriched ETF row's dep_used from its raw fields via the
            # shared helper and require an exact match; every logged
            # bind must correspond to a capped recomputation, and every
            # diversified pick must sit at or under the ceiling.
            _ev_ok, _ev_detail = True, ""
            _capped_ev = set()
            for _e in _DEP_CEILING_EVIDENCE:
                _u2, _c2 = effective_dep(_e["ticker"], _e["kind"],
                                         _e["category"], _e["dep_raw"])
                if abs(_u2 - _e["dep_used"]) > 1e-9 or _c2 != _e["capped"]:
                    _ev_ok = False
                    _ev_detail = (f"{_e['ticker']}: evidence dep_used="
                                  f"{_e['dep_used']:.2f} vs recomputed "
                                  f"{_u2:.2f}")
                    break
                if _e["cls"] == "diversified" \
                        and _e["dep_used"] > DEP_CEILING_DIVERSIFIED + 1e-9:
                    _ev_ok = False
                    _ev_detail = (f"{_e['ticker']}: diversified dep_used "
                                  f"{_e['dep_used']:.2f} above ceiling")
                    break
                if _e["capped"]:
                    _capped_ev.add(_e["ticker"])
            if _ev_ok and set(_DEP_CEILING_BINDS) != _capped_ev:
                _ev_ok = False
                _ev_detail = ("logged binds "
                              f"{sorted(_DEP_CEILING_BINDS)} != capped "
                              f"evidence {sorted(_capped_ev)}")
            if _ev_ok and "kind" in final.columns:
                for _, _r in final[final["kind"] == "etf"].iterrows():
                    _raw = _safe(_r.get("llm_event_dependence"))
                    if _raw is None:
                        _raw = _safe(_r.get("news_penalty"))
                    _u3, _ = effective_dep(
                        _r.get("ticker"), "etf", _r.get("sector"),
                        _raw if _raw is not None else 0.3)
                    if abs(_u3 - float(_r["dep_used"])) > 1e-9:
                        _ev_ok = False
                        _ev_detail = (f"pick {_r['ticker']}: dep_used "
                                      f"{float(_r['dep_used']):.2f} != "
                                      f"recomputed {_u3:.2f}")
                        break
            check("dep_ceiling_applied", _ev_ok,
                  _ev_detail or
                  f"{len(_DEP_CEILING_EVIDENCE)} ETF rows recomputed, "
                  f"{len(_DEP_CEILING_BINDS)} binds match")
        if "est_next_1y" in final.columns:
            # ETF SCORE (2026-11-12): fund picks are checked against
            # the score floor of 50 in live mode, as in pick_group.
            _etf_floor = (50.0 if _EV_MODE == "live"
                          else getattr(args, "min_est_etf", 0.0))
            if "kind" in final.columns:
                _floor_ok = bool(all(
                    float(r["est_next_1y"]) >=
                    ((_etf_floor if str(r.get("kind")) == "etf"
                      else args.min_est) - 1e-9)
                    for _, r in final.iterrows()))
            else:
                _floor_ok = bool(
                    (final["est_next_1y"] >= args.min_est - 1e-9).all())
            check("est_floor", _floor_ok,
                  f"min_est={args.min_est}, min_est_etf={_etf_floor}")
        if "stability" in final.columns:
            check("stability_gate",
                  bool(final["stability"].isin(["A", "B"]).all()),
                  "all picks B-or-better (gate added 2026-10-16)")
        if "risk_strike_count" in final.columns:
            _gate_ok = bool((final["risk_strike_count"] <
                             RISK_GATE_MIN_STRIKES).all())
            # ETF eligibility gate (2026-11-06, tiered): every ETF pick
            # must be tier-1 or tier-2 eligible, and tier-2 picks must
            # respect the slot cap.
            if "kind" in final.columns:
                _n_tier2 = 0
                for _, _r in final[final["kind"] == "etf"].iterrows():
                    _tier, _why = _etf_tier_of(_r)
                    if _tier is None:
                        _gate_ok = False
                    elif _tier == 2:
                        _n_tier2 += 1
                if (ETF_TIER2_MAX_PICKS is not None
                        and _n_tier2 > ETF_TIER2_MAX_PICKS):
                    _gate_ok = False
                # Stock eligibility gate (2026-11-06): every stock pick
                # must have implied upside >= 0 (when recorded). The
                # dep leg left this check on 2026-12-02: dependence at
                # or above STOCK_GATE_MAX_DEP is no longer a bar, it
                # is the est_parts EV haircut (DEP_GATE_HAIRCUT). EY band leg added
                # 2026-11-21: no stock pick may carry a determined
                # earnings yield inside the frozen band. Balance-sheet
                # pocket legs added 2026-11-21: no stock pick may
                # carry a determined cash share at/above the bound or
                # a determined leverage strictly below the bound.
                # Net-income band leg added 2026-11-22: no stock
                # pick may carry a determined ni_ev inside the
                # frozen near-zero band.
                for _, _r in final[final["kind"] == "stock"].iterrows():
                    _iu = _safe(_r.get("implied_upside"))
                    if _iu is not None and _iu < 0:
                        _gate_ok = False
                    _ey = _safe(_r.get("ey"))
                    if _ey is not None and EY_BAND_LO <= _ey <= EY_BAND_HI:
                        _gate_ok = False
                    _cs = _safe(_r.get("cash_share"))
                    if _cs is not None and _cs >= BS_CASH_SHARE_MAX:
                        _gate_ok = False
                    _lv = _safe(_r.get("leverage"))
                    if _lv is not None and _lv < BS_LEVERAGE_MIN:
                        _gate_ok = False
                    _nv = _safe(_r.get("ni_ev"))
                    if _nv is not None and NI_EV_BAND_LO <= _nv <= NI_EV_BAND_HI:
                        _gate_ok = False
            check("risk_flag_gate", _gate_ok,
                  "all picks <2 risk strikes (gate added 2026-10-30); "
                  "ETF picks strike-eligible (tier 1 or 2); "
                  "stock picks pass the iu eligibility gate "
                  "(2026-11-06; dep leg converted to the EV haircut "
                  "2026-12-02), the EY band leg (2026-11-21), "
                  "the balance-sheet pocket legs (2026-11-21) and "
                  "the net-income band leg (2026-11-22)")
        check("has_stability_grade", "stability" in final.columns)
        check("has_confidence", "llm_confidence" in final.columns)
    if _ETF_RANKER_RUN is not None:
        # HYGIENE (2026-12-19): ranker fallback silently changes the
        # fund slate to score order; block before ledger/chart so a
        # degraded slate is never published unnoticed.
        check("etf_ranker_active",
              _ETF_RANKER_RUN.get("ranker_status") == "active",
              f"status={_ETF_RANKER_RUN.get('ranker_status')} "
              f"reason={_ETF_RANKER_RUN.get('reason')}")
    if _FRAME_SNAPSHOT is not None:
        # Auditability assert (2026-10-30): the frame snapshot + manifest
        # written this run must exist on disk, cover every candidate
        # evaluated, and carry this running file's sha256.
        check("frame_manifest_written",
              _verify_frame_snapshot(_FRAME_SNAPSHOT.get("candidates")),
              f"frame rows vs {_FRAME_SNAPSHOT.get('candidates')} "
              f"candidates; manifest hash vs running file")
    fails = [c for c in checks if not c["ok"]]
    log(f"SELF-CHECK: {len(checks) - len(fails)}/{len(checks)} passed")
    return checks, fails


def write_run_summary(path, payload):
    import json as _json
    try:
        if "philosophy" not in payload:
            phil = _load_philosophy()
            if phil:
                payload["philosophy"] = phil
        with open(path, "w") as f:
            _json.dump(payload, f, indent=1, default=str)
        log(f"Run summary: {path}")
    except Exception as e:
        log(f"Could not write run summary: {e}")


def _safe(x):
    try:
        f = float(x)
        return f if f == f else None  # NaN -> None
    except Exception:
        return None


def _print_llm_final(final_stocks, final_etfs, args):
    print("\n" + "=" * 70)
    print(f"TOP PICKS vs {args.benchmark} — {len(final_stocks)} stocks + "
          f"{len(final_etfs)} ETFs — LLM reranked")
    print("=" * 70)
    for title, grp in (("STOCKS", final_stocks), ("ETFs", final_etfs)):
        print(f"\n{title}")
        for i, (_, r) in enumerate(grp.iterrows(), 1):
            dep = r.get("llm_event_dependence", float("nan"))
            cont = r.get("llm_continuation", float("nan"))
            try:
                est = (f"{float(r['est_next_1y']):.0f}"
                       if str(r.get("kind", "")) == "etf"
                       else f"{float(r['est_next_1y']):+.1%}")
            except Exception:
                est = "n/a"
            try:
                cf = f"{float(r['llm_confidence']):.0%}"
            except Exception:
                cf = "n/a"
            print(
                f"{i:2d}. {r['ticker']:8s} | {r['sector'][:20]:20s} | "
                f"1y {r['ret_1y']:+.0%} | est next 1y {est} | conf {cf} | "
                f"dep {dep:.2f} | cont {cont:.2f} | final {r['final_score']:+.2f}"
            )
            print(f"    {r['name'][:60]}")
            if r.get("llm_rationale"):
                print(f"    why: {str(r['llm_rationale'])[:160]}")
            if r.get("llm_risks"):
                print(f"    risks: {str(r['llm_risks'])[:160]}")
    print("\nNote: past performance doesn't predict future returns. This is a")
    print("screening tool, not financial advice.")
    log(f"Phase B complete: {len(final_stocks)} stocks + {len(final_etfs)} ETFs")
    # final picks in the log too, so the log alone carries the full audit trail
    log("--- final picks ---")
    for title, grp in (("stocks", final_stocks), ("etfs", final_etfs)):
        for i, (_, r) in enumerate(grp.iterrows(), 1):
            try:
                est = (f"{float(r['est_next_1y']):.0f}"
                       if str(r.get("kind", "")) == "etf"
                       else f"{float(r['est_next_1y']):+.1%}")
            except Exception:
                est = "n/a"
            try:
                cf = f"{float(r['llm_confidence']):.0%}"
            except Exception:
                cf = "n/a"
            log(f"  {i:2d}. [{title}] {r['ticker']:6s} {str(r['sector'])[:22]:22s} "
                f"1y={r['ret_1y']:+.0%} est={est} conf={cf} "
                f"stab={r.get('stability', '?')} final={r['final_score']:+.2f}")


def etf_benchmark(args):
    """Benchmark ticker for the ETF leg (defaults to the stock benchmark)."""
    return args.etf_benchmark or args.benchmark


def run_etf_pipeline(args, cache, bench_ret, bench_name):
    """Full ETF leg: universe -> outperformers -> infos -> trash -> scores -> gates.

    Returns a scored, gated, winsorized DataFrame (may be empty).
    """
    from cache import StepCache
    etf_universe = cache.get("etf_universe_v5")
    if etf_universe is None:
        # BAR-MEASURE FIX (2026-11-19, Dan directed): list WIDE on the
        # screener's price bands and bar only at confirmation, on total
        # return. The old call barred at listing time on Yahoo's
        # PRICE-only 52w figure against a TOTAL-return benchmark leg
        # (min_52w = bench - 5pp), which charged every income fund its
        # own payout as an extra hurdle before confirmation ever saw
        # it: 255 historical fund-dates that passed total-return
        # confirmation were excluded by that bar, and the 2000 work
        # bound truncated the final band above the bar. The target
        # below is set far above any plausible listing count so the
        # bound cannot bind before the bands exhaust at 0% (the
        # mandate's strength floor stands — funds with a negative 52w
        # gain are still never listed), and no min_52w is passed, so
        # no band is skipped for sitting below the bar on price.
        etf_universe = get_etf_universe(target=100000,
                                        min_price=args.min_price)
        if etf_universe:
            cache.put("etf_universe_v5", etf_universe)
        # Never cache an empty universe (outage would poison same-day retries).
    if not etf_universe:
        log("ETF universe empty; skipping ETF leg")
        return pd.DataFrame()
    bench_pct = bench_ret * 100
    # Every listed name is a candidate now; the total-return
    # confirmation below is the only return test (the same measure on
    # both sides). The old price-bar set is kept as an accounting
    # counter so the log shows the previously invisible population.
    price_barred = {u["ticker"] for u in etf_universe
                    if not (u.get("pct_52w")
                            and u["pct_52w"] > bench_pct - 5)}
    ecands = list(etf_universe)
    ecands.sort(key=lambda d: d.get("pct_52w") or 0, reverse=True)
    print(f"\n{len(ecands)} candidate ETFs listed (wide listing; "
          f"total-return confirmation is the only bar)")
    log(f"ETF listing: {len(etf_universe)} listed, "
        f"{len(price_barred)} of them at/below the old price bar "
        f"(screener 52w% <= {bench_pct - 5:.1f}%) — under the old "
        f"candidate filter they would never have reached confirmation")
    etickers = [c["ticker"] for c in ecands]
    ekey = "etf_prices_" + StepCache.tickers_key(etickers)
    ecloses = cache.get(ekey)
    if ecloses is None:
        ecloses = download_prices(etickers, period="1y")
        cache.put(ekey, ecloses)
        _cache_put_px(cache, ecloses)
    eout = []
    n_wedge_confirmed = 0
    n_wedge_bar_stopped = 0
    for c in ecands:
        s = ecloses.get(c["ticker"])
        r = calc_return(s) if s is not None else np.nan
        if not pd.isna(r) and r > bench_ret:
            c["ret_1y"] = r
            eout.append(c)
            if c["ticker"] in price_barred:
                n_wedge_confirmed += 1
        elif c["ticker"] in price_barred and (pd.isna(r)
                                              or r <= bench_ret - 0.05):
            n_wedge_bar_stopped += 1
    eout.sort(key=lambda d: d["ret_1y"], reverse=True)
    print(f"{len(eout)} confirmed ETF outperformers beat {bench_name} "
          f"({bench_ret:+.1%} 1y)")
    log(f"ETF bar-measure accounting: {len(price_barred)} listed names "
        f"sat at/below the old price bar; of those, "
        f"{n_wedge_confirmed} confirmed on total return and "
        f"{n_wedge_bar_stopped} were stopped by the total-return bar "
        f"at confirmation (total 1y <= bench - 5pp, or unpriced); the "
        f"rest passed the bar but not confirmation. "
        f"Confirmed total: {len(eout)}")
    if not eout:
        return pd.DataFrame()
    eout = _etf_prescreen(eout, ecloses)
    if not eout:
        return pd.DataFrame()
    fkey = "etf_fundamentals_" + StepCache.tickers_key([c["ticker"] for c in eout])
    einfos = cache.get(fkey) or {}
    emiss = [c["ticker"] for c in eout if c["ticker"] not in einfos]
    if emiss:
        log(f"ETF fundamentals: {len(einfos)} cached, fetching {len(emiss)} missing")
        einfos.update(get_fundamentals(emiss, cache_root=cache.root))
        cache.put(fkey, einfos)
    ekept, etrash = etf_trash_filter(eout, ecloses, einfos, us_only=args.us_only)
    log(f"ETF trash filter: {etrash['dropped_total']} dropped, "
        f"{etrash['kept']} kept ({etrash})")
    print(f"ETF trash filter: {etrash['dropped_total']} dropped, {etrash['kept']} kept")
    ekept_t = [c["ticker"] for c in ekept]
    einfos = {t: i for t, i in einfos.items() if t in ekept_t}
    ecloses = {t: s for t, s in ecloses.items() if t in ekept_t}
    edf = build_etf_scores(ecloses, einfos)
    if edf.empty:
        return edf
    print(f"Scored {len(edf)} ETFs. Top 5:")
    for _, r in edf.head(5).iterrows():
        print(f"  {r['ticker']:8s} {str(r['sector'])[:22]:22s} "
              f"base={r['base_score']:+.2f} 1y={r['ret_1y']:+.0%}")
    log(f"etf base_score stats: {edf['base_score'].describe().to_dict()}")
    log_score_breakdown(edf, "etfs", _ETF_SCORE_GROUPS)
    _etf_pool = edf.head(args.n_etf_research) if not edf.empty else edf
    log_character_breakdown(_etf_pool, "etfs (research pool)", _CHAR_PARTS_ETF)
    edf, egate = apply_risk_gates(edf, max_vol=args.max_vol, min_dd=args.min_dd)
    edf, ecap = winsorize_base(edf)
    edf["base_cap"] = ecap
    log(f"ETF gates: {egate['gated_total']} excluded; winsorize cap={ecap:+.2f}")
    # ETF POOL-PRIORITY DEMOTION (2026-11-06, winner-detection rec 4;
    # strike form 2026-11-06 late): base_score has zero ETF
    # winner/loser separation (d +0.03) yet decides the research pool,
    # and it ranks extended funds IN. ETFs already carrying two or
    # more of the three price-side strikes (run, maxdd, dd_freq) are
    # barred no matter what dep the research layer later assigns, so
    # they are demoted below eligible names in pool order (base_score
    # order preserved within each group) — they can still be
    # researched if pool slots remain, they just stop crowding out
    # eligible funds. Only the price-side strikes apply here: dep
    # does not exist until the research layer scores it.
    _run_col = ("ret_6m_skip1m" if "ret_6m_skip1m" in edf.columns
                else ("ret_6m" if "ret_6m" in edf.columns else None))
    if _run_col is not None and len(edf):
        _run = edf[_run_col].fillna(0)
        _pstrikes = (_run > ETF_STRIKE_MAX_RUN).astype(int)
        if "maxdd" in edf.columns:
            _pstrikes = _pstrikes + (edf["maxdd"].fillna(-1)
                                     < ETF_STRIKE_MIN_MAXDD).astype(int)
        if "dd_freq" in edf.columns:
            _pstrikes = _pstrikes + (edf["dd_freq"].fillna(1)
                                     > ETF_STRIKE_MAX_DDFREQ).astype(int)
        _ext = (_pstrikes >= ETF_STRIKE_BAR).astype(int)
        if int(_ext.sum()):
            edf = edf.assign(_etf_ext=_ext).sort_values(
                ["_etf_ext", "base_score"], ascending=[True, False],
                kind="mergesort").drop(columns=["_etf_ext"])
            log(f"etf pool demotion: {int(_ext.sum())} ETFs already "
                f"carrying {ETF_STRIKE_BAR}+ price-side strikes "
                f"demoted in research-pool priority")
    return edf


_TRAIL_VOL_MEMO = {}


def _trail_vol_batch(tickers):
    """Trailing realized volatility per ticker — the input of the
    ETF Score's vol leg (shipped 2026-12-02; see the VOL LEG
    AMENDMENT in _etf_r2_override). Construction exactly as Study A
    (etf_consistency_2026-12-02) built the trait and Study A2
    (etf_consistency_leg_2026-12-02) tested it: std of daily log
    returns over the trailing window of up to 756 trading days
    ending today, longest window available, minimum 252 closes,
    x sqrt(252). Returns {ticker: float or None}; None when fewer
    than 252 closes are available — the leg is then missing and
    the F8 completion fills its weight at the neutral 50, Study
    A2's treatment for every fund its frame could not cover.
    Fetched at grade time, like the expense and AUM feeds
    _etf_r2_override already calls; memoized per ticker set within
    the process. Fail-safe: a failed download yields None for the
    affected tickers, never an exception.
    """
    key = tuple(sorted({str(t) for t in tickers if t}))
    if key in _TRAIL_VOL_MEMO:
        return _TRAIL_VOL_MEMO[key]
    out = {t: None for t in key}
    try:
        closes = download_prices(list(key), period="3y",
                                 min_rows=252)
    except Exception:
        closes = {}
    for t, s in (closes or {}).items():
        try:
            vals = [float(x) for x in s.dropna().iloc[-756:]]
            if len(vals) < 252:
                continue
            with np.errstate(divide="ignore", invalid="ignore"):
                _lr = np.diff(np.log(np.asarray(vals, dtype=float)))
            _vol = float(np.std(_lr, ddof=1) * np.sqrt(252))
            if np.isfinite(_vol):
                out[str(t)] = _vol
        except Exception:
            continue
    _TRAIL_VOL_MEMO[key] = out
    return out


def _etf_r2_override(sub):
    """ETF SCORE — ABSOLUTE GRADE (2026-11-12, Dan approved; replaces
    the same-day percentile design after his "98 looks invincible and
    the same fund prints different scores on different pages"
    objection): the fund figure is an absolute grade, not a
    within-frame ranking. Each of the same three legs the rank audit
    settled on (expense, size, blowoff calm) is graded 0-100 against
    a FIXED anchor table (piecewise-linear interpolation, clamped at
    the ends; the size leg interpolates in log space), and the grade
    is the equal mean of the available leg grades. A leg is available
    when its input is present; unlike the percentile composite there
    is NO constant-leg exclusion, because a fixed yardstick grades a
    constant leg like any other. A fund with no usable leg grades
    exactly 50.0 and is flagged score_fallback=True. The grade is a
    property of the fund: the same fund prints the same number on the
    daily and watchlist pages and across days until its own fee,
    size, or spike changes. It claims only "cheap, large, and calm
    against a fixed demanding standard"; the anchors are judgment set
    against the 2022-2025 point-in-time expense/AUM distributions,
    not a return-validated relationship. Research does not adjust
    this grade; it only gates (strike tiers, the floor, ratings).

    W6 AMENDMENT (2026-11-19, Dan directed; etf_fee_weighting_
    2026-11-19 and etf_fee_verify_2026-11-19): the combination no
    longer averages the three legs. The grade is the F8-corrected
    weighted combination of the expense leg (weight 2) and the
    blowoff leg (weight 1) only. The size leg is still graded
    against its anchor table and recorded in etf_abs_legs, and the
    aum_graded stamps still ride along, but size no longer enters
    the grade: on the 2018-2025 point-in-time bed the size leg
    carried no return information and scrambled the pick margin,
    while the expense leg sorted within category in both eras.
    etf_legs_used now counts the grade legs present (0-2); the
    neutral fill applies per missing grade leg.

    VOL LEG AMENDMENT (2026-12-02, Dan directed; Study A,
    etf_consistency_2026-12-02, and Study A2, etf_consistency_leg_
    2026-12-02): the grade gains a third leg, trailing realized
    volatility, weight 0.5 alongside expense 2 and blowoff 1
    (total grade weight 3.5); etf_legs_used now counts 0-3. The
    leg's input is the standard deviation of daily log returns
    over the trailing window of up to 756 trading days (minimum
    252 closes) x sqrt(252), fetched at grade time by
    _trail_vol_batch. It is the one leg with no anchor table:
    Study A2 graded it by percentile, so its grade is
    100 x (1 - rank percentile) of the fund's trailing vol within
    this run's ranking set — the scored funds with a known
    category (the operative _etf_category_of), at least one of
    the three anchor legs present, and a computable trailing
    vol — inverted, so the steadiest fund grades highest. A fund
    outside the ranking set, or with fewer than 252 closes, has
    no vol grade: the leg is missing and the F8 completion fills
    its weight at the neutral 50, exactly Study A2's treatment.
    On the 2018-2025 point-in-time bed the leg moved the score
    from +10.92% / 10.82% blowups / 26.7% losing slates to
    +10.98% / 10.41% / 23.3%, passing every dominance clause,
    and the 36-cell holdout weight sweep the same day found
    2:1:0.5 the grid's best pooled cell. Because this leg is
    relative to the run's own field, a fund's grade can shift
    slightly when the field changes even if the fund itself does
    not; the expense and blowoff legs stay absolute. The raw
    trailing vol rides along as etf_trail_vol.

    Anchor tables (input -> grade):
      expense ratio (decimal): 0.0->100, 0.0003->90, 0.0006->75,
        0.001->60, 0.002->45, 0.0035->30, 0.005->18, 0.0075->8,
        0.01->2. (100 requires a literally free fund.)
      AUM (dollars, log space): 1e7->4, 5e7->10, 2.5e8->22, 1e9->36,
        5e9->50, 2.5e10->64, 1e11->78, 5e11->90, 2e12->100.
      raw spike: 0.0->85, 0.02->70, 0.05->55, 0.10->40, 0.18->25,
        0.30->12, 0.45->4. (The leg tops at 85, not 100: the spike
        measure can only certify that no spike was detected, which is
        weaker evidence than a positive fact like a fee or a size.)

    Leg inputs: expense is sourced from the SEC filings feed
    (expense_feed.py) directly, exactly as the percentile design did
    (rows reach Phase B with expense_ratio None; the feed never
    raises; on any failure the row's own expense_ratio is the
    fallback, then no leg). AUM is filings-primary since the
    2026-11-12 aum_feed ship: aum_feed.py's SEC N-PORT net assets
    first, then the row's aum, then the listing's screener_aum;
    the value must be > 0. (The base scorer's z_aum is NOT fed
    from this chain — it keeps the row value exactly as before;
    only this grade's size leg changed source.)
    Blowoff grades the RAW spike (max(ret_2w-0.15,0) +
    max(dist_20dma-0.10,0)), never z_blowoff, which is relative to
    the day's field by construction. The spike is computed in
    build_etf_scores, stamped on the quant frame as df["spike"], and
    carried through both bundle builders as cand["spike"]. For
    bundles written before the stamp existed, the leg falls back to
    recomputing the spike from the row's ret_2w/dist_20dma when
    present, and to the ret_2w component alone when only that is
    present (a lower bound on the spike, so an upper bound on the
    leg grade); with none of these present the leg is unavailable.

    The grade overrides est_v2 for fund rows, and est_next_1y too
    when the live mode made est_v2 the effective est; the fund floor
    (50, picks only) and selection read the grade. The percentile
    composite is still computed exactly as before and recorded as
    etf_r2_score / etf_r2_legs for audit continuity, but it no longer
    drives est or selection. etf_abs_score / etf_abs_legs ride along
    on fund rows.
    """
    if "kind" not in sub.columns:
        return sub
    mask = sub["kind"].astype(str).str.lower() == "etf"
    if not mask.any():
        return sub
    rows = [r for _, r in sub[mask].iterrows()]

    _feed_exp = {}
    try:
        from expense_feed import expense_ratios as _erf
        _feed_exp = _erf(
            [str(r.get("ticker")) for r in rows],
            names={str(r.get("ticker")): r.get("name")
                   for r in rows}) or {}
    except Exception:
        _feed_exp = {}

    # AUM FEED (SEC N-PORT net assets; aum_feed.py): filings-primary
    # for the grade's size leg — the fund's own reported net assets
    # outrank the yfinance row value, which is stale in places and
    # occasionally another fund's number entirely (the DCOR case in
    # etf_upgrade_plan_2026-11-12/leg_backfill/REPORT.md).  The feed
    # never raises; on any failure the size leg falls back to the
    # row's aum, then the listing's screener_aum, then no leg —
    # the pre-feed behaviour for whatever the feed cannot cover.
    _feed_aum = {}
    try:
        from aum_feed import net_assets_batch as _afb
        _feed_aum = _afb(
            [str(r.get("ticker")) for r in rows]) or {}
    except Exception:
        _feed_aum = {}

    def _pct(values):
        s = pd.Series(values, dtype=float)
        if s.notna().sum() < 2 or s.nunique(dropna=True) < 2:
            return [None] * len(s)
        return [None if v != v else float(v)
                for v in (s.rank(pct=True) * 100.0)]

    def _exp_val(r):
        v = _feed_exp.get(str(r.get("ticker")))
        if v is None:
            v = _safe(r.get("expense_ratio"))
        return -float(v) if v is not None else None

    p_blow = _pct([_z_of(r).get("z_blowoff") for r in rows])
    p_aum = _pct([(np.log1p(float(r.get("aum")))
                   if _safe(r.get("aum")) is not None
                   and float(r.get("aum")) > -1 else None)
                  for r in rows])
    p_exp = _pct([_exp_val(r) for r in rows])
    leg_names = ["z_blowoff", "z_aum", "z_expense"]
    leg_ok = [any(v is not None for v in p)
              for p in (p_blow, p_aum, p_exp)]
    scores, leg_counts = [], []
    for j, r in enumerate(rows):
        av = [p[j] for p in (p_blow, p_aum, p_exp) if p[j] is not None]
        leg_counts.append(len(av))
        if av:
            scores.append(sum(av) / len(av))
        else:
            scores.append(50.0)
    log(f"etf score (percentile, audit only): {len(rows)} funds "
        f"scored; usable legs: "
        f"{[n for n, ok in zip(leg_names, leg_ok) if ok]}; "
        f"funds on <3 legs: {sum(1 for c in leg_counts if c < 3)}")

    # ---- ABSOLUTE GRADE: fixed anchor tables (see docstring). ----
    _ABS_EXPENSE = [(0.0, 100.0), (0.0003, 90.0), (0.0006, 75.0),
                    (0.001, 60.0), (0.002, 45.0), (0.0035, 30.0),
                    (0.005, 18.0), (0.0075, 8.0), (0.01, 2.0)]
    _ABS_AUM_LOG = [(float(np.log(x)), y) for x, y in
                    [(1e7, 4.0), (5e7, 10.0), (2.5e8, 22.0),
                     (1e9, 36.0), (5e9, 50.0), (2.5e10, 64.0),
                     (1e11, 78.0), (5e11, 90.0), (2e12, 100.0)]]
    _ABS_BLOWOFF = [(0.0, 85.0), (0.02, 70.0), (0.05, 55.0),
                    (0.10, 40.0), (0.18, 25.0), (0.30, 12.0),
                    (0.45, 4.0)]

    def _anchor_grade(x, anchors):
        if x is None or x != x:
            return None
        if x <= anchors[0][0]:
            return anchors[0][1]
        if x >= anchors[-1][0]:
            return anchors[-1][1]
        for (x0, y0), (x1, y1) in zip(anchors, anchors[1:]):
            if x0 <= x <= x1:
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        return anchors[-1][1]

    def _exp_raw(r):
        v = _feed_exp.get(str(r.get("ticker")))
        if v is None:
            v = _safe(r.get("expense_ratio"))
        return float(v) if v is not None else None

    def _aum_raw(r):
        """(value, source, feed-detail) for the grade's size leg.

        Filings-primary order: aum_feed's N-PORT net assets, then
        the row's own aum, then the listing's screener_aum.  Scope
        boundary (2026-11-12): this chain feeds ONLY this grade's
        size leg — the base scorer's z_aum and every other consumer
        keep reading the row value exactly as before.
        """
        detail = _feed_aum.get(str(r.get("ticker")))
        if isinstance(detail, dict):
            v = detail.get("aum")
            if v is not None and float(v) > 0:
                return float(v), "nport", detail
        v = _safe(r.get("aum"))
        if v is not None and float(v) > 0:
            return float(v), "row", None
        v = _safe(r.get("screener_aum"))
        if v is not None and float(v) > 0:
            return float(v), "screener", None
        return None, None, None

    def _spike_raw(r):
        v = _safe(r.get("spike"))
        if v is not None:
            return float(v)
        r2w = _safe(r.get("ret_2w"))
        d20 = _safe(r.get("dist_20dma"))
        if r2w is None and d20 is None:
            return None
        s = 0.0
        if r2w is not None:
            s += max(float(r2w) - 0.15, 0.0)
        if d20 is not None:
            s += max(float(d20) - 0.10, 0.0)
        return s

    abs_scores, abs_leg_counts, abs_leg_detail, fallbacks = [], [], [], []
    abs_fill_detail = []
    aum_stamps = []
    for r in rows:
        g_exp = _anchor_grade(_exp_raw(r), _ABS_EXPENSE)
        _aum_v, _aum_src, _aum_detail = _aum_raw(r)
        g_aum = (_anchor_grade(float(np.log(_aum_v)), _ABS_AUM_LOG)
                 if _aum_v is not None else None)
        aum_stamps.append((_aum_v, _aum_src, _aum_detail))
        g_blow = _anchor_grade(_spike_raw(r), _ABS_BLOWOFF)
        legs = {"expense": g_exp, "aum": g_aum, "blowoff": g_blow}
        abs_leg_detail.append(legs)
    # VOL LEG grades (shipped 2026-12-02; see the VOL LEG AMENDMENT
    # in the docstring): percentile of trailing realized vol within
    # this run's ranking set, inverted. Computed after the anchor
    # legs because the ranking set is defined over them, mirroring
    # Study A2's test-bed mask (known category, at least one bed
    # leg present, trailing vol computable).
    _tvol_map = _trail_vol_batch([str(r.get("ticker")) for r in rows])
    _tvols = [_tvol_map.get(str(r.get("ticker"))) for r in rows]
    _rank_idx = [j for j, r in enumerate(rows)
                 if _etf_category_of(r) not in ("", "Unknown")
                 and any(abs_leg_detail[j][k] is not None
                         for k in ("expense", "aum", "blowoff"))
                 and _tvols[j] is not None]
    _vol_grades = [None] * len(rows)
    if _rank_idx:
        _pcts = pd.Series([_tvols[j] for j in _rank_idx]).rank(
            method="average", pct=True)
        for _j, _p in zip(_rank_idx, _pcts):
            _vol_grades[_j] = 100.0 * (1.0 - float(_p))
    for _j in range(len(rows)):
        abs_leg_detail[_j]["vol"] = _vol_grades[_j]
    log(f"etf grade vol leg: trailing vol for "
        f"{sum(1 for v in _tvols if v is not None)}/{len(rows)} "
        f"funds; ranking set {len(_rank_idx)}")
    # W6 (shipped 2026-11-19, Dan directed; etf_fee_weighting_
    # 2026-11-19 + etf_fee_verify_2026-11-19): the grade combines
    # ONLY the expense leg (weight 2) and the blowoff leg
    # (weight 1). The size leg is still graded against its anchor
    # table and recorded in the legs dict above, but it no longer
    # enters the grade. F8 semantics generalized to the two-leg
    # set: the score is the lower of the weighted mean of the
    # present grade legs and that weighted sum with each missing
    # grade leg filled at the neutral 50, over the total weight
    # 3 — a score can never rise because data is missing. No
    # grade leg present -> exactly 50.0 (score_fallback).
    # VOL LEG (shipped 2026-12-02, Dan directed; Study A2): the
    # grade legs are now expense 2, blowoff 1, vol 0.5 — total
    # weight 3.5, the same F8 semantics over the three-leg set.
    _GRADE_LEGS = (("expense", 2.0), ("blowoff", 1.0),
                   ("vol", 0.5))
    _TOT_W = sum(w for _, w in _GRADE_LEGS)
    for j, r in enumerate(rows):
        legs = abs_leg_detail[j]
        _inc = [(legs[k], w) for k, w in _GRADE_LEGS
                if legs[k] is not None]
        abs_leg_counts.append(len(_inc))
        if _inc:
            _wsum = sum(g * w for g, w in _inc)
            _wpres = sum(w for _, w in _inc)
            _s_avail = _wsum / _wpres
            _filled = (_wsum + 50.0 * (_TOT_W - _wpres)) / _TOT_W
            abs_scores.append(min(_s_avail, _filled))
            abs_fill_detail.append(
                {k: 50.0 for k, w in _GRADE_LEGS if legs[k] is None})
            fallbacks.append(False)
        else:
            abs_scores.append(50.0)
            fallbacks.append(True)
            abs_fill_detail.append({k: 50.0 for k, _ in _GRADE_LEGS})
            log(f"etf grade: {r.get('ticker')} has no usable grade "
                f"leg - fallback grade 50.0 (score_fallback)")
    log(f"etf grade (absolute): {len(rows)} funds graded; "
        f"funds on <3 grade legs: "
        f"{sum(1 for c in abs_leg_counts if c < 3)}; "
        f"fallbacks: {sum(fallbacks)}")
    if _UPGRADE_F8:
        log(f"etf grade: expense:blowoff:vol 2:1:0.5, size "
            f"excluded from the grade; completeness correction "
            f"active; {sum(1 for c in abs_leg_counts if c < 3)} "
            f"funds on <3 grade legs repriced by the neutral fill")
    aum_vals = [s[0] for s in aum_stamps]
    aum_srcs = [s[1] for s in aum_stamps]
    aum_pends = [((s[2] or {}).get("period_end")
                  if s[1] == "nport" else None) for s in aum_stamps]
    aum_fdates = [((s[2] or {}).get("filing_date")
                   if s[1] == "nport" else None) for s in aum_stamps]
    log(f"aum feed: size leg source - nport filings "
        f"{sum(1 for s in aum_srcs if s == 'nport')}/{len(rows)}, "
        f"row aum {sum(1 for s in aum_srcs if s == 'row')}, "
        f"screener aum {sum(1 for s in aum_srcs if s == 'screener')}, "
        f"missing {sum(1 for s in aum_srcs if s is None)}")
    sub.loc[mask, "etf_r2_score"] = scores
    sub.loc[mask, "etf_r2_legs"] = leg_counts
    sub.loc[mask, "etf_abs_score"] = abs_scores
    sub.loc[mask, "etf_abs_legs"] = abs_leg_detail
    sub.loc[mask, "etf_legs_used"] = abs_leg_counts
    sub.loc[mask, "etf_abs_fill"] = abs_fill_detail
    sub.loc[mask, "score_fallback"] = fallbacks
    sub.loc[~mask, "score_fallback"] = False
    sub.loc[mask, "aum_graded"] = aum_vals
    sub.loc[mask, "aum_source"] = aum_srcs
    sub.loc[mask, "aum_period_end"] = aum_pends
    sub.loc[mask, "aum_filing_date"] = aum_fdates
    sub.loc[mask, "etf_trail_vol"] = _tvols
    sub.loc[mask, "est_v2"] = abs_scores
    if _EV_MODE == "live":
        sub.loc[mask, "est_next_1y"] = abs_scores
    return sub

def add_research_columns(df, llm_path=True):
    """Add dep/cont/conf/est/stability columns from the research layer.

    No picking — just enriches. llm_path=True uses the LLM research columns;
    False falls back to the rules-based news layer columns.
    dep_pick = DEP_BLIND_VALUE for stocks in EVERY flow (DEP-BLIND
    2026-12-03; ER UNIFICATION 2026-12-04) — the dep the pick
    decisions and the one ER formula consume; dep_used always
    keeps the assessed value. Funds read dep_used.
    """
    dep_col = "llm_event_dependence" if llm_path else "news_penalty"
    cont_col = "llm_continuation" if llm_path else None
    conf_col = "llm_confidence" if llm_path else None
    sub = df.copy()
    if dep_col in sub.columns:
        dep = pd.to_numeric(sub[dep_col], errors="coerce").fillna(0.3)
    else:
        dep = pd.Series(0.3, index=sub.index)
    if cont_col and cont_col in sub.columns:
        cont = pd.to_numeric(sub[cont_col], errors="coerce").fillna(0.5)
    else:
        cont = pd.Series(0.5, index=sub.index)
    if conf_col and conf_col in sub.columns:
        conf = pd.to_numeric(sub[conf_col], errors="coerce").fillna(0.7)
    else:
        conf = pd.Series(0.5 if not llm_path else 0.7, index=sub.index)
    sub["llm_confidence"] = conf
    recs = _stamp_form4_facts(sub.to_dict("records"))
    recs = _stamp_exec_facts(recs)
    recs = _stamp_ey_facts(recs)
    # Fix B (2026-10-30): diversified-ETF dep ceiling — dep_used is the
    # dep EVERY downstream decision consumes (EV term, stability grade,
    # dep veto, risk-gate strike, watchlist rating). One shared helper,
    # both flows (this function serves Phase B and watchlist-apply).
    global _DEP_CEILING_BINDS, _DEP_CEILING_EVIDENCE
    _dep_eff = [effective_dep(r.get("ticker"), r.get("kind"),
                              r.get("sector"), d)
                for r, d in zip(recs, dep)]
    dep_used = pd.Series([u for u, _ in _dep_eff], index=sub.index)
    dep_capped = pd.Series([c for _, c in _dep_eff], index=sub.index)
    sub["dep_used"] = dep_used
    sub["dep_capped"] = dep_capped
    # DEP-BLIND (2026-12-03) + ER UNIFICATION (2026-12-04):
    # dep_pick is the dep the pick decisions and the ER formula
    # consume (haircut trigger + fact zeroing via est_parts, pick
    # veto, two-strike dep strike). EVERY stock reads
    # DEP_BLIND_VALUE in every flow — there is no flow flag;
    # funds read dep_used.
    dep_pick = pd.Series(
        [DEP_BLIND_VALUE
         if str(r.get("kind") or "").lower() != "etf" else u
         for r, u in zip(recs, dep_used)], index=sub.index)
    sub["dep_pick"] = dep_pick
    _DEP_CEILING_BINDS = {}
    _DEP_CEILING_EVIDENCE = []
    _n_div = _n_conc = 0
    for r, d, (u, cap) in zip(recs, dep, _dep_eff):
        if str(r.get("kind") or "").lower() != "etf":
            continue
        cls = classify_etf_category(r.get("sector"))
        if cls == "diversified":
            _n_div += 1
        else:
            _n_conc += 1
        _DEP_CEILING_EVIDENCE.append(
            {"ticker": str(r.get("ticker")), "kind": "etf",
             "category": str(r.get("sector") or ""), "cls": cls,
             "dep_raw": float(d), "dep_used": float(u),
             "capped": bool(cap)})
        if cap:
            _DEP_CEILING_BINDS[str(r.get("ticker"))] = (float(d), float(u))
    if _n_div or _n_conc:
        log(f"dep ceiling: {_n_div} diversified / {_n_conc} concentrated "
            f"ETF candidates (diversified dep capped at "
            f"{DEP_CEILING_DIVERSIFIED:.2f})")
    for r, d, (u, cap) in zip(recs, dep, _dep_eff):
        if cap:
            log(f"dep ceiling (diversified fund): {r.get('ticker')} "
                f"dep {float(d):.2f} -> {float(u):.2f}")
    _parts = [est_parts(r, d, c, f, dep_pick=dp)
              for r, d, c, f, dp in zip(recs, dep_used, cont, conf,
                                        dep_pick)]
    sub["est_next_1y"] = [p["est"] for p in _parts]
    # RESEARCH REDESIGN recording (2026-11-10): both EV variants and the
    # fact layer ride the frame in every mode; "est" above is whichever
    # variant _EV_MODE makes effective (legacy unless live).
    sub["est_legacy"] = [p["est_legacy"] for p in _parts]
    sub["est_v2"] = [p["est_v2"] for p in _parts]
    # ETF SCORE (2026-11-12): the fund figure is the minimal
    # composite over this frame's researched funds, not the
    # pinned-confidence percent. See _etf_r2_override.
    sub = _etf_r2_override(sub)
    sub["conf_used"] = [p["conf_used"] for p in _parts]
    sub["fact_tilt"] = [p["fact_tilt"] for p in _parts]
    sub["research_score"] = [p["research_score"] for p in _parts]
    sub["no_signal"] = [p["no_signal"] for p in _parts]
    sub["dep_override"] = [p["dep_override"] for p in _parts]
    sub["dep_haircut"] = [p["dep_haircut"] for p in _parts]
    sub["f4_buy"] = [r.get("f4_buy") for r in recs]
    sub["f4_evidence"] = [str(r.get("f4_evidence") or "") for r in recs]
    sub["exec_only"] = [r.get("exec_only") for r in recs]
    sub["exec_evidence"] = [str(r.get("exec_evidence") or "") for r in recs]
    sub["ey"] = [r.get("ey") for r in recs]
    sub["ey_filed"] = [r.get("ey_filed") for r in recs]
    sub["ey_bs_filed"] = [r.get("ey_bs_filed") for r in recs]
    sub["ey_evidence"] = [str(r.get("ey_evidence") or "") for r in recs]
    sub["cash_share"] = [r.get("cash_share") for r in recs]
    sub["cash_filed"] = [r.get("cash_filed") for r in recs]
    sub["cash_bs_filed"] = [r.get("cash_bs_filed") for r in recs]
    sub["cash_evidence"] = [str(r.get("cash_evidence") or "")
                            for r in recs]
    sub["leverage"] = [r.get("leverage") for r in recs]
    sub["lev_debt_filed"] = [r.get("lev_debt_filed") for r in recs]
    sub["lev_bs_filed"] = [r.get("lev_bs_filed") for r in recs]
    sub["lev_evidence"] = [str(r.get("lev_evidence") or "")
                           for r in recs]
    sub["ni_ev"] = [r.get("ni_ev") for r in recs]
    sub["ni_filed"] = [r.get("ni_filed") for r in recs]
    sub["ni_evidence"] = [str(r.get("ni_evidence") or "")
                          for r in recs]
    sub["base_rate"] = [(EV_BASE_ETF if str(r.get("kind") or "").lower() == "etf"
                         else EV_BASE_STOCK) for r in recs]
    sub["cont_tilt"] = [((EV_GAMMA_ETF if str(r.get("kind") or "").lower() == "etf"
                          else EV_GAMMA_STOCK) * (float(c) - 0.50))
                        for r, c in zip(recs, cont)]
    sub["stability"] = [stability_grade(r, d) for r, d in zip(recs, dep_used)]
    # --- est audit trail: formula + per-ticker components, so any reviewer
    # (human or LLM) can re-derive every estimate from the log alone ---
    log("--- expected-value audit: est = conf x (1 + 0.25 x character) x "
        "(BASE[kind] + GAMMA[kind] x (cont - 0.50) - dep_ev x 0.20) — "
        "BASE-ONLY CORE (2026-11-07) + V2 CONTINUATION TILT "
        "(2026-11-07): GAMMA = 0.0 stocks (effect not separately "
        "identified from dep) / 0.0177 ETFs (half the live bucket "
        "estimate, robustness-checked); "
        "BASE = 8.22% stocks / 6.20% ETFs (discovery-window fits from "
        "the 2021-2026 design study; the fitted upside/downside "
        "coefficients are zero, so both are computed and shown for the "
        "gates and the record but carry no EV weight); "
        "upside (stocks, 2026-11-06 steep dampener) = first 15% of 6m run "
        "SKIPPING the most recent month at full weight, beyond at 1/3 "
        "weight (run capped at 30%); upside (ETF momentum figure) = first "
        "25% at full weight, beyond at half (cap 50%); downside = max(|maxDD| x 0.5, "
        "15% stocks / 10% ETFs) x (1 + drawdown_freq), floored at 0.5 x typical earnings-day "
        "move when earnings are within 30d (2026-10-30); "
        "character = quality/entry-timing/structure z-sum, clamped [-2, 2]; "
        "dep_ev = dep_used (diversified-ETF ceiling 0.15 applied, "
        "2026-10-30; charge removed for diversified ETFs, 2026-11-06)")
    for (_, r), d, c, f, dp in zip(sub.iterrows(), dep_used, cont,
                                   conf, dep_pick):
        p = est_parts(r, d, c, f, dep_pick=dp)
        _gap = ""
        if p.get("earn_gap_applied"):
            _gap = (f"; EARNINGS-GAP downside {p['downside_base']:.1%} -> "
                    f"{p['downside']:.1%} (max of base, 0.5 x typical "
                    f"earnings-day move {p['earn_move_typ']:.1%}"
                    f"{', FALLBACK 12%' if p.get('earn_move_fallback') else ''}; "
                    f"earnings in {p['earnings_in_days']:.0f}d)")
        _v2 = ""
        if p.get("est_v2") is not None:
            _v2 = (f"; v2[{p.get('ev_mode')}]={p['est_v2']:+.1%} = "
                   f"{p['conf_adj']:.2f}conf-adj x "
                   f"{1 + 0.25 * p['character']:.2f}char x "
                   f"({p['base_rate']:.3f} base "
                   f"{p['fact_tilt']:+.4f} fact-tilt"
                   f"{' F4-BUY' if p.get('f4_buy') else ''}"
                   f"{' EXEC-ONLY' if p.get('exec_only') else ''}"
                   f"{' DEP-OVERRIDE' if p.get('dep_override') else ''}"
                   f"{' DEP-HAIRCUT' if p.get('dep_haircut') else ''}; "
                   f"rs={p['research_score'] if p['research_score'] is not None else float('nan'):+.3f}"
                   f"{' NO-SIGNAL' if p.get('no_signal') else ''})")
        log(f"  {r['ticker']:6s} est={p['est']:+.1%} = {p['conf']:.2f} x "
            f"{1 + 0.25 * p['character']:.2f}char x "
            f"({p['base_rate']:.3f} base + {p['cont_tilt']:+.4f} tilt "
            f"- {p['dep_ev']:.2f} x 0.20) "
            f"[r6={p['r6']:+.1%} -> upside {p['upside']:.1%} (record only); "
            f"dd={p['dd']:+.0%} x(1+{p['dd_freq']:.2f}freq) -> down {p['downside']:.1%} (record only); "
            f"cont={p['cont']:.2f}; "
            f"char={p['character']:+.2f}]{_gap}{_v2}")
    return sub


def _prior_daily_slates():
    """All prior DAILY frames, oldest first: [(date, frame_name,
    [etf pick tickers in slate order])]. Reads the frames/ dir beside
    this file — the same place _write_frame_manifest writes. Fail-soft:
    unreadable frames are skipped; any wider problem returns []."""
    import glob as _glob
    import json as _json
    out = []
    try:
        _fdir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "frames")
        for _p in sorted(_glob.glob(os.path.join(_fdir,
                                                 "frame_*_daily.json"))):
            try:
                with open(_p) as _f:
                    _doc = _json.load(_f)
                _picks = [str(_r.get("ticker"))
                          for _r in _doc.get("rows", [])
                          if str(_r.get("kind", "")) == "etf"
                          and _r.get("outcome") == "picked"
                          and _r.get("ticker")]
                out.append((str(_doc.get("date") or ""),
                            os.path.basename(_p), _picks))
            except Exception:
                continue
    except Exception:
        return []
    return out


def _apply_etf_retention(first, est_ok, n, cap, min_score, veto,
                         prior_slates=None, guarantee=None):
    """R1 score-band holdover on today's fresh fund walk (shipped
    2026-11-22; frozen test: nightshade/fund_retention_2026-11-22).

    first: the fresh walk's slate DataFrame, exactly as today's
    selection produced it. est_ok: today's eligible, floor-passing
    candidate frame in walk order (the set pick_top_with_sector_cap
    walks). The previous slate is the fund picks of the most recent
    prior daily frame. Hard exits first: a prior pick that is no
    longer a candidate today (no row, left the pool, gate-barred,
    below the score floor, or failing the walk's own score-floor /
    dep-veto skips) is out regardless of the band. Survivors keep
    their seats while their CURRENT score is >= cutoff -
    RETENTION_BAND, where cutoff is the fresh walk's marginal pick
    score (the 10th pick in score order; the lowest score among the
    picks when the walk seats fewer than n). Remaining seats fill
    from the same candidate order under the theme cap counted across
    retained + filled. Returns the slate to use: `first` unchanged
    when the rule seats nobody, so a run with nothing to hold is
    byte-for-byte today's behavior. Records _ETF_RETENTION (per
    retained ticker: the date its current consecutive run began and
    how many consecutive daily slates it has held, counting this
    run) and _ETF_RETENTION_RUN (the run summary the manifest
    carries). Never raises — the caller also wraps it; every early
    return leaves the fresh walk standing.

    TOP-SEAT GUARANTEE (2026-12-06, Dan's directive): when
    `guarantee` names the ranker walk's first-seated fund, that
    fund is pre-seated (one seat, its theme counted toward the
    cap) before the retention pass, so the holdover cannot
    displace it; retention then seats incumbents into the
    remaining seats and the fill pass fills what is left, both
    exactly as today. The retention pass runs twice in that case —
    once as today (the baseline) and once pre-seated — and the
    baseline incumbent the pre-seated run leaves out is recorded
    as the displaced ticker on _ETF_RANKER_GUARANTEE. When the
    guaranteed fund is itself a baseline-retained incumbent, the
    slate is identical to today's and it is carried in the
    retained bookkeeping. With guarantee=None every path is the
    historical one verbatim.

    LIVE-WALK REMOVAL (2026-12-08, Dan's directive): the live
    fund walk no longer calls this function. It survives only
    inside the old-production shadow walk, whose definition is
    frozen for the Feb 2027 audit; pick_group gates the call on
    _ETF_SHADOW_WALK.
    """
    global _ETF_RETENTION, _ETF_RETENTION_RUN
    _ETF_RETENTION = {}
    if prior_slates is None:
        prior_slates = _prior_daily_slates()
    if not prior_slates:
        _ETF_RETENTION_RUN = {"engaged": False,
                              "reason": "no prior daily frame"}
        log("shadow etf retention: no prior daily frame — fresh walk stands")
        return first
    _prior_date, _prior_name, _prior_picks = prior_slates[-1]
    _prior_set = set(_prior_picks)
    if not len(first):
        _ETF_RETENTION_RUN = {"engaged": False,
                              "reason": "fresh walk empty",
                              "prior_frame": _prior_name,
                              "prior_date": _prior_date}
        log("shadow etf retention: fresh walk empty — no retention")
        return first
    _cutoff = float(first["est_next_1y"].min())
    _band_floor = _cutoff - RETENTION_BAND

    def _walk_ok(r):
        # the same skip rules pick_top_with_sector_cap applies:
        # the final_score floor and the event-dependence veto
        try:
            if float(r["final_score"]) < min_score:
                return False
        except Exception:
            return False
        if veto is not None:
            try:
                if float(_dep_pick_of(r)) > veto:
                    return False
            except Exception:
                pass
        return True

    _cand = [r for _, r in est_ok.iterrows() if _walk_ok(r)]
    _cand_by_ticker = {str(r["ticker"]): r for r in _cand}
    _est_ok_tickers = set(str(t) for t in est_ok["ticker"])

    def _exit_reason(t):
        if t not in _est_ok_tickers:
            return ("not a candidate today (left the pool, "
                    "gate-barred, or below the score floor)")
        if t not in _cand_by_ticker:
            return "walk filter (score floor / dep veto)"
        if float(_cand_by_ticker[t]["est_next_1y"]) < _band_floor:
            return (f"score "
                    f"{float(_cand_by_ticker[t]['est_next_1y']):.1f} "
                    f"below the retention band (cutoff {_cutoff:.1f} "
                    f"- {RETENTION_BAND:.0f})")
        return "theme cap or seats filled in the retention pass"

    # retention pass: prior picks in today's candidate order. The
    # pass is a pure seat computation so the TOP-SEAT GUARANTEE can
    # run it twice: once as today (the baseline) and once with the
    # guaranteed fund pre-seated. With no guarantee, the single
    # baseline call is the historical pass verbatim.
    def _seat_incumbents(_taken, _counts, _skip=()):
        _rows = []
        for r in _cand:
            if _taken + len(_rows) >= n:
                break
            _t = str(r["ticker"])
            if _t in _skip or _t not in _prior_set:
                continue
            if float(r["est_next_1y"]) < _band_floor:
                continue
            _sec = _cap_key_of(r)
            if _counts[_sec] >= cap:
                continue
            _rows.append(r)
            _counts[_sec] += 1
        return _rows, _counts

    _base_retained, _base_counts = _seat_incumbents(0, Counter())
    _guarantee_row = None
    _guarantee_ticker = None
    _guarantee_base_retained = False
    _prefix_rows = []
    if guarantee is not None:
        _grow = _cand_by_ticker.get(str(guarantee))
        if _grow is None:
            log(f"etf ranker guarantee: {guarantee} is not in the "
                f"retention candidate set \u2014 guarantee not "
                f"applied")
        else:
            _guarantee_row = _grow
            _guarantee_ticker = str(_grow["ticker"])
    if _guarantee_row is not None:
        _guarantee_base_retained = _guarantee_ticker in {
            str(r["ticker"]) for r in _base_retained}
        _retained, _ret_counts = _seat_incumbents(
            1, Counter({_cap_key_of(_guarantee_row): 1}),
            _skip={_guarantee_ticker})
        if _guarantee_base_retained:
            _retained = [_guarantee_row] + _retained
        else:
            _prefix_rows = [_guarantee_row]
    else:
        _retained, _ret_counts = _base_retained, _base_counts
    if not _base_retained:
        _exits = {t: _exit_reason(t) for t in _prior_picks}
        _ETF_RETENTION_RUN = {
            "engaged": True, "rule": "R1 score-band holdover",
            "band": RETENTION_BAND, "prior_frame": _prior_name,
            "prior_date": _prior_date, "cutoff": _cutoff,
            "retained": [], "prior_exits": _exits,
            "displaced_fresh": []}
        log(f"shadow etf retention: prior slate {_prior_name} "
            f"({_prior_date}); cutoff {_cutoff:.1f}, band floor "
            f"{_band_floor:.1f}; no prior pick retained — fresh "
            f"walk stands; exits: {_exits}")
        return first
    # fill pass: same candidate order, theme cap across
    # retained + filled (and across the guaranteed seat, when one
    # was pre-seated: it holds a real seat and a real theme slot)
    _seated = {str(r["ticker"]) for r in _prefix_rows + _retained}
    _counts = Counter(_ret_counts)
    _filled = []
    for r in _cand:
        if (len(_prefix_rows) + len(_retained) + len(_filled)
                >= n):
            break
        t = str(r["ticker"])
        if t in _seated:
            continue
        _sec = _cap_key_of(r)
        if _counts[_sec] >= cap:
            continue
        _filled.append(r)
        _counts[_sec] += 1
        _seated.add(t)
    _retained_set = {str(r["ticker"]) for r in _retained}
    _slate_rows = _prefix_rows + _retained + _filled
    _slate = pd.DataFrame(_slate_rows)
    # pick_pass bookkeeping mirrors pick_group's passes: retained
    # funds hold first-pass seats; fresh-walk members keep theirs;
    # new fills are second-pass
    _fresh_pass = {str(r["ticker"]): r.get("pick_pass")
                   for _, r in first.iterrows()}
    _slate["pick_pass"] = [
        1 if str(r["ticker"]) in _retained_set
        else (_fresh_pass.get(str(r["ticker"])) or 2)
        for r in _slate_rows]
    # tenure: consecutive daily slates, one per distinct frame date
    # (that date's newest frame — same-day republications and sweep
    # re-runs are one selection day, not several), ending at the
    # prior frame's date; this run extends the run by one
    _by_date = {}
    for _d, _fn, _pk in prior_slates:
        _by_date[_d] = set(_pk)
    _dates_desc = sorted(_by_date, reverse=True)
    for r in _retained:
        t = str(r["ticker"])
        _run = 0
        for _d in _dates_desc:
            if t in _by_date[_d]:
                _run += 1
            else:
                break
        _ETF_RETENTION[t] = {
            "entered_date": (_dates_desc[_run - 1] if _run
                             else _prior_date),
            "slates_held": _run + 1}
    _retained_tickers = [str(r["ticker"]) for r in _retained]
    _exits = {t: _exit_reason(t) for t in _prior_picks
              if t not in _retained_set and t != _guarantee_ticker}
    _displaced = [str(t) for t in first["ticker"]
                  if str(t) not in _seated]
    _ETF_RETENTION_RUN = {
        "engaged": True, "rule": "R1 score-band holdover",
        "band": RETENTION_BAND, "prior_frame": _prior_name,
        "prior_date": _prior_date, "cutoff": _cutoff,
        "retained": _retained_tickers, "prior_exits": _exits,
        "displaced_fresh": _displaced}
    log(f"shadow etf retention: prior slate {_prior_name} ({_prior_date}); "
        f"cutoff {_cutoff:.1f}, band floor {_band_floor:.1f}; "
        f"retained {len(_retained_tickers)}: {_retained_tickers}; "
        f"prior exits: {_exits}; "
        f"fresh picks displaced: {_displaced}")
    if _guarantee_row is not None:
        if _guarantee_base_retained:
            log(f"etf ranker guarantee: {_guarantee_ticker} is a "
                f"retained incumbent \u2014 seated first, no "
                f"displacement")
        else:
            _missing = [str(r["ticker"]) for r in _base_retained
                        if str(r["ticker"]) not in _seated]
            _disp = _missing[-1] if _missing else None
            if isinstance(_ETF_RANKER_GUARANTEE, dict):
                _ETF_RANKER_GUARANTEE["displaced_ticker"] = _disp
            log(f"etf ranker guarantee: {_guarantee_ticker} seated "
                f"first; displaced incumbent: {_disp}")
    return _slate


def _ranker_spike_of(r):
    """The blowoff/spike feature exactly as the ETF grade computes it
    (_spike_raw's chain): the row's stamped spike, else the sum over
    the present components. None when neither is available (the model
    median-fills)."""
    v = _safe(r.get("spike"))
    if v is not None:
        return float(v)
    r2w = _safe(r.get("ret_2w"))
    d20 = _safe(r.get("dist_20dma"))
    if r2w is None and d20 is None:
        return None
    s = 0.0
    if r2w is not None:
        s += max(float(r2w) - 0.15, 0.0)
    if d20 is not None:
        s += max(float(d20) - 0.10, 0.0)
    return s


def _ranker_aum_of(r):
    """The AUM feature: the grade's filings-primary value stamped as
    aum_graded, else the row's aum, else screener_aum (the _aum_raw
    value order). Positive values only; None otherwise."""
    for _k in ("aum_graded", "aum", "screener_aum"):
        v = _safe(r.get(_k))
        if v is not None and float(v) > 0:
            return float(v)
    return None


def _ranker_features_of(r):
    return {"expense": _safe(r.get("expense_ratio")),
            "spike": _ranker_spike_of(r),
            "trail_vol": _safe(r.get("etf_trail_vol")),
            "aum": _ranker_aum_of(r)}


def _stage_etf_ranker_append(erank):
    """Stage this run's fund pool snapshot for the training panel:
    one row per post-dedupe fund candidate, features as stamped on
    the frame, theme/category as selection groups them. The append
    itself fires at the daily manifest write (the publication
    point); staging never raises and never blocks selection."""
    global _ETF_RANKER_APPEND
    _ETF_RANKER_APPEND = None
    try:
        if erank is None or not len(erank):
            return
        rows = []
        for _, r in erank.iterrows():
            f = _ranker_features_of(r)
            rows.append({"ticker": str(r["ticker"]),
                         "theme": str(_cap_key_of(r)),
                         "category": str(_etf_category_of(r)),
                         "expense": f["expense"], "spike": f["spike"],
                         "trail_vol": f["trail_vol"], "aum": f["aum"]})
        _ETF_RANKER_APPEND = {"date": run_date(), "rows": rows,
                              "picks": []}
    except Exception as _e:
        log(f"etf ranker: panel snapshot staging failed ({_e}) — "
            f"run unaffected")
        _ETF_RANKER_APPEND = None


def _etf_ranker_prepare(erank):
    """Fit the ETF ranker (etf_ranker.py) on the versioned training
    panel and stamp its ordering on the fund frame: ranker_order
    (0-based position in the frozen tier order), ranker_pred_ret,
    ranker_pred_blow, ranker_eligible. Returns the stamped frame, or
    None on ANY failure in the model path — the caller then keeps
    today's score ordering (fail-safe; the manifest records the
    status). Never raises."""
    global _ETF_RANKER_RUN, _ETF_RANKER_MAP, _ETF_RANKER_GUARANTEE
    _ETF_RANKER_RUN = None
    _ETF_RANKER_MAP = {}
    _ETF_RANKER_GUARANTEE = None
    try:
        import etf_ranker as _rk
    except Exception as _e:
        _ETF_RANKER_RUN = {"version": "etf-ranker-v1-2026-12-06",
                           "recording_only": True,
                           "ranker_status": "fallback",
                           "reason": f"ranker module unavailable: {_e}"}
        log(f"etf ranker: module unavailable ({_e}) — score order "
            f"stands")
        return None
    try:
        if erank is None or not len(erank):
            _ETF_RANKER_RUN = {"version": _rk.VERSION,
                               "recording_only": True,
                               "ranker_status": "fallback",
                               "reason": "no fund candidates"}
            return None
        root = os.path.dirname(os.path.abspath(__file__))
        panel = _rk.load_panel(root)
        cands = []
        for _, r in erank.iterrows():
            f = _ranker_features_of(r)
            cands.append({"ticker": str(r["ticker"]),
                          "expense": f["expense"], "spike": f["spike"],
                          "trail_vol": f["trail_vol"], "aum": f["aum"]})
        res = _rk.fit_predict(root, panel, run_date(),
                              pd.DataFrame(cands))
        if res.get("status") != "active":
            _ETF_RANKER_RUN = {"version": _rk.VERSION,
                               "recording_only": True,
                               "ranker_status": "fallback",
                               "reason": res.get("reason"),
                               "training": res.get("training")}
            log(f"etf ranker: FALLBACK to score order "
                f"({res.get('reason')})")
            return None
        preds = res["predictions"]
        order = list(res["order"])
        pos = {t: i for i, t in enumerate(order)}
        pmap = {str(pr["ticker"]): pr for _, pr in preds.iterrows()}
        out = erank.copy()
        out["ranker_order"] = [pos.get(str(t)) for t in out["ticker"]]
        out["ranker_pred_ret"] = [
            (float(pmap[str(t)]["pred_ret"]) if str(t) in pmap else None)
            for t in out["ticker"]]
        out["ranker_pred_blow"] = [
            (float(pmap[str(t)]["pred_blow"]) if str(t) in pmap else None)
            for t in out["ticker"]]
        out["ranker_eligible"] = [
            (bool(pmap[str(t)]["eligible"]) if str(t) in pmap else None)
            for t in out["ticker"]]
        _ETF_RANKER_MAP = {}
        for t in order:
            pr = pmap[t]
            if bool(pr["eligible"]):
                _ETF_RANKER_MAP[t] = (0, -float(pr["pred_ret"]))
            else:
                _ETF_RANKER_MAP[t] = (1, float(pr["pred_blow"]))
        _ETF_RANKER_RUN = {
            "version": _rk.VERSION, "recording_only": True,
            "ranker_status": "active",
            "decision_date": run_date(),
            "training": res["training"],
            "p_max": float(res["p_max"]),
            "alpha_return": float(res["alpha"]),
            "lambda_blowup": float(res["lambda"]),
            "n_candidates": int(len(preds)),
            "n_eligible": int(preds["eligible"].sum()),
            "predictions": {str(pr["ticker"]): {
                "pred_rel_ret": float(pr["pred_ret"]),
                "pred_blowup_prob": float(pr["pred_blow"]),
                "cap_eligible": bool(pr["eligible"])}
                for _, pr in preds.iterrows()},
            "order": order}
        log(f"etf ranker: ACTIVE — trained on "
            f"{res['training']['n_dates']} dates / "
            f"{res['training']['n_rows']} rows (latest matured "
            f"{res['training']['latest_matured_date']}); "
            f"p_max={res['p_max']:.4f}; "
            f"{int(preds['eligible'].sum())}/{len(preds)} candidates "
            f"cap-eligible")
        return out
    except Exception as _e:
        # clear BOTH globals on any failure: a half-built ordering
        # map must never leak into honorable mentions when the walk
        # itself fell back to score order
        _ETF_RANKER_MAP = {}
        _ETF_RANKER_RUN = {"version": "etf-ranker-v1-2026-12-06",
                           "recording_only": True,
                           "ranker_status": "fallback",
                           "reason": f"ranker prepare failed: {_e}"}
        log(f"etf ranker: prepare FAILED ({_e}) — score order stands")
        return None


def _etf_ranker_manifest_block(rows):
    """The daily manifest's recording-only etf_ranker block, built
    from this run's ranker record joined with the published frame
    rows. When the ranker did not run in this process (a rerender),
    the block says so — the retention/prospective-block precedent."""
    base = {"version": "etf-ranker-v1-2026-12-06",
            "recording_only": True}
    rec = _ETF_RANKER_RUN
    # TOP-SEAT GUARANTEE REMOVED (2026-12-08, Dan's directive):
    # the guarantee no longer exists in the live walk, so the
    # non-active record states the removal, not "inactive".
    _gs_inactive = {"status": "removed", "ticker": None,
                    "displaced_ticker": None, "pred_rel_ret": None}
    if not rec:
        return {**base, "ranker_status": "not_run",
                "reason": "ranker did not run in this process",
                "guaranteed_seat": _gs_inactive}
    if rec.get("ranker_status") != "active":
        out = {**base, "ranker_status": "fallback",
               "reason": rec.get("reason"),
               "guaranteed_seat": _gs_inactive}
        if rec.get("training"):
            out["training"] = rec["training"]
        return out
    preds = rec.get("predictions") or {}
    selected = []
    for row in (rows or []):
        if (str(row.get("kind", "")) == "etf"
                and str(row.get("outcome", "")) == "picked"):
            t = str(row.get("ticker"))
            p = preds.get(t) or {}
            selected.append({"ticker": t,
                             "pred_rel_ret": p.get("pred_rel_ret"),
                             "pred_blowup_prob": p.get("pred_blowup_prob"),
                             "cap_eligible": p.get("cap_eligible")})
    top25 = []
    for t in (rec.get("order") or [])[:25]:
        p = preds.get(t) or {}
        top25.append({"ticker": t,
                      "pred_rel_ret": p.get("pred_rel_ret"),
                      "pred_blowup_prob": p.get("pred_blowup_prob"),
                      "cap_eligible": p.get("cap_eligible")})
    # OLD-PRODUCTION SHADOW SLATE (2026-12-06, Dan's validation
    # program): the fund picks and honorable mentions the pre-ranker
    # score ordering chose from the same gate-passing set on the same
    # inputs, computed by the production selection itself in
    # pick_final and stashed in _ETF_RANKER_SHADOW. Labelled as the
    # never-revised counterfactual; the monthly audits judge the
    # ranker on paired new-vs-old comparisons from this record.
    _sh = _ETF_RANKER_SHADOW
    if _sh is not None:
        def _sh_rec(t):
            p = preds.get(t) or {}
            return {"ticker": t,
                    "pred_rel_ret": p.get("pred_rel_ret"),
                    "pred_blowup_prob": p.get("pred_blowup_prob"),
                    "cap_eligible": p.get("cap_eligible")}
        shadow_block = {
            "label": ("old-production score-order counterfactual "
                      "(never revised)"),
            "picks": [_sh_rec(t) for t in _sh.get("picks") or []],
            "retention_seated": _sh.get("retention_seated"),
            "honorable_mentions": _sh.get("honorable_mentions")}
    else:
        shadow_block = None
    _g = _ETF_RANKER_GUARANTEE or {}
    if _g:
        _gs_active = {"status": "active",
                      "ticker": _g.get("ticker"),
                      "displaced_ticker": _g.get("displaced_ticker"),
                      "pred_rel_ret": _g.get("pred_rel_ret")}
    else:
        # nothing sets the guarantee since its 2026-12-08
        # removal: an active ranker run records the removal,
        # not an "active" seat that does not exist.
        _gs_active = {"status": "removed",
                      "ticker": None,
                      "displaced_ticker": None,
                      "pred_rel_ret": None}
    return {**base, "ranker_status": "active",
            "decision_date": rec.get("decision_date"),
            "training": rec.get("training"),
            "p_max": rec.get("p_max"),
            "alpha_return": rec.get("alpha_return"),
            "lambda_blowup": rec.get("lambda_blowup"),
            "n_candidates": rec.get("n_candidates"),
            "n_eligible": rec.get("n_eligible"),
            "selected": selected, "ranked_top25": top25,
            "guaranteed_seat": _gs_active,
            "shadow_slate_old_production": shadow_block}


def pick_final(adj, args, llm_path):
    """Final picks: n_stocks most-confident stocks + n_etfs most-confident ETFs.

    Each group gets its own sector/category cap, quality floor, expected-value
    floor (no negative-EV picks -- the HGER lesson), and event-dependence veto.
    Adds confidence-weighted est_next_1y and stability grade to each pick.
    """
    veto = args.veto_dep if llm_path else None
    # DEP-BLIND (2026-12-03) + ER UNIFICATION (2026-12-04): every
    # enrichment stamps dep_pick = DEP_BLIND_VALUE for stocks;
    # there is no per-flow switch.
    adj = add_research_columns(adj, llm_path=llm_path)
    # CONSOLIDATED DESIGN (2026-11-23): no step-4 re-check — the
    # mechanical fence inputs now read the step-2 screen stamps
    # carried on the rows; the research fences (dep gate, dep
    # strike, final stability grade) and the portfolio rules below
    # are all that remain at the walk.
    adj = _apply_fence_screen(adj)

    # reset per-run stability-gate record (ticker -> C/D grade)
    global _STABILITY_GATED
    _STABILITY_GATED = {}
    # reset per-run risk-gate record (ticker -> {count, strikes})
    global _RISK_GATED
    _RISK_GATED = {}
    # reset per-run ETF eligibility-gate record (ticker -> reason)
    global _ETF_GATED
    _ETF_GATED = {}
    # reset per-run ETF score-floor and fund-rank records (exact
    # why-not-picked reasons, 2026-12-08)
    global _ETF_FLOOR_GATED
    _ETF_FLOOR_GATED = {}
    global _FUND_RANKED
    _FUND_RANKED = {}
    global _SCORE_FLOOR_GATED
    _SCORE_FLOOR_GATED = {}
    global _ETF_TIER2
    _ETF_TIER2 = {}
    global _ETF_TIER2_CAPPED
    _ETF_TIER2_CAPPED = {}
    # reset per-run fund-retention records (R1 holdover, 2026-11-22;
    # REMOVED from the live walk 2026-12-08, Dan's directive — the
    # run record now states the removal so the daily manifest's
    # etf_selection.retention block carries it explicitly; the
    # old-production shadow walk still runs the rule internally
    # and its writes are snapshot/restored over this record)
    global _ETF_RETENTION
    _ETF_RETENTION = {}
    global _ETF_RETENTION_RUN
    _ETF_RETENTION_RUN = {
        "engaged": False, "status": "removed",
        "rule": "R1 score-band holdover",
        "reason": ("retention removed 2026-12-08 (Dan's "
                   "directive): the live fund slate is the fresh "
                   "walk; prior picks are not re-seated"),
        "retained": []}
    # reset per-run ETF ranker records (2026-12-06)
    global _ETF_RANKER_RUN
    _ETF_RANKER_RUN = None
    global _ETF_RANKER_MAP
    _ETF_RANKER_MAP = {}
    global _ETF_RANKER_APPEND
    _ETF_RANKER_APPEND = None
    global _ETF_RANKER_SHADOW
    _ETF_RANKER_SHADOW = None
    global _ETF_RANKER_GUARANTEE
    _ETF_RANKER_GUARANTEE = None
    global _ETF_OVERLAP_KEYED
    _ETF_OVERLAP_KEYED = False
    # reset per-run stock eligibility-gate record (ticker -> reason)
    global _STOCK_GATED
    _STOCK_GATED = {}
    # reset per-run dedupe record (auditability frame snapshot)
    global _FRAME_DEDUPE_DROPS
    _FRAME_DEDUPE_DROPS = {}
    # reset per-run Variant A offense records (budget exclusions +
    # eligible-set offense ranking; frame/HM reason strings read these)
    global _OFFENSE_BUDGET
    _OFFENSE_BUDGET = {}
    global _OFFENSE_RANKED
    _OFFENSE_RANKED = {}
    global _EV_RANKED
    _EV_RANKED = {}
    global _SHADOW_OFFENSE_PICKS
    _SHADOW_OFFENSE_PICKS = []
    # TWO-STRIKE RISK GATE inputs (2026-10-30): strike counts for every
    # selection candidate; pick_group bars >=2-strike names from picks.
    adj = compute_risk_strikes(adj, llm_path=llm_path)

    # research-driven hard exclusions (rule violations, etc.)
    if "llm_excluded" in adj.columns and adj["llm_excluded"].any():
        _ex = adj[adj["llm_excluded"]]
        for _, r in _ex.iterrows():
            log(f"RESEARCH EXCLUSION: {r['ticker']} — {r.get('llm_exclude_reason', '')}")
        print(f"Research excluded {_ex['ticker'].tolist()}")
        adj = adj[~adj["llm_excluded"]].copy()

    if "kind" in adj.columns:
        srank = adj[adj["kind"] == "stock"]
        erank = adj[adj["kind"] == "etf"]
    else:
        srank, erank = adj, adj.iloc[0:0]

    # share-class dedupe (safety net for Phase B bundles built before the
    # Phase A dedupe): never hold two listings of the same company
    if not srank.empty and "name" in srank.columns:
        srank = srank.copy()
        srank["_ckey"] = srank["name"].str.lower().str.replace(
            r"\b(class [a-c]|inc\.?|corp\.?|corporation|company|co\.?|ltd\.?|plc|holdings?|group)\b",
            "", regex=True).str.replace(r"[^a-z0-9]", "", regex=True)
        srank = srank.sort_values("final_score", ascending=False)
        _dup_mask = srank.duplicated("_ckey", keep="first")
        _dropped_names = list(srank.loc[_dup_mask, "ticker"]) if _dup_mask.any() else []
        if _dup_mask.any():
            _kept_by_key = dict(zip(srank.loc[~_dup_mask, "_ckey"],
                                    srank.loc[~_dup_mask, "ticker"]))
            for _dt, _dk in zip(srank.loc[_dup_mask, "ticker"],
                                srank.loc[_dup_mask, "_ckey"]):
                _FRAME_DEDUPE_DROPS[str(_dt)] = (
                    f"share-class duplicate of {_kept_by_key.get(_dk, '?')} "
                    f"— kept the higher-scoring listing")
        srank = srank[~_dup_mask].drop(columns=["_ckey"])
        if _dropped_names:
            log(f"share-class dedupe: {len(_dropped_names)} duplicate listings "
                f"removed: {_dropped_names}")

    # ETF portfolio dedupe: never hold two wrappers of the same portfolio
    # (ETF analogue of the GOOG/GOOGL rule, e.g. QQQ vs QQQM). Keyed on a
    # small alias map for known identical-portfolio pairs surfaced by
    # research, falling back to normalized fund name.
    if not erank.empty and "name" in erank.columns:
        erank = erank.copy()
        _noname = (erank["name"].str.lower()
                   .str.replace(r"\b(etf|trust|fund|index|shares?)\b", "", regex=True)
                   .str.replace(r"[^a-z0-9]", "", regex=True))
        erank["_pkey"] = [_ETF_PORTFOLIO_ALIASES.get(str(t).lower(), n)
                          for t, n in zip(erank["ticker"], _noname)]
        erank = erank.sort_values("final_score", ascending=False)
        _dup_mask = erank.duplicated("_pkey", keep="first")
        _dropped_names = list(erank.loc[_dup_mask, "ticker"]) if _dup_mask.any() else []
        if _dup_mask.any():
            _kept_by_key = dict(zip(erank.loc[~_dup_mask, "_pkey"],
                                    erank.loc[~_dup_mask, "ticker"]))
            for _dt, _dk in zip(erank.loc[_dup_mask, "ticker"],
                                erank.loc[_dup_mask, "_pkey"]):
                _FRAME_DEDUPE_DROPS[str(_dt)] = (
                    f"duplicate portfolio wrapper of "
                    f"{_kept_by_key.get(_dk, '?')} "
                    f"— kept the higher-scoring listing")
        erank = erank[~_dup_mask].drop(columns=["_pkey"])
        if _dropped_names:
            log(f"ETF portfolio dedupe: {len(_dropped_names)} duplicate "
                f"wrappers removed: {_dropped_names}")

    # ETF RANKER (2026-12-06): stage this run's fund pool snapshot for
    # the training panel (appended at the daily manifest write; the
    # staging never raises), then fit the ranker on the panel and stamp
    # its ordering on the fund frame. Any failure in the model path
    # leaves the historical score ordering in force for this run
    # (fail-safe; the manifest records the ranker status).
    _stage_etf_ranker_append(erank)
    _erank_plain = erank
    _rk_stamped = _etf_ranker_prepare(erank)
    if _rk_stamped is not None:
        erank = _rk_stamped

    def pick_group(ranked, n, cap, label):
        global _ETF_RANKER_GUARANTEE
        # STABILITY GATE (2026-10-16, Dan's call after DELL): a pick slot
        # requires stability B or better. The system knew DELL was fragile
        # (C: 76% vol, -32% drawdown) and picked it anyway on EV because
        # stability graded but never constrained. C/D names are still
        # researched, keep their EVs, and can appear as honorable mentions —
        # they just can't be buys. Empty slots beat fragile picks.
        if "stability" in ranked.columns:
            gated = ranked[~ranked["stability"].isin(["A", "B"])]
            if len(gated):
                log(f"stability gate (B-or-better): {len(gated)} {label} "
                    f"barred from picks: "
                    f"{[str(t) + '(' + str(s) + ')' for t, s in zip(gated['ticker'], gated['stability'])]}")
                for t, s in zip(gated["ticker"], gated["stability"]):
                    _STABILITY_GATED[str(t)] = str(s)
            ranked = ranked[ranked["stability"].isin(["A", "B"])].copy()
        else:
            log(f"WARNING: stability gate skipped for {label} — no "
                f"'stability' column on ranked frame")
        # TWO-STRIKE RISK GATE (2026-10-30, Dan delegated judgment after
        # the October audit): the audit's §11 cohort — names carrying >=2
        # of {earnings <=14d, 6m run >=50%, implied_upside <0, dep >=0.40}
        # — went 75% negative with a 26% deep-loss rate vs 4% for the
        # rest, and contained every blowup (FTNT, FFIV, TWLO, NTAP).
        # >=2-strike names keep their EVs and can appear as honorable
        # mentions with the strike detail — they just can't be buys.
        if "risk_strike_count" in ranked.columns:
            rgated = ranked[ranked["risk_strike_count"] >=
                            RISK_GATE_MIN_STRIKES]
            if len(rgated):
                log(f"risk-flag gate (>={RISK_GATE_MIN_STRIKES} strikes): "
                    f"{len(rgated)} {label} barred from picks: "
                    f"{[str(t) + '(' + str(c) + ' strikes: ' + ', '.join(s) + ')' for t, c, s in zip(rgated['ticker'], rgated['risk_strike_count'], rgated['risk_strikes'])]}")
                for t, c, s in zip(rgated["ticker"],
                                   rgated["risk_strike_count"],
                                   rgated["risk_strikes"]):
                    _RISK_GATED[str(t)] = {"count": int(c),
                                           "strikes": list(s)}
            ranked = ranked[ranked["risk_strike_count"] <
                            RISK_GATE_MIN_STRIKES].copy()
        else:
            log(f"WARNING: risk-flag gate skipped for {label} — no "
                f"'risk_strike_count' column on ranked frame")
        # STOCK ELIGIBILITY GATE (2026-11-06, Dan shipped on the stock
        # test battery): stocks only. A stock cannot be picked when
        # analyst implied upside is negative (targets below price —
        # October's strongest single separator: iu>=0 picks +3.2% vs
        # iu<0 picks -18.1%). The gate's second leg (dep_used >= 0.30
        # bars) was CONVERTED on 2026-12-02 (Dan's ship directive;
        # K1 of combined_program_2026-12-02): dependence no longer
        # excludes — est_parts subtracts the DEP_GATE_HAIRCUT from
        # the expected return of every stock at or above the line
        # and the name competes on the haircut figure. Validation-half reconstructions: the iu leg
        # alone flipped picks -2.0% -> +1.1%; both legs -> +2.9% kept
        # picks / +3.0% reconstructed, deep-loss ~1.5%. Missing
        # implied upside never bars (it is computed pre-selection for
        # every candidate; absence is a data gap, not a verdict).
        # Barred names keep their EVs and can appear as honorable
        # mentions. A third leg joined 2026-11-21 (the EY band; see
        # EY_BAND_LO for its frozen-test provenance): a mechanical
        # earnings yield inside the slightly-negative band bars the
        # name the same way; an undetermined yield never bars. Two
        # more legs joined later the same day (the balance-sheet
        # pockets; see BS_CASH_SHARE_MAX / BS_LEVERAGE_MIN): a
        # cash-heavy or almost debt-free balance sheet bars the
        # name the same way; an undetermined ratio never bars. A
        # sixth leg joined 2026-11-22 (the net-income near-zero
        # band; see NI_EV_BAND_LO): a mechanical net income /
        # enterprise value inside the frozen band bars the name
        # the same way; an undetermined value never bars.
        if label == "stocks":
            _sfails = {}
            for _, r in ranked.iterrows():
                _iu = _safe(r.get("implied_upside"))
                _why = []
                if _iu is not None and _iu < 0:
                    _why.append(f"implied upside {_iu:+.1%} < 0")
                # EY BAND LEG (2026-11-21, Dan's ship directive; see
                # EY_BAND_LO): the mechanical earnings yield stamped
                # by ey_feed in the enrichment path. Fail-soft like
                # the test: ey None (uncovered) never bars.
                _ey = _safe(r.get("ey"))
                if _ey is not None and EY_BAND_LO <= _ey <= EY_BAND_HI:
                    _why.append(
                        f"earnings yield {_ey * 100:.2f}% in the "
                        f"slightly-negative band {EY_BAND_LO * 100:.2f}% "
                        f"to {EY_BAND_HI * 100:.2f}% (10-K filed "
                        f"{r.get('ey_filed')})")
                # CASH POCKET LEG (2026-11-21, Dan's ship directive;
                # see BS_CASH_SHARE_MAX): cash & equivalents at or
                # above the frozen share of total assets bars.
                # Fail-soft: an undetermined share never bars.
                _cs = _safe(r.get("cash_share"))
                if _cs is not None and _cs >= BS_CASH_SHARE_MAX:
                    _why.append(
                        f"cash {_cs * 100:.2f}% of assets at or "
                        f"above the {BS_CASH_SHARE_MAX * 100:.2f}% "
                        f"line (10-K filed {r.get('cash_filed')})")
                # LOW-DEBT POCKET LEG (2026-11-21, Dan's ship
                # directive; see BS_LEVERAGE_MIN): total debt
                # strictly below the frozen share of total assets
                # bars. Fail-soft: no leverage on file (including
                # no debt version at all) never bars.
                _lv = _safe(r.get("leverage"))
                if _lv is not None and _lv < BS_LEVERAGE_MIN:
                    _why.append(
                        f"debt {_lv * 100:.2f}% of assets below "
                        f"the {BS_LEVERAGE_MIN * 100:.2f}% floor "
                        f"(10-K filed {r.get('lev_debt_filed')})")
                # NET-INCOME BAND LEG (2026-11-22, Dan's ship
                # directive; see NI_EV_BAND_LO): the mechanical
                # net income / enterprise value stamped by
                # ey_feed in the enrichment path; a determined
                # value inside the frozen near-zero band bars.
                # Fail-soft: an undetermined value never bars.
                _nv = _safe(r.get("ni_ev"))
                if _nv is not None and NI_EV_BAND_LO <= _nv <= NI_EV_BAND_HI:
                    _why.append(
                        f"net income yield {_nv * 100:.2f}% in "
                        f"the near-zero band "
                        f"{NI_EV_BAND_LO * 100:.2f}% to "
                        f"{NI_EV_BAND_HI * 100:.2f}% (10-K filed "
                        f"{r.get('ni_filed')})")
                if _why:
                    _sfails[str(r["ticker"])] = ", ".join(_why)
            if _sfails:
                log(f"stock eligibility gate (implied upside >= 0, "
                    f"EY outside "
                    f"[{EY_BAND_LO * 100:.2f}%, {EY_BAND_HI * 100:.2f}%], "
                    f"cash < {BS_CASH_SHARE_MAX * 100:.2f}% of assets, "
                    f"debt >= {BS_LEVERAGE_MIN * 100:.2f}% of assets, "
                    f"NI/EV outside [{NI_EV_BAND_LO * 100:.2f}%, "
                    f"{NI_EV_BAND_HI * 100:.2f}%]): "
                    f"{len(_sfails)} "
                    f"stocks barred from picks: "
                    f"{[t + ' (' + w + ')' for t, w in _sfails.items()]}")
                for t, w in _sfails.items():
                    _STOCK_GATED[t] = f"stock eligibility gate ({w})"
                ranked = ranked[~ranked["ticker"].astype(str)
                                .isin(set(_sfails))].copy()
        # ETF ELIGIBILITY GATE, TIERED (2026-11-06: R7 core + tier-2
        # proven-strength lane — see _etf_tier_of): ETFs only. Tier 1 is
        # the validated R7 (run <= +15%, dep <= 0.20). Tier 2 admits
        # extended/higher-dep names whose drawdown record is shallow
        # and rare (the October winners' profile), slot-capped after
        # selection. Barred names keep their EVs and can appear as
        # honorable mentions.
        if label == "ETFs":
            _fails = {}
            _tier2_names = []
            for _, r in ranked.iterrows():
                _tier, _why = _etf_tier_of(r)
                if _tier is None:
                    _fails[str(r["ticker"])] = _why
                elif _tier == 2:
                    _tier2_names.append(str(r["ticker"]))
            if _tier2_names:
                log(f"etf strike lane (exactly 1 strike against the "
                    f"lines: run +{ETF_STRIKE_MAX_RUN:.0%}, dep "
                    f"{ETF_STRIKE_MAX_DEP:.2f}, maxdd "
                    f"{ETF_STRIKE_MIN_MAXDD:.0%}, dd_freq "
                    f"{ETF_STRIKE_MAX_DDFREQ:.2f}): {len(_tier2_names)} "
                    f"ETFs eligible with one strike: {_tier2_names}")
                for t in _tier2_names:
                    _ETF_TIER2[t] = True
            # BENCHMARK SELF-EXCLUSION (2026-11-07, shipped with the
            # base-only EV): the ETF benchmark is this leg's yardstick,
            # not a pick candidate — a fund cannot beat itself. Under
            # the retired price-term EV its estimate never topped the
            # list; the base-rate core ranks it first on research
            # scores alone (Nov 6 bundle rehearsal: VOO +5.0%, the top
            # ETF), so the structural ineligibility is now explicit.
            # VGT remains eligible in this leg: it is the STOCK
            # benchmark and is measured here against VOO, not itself.
            _bench = etf_benchmark(args)
            if _bench:
                for _, r in ranked.iterrows():
                    if str(r["ticker"]) == str(_bench):
                        _fails[str(r["ticker"])] = (
                            f"benchmark fund {_bench} is the ETF "
                            f"yardstick, not a pick candidate")
            # FUND LIQUIDATION PICK BAR (2026-12-04, correctness
            # ship — fund_liquidation_pick_bar_2026-12-04/SHIP.md):
            # a fund whose current assessment codes closure_notice
            # has announced a liquidation, merger, or closure; the
            # P2 census puts the median announcement-to-last-trade
            # span at 20 days, so a one-year-horizon pick in it is
            # incoherent. The fact is coded in this flow (step-3
            # ETF EVENT CODING) and until now was read only by the
            # watchlist ratings' lifecycle leg (compute_rating);
            # the pick path bars it here, in the same gate record
            # as the strike bars, so the fund stays honorable-
            # mention eligible with the reason named. sponsor_
            # trouble is NOT required: this is the eligibility
            # question, not the sell/hold one. Fail-soft like the
            # other legs: facts not coded for the row never bar.
            for _, r in ranked.iterrows():
                _ef = _facts_of(r)
                if _ef is not None and _ef.get("closure_notice"):
                    _fails[str(r["ticker"])] = (
                        "liquidation announced (closure_notice "
                        "coded): the fund is terminating and will "
                        "return cash to holders")
            if _fails:
                log(f"etf eligibility gate: {len(_fails)} ETFs barred "
                    f"from picks: "
                    f"{[t + ' (' + w + ')' for t, w in _fails.items()]}")
                for t, w in _fails.items():
                    _ETF_GATED[t] = (f"etf eligibility gate ({w})")
                ranked = ranked[~ranked["ticker"].astype(str)
                                .isin(set(_fails))].copy()
        # expected-value floor first: never pick a negative-EV name.
        # ETFs use their own floor (2026-11-06): in no-momentum EV units
        # the validated floor is 0% — the gate and the dep/downside
        # terms do the protective work the old +3% did in momentum
        # units. Stocks keep --min-est.
        # ETF SCORE (2026-11-12): in live mode the fund figure is
        # the 0-100 score and the fund floor is 50 on that scale
        # (picks only). The percent --min-est-etf semantics died with
        # the old formula. Stocks keep --min-est.
        _floor = ((50.0 if _EV_MODE == "live"
                   else getattr(args, "min_est_etf", 0.0))
                  if label == "ETFs" else args.min_est)
        cut = ranked[ranked["est_next_1y"] < _floor]
        if len(cut):
            _floor_lbl = (f"score {_floor:.0f}"
                          if label == "ETFs" and _EV_MODE == "live"
                          else f"{_floor:+.1%}")
            log(f"est floor ({_floor_lbl}): {len(cut)} {label} excluded: "
                f"{cut['ticker'].tolist()}")
        if label == "ETFs" and _EV_MODE == "live" and len(cut):
            # EXACT WHY-NOT-PICKED (2026-12-08, Dan's directive):
            # record every fund the score floor bars, with its
            # score, so its honorable-mention reason names the
            # floor instead of the generic outranked sentence.
            for _ft, _fs in zip(cut["ticker"].astype(str),
                                cut["est_next_1y"]):
                try:
                    _ETF_FLOOR_GATED[str(_ft)] = float(_fs)
                except Exception:
                    pass
        est_ok = ranked[ranked["est_next_1y"] >= _floor]
        # EV shortlist: final_score's job is the quality floor (min_score);
        # among floor-passers, expected value ranks and selects. The number
        # the chart shows is the number that awards places.
        # VARIANT A — OFFENSE-RANKED STOCK SELECTION (shipped 2026-11-07;
        # SUPERSEDED 2026-11-16 evening by Dan's directive to switch to
        # expected-return ordering — see the EV ORDERING note at the sort
        # below. The pain budget and the offense records from this design
        # are retained; the ranking key is what changed.)
        # Original Variant A note (shipped 2026-11-07
        # on Dan's approval, under the refined mandate: "continue to do
        # well" is the mandate's offensive clause, and going negative
        # inside a correction is acceptable when the name does well over
        # the next year — evidence in offensive_study_2026-11-07/,
        # balanced_study_2026-11-07/ and selection_offense_2026-11-07/).
        # STOCKS ONLY: eligibility is untouched (final_score floor,
        # stability B-or-better, two-strike gate, iu/dep eligibility
        # gate, the +5% EV floor above), but among eligible names the
        # momentum leg (offense score) awards the places instead of EV,
        # after a pain budget removes the eligible set's extreme-vol
        # tail (vol60 above its own 95th percentile; excluded names stay
        # honorable-mention eligible). Six-year backtest (survivor-
        # flattered, top-slice effects): momentum-leg selection +20.3%
        # fwd252 vs the EV blend's +6.9%, winner capture 30% vs 17%;
        # the budget trims the worst pain slice. EV remains the printed
        # number, the display sort, and the floor. ETFs unchanged.
        # Judged by the Nov 30 audit on live picks vs the evaluated
        # cohort (pre-registered with the ship).
        if label == "stocks" and len(est_ok):
            est_ok = est_ok.copy()
            est_ok["offense_score"] = [_offense_score_of(r)
                                       for _, r in est_ok.iterrows()]
            _nosc = int(est_ok["offense_score"].isna().sum())
            # ELIGIBLE SNAPSHOT (logging package, 2026-11-13): capture
            # the eligible set — every eligible name with its offense
            # score and vol60; the snapshot is written before the
            # offense sort. Recording only; the writer never raises.
            _elig_snap = [{"ticker": str(_er["ticker"]),
                           "offense_score": _safe(_er.get("offense_score")),
                           "vol60": _safe(_er.get("vol60")),
                           "vol_budget_barred": False}
                          for _, _er in est_ok.iterrows()]
            # VOLATILITY BUDGET REMOVED (2026-11-24, Dan's
            # directive): the Variant A pain budget that trimmed the
            # eligible set's extreme-vol tail (vol60 above its own
            # 95th percentile) was removed after the construction
            # sweep found removal DOMINANT on the clean 57-date bed
            # (return +17.6pp, blowups -1.6pp, losing slates flat;
            # studies_2026-11-24/construction_sweep). The eligible
            # set now goes to the EV ranking untrimmed;
            # _OFFENSE_BUDGET stays empty and every snapshot row
            # records vol_budget_barred=False.
            _write_eligible_snapshot(_elig_snap)
            # EV ORDERING (Dan's directive, 2026-11-16 evening): the
            # confirmation panel closed NOT CONFIRMED under its frozen
            # bar (combined pooled paired +2.80pp vs the +3pp bar;
            # blowups 8.8% EV vs 17.5% offense), and Dan directed the
            # switch as a judgment call anyway. Eligible stocks are now
            # ranked by expected return (est_next_1y). Everything else
            # is unchanged: all gates and floors stand. (The vol pain
            # budget that once trimmed the eligible set's extreme-vol
            # tail before ranking was removed 2026-11-24.) The offense
            # ranking is still
            # computed and recorded (_OFFENSE_RANKED, the eligible
            # snapshot, frame-row offense_score) and the offense-ordered
            # shadow slate is recorded in the manifest, so the Nov 30
            # audit keeps the price-run counterfactual on live data.
            _off_sorted = est_ok.sort_values("offense_score",
                                             ascending=False,
                                             na_position="last")
            for _i, _t in enumerate(_off_sorted["ticker"].astype(str), 1):
                _OFFENSE_RANKED[_t] = (_i, len(est_ok))
            est_ok = est_ok.sort_values("est_next_1y", ascending=False,
                                        na_position="last")
            for _i, _t in enumerate(est_ok["ticker"].astype(str), 1):
                _EV_RANKED[_t] = (_i, len(est_ok))
            log(f"EV-ordered selection: ranking {len(est_ok)} eligible "
                f"stocks by expected return (est_next_1y); offense "
                f"ranking recorded for audit monitoring; {_nosc} names "
                f"without z components in the shadow ranking")
        else:
            est_ok = est_ok.sort_values("est_next_1y", ascending=False)
        # ETF RANKER (2026-12-06): when the ranker is active for this
        # run (its ordering stamped on the ranked frame by pick_final),
        # the fund walk consumes a ranker-ordered copy of the eligible
        # set, and the cap tiebreak + overlap eviction key on ranker
        # order — the tested construction. Retention below still
        # receives the score-ordered est_ok, exactly as today. Stocks
        # never carry the stamp, so this is inert for them.
        _est_walk = est_ok
        _rk_key = None
        if (label == "ETFs" and len(est_ok)
                and "ranker_order" in est_ok.columns
                and bool(est_ok["ranker_order"].notna().any())):
            _est_walk = est_ok.sort_values(
                ["ranker_order", "ticker"], ascending=[True, True],
                na_position="last").copy()

            def _rk_key(r):
                _p = _safe(r.get("ranker_order"))
                return -float(_p) if _p is not None else float("-inf")
        if len(_est_walk):
            # EXACT WHY-NOT-PICKED (2026-12-08, Dan's directive):
            # the seating function silently skips any row whose
            # final_score is under min_score (the quality floor);
            # record those names here so their reason names the
            # floor instead of an outranked sentence.
            for _, _sr in _est_walk.iterrows():
                _sf = _safe(_sr.get("final_score"))
                if _sf is not None and _sf < args.min_score:
                    _SCORE_FLOOR_GATED[str(_sr["ticker"])] = float(_sf)
        if label == "ETFs" and len(_est_walk):
            # EXACT WHY-NOT-PICKED (2026-12-08, Dan's directive):
            # record each eligible fund's position in the walk's
            # own selection order, so a fund that simply ranked
            # below the pick line states its exact rank instead of
            # the generic sentence.
            for _i, _t in enumerate(_est_walk["ticker"].astype(str), 1):
                _FUND_RANKED[str(_t)] = (_i, len(_est_walk))
        first = pick_top_with_sector_cap(_est_walk, n=n, max_per_sector=cap,
                                         min_score=args.min_score, veto_dep=veto,
                                         tiebreak_key=_rk_key)
        first = first.copy()
        first["pick_pass"] = 1
        # second pass: fill empty slots with the next-best floor-passers.
        # The category cap is HARD: the fill pass may not exceed it either.
        # Within the cap, prefer categories not yet represented before
        # doubling up. An empty slot beats a redundant third-of-theme.
        # (Hard floors — score, est, veto, gates — never bend.)
        if len(first) < n:
            taken = set(first["ticker"]) if len(first) else set()
            taken_counts = (Counter(_cap_key_of(r)
                                    for _, r in first.iterrows())
                            if len(first) else Counter())
            rest = _est_walk[~_est_walk["ticker"].isin(taken)].copy()
            rest["_capkey"] = rest.apply(_cap_key_of, axis=1)
            rest = rest[rest["_capkey"].map(lambda s: taken_counts.get(s, 0) < cap).astype(bool)]
            if not rest.empty:
                rest["_newcat"] = (~rest["_capkey"].isin(set(taken_counts))).astype(int)
                if _rk_key is not None and "ranker_order" in rest.columns:
                    rest = rest.sort_values(["_newcat", "ranker_order"],
                                            ascending=[False, True],
                                            na_position="last")
                else:
                    _fillkey = "est_next_1y"
                    rest = rest.sort_values(["_newcat", _fillkey],
                                            ascending=[False, False],
                                            na_position="last")
                rest = rest.drop(columns=["_newcat", "_capkey"])
            fill = pick_top_with_sector_cap(rest, n=n - len(first),
                                            max_per_sector=cap,
                                            min_score=args.min_score,
                                            veto_dep=veto,
                                            initial_counts=taken_counts,
                                            tiebreak_key=_rk_key)
            if len(fill):
                fill = fill.copy()
                fill["pick_pass"] = 2
                log(f"fill pass ({label}): +{len(fill)} within category cap: "
                    f"{fill['ticker'].tolist()}")
                first = pd.concat([first, fill], ignore_index=True)
        if label == "stocks" and len(est_ok):
            # SHADOW OFFENSE SLATE (audit monitoring, 2026-11-16): rerun
            # the same two-pass selection on the offense-sorted eligible
            # set and record which names price-run ordering would have
            # picked, so the audit can score the live counterfactual
            # without reconstructing it from frame rows. Recording only;
            # never raises, never affects the real selection.
            try:
                _sh = est_ok.sort_values("offense_score", ascending=False,
                                         na_position="last")
                _sh_first = pick_top_with_sector_cap(
                    _sh, n=n, max_per_sector=cap,
                    min_score=args.min_score, veto_dep=veto)
                _sh_taken = (list(_sh_first["ticker"])
                             if len(_sh_first) else [])
                if len(_sh_first) < n:
                    _sh_counts = (Counter(_cap_key_of(r)
                                          for _, r in
                                          _sh_first.iterrows())
                                  if len(_sh_first) else Counter())
                    _sh_rest = _sh[~_sh["ticker"].isin(
                        set(_sh_taken))].copy()
                    _sh_rest["_capkey"] = _sh_rest.apply(_cap_key_of,
                                                         axis=1)
                    _sh_rest = _sh_rest[_sh_rest["_capkey"].map(
                        lambda s: _sh_counts.get(s, 0) < cap).astype(bool)]
                    if not _sh_rest.empty:
                        _sh_rest["_newcat"] = (
                            ~_sh_rest["_capkey"].isin(
                                set(_sh_counts))).astype(int)
                        _sh_rest = _sh_rest.sort_values(
                            ["_newcat", "offense_score"],
                            ascending=[False, False],
                            na_position="last")
                        _sh_rest = _sh_rest.drop(
                            columns=["_newcat", "_capkey"])
                    _sh_fill = pick_top_with_sector_cap(
                        _sh_rest, n=n - len(_sh_first),
                        max_per_sector=cap, min_score=args.min_score,
                        veto_dep=veto, initial_counts=_sh_counts)
                    if len(_sh_fill):
                        _sh_taken += list(_sh_fill["ticker"])
                _SHADOW_OFFENSE_PICKS.clear()
                _SHADOW_OFFENSE_PICKS.extend(
                    [str(_t) for _t in _sh_taken])
                _real = (list(first["ticker"]) if len(first) else [])
                log(f"shadow offense slate (audit monitoring): "
                    f"{_SHADOW_OFFENSE_PICKS}; overlap with EV picks "
                    f"{len(set(_real) & set(_SHADOW_OFFENSE_PICKS))}"
                    f"/{len(_real)}")
            except Exception as _she:
                log(f"shadow offense slate failed (recording only): "
                    f"{_she}")
        if label == "ETFs" and len(first):
            # redundancy is not diversification: enforce the overlap cap on
            # the selected portfolio (post-selection repair, not pre-filter)
            first = repair_etf_overlap(first, _est_walk,
                                       max_overlap=args.max_etf_overlap,
                                       cap=cap, min_score=args.min_score,
                                       veto_dep=veto, order_key=_rk_key)
            # tier-2 (one-strike) picks were slot-capped under the
            # tiered gate; the cap was removed 2026-11-06 late, so this
            # call is now a no-op kept for the eviction bookkeeping path
            first = enforce_etf_tier2_cap(first, _est_walk, cap=cap,
                                          min_score=args.min_score,
                                          veto_dep=veto)
        # RETENTION + GUARANTEE GATE (2026-12-08, Dan's directive):
        # the block below now runs ONLY for the old-production
        # shadow walk (_ETF_SHADOW_WALK), whose slate definition
        # is frozen for the Feb 2027 audit. The live walk removed
        # both mechanisms: the fresh walk above is the live slate.
        if label == "ETFs" and llm_path and _EV_MODE == "live" \
                and len(first) and _ETF_SHADOW_WALK:
            # FUND RETENTION (R1 score-band holdover, shipped
            # 2026-11-22 — see RETENTION_BAND and
            # _apply_etf_retention): the fresh walk above stands
            # exactly as computed; the holdover then re-seats prior
            # picks inside the band before the remaining seats fill
            # from the same candidate order. Daily Phase B only
            # (llm_path, live score scale): the watchlist rates a
            # fixed list and never reaches pick_final, and the band
            # is denominated in live-mode score points. Fail-soft
            # like the other recording/selection overlays — a
            # retention failure leaves the fresh walk standing and
            # is logged, never silent.
            # TOP-SEAT GUARANTEE (2026-12-06, Dan's directive):
            # when the ranker ordered this walk, its first-seated
            # fund (the fresh slate's smallest ranker_order — the
            # walk's swaps and the overlap repair can never remove
            # the top-priority fund) is guaranteed its seat against
            # the retention holdover, and the guarantee is recorded
            # for the manifest. The shadow walk runs on the
            # unstamped frame (no ranker_order column), so it never
            # computes a guarantee.
            _guarantee = None
            if _rk_key is not None and len(first) \
                    and "ranker_order" in first.columns:
                try:
                    _ord = pd.to_numeric(first["ranker_order"],
                                         errors="coerce")
                    if _ord.notna().any():
                        _grow = first.loc[_ord.idxmin()]
                        _guarantee = str(_grow["ticker"])
                        _ETF_RANKER_GUARANTEE = {
                            "ticker": _guarantee,
                            "displaced_ticker": None,
                            "pred_rel_ret": _safe(
                                _grow.get("ranker_pred_ret"))}
                except Exception as _g_e:
                    log(f"etf ranker guarantee: computation failed "
                        f"({_g_e}) \u2014 no guarantee this run")
                    _guarantee = None
                    _ETF_RANKER_GUARANTEE = None
            try:
                first = _apply_etf_retention(
                    first, est_ok, n=n, cap=cap,
                    min_score=args.min_score, veto=veto,
                    guarantee=_guarantee)
            except Exception as _ret_e:
                log(f"etf retention: FAILED ({_ret_e}) — fresh "
                    f"walk stands")
        elif label == "ETFs" and llm_path and _EV_MODE == "live" \
                and len(first):
            # LIVE WALK (2026-12-08): retention and the top-seat
            # guarantee are removed — the fresh walk stands as
            # the live fund slate; no prior pick is re-seated and
            # no fund is pre-seated. The manifest records the
            # removal (etf_selection.retention, seeded at the
            # pick_final reset, and etf_ranker.guaranteed_seat).
            log("etf retention: removed 2026-12-08 (Dan's "
                "directive) — fresh walk is the live fund slate")
        # divergence self-check (informational, not a gate): how much does
        # final_score-ordered selection disagree with pure EV ordering?
        # Flags high-EV unpicked names (e.g. HPE) for the monthly audit.
        try:
            ev_rank = est_ok.sort_values("est_next_1y", ascending=False)
            ev_top = list(ev_rank["ticker"].head(n))
            sel = list(first["ticker"]) if len(first) else []

            def _fmt(t):
                v = float(ev_rank.loc[ev_rank["ticker"] == t,
                                     "est_next_1y"].iloc[0])
                return "%s(%+.1f%%)" % (t, 100 * v)

            hi_unpicked = [_fmt(t) for t in ev_top if t not in sel]
            lo_picked = [_fmt(t) for t in sel if t not in ev_top]
            log("selection/divergence check (%s): EV-top-%d overlap %d/%d; "
                "high-EV unpicked: %s; picked outside EV-top-%d: %s"
                % (label, n, n - len(hi_unpicked), n,
                   hi_unpicked or ["none"], n, lo_picked or ["none"]))
            # opportunity cost of each constraint-driven exclusion: state the
            # binding constraint and the EV gap to the lowest-EV pick — the
            # honest margin for "include X within N slots" is displacing the
            # weakest pick. Feeds the monthly audit's cap-vs-return question.
            if hi_unpicked and sel:
                sec_of, ev_of = {}, {}
                for t in set(ev_top) | set(sel):
                    r_ = ev_rank.loc[ev_rank["ticker"] == t].iloc[0]
                    ev_of[t] = float(r_["est_next_1y"])
                    sec_of[t] = str(r_.get("sector", ""))
                sec_counts = {}
                for t in sel:
                    sec_counts[sec_of[t]] = sec_counts.get(sec_of[t], 0) + 1
                min_pick = min(sel, key=lambda t: ev_of[t])
                for t in ev_top:
                    if t in sel:
                        continue
                    why = ("%s cap full" % sec_of[t]
                           if sec_counts.get(sec_of[t], 0) >= cap
                           else "final_score order")
                    gap = 100 * (ev_of[t] - ev_of[min_pick])
                    log("  opportunity cost (%s): %s(%+.1f%%) unpicked [%s]; "
                        "including it within %d slots displaces lowest-EV "
                        "pick %s(%+.1f%%) — EV gap %+.1fpp"
                        % (label, t, 100 * ev_of[t], why, n,
                           min_pick, 100 * ev_of[min_pick], gap))
        except Exception as e:
            log("selection/divergence check (%s): skipped (%s)" % (label, e))
        return first

    # OLD-PRODUCTION SHADOW SLATE (2026-12-06, Dan's validation
    # program): when the ranker is active, also compute — with the
    # production selection itself, on the unstamped frame — the fund
    # picks and honorable mentions the pre-ranker score ordering
    # would have chosen from the same gate-passing set on the same
    # inputs, and stash them for the manifest's etf_ranker block as
    # the never-revised counterfactual the monthly audits judge the
    # ranker against (paired new-vs-old on identical pools/dates).
    # Recording only: every selection global the shadow run touches
    # is snapshotted and restored, and ledger appends are suppressed
    # for its duration, so the real selection below is exactly the
    # run that would have happened without it. Never raises.
    if _rk_stamped is not None:
        log("etf ranker shadow: computing the old-production "
            "counterfactual slate (recording only) — the duplicate "
            "fund walk in the log section that follows is the shadow")
        try:
            _sh_names = ("_STABILITY_GATED", "_RISK_GATED",
                         "_ETF_GATED", "_ETF_FLOOR_GATED",
                         "_FUND_RANKED", "_SCORE_FLOOR_GATED",
                         "_ETF_TIER2",
                         "_ETF_TIER2_CAPPED", "_LAST_OVERLAP_DROPS",
                         "_ETF_RETENTION", "_ETF_RETENTION_RUN",
                         "_ETF_OVERLAP_KEYED", "_ETF_RANKER_MAP",
                         "_ETF_RANKER_RUN", "_ETF_RANKER_GUARANTEE",
                         "_ETF_SHADOW_WALK")
            _sh_saved = {}
            for _k in _sh_names:
                _v = globals().get(_k)
                _sh_saved[_k] = (dict(_v) if isinstance(_v, dict)
                                 else _v)
            _sh_append = globals().get("ledger_append")
            globals()["ledger_append"] = lambda *a, **k: None
            # the shadow must see the pre-ranker world: no ranker
            # ordering map, no active-ranker flag for reason wording
            globals()["_ETF_RANKER_MAP"] = {}
            globals()["_ETF_RANKER_RUN"] = None
            # and the retention block inside pick_group must run
            # for this walk only (the frozen shadow definition):
            # the live walk removed retention + the guarantee on
            # 2026-12-08 and skips the block on this flag
            globals()["_ETF_SHADOW_WALK"] = True
            try:
                _sh_etfs = pick_group(_erank_plain, args.n_etfs,
                                      args.max_per_etf_category,
                                      "ETFs")
                _sh_retained = sorted(
                    str(t) for t in (_ETF_RETENTION or {}).keys())
                _sh_hm = honorable_mentions(adj, _sh_etfs, args)
            finally:
                globals()["ledger_append"] = _sh_append
                for _k, _v in _sh_saved.items():
                    globals()[_k] = _v
            _ETF_RANKER_SHADOW = {
                "picks": ([str(t) for t in _sh_etfs["ticker"]]
                          if _sh_etfs is not None and len(_sh_etfs)
                          else []),
                "retention_seated": _sh_retained,
                "honorable_mentions": [
                    {"ticker": str(h.get("ticker")),
                     "reason": str(h.get("reason", ""))}
                    for h in (_sh_hm or [])
                    if str(h.get("kind", "")) == "etf"]}
            _sh_hm_tickers = [h["ticker"] for h in
                              _ETF_RANKER_SHADOW["honorable_mentions"]]
            log(f"etf ranker shadow (old production): picks "
                f"{_ETF_RANKER_SHADOW['picks']}; fund HMs "
                f"{_sh_hm_tickers}")
        except Exception as _sh_e:
            _ETF_RANKER_SHADOW = None
            log(f"etf ranker shadow: FAILED ({_sh_e}) — recording "
                f"only, run unaffected")
    final_stocks = pick_group(srank, args.n_stocks, args.max_per_sector, "stocks")
    # for ETFs the 'sector' column holds the fund category; the cap is a hard
    # max of 2 per category (a third tech ETF is redundant, not diversifying)
    final_etfs = pick_group(erank, args.n_etfs, args.max_per_etf_category, "ETFs")
    # display order: highest confidence-weighted expected 1y return first
    if not final_stocks.empty:
        final_stocks = final_stocks.sort_values("est_next_1y", ascending=False)
    if not final_etfs.empty:
        # TOP-SEAT DISPLAY (2026-12-06, Dan's directive): on a
        # ranker-active run the fund picks print in predicted
        # relative-return order, so pick #1 is the selected fund
        # expected to do best next year; a selected fund without a
        # prediction (never on an active run — every candidate is
        # predicted) sorts after the predicted ones by ETF score.
        # Fallback days keep the historical score order.
        if (_ranker_active_now()
                and "ranker_pred_ret" in final_etfs.columns
                and final_etfs["ranker_pred_ret"].notna().any()):
            _fe = final_etfs.copy()
            _fe["_rk_pred"] = pd.to_numeric(_fe["ranker_pred_ret"],
                                            errors="coerce")
            _fe["_rk_has"] = _fe["_rk_pred"].notna().astype(int)
            _fe = _fe.sort_values(
                ["_rk_has", "_rk_pred", "est_next_1y"],
                ascending=[False, False, False], na_position="last")
            final_etfs = _fe.drop(columns=["_rk_has", "_rk_pred"])
        else:
            final_etfs = final_etfs.sort_values("est_next_1y",
                                                ascending=False)
    # ETF RANKER (2026-12-06): record the published fund picks on the
    # staged panel snapshot (the append itself fires at the daily
    # manifest write; recording only, never raises).
    if _ETF_RANKER_APPEND is not None:
        try:
            _ETF_RANKER_APPEND["picks"] = (
                [str(t) for t in final_etfs["ticker"]]
                if final_etfs is not None and len(final_etfs) else [])
        except Exception:
            pass
    return final_stocks, final_etfs


# ---------------- Watchlist mode: Dan's tickers, full pipeline ----------------

def _watchlist_cand(r, headlines):
    """Candidate dict for the research bundle (same shape as Phase A)."""
    cand = {
        "ticker": r["ticker"], "name": r["name"], "sector": r["sector"],
        "kind": r.get("kind", "stock"),
        "ret_1y": float(r["ret_1y"]), "ret_6m": _safe(r.get("ret_6m")),
        "ret_6m_skip1m": _safe(r.get("ret_6m_skip1m")),
        "ret_3m": _safe(r.get("ret_3m")),
        "vol60": float(r["vol60"]),
        "maxdd": float(r["maxdd"]),
        "dd_freq": _safe(r.get("dd_freq")),
        "character": _safe(r.get("character")),
        "beta": _safe(r.get("beta")), "roe": _safe(r.get("roe")),
        "margin": _safe(r.get("margin")), "fpe": _safe(r.get("fpe")),
        "base_score": float(r["base_score"]),
        "base_w": float(r["base_w"]) if "base_w" in r and pd.notna(r["base_w"]) else float(r["base_score"]),
        "base_cap": _safe(r.get("base_cap")),
        "z": _z_of(r),
        "earnings_in_days": _safe(r.get("earnings_in_days")),
        "earn_soon": bool(r.get("earn_soon", 0.0)),
        "insider_ratio": _safe(r.get("insider_ratio")),
        "headlines": headlines[:12],
    }
    if r.get("kind") == "etf":
        cand["expense_ratio"] = _safe(r.get("expense_ratio"))
        cand["aum"] = _safe(r.get("aum"))
        cand["spike"] = _safe(r.get("spike"))
    cand["country"] = r.get("country", "")
    return cand


def _adapt_research_store_outputs(raw, what, flow=None):
    """Accept either a legacy research-outputs file or the unified
    research_store.json. Returns the legacy-shaped {"stocks": ..., "world":
    ...} dict the merge expects. flow selects which flow's world layer is
    served ("mint-chip-daily" / "mint-chip-watchlist-daily"); None serves
    none. Pure passthrough for legacy files, so existing behavior is
    unchanged when no store is in play."""
    try:
        from research_store import adapt_if_store
    except ImportError:
        return raw
    global _THEME_FACTS
    if isinstance(raw, dict) and isinstance(raw.get("themes"), dict):
        _THEME_FACTS = raw["themes"]
    adapted = adapt_if_store(raw, flow)
    if adapted is not raw:
        log(f"{what}: unified research_store.json detected "
            f"({len(adapted.get('stocks', {}))} ticker assessments)")
    return adapted


def _cache_put_px(cache, closes):
    """ADDITIVE price-cache sharing: also store each ticker's close series
    under px_<TICKER> in the same date partition, so a later flow (e.g. the
    watchlist) can reuse prices this flow already downloaded today. Existing
    bulk keys are untouched."""
    n = 0
    for t, s in (closes or {}).items():
        if s is not None:
            cache.put(f"px_{t}", s)
            n += 1
    return n


def _get_px_or_download(cache, tickers, period="1y"):
    """Return ({ticker: closes}, n_from_cache). Reuses per-ticker px_
    entries first; bulk-downloads only the misses, then backfills px_ for
    them. Falls back to a full download when the cache is disabled."""
    closes, miss = {}, []
    for t in tickers:
        s = cache.get(f"px_{t}")
        if s is None:
            miss.append(t)
        else:
            closes[t] = s
    if miss:
        fresh = download_prices(miss, period=period)
        for t, s in (fresh or {}).items():
            closes[t] = s
            if s is not None:
                cache.put(f"px_{t}", s)
    return closes, len(tickers) - len(miss)


def run_watchlist(args, tickers):
    """Phase A for --watchlist: Dan's tickers through quant + headlines.

    No benchmark, no picking, no trash filters — every ticker the user
    provided that has usable price history gets researched and charted,
    sorted by est_next_1y. Foreign-domiciled names are flagged, not dropped
    (they're his explicit list).
    """
    import json as _json
    from cache import StepCache
    from llm_research import build_research_bundle
    setup_logging()
    cache = StepCache(args.cache_dir, enabled=not args.no_cache, log=log,
                      date_str=pipeline_today())
    tickers = [t.strip().upper() for t in tickers if t.strip()]
    log(f"Watchlist Phase A: {tickers}")
    print(f"Watchlist: {', '.join(tickers)}")

    _wkey = "watchlist_prices_" + StepCache.tickers_key(tickers)
    closes = cache.get(_wkey)
    if closes is None:
        closes, _n_px = _get_px_or_download(cache, tickers)
        cache.put(_wkey, closes)
        log(f"watchlist: {_n_px} tickers' 1y prices from per-ticker cache, "
            f"{len(tickers) - _n_px} downloaded")
    else:
        log(f"watchlist: {len(closes)} tickers' 1y prices from cache")
    ok = [t for t in tickers
          if t in closes and closes[t] is not None and len(closes[t]) >= 60]
    for t in tickers:
        if t not in ok:
            log(f"watchlist: no usable price history for {t}, skipped")
            print(f"  {t}: no usable price history, skipped")
    if not ok:
        print("No usable price data for any ticker. Aborting.")
        return
    infos = get_fundamentals(ok, cache_root=cache.root)
    is_etf = {t: (infos.get(t, {}).get("quoteType") == "ETF") for t in ok}
    st = [t for t in ok if not is_etf[t]]
    et = [t for t in ok if is_etf[t]]
    log(f"watchlist: {len(st)} stocks, {len(et)} ETFs")

    frames = []
    if st:
        srows = [{"ticker": t, "name": str(infos.get(t, {}).get("longName") or t)}
                 for t in st]
        scloses = {t: closes[t] for t in st}
        sinfos = {t: infos[t] for t in st if t in infos}
        # No trash filters in watchlist mode: every user-supplied ticker
        # with price data is scored, researched, and charted.
        kt = [r["ticker"] for r in srows]
        log(f"watchlist stocks: {len(kt)} (no trash filters)")
        sdf = build_scores({t: scloses[t] for t in kt},
                           {t: sinfos[t] for t in kt if t in sinfos},
                           min_rows=60)
        _dropped = [t for t in kt if t not in set(sdf["ticker"])] if not sdf.empty else list(kt)
        for t in _dropped:
            log(f"watchlist: {t} dropped by scorer (<60 trading days of history)")
            print(f"  {t}: insufficient history for scoring (<60 trading days), skipped")
        if not sdf.empty:
            sdf["kind"] = "stock"
            log_score_breakdown(sdf, "watchlist stocks", _STOCK_SCORE_GROUPS)
            frames.append(sdf)
    if et:
        erows = [{"ticker": t, "name": str(infos.get(t, {}).get("longName") or t)}
                 for t in et]
        ecloses = {t: closes[t] for t in et}
        einfos = {t: infos[t] for t in et if t in infos}
        kt = [r["ticker"] for r in erows]
        log(f"watchlist ETFs: {len(kt)} (no trash filters)")
        edf = build_etf_scores({t: ecloses[t] for t in kt},
                               {t: einfos[t] for t in kt if t in einfos})
        if not edf.empty:
            log_score_breakdown(edf, "watchlist etfs", _ETF_SCORE_GROUPS)
            frames.append(edf)
    if not frames:
        print("Watchlist: nothing to score.")
        return
    df = pd.concat(frames, ignore_index=True)
    df["country"] = df["ticker"].map(lambda t: infos.get(t, {}).get("country") or "")
    for _, r in df.iterrows():
        if r["country"] and r["country"] != "United States":
            log(f"watchlist: {r['ticker']} domiciled in {r['country']} (flagged, kept)")
    df, _cap = winsorize_base(df)

    log("Watchlist: fetching headlines...")
    market_headlines = cache.get("market_headlines")
    if market_headlines is None:
        market_headlines = fetch_market_headlines()
        cache.put("market_headlines", market_headlines)
    cands = []
    _hl = fetch_headlines_threaded(
        [(r["ticker"], r["name"]) for _, r in df.iterrows()],
        cache=cache, label="watchlist news")
    for _, r in df.iterrows():
        t = r["ticker"]
        headlines = _hl.get(t, [])
        cands.append(_watchlist_cand(r, headlines))

    bundle = build_research_bundle(
        cands, market_headlines,
        {"mode": "watchlist", "tickers": tickers,
         "note": "user-supplied tickers; no benchmark comparison. "
                 "LLM decides event_dependence/continuation/confidence; "
                 "output sorted by est_next_1y, no floors."},
        fetch_market_internals(cache))
    bp = f"watchlist_bundle_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(bp, "w") as f:
        _json.dump(bundle, f, indent=1, default=str)
    log(f"Watchlist Phase A complete. Bundle: {bp}")
    print("\n" + "=" * 70)
    print("WATCHLIST BUNDLE WRITTEN (agent backend)")
    print("=" * 70)
    print(f"Bundle: {bp}")
    print("Next: research the web and write watchlist_outputs.json per the")
    print("schema inside the bundle. Then run:")
    print(f"  python3 screener.py --watchlist-apply {bp} watchlist_outputs.json")


def load_json_arg(path, what):
    """Load a worker-written JSON file with a clean error, not a traceback.

    The research/market-chat files are hand-written by an agent; a malformed
    file should explain itself (which file, what's wrong, how to recover)
    instead of dumping a json.decoder traceback. Exits nonzero so crons
    report the failure instead of publishing a half-built page.
    """
    import json as _json
    try:
        with open(path) as f:
            return _json.load(f)
    except FileNotFoundError:
        log(f"ERROR: {what} file not found: {path}")
    except _json.JSONDecodeError as e:
        log(f"ERROR: {what} file is not valid JSON: {path}: {e}. "
            f"Fix the JSON (common cause: trailing comma, unclosed brace) "
            f"and re-run.")
    except OSError as e:
        log(f"ERROR: cannot read {what} file {path}: {e}")
    raise SystemExit(f"Phase B aborted: bad {what} file ({path})")


def validate_outputs(outputs, what="research outputs"):
    """Light schema check on the research outputs before merging.

    apply_llm_outputs() is defensive (clamps ranges, fills neutral defaults),
    so this only verifies the top-level shape and warns on suspicious
    entries — it never crashes a run that could proceed.
    """
    if not isinstance(outputs, dict):
        log(f"WARNING: {what} is not a JSON object — research merge skipped")
        return {}
    stocks = outputs.get("stocks")
    if not isinstance(stocks, dict):
        log(f"WARNING: {what} has no 'stocks' object — research merge skipped")
        return {}
    n_bad = 0
    for t, s in stocks.items():
        if not isinstance(s, dict):
            log(f"WARNING: {what}['stocks']['{t}'] is not an object — skipped")
            n_bad += 1
            continue
        for f in ("event_dependence", "continuation", "confidence"):
            try:
                v = float(s.get(f, 0.5))
                if not (0.0 <= v <= 1.0):
                    log(f"WARNING: {t}.{f}={s.get(f)} out of [0,1] — clamped")
            except (TypeError, ValueError):
                log(f"WARNING: {t}.{f}={s.get(f)!r} not numeric — default used")
                n_bad += 1
        if not s.get("assessed_date"):
            log(f"WARNING: {t} has no assessed_date — provenance unknown")
    if n_bad == 0:
        log(f"{what}: {len(stocks)} assessments, schema OK")
    return outputs


def run_watchlist_apply(args):
    """Phase B for --watchlist-apply: apply research, sort by est, chart.

    No floors, no caps, no picking — every researched ticker is shown,
    sorted by confidence-weighted est_next_1y, highest first.
    """
    import json as _json
    from llm_research import apply_llm_outputs
    setup_logging()
    log("Watchlist Phase B: applying research")
    bundle = load_json_arg(args.watchlist_apply[0], "watchlist bundle")
    outputs = validate_outputs(
        _adapt_research_store_outputs(
            load_json_arg(args.watchlist_apply[1], "watchlist research outputs"),
            "watchlist research outputs",
            flow="mint-chip-watchlist-daily"),
        "watchlist research outputs")
    df = pd.DataFrame(bundle["candidates"])
    log(f"Loaded {len(df)} watchlist candidates")
    ranked = apply_llm_outputs(df, outputs,
                               w_down=args.w_down, w_up=args.w_up,
                               w_outlier=args.w_outlier)
    log_research_assessments(ranked)
    # earnings-gap EV downside input applies in watchlist mode too (it
    # is an EV input, not a selection gate); the two-strike risk gate
    # does NOT apply here — watchlist rates every name.
    ranked = attach_earnings_gap_inputs(ranked)
    final = add_research_columns(ranked, llm_path=True)
    final = final.sort_values("est_next_1y", ascending=False).reset_index(drop=True)

    def _cf(x):
        try:
            return f"{float(x):.0%}"
        except Exception:
            return "n/a"
    print("\nWATCHLIST — by est. next 1y")
    print("=" * 70)
    for i, (_, r) in enumerate(final.iterrows(), 1):
        try:
            est = (f"{float(r['est_next_1y']):.0f}"
                   if str(r.get("kind", "")) == "etf"
                   else f"{float(r['est_next_1y']):+.1%}")
        except Exception:
            est = "n/a"
        flag = " [non-US]" if r.get("country") and r["country"] != "United States" else ""
        print(f"{i:2d}. {r['ticker']:6s} | {r['sector'][:22]:22s} | "
              f"1y {r['ret_1y']:+.0%} | est next 1y {est} | conf {_cf(r.get('llm_confidence'))} | "
              f"stab {r.get('stability', '?')}{flag}")
        log(f"  {i:2d}. {r['ticker']:6s} {r['sector'][:22]:22s} "
            f"1y={r['ret_1y']:+.0%} est={est} conf={_cf(r.get('llm_confidence'))} "
            f"stab={r.get('stability', '?')}{flag}")
        print(f"    {r['name'][:60]}")
        if r.get("llm_rationale"):
            print(f"    why: {str(r['llm_rationale'])[:150]}")
    print("\nNote: past performance doesn't predict future returns. This is a")
    print("screening tool, not financial advice.")

    # Buy/Hold/Sell: what Mint would do, from pipeline outputs (auditable)
    _stamp_rating_extras(final, args.watchlist_apply[1])
    final = add_ratings(final)
    out = f"watchlist_results_{datetime.now().strftime('%Y%m%d')}.csv"
    final.to_csv(out, index=False)
    print(f"Saved: {out}")
    # AUDITABILITY (2026-10-30, instrumentation only): full-frame
    # snapshot + run manifest for the watchlist flow; verified into the
    # checks list below as frame_manifest_written.
    _wl_frame_ok = False
    try:
        write_frame_snapshot_watchlist(final, args.watchlist_apply[0], args)
        _wl_frame_ok = _verify_frame_snapshot(len(final))
    except Exception as e:
        log(f"frame snapshot (watchlist): FAILED ({e})")
    # business summaries for blurb grounding + researcher-written blurbs
    try:
        _picks = list(final["ticker"])
        if _picks:
            fetch_pick_summaries(_picks)
    except Exception as e:
        log(f"pick summaries: skipped ({e})")
    wl_chat = None
    try:
        import json as _json2
        with open("watchlist_chat.json") as _f:
            wl_chat = _json2.load(_f)
        # valid JSON but wrong type (e.g. a list) would crash .get() later
        if not isinstance(wl_chat, dict):
            log(f"WARNING: watchlist_chat.json is {type(wl_chat).__name__}, "
                f"not an object — blurbs skipped")
            wl_chat = None
    except Exception:
        wl_chat = None
    if wl_chat and wl_chat.get("tickers"):
        _rmap = {str(r["ticker"]): (r["rating"], r["rating_reason"])
                 for _, r in final.iterrows()}
        for _t in wl_chat["tickers"]:
            _rt, _rr = _rmap.get(str(_t.get("ticker")), ("HOLD", ""))
            _t["rating"] = _t.get("rating") or _rt
            _t["rating_reason"] = _t.get("rating_reason") or _rr
    if wl_chat is not None:
        # overall quality verdict — computed from the ratings, stays honest
        wl_chat["summary"] = watchlist_quality_summary(
            list(final["rating"]), list(final["est_next_1y"]),
            list(final["ticker"]))
        log(f"  watchlist summary: {wl_chat['summary']}")
    sfinal = final[final["kind"] == "stock"]
    efinal = final[final["kind"] == "etf"]
    chart_path = f"watchlist_chart_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
    make_chart_html(sfinal, efinal, chart_path,
                    {"benchmark": "", "mode": "watchlist",
                     "heading": "Watchlist: by rating",
                     "asof": run_stamp()},
                    titles=("Stocks: by rating", "ETFs: by rating"),
                    watchlist_chat=wl_chat)
    print(f"Chart: {chart_path}")
    checks = []
    checks.append(("no_nan_est", not final["est_next_1y"].isna().any()))
    checks.append(("has_confidence", "llm_confidence" in final.columns))
    # ER UNIFICATION guard (2026-12-04, Dan's directive): every
    # stock row on the watchlist frame must carry the blind
    # constant the one ER formula reads, exactly as the daily
    # flow's self-check asserts — a flow-dependent dep_pick here
    # is how the two pages came to print two ERs for one name.
    _dp_ok = False
    if "dep_pick" in final.columns:
        try:
            _dp_ok = bool(all(
                abs(float(_v) - DEP_BLIND_VALUE) <= 1e-9
                for _v in final.loc[final["kind"] == "stock",
                                    "dep_pick"]))
        except Exception:
            _dp_ok = False
    checks.append(("dep_pick_unified", _dp_ok))
    checks.append(("sorted_by_est",
                   bool((final["est_next_1y"].values[:-1] >=
                         final["est_next_1y"].values[1:]).all())))
    checks.append(("frame_manifest_written", _wl_frame_ok))
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    _patch_manifest_self_check(
        f"{sum(1 for _, o in checks if o)}/{len(checks)}")
    write_run_summary(
        f"watchlist_summary_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
        {"timestamp": datetime.now().isoformat(), "mode": "watchlist",
         "tickers": bundle["meta"].get("tickers"),
         "checks": [{"name": n, "ok": bool(o)} for n, o in checks],
         "picks": [
             {"ticker": r["ticker"], "kind": r.get("kind"),
              "sector": r["sector"], "country": r.get("country", ""),
              "ret_1y": round(float(r["ret_1y"]), 4),
              "est_next_1y": round(float(r["est_next_1y"]), 4),
              "confidence": _safe(r.get("llm_confidence")),
              "stability": r.get("stability"),
              "event_dependence": _safe(r.get("llm_event_dependence")),
              "continuation": _safe(r.get("llm_continuation")),
              "rationale": r.get("llm_rationale", "")}
             for _, r in final.iterrows()],
         "chart": chart_path})


# ---------------- Render-only re-bakes (2026-11-11 runtime package) ----
# Passes 2-3 of each flow exist only to bake new chat text (market today /
# watchlist today / suggested moves) into the chart, yet a full apply
# re-fetches summaries and recomputes everything to do it. The rerender
# instead rebuilds the chart from the chart block the frame snapshot
# recorded at apply time (the exact rows make_chart_html consumed) plus
# the CURRENT chat JSON. No network fetches, no feed stamping, no ledger
# writes, no recomputation. The one intended difference from a full
# re-apply is the page's generation stamp (run_stamp at rerender time),
# exactly as a full re-apply would also re-stamp.

def _load_chat_json(path):
    """Chat JSON exactly as the apply paths load it: a parsed dict, or
    None when the file is missing, unreadable, or not an object."""
    import json as _json
    try:
        with open(path) as f:
            data = _json.load(f)
        if not isinstance(data, dict):
            log(f"WARNING: {path} is {type(data).__name__}, "
                f"not an object — chat skipped")
            return None
        return data
    except Exception:
        return None


def _rerender_verify(html_text, sections):
    """sections: list of (label, marker, leads). Prints one RERENDER
    CHECK line per section; returns True iff every section marker and
    every block lead is present in the baked HTML."""
    import html as _html
    ok_all = True
    for label, marker, leads in sections:
        ok = marker in html_text
        missing = [ld for ld in leads
                   if ld and _html.escape(str(ld)) not in html_text]
        if missing:
            ok = False
        print(f"RERENDER CHECK: {label}: "
              f"{'PASS' if ok else 'FAIL'}"
              + (f" (missing leads: {missing})" if missing else ""))
        ok_all = ok_all and ok
    return ok_all


def run_rerender(frame_path):
    """Daily flow, render-only: rebuild the chart from the frame's
    chart block + the current market_chat.json."""
    import json as _json
    setup_logging()
    log(f"RERENDER (daily): rebuilding chart from {frame_path} — "
        f"no fetches, no recomputation, no ledger writes")
    with open(frame_path) as f:
        frame = _json.load(f)
    chart = frame.get("chart") or {}
    if chart.get("mode") != "daily" or "stocks" not in chart:
        print("RERENDER ERROR: frame has no daily chart block (written "
              "before the rerender ship?) — run the full --llm-apply")
        sys.exit(1)
    # HM STABILITY BACKFILL (2026-11-13): chart blocks written before
    # the mention row gained its stability cell carry no per-mention
    # stability; the frame rows of the same run do, so lend it over.
    _stab = {str(r.get("ticker")): r.get("stability")
             for r in (frame.get("rows") or []) if r.get("ticker")}
    for _h in chart.get("honorable") or []:
        if not _h.get("stability") and _stab.get(str(_h.get("ticker"))):
            _h["stability"] = _stab[str(_h.get("ticker"))]
    # HM REASON ENRICHMENT (2026-12-09): rebuild the expanded-standard
    # ctx from the frame (pick rows + rows) and rewrite each mention
    # reason with its numbers. A frame row that carries no dep_event
    # falls back to the research store's current record for that
    # ticker (the Dec 9 frame predates the store dep_event carry fix;
    # the store phrase is the researcher's own documented driver).
    try:
        _rows_by_t = {str(r.get("ticker")): r
                      for r in (frame.get("rows") or [])
                      if r.get("ticker")}
        _store_dep = {}
        try:
            import json as _sj
            with open("research_store.json") as _sf:
                _store = _sj.load(_sf)
            for _t, _e in ((_store.get("tickers") or {}).items()):
                _de = ((_e or {}).get("assessment") or {}).get("dep_event")
                if isinstance(_de, str) and _de.strip():
                    _store_dep[str(_t)] = _de
        except Exception:
            _store_dep = {}
        _pick_rows = [r for r in (frame.get("rows") or [])
                      if r.get("outcome") == "picked"]
        _ctx = {"cap_holders": {}, "stock_cutoff": None,
                "fund_cutoff": None, "score_floor_min": None}
        for _r in _pick_rows:
            _k = str(_r.get("kind", ""))
            _g = (str(_r.get("etf_theme") or _r.get("category") or "")
                  if _k == "etf" else str(_r.get("category") or ""))
            _est = _safe(_r.get("est_next_1y"))
            _fig = (f"ETF Score {_est:.1f}" if _k == "etf"
                    and _est is not None else
                    f"{_est:+.2%}" if _est is not None else "")
            _ctx["cap_holders"].setdefault((_k, _g), []).append(
                (str(_r.get("ticker")), _fig))
            if _k != "etf" and _est is not None and (
                    _ctx["stock_cutoff"] is None
                    or _est < _ctx["stock_cutoff"][1]):
                _ctx["stock_cutoff"] = (str(_r.get("ticker")), _est)
        _pred_by_t = {}
        for _sec in ("etfs",):
            for _c in chart.get(_sec) or []:
                _pv = _safe(_c.get("ranker_pred_ret"))
                if _pv is not None:
                    _pred_by_t[str(_c.get("ticker"))] = _pv
        for _h in chart.get("honorable") or []:
            _pv = _safe(_h.get("ranker_pred_ret"))
            if _pv is not None:
                _pred_by_t[str(_h.get("ticker"))] = _pv
        for _t, _pv in _pred_by_t.items():
            _r = _rows_by_t.get(_t) or {}
            if str(_r.get("outcome")) == "picked":
                _idx = 100.0 * (1.0 + float(_pv))
                if _ctx["fund_cutoff"] is None or _idx < _ctx["fund_cutoff"][1]:
                    _ctx["fund_cutoff"] = (_t, _idx)
        for _h in chart.get("honorable") or []:
            _r = dict(_rows_by_t.get(str(_h.get("ticker"))) or {})
            if not _r.get("dep_event") and _store_dep.get(
                    str(_h.get("ticker"))):
                _r["dep_event"] = _store_dep[str(_h.get("ticker"))]
            _r["kind"] = _h.get("kind")
            _r["est_next_1y"] = _h.get("est_next_1y")
            if _safe(_h.get("ranker_pred_ret")) is not None:
                _r["ranker_pred_ret"] = _h.get("ranker_pred_ret")
            _h["reason"] = _hm_enrich_reason(
                _reader_reason(str(_h.get("reason", "")),
                               str(_h.get("kind", ""))),
                _hm_row_ctx(_r), _ctx)
    except Exception as _e:
        log(f"rerender HM reason enrichment failed ({_e}) — "
            f"reasons bake as recorded")
    mc = _load_chat_json("market_chat.json")
    chart_path = (f"chart_{datetime.now().strftime('%Y%m%d_%H%M%S')}_"
                  f"{chart.get('benchmark') or 'VGT'}_llm.html")
    make_chart_html(pd.DataFrame(chart.get("stocks") or []),
                    pd.DataFrame(chart.get("etfs") or []),
                    chart_path,
                    {"benchmark": chart.get("benchmark", ""),
                     "etf_benchmark": chart.get("etf_benchmark")
                     or chart.get("benchmark", ""),
                     "asof": run_stamp()},
                    honorable=chart.get("honorable") or [],
                    market_chat=mc)
    print(f"Chart: {chart_path}")
    with open(chart_path) as f:
        html_text = f.read()
    sections = []
    if mc and mc.get("market_today"):
        sections.append(
            ("market_today", "<h2>Market today</h2>",
             [b.get("lead") for b in mc["market_today"]
              if isinstance(b, dict)]))
    if not sections:
        print("RERENDER CHECK: no chat sections to verify "
              "(market_chat.json has no market_today)")
        return
    if not _rerender_verify(html_text, sections):
        sys.exit(1)


def run_watchlist_rerender(frame_path):
    """Watchlist flow, render-only: rebuild the watchlist chart from the
    frame's chart block + the current watchlist_chat.json, reapplying
    the apply path's own chat mutations (rating injection + the
    computed quality summary) from the recorded rows."""
    import json as _json
    setup_logging()
    log(f"RERENDER (watchlist): rebuilding chart from {frame_path} — "
        f"no fetches, no recomputation, no ledger writes")
    with open(frame_path) as f:
        frame = _json.load(f)
    chart = frame.get("chart") or {}
    if chart.get("mode") != "watchlist" or "rows" not in chart:
        print("RERENDER ERROR: frame has no watchlist chart block "
              "(written before the rerender ship?) — run the full "
              "--watchlist-apply")
        sys.exit(1)
    rows = chart["rows"]
    wl_chat = _load_chat_json("watchlist_chat.json")
    if wl_chat and wl_chat.get("tickers"):
        _rmap = {str(rec.get("ticker")): (rec.get("rating"),
                                          rec.get("rating_reason"))
                 for rec in rows}
        for _t in wl_chat["tickers"]:
            _rt, _rr = _rmap.get(str(_t.get("ticker")), ("HOLD", ""))
            _t["rating"] = _t.get("rating") or _rt
            _t["rating_reason"] = _t.get("rating_reason") or _rr
    if wl_chat is not None:
        wl_chat["summary"] = watchlist_quality_summary(
            [rec.get("rating") for rec in rows],
            [rec.get("est_next_1y") for rec in rows],
            [rec.get("ticker") for rec in rows])
        log(f"  watchlist summary: {wl_chat['summary']}")
    final = pd.DataFrame(rows)
    sfinal = final[final["kind"] == "stock"]
    efinal = final[final["kind"] == "etf"]
    chart_path = (f"watchlist_chart_"
                  f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.html")
    make_chart_html(sfinal, efinal, chart_path,
                    {"benchmark": "", "mode": "watchlist",
                     "heading": "Watchlist: by rating",
                     "asof": run_stamp()},
                    titles=("Stocks: by rating",
                            "ETFs: by rating"),
                    watchlist_chat=wl_chat)
    print(f"Chart: {chart_path}")
    with open(chart_path) as f:
        html_text = f.read()
    sections = []
    if wl_chat and wl_chat.get("watchlist_today"):
        sections.append(
            ("watchlist_today", "<h2>Watchlist today</h2>",
             [b.get("lead") for b in wl_chat["watchlist_today"]
              if isinstance(b, dict)]))
    if wl_chat and wl_chat.get("suggested_moves"):
        sections.append(
            ("suggested_moves", "<h2>Fresh Off the Mint</h2>",
             [b.get("lead") for b in wl_chat["suggested_moves"]
              if isinstance(b, dict)]))
    if not sections:
        print("RERENDER CHECK: no chat sections to verify "
              "(watchlist_chat.json has no watchlist_today or "
              "suggested_moves)")
        return
    if not _rerender_verify(html_text, sections):
        sys.exit(1)


# ---------------- Thesis ledger: post-buy accountability ----------------
# The system used to forget its picks the moment it published them. The ledger
# records every pick (with the prediction it was picked on) and every rejected
# near-miss (the control group), append-only, so a later audit can measure
# predictions against outcomes and the formula can be improved from evidence.
THESIS_LEDGER = "thesis_ledger.jsonl"
REJECTED_LEDGER = "rejected_ledger.jsonl"
THESIS_TRACK_DAYS = 90  # price-based checks cover picks this fresh or newer

_RUN_DATE = None


def run_date():
    """Process-wide run date, pinned on first call. A run crossing midnight
    must not split its ledger events across two dates (idempotency keys and
    the audit both assume one date per run)."""
    global _RUN_DATE
    if _RUN_DATE is None:
        _RUN_DATE = datetime.now().strftime("%Y-%m-%d")
    return _RUN_DATE


def ledger_append(path, event):
    import json as _json
    event = dict(event)
    event.setdefault("date", run_date())
    event.setdefault("ts", datetime.now().isoformat())
    with open(path, "a") as f:
        f.write(_json.dumps(event, default=str) + "\n")


def _ledger_seen_today(path, event="picked"):
    """Tickers already recorded with `event` today — keeps Phase B idempotent."""
    import json as _json
    seen = set()
    try:
        today = run_date()
        with open(path) as f:
            for line in f:
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if e.get("event") == event and e.get("date") == today:
                    seen.add(e.get("ticker"))
    except FileNotFoundError:
        pass
    return seen


_LAST_DATA_COMPLETENESS = {}
_LAST_OVERLAP_DROPS = {}  # loser -> (winner, overlap); set by apply_etf_overlap_cap
_STABILITY_GATED = {}  # ticker -> grade; C/D names barred from pick slots (2026-10-16)
_RISK_GATED = {}  # ticker -> {count, strikes}; >=2-strike names barred from pick slots (2026-10-30)
_ETF_GATED = {}  # ticker -> reason; ETFs barred by the extension/dep eligibility gate (2026-11-06)
_ETF_FLOOR_GATED = {}  # ticker -> ETF Score; funds barred from picks by the 50 score floor (2026-12-08, exact why-not-picked reasons, Dan's directive)
_FUND_RANKED = {}  # ticker -> (rank, n_eligible); the fund walk's selection-order ranking of eligible funds (2026-12-08, exact why-not-picked reasons)
_SCORE_FLOOR_GATED = {}  # ticker -> final_score; names barred from picks by the min_score quality floor inside the seating function (2026-12-08, exact why-not-picked reasons)
_STOCK_GATED = {}  # ticker -> reason; stocks barred by the iu/dep eligibility gate (2026-11-06)
_ETF_TIER2 = {}  # ticker -> True; ETFs eligible only via the tier-2 proven-strength lane (2026-11-06)
_ETF_TIER2_CAPPED = {}  # ticker -> reason; tier-2 ETFs that lost the tier-2 slot cap (2026-11-06)
_FRAME_DEDUPE_DROPS = {}  # ticker -> reason; share-class/ETF-wrapper dedupe losers in pick_final (auditability, 2026-10-30)
_OFFENSE_BUDGET = {}  # ticker -> reason; eligible stocks excluded by the Variant A vol pain budget (2026-11-07; budget removed 2026-11-24, so this stays empty)
_OFFENSE_RANKED = {}  # ticker -> (rank, n_eligible); offense ranking of eligible stocks (Variant A 2026-11-07; retained as audit monitoring since the 2026-11-16 switch to EV ordering)
_EV_RANKED = {}  # ticker -> (rank, n_eligible); expected-return ranking of eligible stocks (selection ordering since 2026-11-16, Dan's directive)
_SHADOW_OFFENSE_PICKS = []  # tickers the offense (price-run) ordering would have picked this run; recorded in the manifest for the audit (2026-11-16)
_ETF_RETENTION = {}  # ticker -> {entered_date, slates_held}; fund picks seated by the R1 retention rule this run (2026-11-22)
_ETF_RETENTION_RUN = None  # run-level retention summary for the manifest (daily flow only, 2026-11-22)
_ETF_RANKER_RUN = None  # ETF RANKER (2026-12-06, etf_ranker.py): this run's ranker record; the daily manifest's etf_ranker block is built from it
_ETF_RANKER_MAP = {}  # ticker -> (tier, key); ranker ordering for honorable mentions, set when the ranker is active
_ETF_RANKER_APPEND = None  # staged live panel snapshot {date, rows, picks} for the manifest write hook (daily flow only)
_ETF_RANKER_SHADOW = None  # old-production shadow slate {picks, retention_seated, honorable_mentions} for the manifest (Dan's validation program, 2026-12-06)
_ETF_SHADOW_WALK = False  # True only while pick_final runs the old-production shadow walk; pick_group's retention block keys on it (the live walk removed retention + the guarantee 2026-12-08 and never enters the block)
_ETF_RANKER_GUARANTEE = None  # TOP-SEAT GUARANTEE (2026-12-06, Dan's directive; REMOVED from the live walk 2026-12-08, Dan's directive): formerly {ticker, displaced_ticker, pred_rel_ret} set by the real fund walk for the manifest's guaranteed_seat record; nothing sets it now and the manifest block records status "removed"
_ETF_OVERLAP_KEYED = False  # True when the overlap repair last ran on the ranker ordering (reason wording only)
_FRAME_SNAPSHOT = None  # {frame_path, manifest_path, candidates} set by write_frame_snapshot_* (auditability, 2026-10-30)


def _run_close_price(ticker):
    """The run's own last close for a ticker, read from the price
    store (price_store is the download chokepoint: every name the
    run priced has its series on disk). Read-only, no fetch,
    fail-soft -- None when the store holds no series for the name.
    Recording only: entry prices for ledger events on names the
    pick-price fetch never covered (the rejected control group)."""
    try:
        import price_store as _ps
        s = _ps._load(str(ticker))
        if s is None or not len(s):
            return None
        return float(s.iloc[-1])
    except Exception:
        return None


def fetch_pick_prices(tickers, cache=None):
    """Robust pick-price fetch: batch attempts, then per-ticker fallback.

    Returns (prices, completeness dict). A run with missing prices is
    INCOMPLETE_DATA — the structural self-checks can pass while price data
    is absent, so completeness gets its own explicit status, recorded in the
    log and the run summary.

    Date-partitioned cache (keyed by ticker set): same-day reruns — including
    the two-pass Phase B pattern — reuse prices instead of re-downloading.
    """
    from cache import StepCache
    tickers = list(dict.fromkeys(tickers))
    lkey = "ledger_prices_" + StepCache.tickers_key(tickers)
    if cache is not None:
        hit = cache.get(lkey)
        if hit and isinstance(hit, dict) and "prices" in hit:
            log(f"ledger: pick prices from cache "
                f"({hit['completeness'].get('got')}/{len(tickers)})")
            return hit["prices"], hit["completeness"]
    prices = {}
    for attempt in (1, 2):
        try:
            px = download_prices(tickers, period="5d", min_rows=3)
            for t in tickers:
                s = px[t].dropna() if t in px else None
                if s is not None and len(s):
                    prices[t] = float(s.iloc[-1])
            missing = [t for t in tickers if t not in prices]
            if not missing:
                break
            log(f"ledger: price fetch attempt {attempt} missed {missing}")
            if not prices:
                # Attempt 1 returned nothing at all — attempt 2 is the same
                # call and won't help; skip straight to the per-ticker
                # fallback instead of burning another 10s + full batch.
                log("ledger: attempt 1 got zero prices — skipping attempt 2")
                break
        except Exception as e:
            log(f"ledger: pick-price fetch failed (attempt {attempt}): {e}")
        time.sleep(10)
    missing = [t for t in tickers if t not in prices]
    if missing:
        # per-ticker fallback: single-ticker downloads often succeed when the
        # batched call is rate-limited into returning nothing
        log(f"ledger: per-ticker fallback for {missing}")
        for t in missing:
            try:
                # PRICE CACHE (2026-12-02): same 5d last-close pattern,
                # routed through download_prices/price_store (min_rows=1).
                _c = download_prices([t], period="5d", min_rows=1)
                s = _c.get(t)
                if s is not None and len(s.dropna()):
                    prices[t] = float(s.dropna().iloc[-1])
                    log(f"ledger: fallback got {t}={prices[t]:.2f}")
            except Exception as e:
                log(f"ledger: fallback failed for {t} ({e})")
            time.sleep(1)
    missing = [t for t in tickers if t not in prices]
    status = "COMPLETE" if not missing else "INCOMPLETE_DATA"
    log(f"data_completeness: {status} ({len(prices)}/{len(tickers)} pick prices)"
        + (f" — missing: {missing}; ledger entries lack pick_price"
           if missing else ""))
    completeness = {"status": status, "got": len(prices),
                    "total": len(tickers), "missing": missing}
    if cache is not None and status == "COMPLETE":
        # Only complete fetches are cached: an INCOMPLETE result must not
        # poison later reruns — they should retry Yahoo fresh.
        cache.put(lkey, {"prices": prices, "completeness": completeness})
    return prices, completeness


# OP-6 (Dec 2026 audit, shipped 2026-12-31): sector benchmark
# assigned at pick-record time, so sector-relative audit reads are
# never assigned after outcomes are known. Standard SPDR sector
# funds keyed by the ledger sector field. Recording only.
SECTOR_BENCHMARKS = {
    "Technology": "XLK",
    "Healthcare": "XLV",
    "Financial Services": "XLF",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Industrials": "XLI",
    "Energy": "XLE",
    "Basic Materials": "XLB",
    "Real Estate": "XLRE",
    "Communication Services": "XLC",
    "Utilities": "XLU",
}


def sector_benchmark_of(kind, sector):
    """The pick's sector fund, stamped at record time (OP-6).
    None for funds and for an unmapped sector — never guessed."""
    if str(kind or "") != "stock":
        return None
    return SECTOR_BENCHMARKS.get(str(sector or ""))


def record_picks_ledger(final, ranked, args, cache=None):
    """Append pick events for today's finals + rejected events for the
    audit-interesting near-misses (vetoes, exclusions, EV-floor fails)."""
    import json as _json  # noqa: F401 (kept local like the rest of this file)
    global _LAST_DATA_COMPLETENESS
    if os.environ.get("MINT_NO_LEDGER") == "1":
        # HYGIENE (2026-12-19): provisional/noon stages must never
        # append pick events; only the final published stage writes.
        log("ledger: MINT_NO_LEDGER=1 — pick ledger append skipped")
        return
    today = run_date()
    tickers = list(final["ticker"])
    prices, _LAST_DATA_COMPLETENESS = fetch_pick_prices(tickers, cache)
    if _LAST_DATA_COMPLETENESS["missing"]:
        log(f"ledger: recording {len(_LAST_DATA_COMPLETENESS['missing'])} picks "
            f"without prices")
    already = _ledger_seen_today(THESIS_LEDGER, "picked")
    _sup_before = _ledger_seen_today(THESIS_LEDGER, "superseded")
    # Pick evidence context (audit instrumentation only — never
    # selection, never a gate). Computed for stock picks via
    # pick_checks; ETFs skip (the fields are stock-only).
    # Any failure here yields null fields; it must never break the append.
    pick_ctx = {}
    try:
        from pick_checks import check_tickers as _pick_check
        stock_ticks = [t for t in tickers
                       if str(final[final["ticker"] == t].iloc[0].get("kind", ""))
                       == "stock"]
        if stock_ticks:
            pick_ctx = _pick_check(stock_ticks) or {}
        n_iu = sum(1 for v in pick_ctx.values()
                   if v.get("implied_upside") is not None)
        log(f"ledger: pick check done for {len(stock_ticks)} stock picks "
            f"(implied upside for {n_iu})")
    except Exception as e:
        log(f"ledger: pick check failed ({e}) — continuing with null fields")
    npick = 0
    for _, r in final.iterrows():
        # A ticker picked by an earlier run today and superseded
        # since (Fix 2, below) is recorded as picked again when it
        # returns to the day's final slate, so the last event for
        # (ticker, date) decides; readers apply last-event-wins.
        if r["ticker"] in already and r["ticker"] not in _sup_before:
            continue
        _fc = pick_ctx.get(r["ticker"], {})
        _pev = {
            "event": "picked",
            "ticker": r["ticker"], "kind": r.get("kind", ""),
            "name": r.get("name", ""), "sector": r.get("sector", ""),
            "pick_price": prices.get(r["ticker"]),
            "ret_1y": _safe(r.get("ret_1y")),
            "est_next_1y": _safe(r.get("est_next_1y")),
            "dep": _safe(r.get("llm_event_dependence")),
            "cont": _safe(r.get("llm_continuation")),
            "conf": _safe(r.get("llm_confidence")),
            "character": _safe(r.get("character")),
            "stability": (r.get("stability")
                          if isinstance(r.get("stability"), str) else None),
            "dd_freq": _safe(r.get("dd_freq")),
            "base_score": _safe(r.get("base_score")),
            "final_score": _safe(r.get("final_score")),
            "z": _z_of(r),
            # Pick evidence fields (audit instrumentation, added
            # 2026-10-05; module renamed pick_checks 2026-11-20 when
            # its second-screen verdict field was retired):
            # sue = most recent earnings surprise (fraction);
            # beat_streak = consecutive positive surprises;
            # implied_upside = (analyst mean target - price)/price.
            # RESEARCHER RULE: these fields are context for the monthly
            # audit only. They must NOT move continuation/confidence
            # scores until the audit validates them against outcomes.
            "sue": _safe(_fc.get("sue")),
            "beat_streak": _fc.get("beat_streak"),
            "implied_upside": _safe(_fc.get("implied_upside")),
            "rationale": str(r.get("llm_rationale", "") or "")[:500],
            "benchmark": args.benchmark,
            "etf_benchmark": etf_benchmark(args),
            # OP-6 (2026-12-31): sector fund assigned now, at
            # record time. Recording only.
            "sector_benchmark": sector_benchmark_of(
                r.get("kind", ""), r.get("sector", "")),
        }
        if bool(r.get("dep_capped")):
            _pev["dep_capped"] = True
        # NEWS-SWEEP PASS-THROUGH (logging package, 2026-11-13): when
        # the pick's assessment carries a news_sweep outcome (the
        # daily flow's step-5 sweep writes searched/found/changed into
        # the assessment on a re-score), copy it onto the pick event.
        # Absent field = no key — never a fabricated default.
        _nsw = r.get("llm_news_sweep")
        if isinstance(_nsw, str) and _nsw:
            _pev["news_sweep"] = _nsw
        _off = _safe(r.get("offense_score"))
        if _off is not None:
            _pev["offense_score"] = _off
        _f4v = _safe(r.get("f4_buy"))
        _pev["f4_buy"] = (int(_f4v) if _f4v in (0, 1)
                          and str(r.get("kind", "")) == "stock" else None)
        _eov = _safe(r.get("exec_only"))
        _pev["exec_only"] = (int(_eov) if _eov in (0, 1)
                             and str(r.get("kind", "")) == "stock" else None)
        # Auditability (2026-10-30): the pick's two-strike risk-gate
        # inputs, from the same columns pick_final's gate consumed.
        _strikes = r.get("risk_strikes")
        _pev["risk_strikes"] = ([str(s) for s in _strikes]
                                if isinstance(_strikes, (list, tuple))
                                else [])
        _scount = _safe(r.get("risk_strike_count"))
        _pev["risk_strike_count"] = (int(_scount) if _scount is not None
                                     else len(_pev["risk_strikes"]))
        # OP-2 (Nov 2026 audit, shipped 2026-11-30): uniform audit
        # stamps. strike_count mirrors risk_strike_count under the
        # name the audit reads; the three coded facts ride the event
        # so Item 1(d) fact cohorts build from the ledger alone.
        # Null when the fact was not coded for the row (a missing
        # stamp stays distinguishable from a coded 0). Recording only.
        _pev["strike_count"] = _pev["risk_strike_count"]
        _pfacts = _facts_of(r)
        for _fk in ("dividend_up", "buyback", "big_acquisition"):
            _fv = _pfacts.get(_fk) if isinstance(_pfacts, dict) else None
            _pev[_fk] = int(bool(_fv)) if _fv is not None else None
        ledger_append(THESIS_LEDGER, _pev)
        npick += 1
    # SUPERSEDE STALE PICKS (2026-11-20, defect fix): the ledger is
    # append-only, so when today's slate is republished with changes,
    # a ticker picked by an earlier run but absent from this final
    # slate would keep reading as a pick (Nov 19: 22 pick events
    # against a 20-pick slate - IJH and QLV). Append one "superseded"
    # event per stale ticker; existing lines are never edited or
    # deleted. Idempotent: a superseded ticker is never superseded
    # twice, and a ticker that returns to the final slate is recorded
    # as picked again by the loop above, so the last event for
    # (ticker, date) decides.
    try:
        _sup_seen = _ledger_seen_today(THESIS_LEDGER, "superseded")
        _stale = sorted(set(already) - set(tickers))
        n_sup = 0
        for _t in _stale:
            if _t in _sup_seen:
                continue
            ledger_append(THESIS_LEDGER, {
                "event": "superseded", "ticker": _t,
                "pick_date": today,
                "reason": ("picked by an earlier run today; absent "
                           "from the day's final slate (same-day "
                           "republication)"),
            })
            n_sup += 1
        if n_sup:
            log(f"ledger: superseded {n_sup} stale pick(s) from "
                f"earlier runs today: {_stale}")
    except Exception as e:
        log(f"ledger: supersede pass failed ({e}) - stale picks "
            "remain unmarked")
    # ETF GRADED SCORES (2026-11-20, defect fix): the rejected loop's
    # score-floor test must read the GRADED fund score, the same value
    # selection and the frame writer use. The ranked table here never
    # passed through add_research_columns, so its est_next_1y is the
    # bundle's (None for funds) and the score-floor branch below could
    # never fire: zero "ETF score floor" ledger events were recorded
    # from the score's 2026-11-12 ship through 2026-11-19 while the
    # frames show 261. Enrich a copy exactly as the frame writer does
    # and read the graded est from it. Recording only: this runs
    # after selection, the frame snapshot and the self-check, and
    # feeds nothing back into any of them.
    _graded_est = {}
    try:
        _enr = add_research_columns(ranked, llm_path=True)
        for _, _r in _enr.iterrows():
            if str(_r.get("kind", "")) == "etf":
                _v = _safe(_r.get("est_next_1y"))
                if _v is not None:
                    _graded_est[str(_r["ticker"])] = _v
    except Exception as e:
        log(f"ledger: graded-score enrichment failed ({e}) - score-floor "
            f"recording falls back to the ranked table's values")
    # rejected control group: names the system said no to, so the audit can
    # ask whether the vetoes/exclusions/floors were right
    final_set = set(tickers)
    rseen = _ledger_seen_today(REJECTED_LEDGER, "rejected")
    veto = getattr(args, "veto_dep", 0.7) or 0.7
    recorded = 0
    _rej_unpriced = 0
    for _, r in ranked.iterrows():
        t = r["ticker"]
        # NO per-call cap on the control group (cap removed 2026-11-12):
        # the old `recorded >= 15` stop silently truncated the rejected
        # ledger whenever more than 15 researched names carried gate /
        # floor / exclusion reasons, and because appends are idempotent
        # the recorded set ended up depending on how many times Phase B
        # happened to run that day (recording-gap investigation:
        # recording_gap_2026-11-12/REPORT.md). Idempotency via rseen
        # already guarantees exactly-once; record them all.
        if t in final_set or t in rseen:
            continue
        d = _safe(r.get("llm_event_dependence"))
        d_used, d_cap = effective_dep(
            t, r.get("kind"), r.get("sector"), d if d is not None else 0.3)
        c = _safe(r.get("llm_continuation"))
        f_ = _safe(r.get("llm_confidence"))
        p = est_parts(r, d_used,
                      c if c is not None else 0.5, f_ if f_ is not None else 1.0)
        _gscore = _graded_est.get(str(t), _safe(r.get("est_next_1y")))
        reason = None
        extra = {}
        if d_cap:
            extra["dep_capped"] = True
        if r.get("llm_excluded"):
            reason = f"research exclusion: {str(r.get('llm_exclude_reason', ''))[:200]}"
        elif t in _RISK_GATED:
            _rg = _RISK_GATED[t]
            reason = (f"risk-flag gate ({_rg['count']} strikes: "
                      f"{', '.join(_rg['strikes'])})")
            extra = {"risk_strikes": list(_rg["strikes"]),
                     "risk_strike_count": int(_rg["count"]),
                     **extra}
        elif t in _ETF_GATED:
            reason = _ETF_GATED[t]
        elif t in _STOCK_GATED:
            reason = _STOCK_GATED[t]
        elif t in _ETF_TIER2_CAPPED:
            reason = _ETF_TIER2_CAPPED[t]
        elif d is not None and d_used > veto:
            reason = f"event-dependence veto (dep={d_used:.2f} > {veto})"
        elif (r.get("kind") == "etf" and _EV_MODE == "live"
              and _gscore is not None and _gscore < 50.0):
            # ETF SCORE (2026-11-12): a fund under the score floor is
            # recorded with its GRADED score, not the old percent and
            # not the ranked table's est_next_1y (see _graded_est).
            _s = _gscore
            reason = f"ETF score floor (score={_s:.0f} < 50)"
            p = dict(p)
            p["est"] = _s
        elif p["est"] < (getattr(args, "min_est_etf", 0.0)
                         if r.get("kind") == "etf" else args.min_est):
            _fl2 = (getattr(args, "min_est_etf", 0.0)
                    if r.get("kind") == "etf" else args.min_est)
            reason = f"expected-value floor (est={p['est']:+.1%} < {_fl2:+.0%})"
        else:
            continue  # sector cap / score rank — not audit-interesting
        # OP-2 (Nov 2026 audit, shipped 2026-11-30): the same audit
        # stamps the pick events carry — strike count, stability
        # grade, and the three coded facts — so strike / stability /
        # fact cohorts build from the ledger alone (Items 1(d), 1(h),
        # 2(k)). Stability falls back to the canonical grade the
        # enrichment computes when the caller's ranked lacks the
        # column (the honorable-mention path's pattern). Null when
        # unavailable for the row. Recording only.
        _rstab = r.get("stability")
        if _rstab is None or (isinstance(_rstab, float)
                              and _rstab != _rstab):
            try:
                _rstab = stability_grade(r, _dep_used_of(r))
            except Exception:
                _rstab = None
        _rscount = _safe(r.get("risk_strike_count"))
        if _rscount is None and t in _RISK_GATED:
            _rscount = _RISK_GATED[t]["count"]
        _rstamp = {
            "strike_count": (int(_rscount) if _rscount is not None
                             else None),
            "stability": (_rstab if isinstance(_rstab, str) else None),
        }
        _rfacts = _facts_of(r)
        for _fk in ("dividend_up", "buyback", "big_acquisition"):
            _fv = _rfacts.get(_fk) if isinstance(_rfacts, dict) else None
            _rstamp[_fk] = int(bool(_fv)) if _fv is not None else None
        # W-3 PRICE (wiring audit, 2026-12-05): the prices dict
        # was fetched for final-slate tickers only and this loop
        # skips exactly those, so every rejected event recorded
        # price: null (4,998 of 4,998). Fall back to the run's own
        # last close from the price store -- data the run already
        # has, no new fetch. Still null when the store holds no
        # series for the name; the count is logged after the loop.
        _rej_price = prices.get(t)
        if _rej_price is None:
            _rej_price = _run_close_price(t)
            if _rej_price is None:
                _rej_unpriced += 1
        ledger_append(REJECTED_LEDGER, {
            "event": "rejected", "ticker": t, "kind": r.get("kind", ""),
            "name": r.get("name", ""), "price": _rej_price,
            "reason": reason, "est_next_1y": round(p["est"], 4),
            "dep": d, "cont": c, "conf": f_,
            **extra,
            **_rstamp,
        })
        recorded += 1
    log(f"ledger: recorded {npick} new picks ({len(final)} final), "
        f"{recorded} rejected (control group)")
    if _rej_unpriced:
        log(f"ledger: {_rej_unpriced} rejected event(s) recorded "
            f"without a price (no series in the run's price store)")
    # LEDGER RECONCILIATION (logging package, 2026-11-13): one line
    # comparing the frame's outcome counts against today's ledgers,
    # so a silent recording gap (the 2026-11-12 cap bug class) shows
    # up in the run log the day it happens. Status is OK iff
    #   (1) every pick in the frame has a "picked" event in today's
    #       thesis ledger after this call, and
    #   (2) every rejection an independent re-derivation of the
    #       recording rules (below) finds ledger-worthy is present in
    #       today's rejected ledger after this call.
    # The counts are NOT expected to be equal on the rejected leg:
    # rejected_in_frame counts every frame row with outcome
    # "rejected", while the ledger by design records only gate /
    # floor / veto / exclusion rejections (cap and rank losses are
    # skipped — see the loop above). On an idempotent re-run the
    # appended counts are 0 and status stays OK, because the lines
    # already exist. Recording only; never gates the run.
    try:
        _fout = _LAST_FRAME_OUTCOMES or {}
        _picks_in_frame = _fout.get("picked", len(final))
        _rej_in_frame = _fout.get("rejected", 0)
        _seen_picks = _ledger_seen_today(THESIS_LEDGER, "picked")
        _picks_ok = set(final["ticker"].astype(str)) <= \
            {str(t) for t in _seen_picks}
        _intended = set()
        for _, r in ranked.iterrows():
            t = str(r["ticker"])
            if t in final_set:
                continue
            _d = _safe(r.get("llm_event_dependence"))
            _du, _dcx = effective_dep(
                t, r.get("kind"), r.get("sector"),
                _d if _d is not None else 0.3)
            _gs = _graded_est.get(t, _safe(r.get("est_next_1y")))
            _why = (bool(r.get("llm_excluded"))
                    or t in _RISK_GATED or t in _ETF_GATED
                    or t in _STOCK_GATED or t in _ETF_TIER2_CAPPED
                    or (_d is not None and _du > veto)
                    or (r.get("kind") == "etf" and _EV_MODE == "live"
                        and _gs is not None and _gs < 50.0))
            if not _why:
                _c = _safe(r.get("llm_continuation"))
                _f = _safe(r.get("llm_confidence"))
                _p = est_parts(r, _du, _c if _c is not None else 0.5,
                               _f if _f is not None else 1.0)
                _fl = (getattr(args, "min_est_etf", 0.0)
                       if r.get("kind") == "etf" else args.min_est)
                _why = _p["est"] < _fl
            if _why:
                _intended.add(t)
        _seen_rej = _ledger_seen_today(REJECTED_LEDGER, "rejected")
        _rej_ok = _intended <= {str(t) for t in _seen_rej}
        _status = "OK" if (_picks_ok and _rej_ok) else "MISMATCH"
        log(f"LEDGER RECONCILIATION: picks_in_frame={_picks_in_frame} "
            f"picks_appended={npick} rejected_in_frame={_rej_in_frame} "
            f"rejected_appended={recorded} status={_status}")
        if not _picks_ok:
            log("LEDGER RECONCILIATION detail: frame picks missing "
                "from today's thesis ledger: "
                f"{sorted(set(final['ticker'].astype(str)) - {str(t) for t in _seen_picks})}")
        if not _rej_ok:
            log("LEDGER RECONCILIATION detail: ledger-worthy "
                "rejections missing from today's rejected ledger: "
                f"{sorted(_intended - {str(t) for t in _seen_rej})}")
    except Exception as e:
        log(f"LEDGER RECONCILIATION: unavailable ({e})")
    # spell exits: why did yesterday's picks stop being picks? (audit
    # instrumentation, 2026-10-30 — the October audit could not attribute
    # whipsaw without exit reasons). Never breaks the pick recording.
    try:
        _record_spell_exits(final_set, ranked, args, today)
    except Exception as e:
        log(f"ledger: spell-exit recording failed ({e})")


def _record_spell_exits(final_set, ranked, args, today):
    """Append an 'exit' event for each ticker whose latest pick spell
    ended before today (picked on an earlier date, not picked today),
    with the reason the code can determine at this point:

      thesis_break   latest thesis-check status is 'broken'
      risk_flag_gate barred today by the two-strike risk gate
      gate_trip      stability gate, dep veto, or research exclusion
      overlap        evicted by the ETF holdings-overlap repair
      ev_below_floor still in today's pool but EV under the floor
      cap            in today's pool, passed floors/gates, lost on
                     sector cap / slot count / score order
      pool_exit      not in today's research pool at all

    Idempotent per (ticker, pick_date): a spell's exit is recorded once.
    Residual gap: 'cap' bundles cap-full, slot-count and ranking losses
    (pick_top_with_sector_cap logs the split, but the ledger does not
    separate them), and a name dropped by the pre-research risk gates
    reads as pool_exit."""
    import json as _json
    latest_pick = {}   # ticker -> (date, event)
    latest_check = {}  # ticker -> status
    exited = set()     # (ticker, pick_date) with an exit already recorded
    try:
        with open(THESIS_LEDGER) as f:
            for line in f:
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                t = e.get("ticker")
                if not t:
                    continue
                if e.get("event") == "picked":
                    if (t not in latest_pick
                            or e.get("date", "") >= latest_pick[t][0]):
                        latest_pick[t] = (e.get("date", ""), e)
                elif e.get("event") == "superseded":
                    # SUPERSEDE (2026-11-20): a pick unpicked by the
                    # same day's final slate never began a spell, so
                    # no exit is fabricated for it on later days. A
                    # later re-pick re-adds it via the branch above.
                    _pd = e.get("pick_date") or e.get("date")
                    if t in latest_pick and latest_pick[t][0] == _pd:
                        del latest_pick[t]
                elif e.get("event") == "check":
                    latest_check[t] = e.get("status")
                elif e.get("event") == "exit":
                    exited.add((t, e.get("pick_date")))
    except FileNotFoundError:
        return
    ranked_by_ticker = {}
    if ranked is not None and len(ranked):
        for _, r in ranked.iterrows():
            ranked_by_ticker[str(r["ticker"])] = r
    veto = getattr(args, "veto_dep", 0.7) or 0.7
    n_exit = 0
    for t, (pdate, _ev) in sorted(latest_pick.items()):
        if not pdate or pdate >= today or t in final_set:
            continue
        if (t, pdate) in exited:
            continue
        r = ranked_by_ticker.get(t)
        if latest_check.get(t) == "broken":
            reason = "thesis_break"
        elif t in _RISK_GATED:
            reason = "risk_flag_gate"
        elif t in _STABILITY_GATED:
            reason = "gate_trip"
        elif t in _ETF_GATED:
            reason = "gate_trip"
        elif t in _STOCK_GATED:
            reason = "gate_trip"
        elif r is None:
            reason = "pool_exit"
        elif bool(r.get("llm_excluded")):
            reason = "gate_trip"
        elif t in _LAST_OVERLAP_DROPS:
            reason = "overlap"
        else:
            d = _safe(r.get("llm_event_dependence"))
            d_used, _dcap = effective_dep(
                t, r.get("kind"), r.get("sector"),
                d if d is not None else 0.3)
            if d is not None and d_used > veto:
                reason = "gate_trip"
            else:
                c = _safe(r.get("llm_continuation"))
                f_ = _safe(r.get("llm_confidence"))
                p = est_parts(r, d_used,
                              c if c is not None else 0.5,
                              f_ if f_ is not None else 1.0)
                if r.get("kind") == "etf" and _EV_MODE == "live":
                    # ETF SCORE (2026-11-12): judge the exit against
                    # the score floor of 50, not the old percent.
                    _s = _safe(r.get("est_next_1y"))
                    reason = ("ev_below_floor"
                              if (_s is not None and _s < 50.0)
                              else "cap")
                else:
                    _xfl = (getattr(args, "min_est_etf", 0.0)
                            if r.get("kind") == "etf" else args.min_est)
                    reason = ("ev_below_floor" if p["est"] < _xfl
                              else "cap")
        ledger_append(THESIS_LEDGER, {
            "event": "exit", "ticker": t, "date": today,
            "pick_date": pdate, "exit_reason": reason,
        })
        n_exit += 1
        log(f"ledger: exit {t} (picked {pdate}) — {reason}")
    if n_exit:
        log(f"ledger: recorded {n_exit} spell exits")


_DIV_CACHE_FILE = "dividends_cache.json"
_DIV_CACHE_TTL_DAYS = 7


def _div_cache_load():
    import json as _json
    try:
        return _json.load(open(_DIV_CACHE_FILE))
    except Exception:
        return {}


def _div_cache_save(store):
    """Atomic write (tmp file + os.replace), the price_store /
    business_summaries pattern; fail-soft."""
    import json as _json
    try:
        tmp = _DIV_CACHE_FILE + ".tmp"
        with open(tmp, "w") as f:
            _json.dump(store, f)
        os.replace(tmp, _DIV_CACHE_FILE)
    except Exception:
        pass


def _div_cash_map(tickers, cache):
    """{ticker: [[iso_ex_date, cash_per_share], ...]} from yfinance
    dividend history — the same vendor the check's prices come from.
    Fail-soft: any failure yields [] for that ticker (recorded
    downstream as 0.0); never raises.

    PERSISTENT PER-TICKER FILE CACHE (2026-12-02, download audit C-7;
    replaces the per-ticker-set StepCache entry): dividend history is
    append-only, so it now lives in dividends_cache.json at project
    root (the etf_holdings_cache.json pattern), one entry per ticker
    with a fetched-date stamp and a 7-day TTL; on expiry only that
    ticker refetches. A failed fetch is NOT persisted (the ticker
    retries next call rather than freezing an empty history for the
    TTL); a genuinely empty history is. The `cache` argument is kept
    for signature compatibility and is no longer used. Audit
    instrumentation only — no pick logic reads this map; a dividend
    paid inside the TTL window can be missing from div_cash_ps for at
    most the TTL, which the audit accepted."""
    today = datetime.now().date()
    store = _div_cache_load()
    out = {}
    todo = []
    for t in tickers:
        rows = None
        hit = store.get(t)
        if hit:
            try:
                age = (today -
                       datetime.fromisoformat(hit["date"]).date()).days
                if age <= _DIV_CACHE_TTL_DAYS:
                    rows = hit["rows"]
            except Exception:
                rows = None
        if rows is None:
            todo.append(t)
        else:
            out[t] = rows
    if todo:
        fetched = {}
        try:
            import yfinance as yf
            from concurrent.futures import ThreadPoolExecutor

            def _one_div(t):
                try:
                    divs = yf.Ticker(t).dividends
                    if divs is not None and len(divs):
                        return t, [[str(idx.date()), float(v)]
                                   for idx, v in divs.items()], True
                    return t, [], True
                except Exception:
                    return t, [], False

            with ThreadPoolExecutor(max_workers=8) as ex:
                for t, rows, ok in ex.map(_one_div, list(todo)):
                    out[t] = rows
                    if ok:
                        fetched[t] = rows
        except Exception:
            for t in todo:
                out.setdefault(t, [])
        if fetched:
            for t, rows in fetched.items():
                store[t] = {"date": today.isoformat(), "rows": rows}
            _div_cache_save(store)
    return out


def thesis_check(track_days=THESIS_TRACK_DAYS, cache=None):
    """Price-based thesis check for picks made within the last `track_days`.

    Appends 'check' events (intact/watch/broken) to the ledger and returns
    the status list. The daily agent does the news-based re-verification on
    top and amends reasons; this function only measures price truth.

    The 3mo price fetch is date-partitioned cached (keyed by ticker set), so
    repeated same-day checks don't re-download.
    """
    import json as _json
    from cache import StepCache
    if cache is None:
        # standalone invocation (e.g. python3 -c): use the default cache dir
        cache = StepCache("cache", log=log, date_str=pipeline_today())
    picks = {}
    try:
        with open(THESIS_LEDGER) as f:
            for line in f:
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if e.get("event") == "picked":
                    # Key by (ticker, date): a re-picked ticker's earlier
                    # prediction must not be shadowed — the audit measures
                    # every prediction, not just the latest.
                    picks[(e["ticker"], e.get("date"))] = e
                elif e.get("event") == "superseded":
                    # SUPERSEDE (2026-11-20): a pick unpicked by the
                    # same day's final slate is not a live pick. Last
                    # event for (ticker, date) decides; a later
                    # re-pick (recorded again) restores it above.
                    picks.pop((e.get("ticker"),
                               e.get("pick_date") or e.get("date")), None)
    except FileNotFoundError:
        log("thesis_check: no ledger yet — 0 tracked")
        return []
    cutoff = (datetime.now() - timedelta(days=track_days)).strftime("%Y-%m-%d")
    tracked = {k: e for k, e in picks.items()
               if e.get("date", "") >= cutoff and e.get("pick_price")}
    if not tracked:
        log("thesis_check: 0 tracked (no picks with prices in window) — "
            "not a fetch failure")
        return []
    out = []
    try:
        _track_tickers = sorted({t for t, _d in tracked})
        tkey = "thesis_prices_" + StepCache.tickers_key(_track_tickers)
        px = cache.get(tkey)
        if px is None:
            px = download_prices(_track_tickers, period="3mo")
            cache.put(tkey, px)
        else:
            log(f"thesis_check: {len(px)} tickers' 3mo prices from cache")
    except Exception as e:
        log(f"thesis_check: price fetch failed ({e})")
        return []
    # DIVIDEND CASH (logging package, 2026-11-13): dividend history
    # for the div_cash_ps field on each check line — fail-soft, an
    # empty map simply records 0.0 everywhere.
    try:
        div_map = _div_cash_map(_track_tickers, cache)
    except Exception:
        div_map = {}
    today = run_date()
    # Today's existing check events, so reruns don't duplicate identical
    # results (a status CHANGE still records — that's the timeline).
    seen_checks = set()
    try:
        with open(THESIS_LEDGER) as f:
            for line in f:
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if (e.get("event") == "check" and e.get("date") == today):
                    seen_checks.add((e.get("ticker"), e.get("status"),
                                     e.get("reason")))
    except FileNotFoundError:
        pass
    for (t, _pick_date), e in tracked.items():
        if t not in px:
            continue
        s = px[t].dropna()
        # Anchor to the last available bar on or before the pick date, so
        # weekend picks (dated Sat/Sun with no price bars) measure from
        # Friday's close instead of tracking nothing.
        _anchor = s.index[s.index <= pd.Timestamp(e["date"])]
        if len(_anchor) == 0:
            continue
        s = s.loc[_anchor[-1]:]
        if len(s) == 0:
            continue
        pp = float(e["pick_price"])
        # Measure the return INSIDE the fetched series (fix 2026-11-10,
        # Dan-approved): download_prices returns split/dividend-adjusted
        # closes, while the ledger's pick_price is the raw price recorded
        # on pick day. Dividing the adjusted series by the raw pick price
        # mixed two bases and manufactured phantom losses after a split
        # (MTUM, 4:1 on 2026-11-05, printed -79% against a true -17%).
        # The series' own pick-date bar is the same-basis anchor; the raw
        # pick_price stays in the record, alongside pick_price_adj.
        pp_adj = float(s.iloc[0])
        ret = float(s.iloc[-1] / pp_adj - 1)
        dd = float(((s - s.cummax()) / s.cummax()).min())
        days = (datetime.now() - datetime.fromisoformat(e["date"])).days
        status = "intact"
        reason = "price-based: within tolerance"
        # Guardrail: a return worse than the spell's own max drawdown is
        # arithmetically impossible on a single price basis. If it ever
        # appears, the data (not the thesis) is the problem: flag it as a
        # watch for review instead of recording a broken status.
        data_suspect = ret < dd - 0.02
        if data_suspect:
            status, reason = "watch", (
                f"data suspect: return {ret:+.0%} is worse than the max "
                f"dip {dd:+.0%} since pick, which cannot happen on one "
                f"price basis (possible split or bad price data); flagged "
                f"for review, not treated as broken")
        elif dd <= -0.15 or ret <= -0.15:
            status, reason = "broken", f"price-based: {dd:+.0%} max dip since pick"
        elif dd <= -0.08 or ret <= -0.08:
            status, reason = "watch", f"price-based: {dd:+.0%} dip since pick"
        if (t, status, reason) in seen_checks:
            continue  # identical check already recorded today
        # DIVIDEND CASH (logging package, 2026-11-13): total cash
        # dividends per share with ex-dates in (pick_date, today] —
        # the income leg of the pick's outcome, kept separate from
        # the price return above (whose series is dividend-adjusted,
        # so without this field the audit cannot split price vs
        # income). 0.0 when none were paid (or the fetch failed).
        _dcash = 0.0
        for _dstr, _amt in (div_map.get(t) or []):
            if e["date"] < _dstr <= today:
                _dcash += float(_amt)
        rec = {"event": "check", "ticker": t, "date": today, "status": status,
               "days_held": days, "ret_since_pick": round(ret, 4),
               "dd_since_pick": round(dd, 4), "pick_price": pp,
               "pick_price_adj": round(pp_adj, 4), "reason": reason,
               "pick_date": e["date"],
               "div_cash_ps": round(_dcash, 4)}
        if data_suspect:
            rec["data_suspect"] = True
        ledger_append(THESIS_LEDGER, rec)
        out.append(rec)
    nb = sum(1 for r in out if r["status"] == "broken")
    nw = sum(1 for r in out if r["status"] == "watch")
    log(f"thesis_check: {len(out)} tracked, {nb} broken, {nw} watch")
    return out


def _s3_screen_universe(cache, universe, bench_closes, benchmark):
    """UNIVERSE-LEVEL S3 SCREEN (funnel redesign, 2026-11-12 — the
    screen that passed the screen-study tournament, computed the
    way the tournament computed it: over the full universe, before
    any return-based filtering).

    For every name in the cached listing, take its returns relative
    to the benchmark over three windows (1y, 6m skipping the last
    month, 3m — build_scores' exact expressions), z-score each
    window's relative returns across the priced population
    (mean/sd, ddof=1; a missing window contributes z = 0, the
    tournament's rule), and admit the name when the equal-weight
    blend of the three z's is > 0. Admissions are ranked by blend
    and truncated at _S3_FUNNEL_CAP (a post-screen safety valve —
    the only cap in the redesigned funnel).

    Returns (outperformers, closes) on success. Returns None on ANY
    data doubt — benchmark windows unmeasurable, an empty or
    partial universe price pass, zero admissions on a healthy
    population, or an exception — and the caller then runs the
    incumbent funnel verbatim. A z-blend is a population statistic:
    computed over a partial population it is a different screen,
    so the redesign never screens on one.
    """
    from cache import StepCache
    try:
        bpx = bench_closes.get(benchmark) if bench_closes else None
        if bpx is None or len(bpx.dropna()) < 2:
            log("S3 FUNNEL FALLBACK: benchmark series missing — "
                "running the incumbent funnel")
            return None
        b1 = calc_return(bpx)
        b6 = (calc_return(bpx.iloc[:-21], 126)
              if len(bpx.dropna()) > 21 else np.nan)
        b3 = calc_return(bpx, 63)
        if pd.isna(b1) or pd.isna(b6) or pd.isna(b3):
            log("S3 FUNNEL FALLBACK: a benchmark window return is "
                "NaN — running the incumbent funnel")
            return None
        tickers = [u["ticker"] for u in universe
                   if u["ticker"] not in BENCHMARK_CHOICES]
        pkey = "prices_" + StepCache.tickers_key(tickers)
        closes = cache.get(pkey)
        if closes is None:
            closes = download_prices(tickers, period="1y")
            if closes:
                cache.put(pkey, closes)
                _cache_put_px(cache, closes)
        if not closes:
            log("S3 FUNNEL FALLBACK: universe price download "
                "returned nothing — running the incumbent funnel")
            return None
        coverage = len(closes) / len(tickers) if tickers else 0.0
        if coverage < _S3_MIN_COVERAGE or \
                len(closes) < _S3_MIN_POPULATION:
            log(f"S3 FUNNEL FALLBACK: universe price coverage "
                f"{coverage:.0%} ({len(closes)}/{len(tickers)} "
                f"priced) is below the fail-safe bar — running the "
                f"incumbent funnel")
            return None

        def _rets(s):
            if s is None:
                return (np.nan, np.nan, np.nan)
            r1 = calc_return(s)
            r6 = (calc_return(s.iloc[:-21], 126)
                  if len(s.dropna()) > 21 else np.nan)
            r3 = calc_return(s, 63)
            return (r1, r6, r3)

        def _z(x):
            x = np.asarray(x, dtype=float)
            mu = np.nanmean(x)
            sd = np.nanstd(x, ddof=1)
            if not sd or np.isnan(sd):
                return np.zeros(len(x))
            z = (x - mu) / sd
            return np.where(np.isnan(z), 0.0, z)

        rows = []
        rel1, rel6, rel3 = [], [], []
        for u in universe:
            t = u["ticker"]
            if t in BENCHMARK_CHOICES:
                continue
            r = _rets(closes.get(t))
            rows.append((u, r))
            rel1.append(r[0] - b1)
            rel6.append(r[1] - b6)
            rel3.append(r[2] - b3)
        z1 = _z(rel1)
        z6 = _z(rel6)
        z3 = _z(rel3)
        blend = z1 + z6 + z3
        admitted = []
        for i, (u, r) in enumerate(rows):
            if blend[i] > 0:
                c = dict(u)
                c["ret_1y"] = r[0]
                c["s3_blend"] = float(blend[i])
                admitted.append(c)
        if not admitted:
            log("S3 FUNNEL FALLBACK: the blend admitted zero names "
                "on a healthy population — a data failure, not a "
                "market verdict; running the incumbent funnel")
            return None
        admitted.sort(key=lambda d: d["s3_blend"], reverse=True)
        if len(admitted) > _S3_FUNNEL_CAP:
            cut = admitted[_S3_FUNNEL_CAP - 1]["s3_blend"]
            log(f"S3 funnel cap: {len(admitted)} admitted > cap "
                f"{_S3_FUNNEL_CAP}; truncating the lowest-blend "
                f"{len(admitted) - _S3_FUNNEL_CAP} names "
                f"(cut at blend {cut:+.3f})")
            admitted = admitted[:_S3_FUNNEL_CAP]
        log(f"S3 funnel: universe {len(universe)} -> priced "
            f"{len(closes)} ({coverage:.0%}) -> admitted "
            f"{len(admitted)} (blend > 0, cap {_S3_FUNNEL_CAP})")
        log("S3 admitted top 10 by blend: " +
            ", ".join(f"{c['ticker']}({c['s3_blend']:+.2f})"
                      for c in admitted[:10]))
        # SCREEN SNAPSHOT (logging package, 2026-11-13): the full
        # admitted set, persisted where it is computed (Phase A).
        # Only on the S3 success path — a fallback day runs the
        # incumbent funnel, which has no blend scores to snapshot.
        # The writer never raises, so this cannot trip the fallback.
        _write_screen_snapshot(admitted, benchmark, len(universe),
                               len(closes))
        # UNIVERSE SNAPSHOT (2026-11-14): every priced name, not
        # just the admitted set — see _write_universe_snapshot. The
        # writer never raises, so this cannot trip the fallback.
        _admitted_tickers = {c["ticker"] for c in admitted}
        _univ_rows = []
        for i, (u, r) in enumerate(rows):
            t = u["ticker"]
            if closes.get(t) is None:
                continue
            _univ_rows.append({
                "ticker": str(t),
                "ret_1y": _safe(r[0]),
                "ret_6m_skip1m": _safe(r[1]),
                "ret_3m": _safe(r[2]),
                "rel_1y": _safe(rel1[i]),
                "rel_6m_skip1m": _safe(rel6[i]),
                "rel_3m": _safe(rel3[i]),
                "z_1y": _safe(z1[i]),
                "z_6m_skip1m": _safe(z6[i]),
                "z_3m": _safe(z3[i]),
                "s3_blend": _safe(blend[i]),
                "admitted": t in _admitted_tickers})
        _write_universe_snapshot(_univ_rows, benchmark,
                                 len(universe), len(closes),
                                 len(admitted), "s3")
        return admitted, closes
    except Exception as e:
        log(f"S3 FUNNEL FALLBACK: exception ({e}) — running the "
            f"incumbent funnel")
        return None


def main():
    ap = argparse.ArgumentParser(description="Free stock screener with dynamic news risk")
    ap.add_argument("--benchmark", default="SPMO", choices=BENCHMARK_CHOICES)
    ap.add_argument("--etf-benchmark", default=None, choices=BENCHMARK_CHOICES,
                    help="separate benchmark for the ETF leg "
                         "(default: same as --benchmark)")
    ap.add_argument("--compare-benchmarks", action="store_true")
    ap.add_argument("--test", action="store_true", help="quick test (caps outperformers at 60)")
    ap.add_argument("--min-mcap", type=float, default=2e9,
                    help="minimum market cap in USD for the screener universe (default 2B)")
    ap.add_argument("--min-price", type=float, default=5.0,
                    help="minimum share price in USD (default 5)")
    ap.add_argument("--max-outperformers", type=int, default=800,
                    help="safety cap on outperformers to score (default 800)")
    ap.add_argument("--top-n", type=int, default=10)
    ap.add_argument("--max-per-sector", type=int, default=2)
    ap.add_argument("--with-llm", action="store_true",
                    help="use the 3-layer LLM research stack instead of the rules news layer")
    ap.add_argument("--llm-backend", default="agent", choices=["agent", "auto"],
                    help="agent=file handoff (no keys); auto=free API failover chain")
    ap.add_argument("--ev-mode", default="legacy",
                    choices=["legacy", "shadow", "live"],
                    help="research-redesign EV mode for stocks: legacy = "
                         "production EV decides, v2 not recorded unless "
                         "shadow; shadow = v2 computed and recorded in "
                         "frames, production still decides; live = v2 "
                         "IS the stock EV (ETFs always legacy)")
    ap.add_argument("--run-trigger", default="unspecified",
                    help="how this run was started (scheduled / chain / "
                         "fallback / manual), stamped into frame meta "
                         "by the logging package; the pipeline never "
                         "infers it — absent means 'unspecified'")
    ap.add_argument("--llm-apply", nargs=2, metavar=("BUNDLE", "OUTPUTS"),
                    help="phase B: rerank from a research bundle + filled llm outputs")
    ap.add_argument("--watchlist",
                    help="comma-separated tickers to run through the pipeline "
                         "(Phase A: quant + headlines, writes watchlist bundle)")
    ap.add_argument("--watchlist-apply", nargs=2, metavar=("BUNDLE", "OUTPUTS"),
                    help="watchlist Phase B: apply research, sort by est, chart")
    ap.add_argument("--rerender", metavar="FRAME", default=None,
                    help="daily flow, render-only: rebuild the chart from a "
                         "frame snapshot's chart block + current "
                         "market_chat.json (no fetches, no recomputation, "
                         "no ledger writes)")
    ap.add_argument("--watchlist-rerender", metavar="FRAME", default=None,
                    help="watchlist flow, render-only: rebuild the watchlist "
                         "chart from a frame snapshot's chart block + "
                         "current watchlist_chat.json")
    ap.add_argument("--max-vol", type=float, default=0.80,
                    help="absolute risk gate: exclude vol60 above this (default 0.80)")
    ap.add_argument("--min-dd", type=float, default=-0.40,
                    help="absolute risk gate: exclude max drawdown below this (default -0.40)")
    ap.add_argument("--min-score", type=float, default=0.0,
                    help="quality floor for final picks (default 0.0)")
    ap.add_argument("--veto-dep", type=float, default=0.7,
                    help="LLM event-dependence above this is vetoed from final picks (default 0.7)")
    ap.add_argument("--w-down", type=float, default=1.5,
                    help="rerank weight: penalty per unit event_dependence (default 1.5)")
    ap.add_argument("--w-up", type=float, default=1.0,
                    help="rerank weight: reward per unit continuation (default 1.0)")
    ap.add_argument("--w-outlier", type=float, default=0.5,
                    help="rerank weight: extra penalty for outlier base_score * event_dependence (default 0.5)")
    ap.add_argument("--n-stocks", type=int, default=10,
                    help="final stock picks (default 10)")
    ap.add_argument("--n-etfs", type=int, default=10,
                    help="final ETF picks (default 10)")
    ap.add_argument("--min-est", type=float, default=0.05,
                    help="stock expected-value floor (default 0.05 since 2026-11-16, Dan's directive: a pick must clear +5%%; the +1.5%% floor set 2026-11-06 admitted tail picks as low as +2.8%% (AJG, 2026-11-16) while stronger names sat in honorable mentions; slots stay empty rather than hold a sub-bar name; the iu/dep eligibility gate still does the protective work)")
    ap.add_argument("--min-est-etf", type=float, default=0.0,
                    help="ETF expected-value floor in no-momentum EV units (default 0.0 since 2026-11-06; the ETF eligibility gate does the protective work)")
    ap.add_argument("--us-only", dest="us_only", action="store_true", default=True,
                    help="US-domiciled stocks and US-focused ETFs only (default on)")
    ap.add_argument("--no-us-only", dest="us_only", action="store_false",
                    help="disable the US-only filter")
    ap.add_argument("--n-etf-research", type=int, default=100,
                    help="top ETF quant candidates entering research (default 100)")
    ap.add_argument("--n-stock-research", type=int, default=100,
                    help="top stock quant candidates entering research (default 100)")
    ap.add_argument("--news-invalidate-threshold", type=float, default=0.65,
                    help="news score (bad or good) at/above which a carried assessment "
                         "is invalidated, forcing fresh research (default 0.65)")
    ap.add_argument("--n-surge", type=int, default=10,
                    help="max fast-movers (10d return >= 10%%) outside the research pool "
                         "pulled in for fresh assessment (default 10)")
    ap.add_argument("--surge-min-10d", type=float, default=0.10,
                    help="min 10-day return for a surge candidate (default 0.10)")
    ap.add_argument("--max-etf-overlap", type=float, default=0.30,
                    help="max pairwise top-10 holdings overlap between picked ETFs (default 0.30; lower-EV member of over-threshold pairs is excluded)")
    ap.add_argument("--max-per-etf-category", type=int, default=2,
                    help="max final ETFs per fund category (default 4)")
    ap.add_argument("--no-cache", action="store_true",
                    help="ignore the on-disk cache; make all calls fresh")
    ap.add_argument("--cache-dir", default="cache",
                    help="cache directory (default: cache/)")
    args = ap.parse_args()

    global _EV_MODE, _RUN_TRIGGER
    _EV_MODE = getattr(args, "ev_mode", "legacy") or "legacy"
    _RUN_TRIGGER = getattr(args, "run_trigger", "unspecified") \
        or "unspecified"

    # Shared cache, constructed once: every branch (Phase A, Phase B,
    # watchlist) uses this. Previously Phase B referenced `cache` before it
    # was bound, raising UnboundLocalError (swallowed) and silently skipping
    # ledger recording.
    from cache import StepCache
    cache = StepCache(args.cache_dir, enabled=not args.no_cache, log=log,
                      date_str=pipeline_today())

    # ---- Phase B: apply already-done LLM research, no re-fetching ----
    if args.watchlist:
        run_watchlist(args, args.watchlist.split(","))
        return

    if args.watchlist_apply:
        run_watchlist_apply(args)
        return

    if args.rerender:
        run_rerender(args.rerender)
        return

    if args.watchlist_rerender:
        run_watchlist_rerender(args.watchlist_rerender)
        return

    if args.llm_apply:
        import json as _json
        from llm_research import apply_llm_outputs
        bundle = load_json_arg(args.llm_apply[0], "research bundle")
        phase_a_log = (bundle.get("meta") or {}).get("phase_a_log")
        if phase_a_log and os.path.exists(phase_a_log):
            continue_logging(phase_a_log)
            log("=== PHASE B: applying LLM research (same log as Phase A) ===")
        else:
            setup_logging()
            log("Phase B: applying LLM research (no Phase A log found; new file)")
        outputs = validate_outputs(
            _adapt_research_store_outputs(
                load_json_arg(args.llm_apply[1], "research outputs"),
                "research outputs",
                flow="mint-chip-daily"))
        df = pd.DataFrame(bundle["candidates"])
        log(f"Loaded {len(df)} candidates from bundle")
        kinds = df["kind"].value_counts().to_dict() if "kind" in df.columns else {}
        log(f"candidate kinds: {kinds}")
        ranked = apply_llm_outputs(df, outputs,
                                   w_down=args.w_down, w_up=args.w_up,
                                   w_outlier=args.w_outlier)
        log_world_layer(outputs)
        log_research_assessments(ranked)
        # auditability (2026-10-30): keep the pre-gate frame so the
        # frame snapshot can cover every evaluated candidate, including
        # pre-selection-gate drops (reference only — gates return a copy)
        pre_gate_ranked = ranked
        # absolute risk gates also apply on the Phase-B path
        ranked, gate_report = apply_risk_gates(ranked, max_vol=args.max_vol,
                                               min_dd=args.min_dd)
        # Oct 30, 2026 inputs: typical earnings-day moves (earnings-gap
        # EV downside floor) + pre-selection implied upside (risk gate)
        ranked = attach_earnings_gap_inputs(ranked, cache)
        ranked = attach_implied_upside(ranked, cache)
        hygiene_preflight()
        final_stocks, final_etfs = pick_final(ranked, args, llm_path=True)
        final = pd.concat([final_stocks, final_etfs], ignore_index=True)
        _print_llm_final(final_stocks, final_etfs, args)
        out = (f"screener_results_{datetime.now().strftime('%Y%m%d')}_"
               f"{args.benchmark}_llm.csv")
        final.to_csv(out, index=False)
        print(f"Saved: {out}")
        # AUDITABILITY (2026-10-30, instrumentation only): honorable
        # mentions are computed here instead of after the ledger write
        # (pure computation on the same inputs — the chart below reuses
        # this same list) so the frame snapshot can carry the exact HM
        # reasons; frame + manifest are written BEFORE the self-check,
        # whose frame_manifest_written assert verifies them. Neither
        # step feeds selection.
        hm = honorable_mentions(ranked, final, args)
        try:
            write_frame_snapshot_daily(ranked, pre_gate_ranked, final, hm,
                                       args.llm_apply[0], args, gate_report)
        except Exception as e:
            log(f"frame snapshot: FAILED ({e}) — the self-check's "
                f"frame_manifest_written assert will fail this run")
            _mark_frame_failed(len(pre_gate_ranked))
        # Self-check gates the run: a failure aborts BEFORE ledger appends
        # and chart write, so a broken run never records picks or produces
        # a publishable page.
        checks, fails = run_self_check(final, args, out)
        _patch_manifest_self_check(
            f"{len(checks) - len(fails)}/{len(checks)}")
        if fails:
            print("\n!!! SELF-CHECK FAILURES:")
            for c in fails:
                print(f"    FAIL: {c['name']} {c['detail']}")
            log_error(f"SELF-CHECK failed: {[c['name'] for c in fails]} — "
                      f"aborting before ledger/chart")
            sys.exit(1)
        # thesis ledger: record picks + rejected control group (audit trail)
        try:
            record_picks_ledger(final, ranked, args, cache)
        except Exception as e:
            log(f"ledger: record_picks_ledger failed ({e})")
        chart_path = (f"chart_{datetime.now().strftime('%Y%m%d_%H%M%S')}_"
                      f"{args.benchmark}_llm.html")
        # hm computed earlier (auditability frame snapshot) — reused here
        # market chat (researcher-written, plain language) + business
        # summaries for tomorrow's market chat — both optional files
        mc = None
        try:
            import json as _json
            with open("market_chat.json") as _f:
                mc = _json.load(_f)
            if not isinstance(mc, dict):
                log(f"WARNING: market_chat.json is {type(mc).__name__}, "
                    f"not an object — market chat skipped")
                mc = None
        except Exception:
            mc = None
        try:
            _picks = list(final["ticker"]) if len(final) else []
            _hm_t = [h.get("ticker") for h in (hm or []) if h.get("ticker")]
            _all = list(dict.fromkeys(list(_picks) + _hm_t))
            if _all:
                fetch_pick_summaries(_all)
        except Exception as e:
            log(f"pick summaries: skipped ({e})")
        # Same-day Fuse (Dan, 2026-12-25): final Phase B records
        # today's Fuse picks before rendering, so the published
        # Mint page carries them. Provisional pre-run Phase B sets
        # MINT_NO_LEDGER=1 and must not create the record early.
        if os.environ.get("MINT_NO_LEDGER") != "1":
            ensure_fuse_record_today()
        make_chart_html(final_stocks, final_etfs, chart_path,
                        {"benchmark": args.benchmark,
                         "etf_benchmark": etf_benchmark(args),
                         "asof": run_stamp()},
                        honorable=hm, market_chat=mc)
        print(f"Chart: {chart_path}")
        # (self-check already gated above, before ledger/chart)
        write_run_summary(
            f"run_summary_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{args.benchmark}_llm.json",
            {"timestamp": datetime.now().isoformat(),
             "args": {k: v for k, v in vars(args).items()},
             "log_file": LOG_FILE, "phase": "B",
             "stages": {"candidates": len(df), "gated": gate_report.get("gated_total"),
                        "final_stocks": len(final_stocks),
                        "final_etfs": len(final_etfs)},
             "gate_report": gate_report,
             "self_check": checks,
             "data_completeness": _LAST_DATA_COMPLETENESS or {},
             "final_picks": [
                 {"ticker": r["ticker"], "kind": r.get("kind"),
                  "sector": r["sector"],
                  "ret_1y": round(float(r["ret_1y"]), 4),
                  "vol60": round(float(r["vol60"]), 4),
                  "maxdd": round(float(r["maxdd"]), 4),
                  "base_score": round(float(r["base_score"]), 3),
                  "final_score": round(float(r["final_score"]), 3),
                  "est_next_1y": round(float(r["est_next_1y"]), 4),
                  "confidence": _safe(r.get("llm_confidence")),
                  "stability": r.get("stability"),
                  "pick_pass": int(r.get("pick_pass", 1)),
                  "event_dependence": _safe(r.get("llm_event_dependence")),
                  "continuation": _safe(r.get("llm_continuation"))}
                 for _, r in final.iterrows()],
             "chart": chart_path})
        return

    log_path = setup_logging()
    log(f"Logging to {log_path}" if log_path else "File logging unavailable")
    log_levers(args)

    # cache was constructed once at the top of main() so Phase B can use it;
    # just report it here.
    if args.no_cache:
        log("cache disabled (--no-cache): all calls fresh")
    else:
        log(f"cache dir: {cache.report()['dir']} (date-partitioned; --no-cache for fresh)")

    print("=" * 70)
    print("STOCK SCREENER — beat the benchmark, minimize post-buy drawdown")
    print("Free APIs only. Not financial advice.")
    print("=" * 70)

    # 1) Benchmark 1y return
    bench_tickers = BENCHMARK_CHOICES if args.compare_benchmarks else [args.benchmark]
    _eb = etf_benchmark(args)
    if _eb not in bench_tickers:
        bench_tickers = bench_tickers + [_eb]
    bench_closes = cache.get("bench_" + "_".join(bench_tickers))
    if bench_closes is None:
        bench_closes = download_prices(bench_tickers, period="1y")
        cache.put("bench_" + "_".join(bench_tickers), bench_closes)
    # PRICE STORE BENCH INGEST (2026-12-02): the StepCache above serves
    # the benchmark series on most runs, so benchmarks never flow
    # through price_store.get_closes and never persist in the price
    # store (VOO was missing from it entirely). Ingest the series this
    # run actually used, hit or miss, so the store always carries the
    # benchmarks with fresh tails for any later reader.
    try:
        import price_store as _price_store
        for _bt, _bs in (bench_closes or {}).items():
            _price_store.ingest_series(_bt, _bs, log=log)
    except Exception as _ing_e:
        log(f"  price_store benchmark ingest failed ({_ing_e})")
    bench_rets = {t: calc_return(s) for t, s in bench_closes.items()}
    for t, r in bench_rets.items():
        print(f"Benchmark {t}: 1y return = {r:+.1%}" if not pd.isna(r) else f"Benchmark {t}: n/a")
    if not args.compare_benchmarks:
        bench_ret = bench_rets.get(args.benchmark, np.nan)
        if pd.isna(bench_ret):
            print(f"Could not get benchmark {args.benchmark} return. Exiting.")
            sys.exit(1)
        etf_bench_ret = bench_rets.get(_eb, np.nan)
        if pd.isna(etf_bench_ret):
            print(f"Could not get ETF benchmark {_eb} return. Exiting.")
            sys.exit(1)
    else:
        # if comparing, use the best benchmark as the hurdle? No — use the user's chosen default SPMO
        bench_ret = bench_rets.get("SPMO", np.nan)
        etf_bench_ret = bench_rets.get(_eb, bench_ret)

    # 2) Universe: FULL yfinance screener pull (paged), then outperformers only.
    # No top-N cap: every stock beating the benchmark goes through fundamentals.
    universe = cache.get("universe_v3")
    if universe is None:
        universe = get_all_screener_stocks(min_mcap=args.min_mcap, min_price=args.min_price)
        if universe:
            cache.put("universe_v3", universe)
        # Never cache an empty universe: a 429/outage would otherwise poison
        # every same-day retry (COMPLETE-only caching, same as ledger prices).
    if not universe:
        print("Could not fetch screener universe. Try again later.")
        sys.exit(1)

    # 3) The stock screen. FUNNEL REDESIGN (2026-11-12): with
    # _S3_FUNNEL on, _s3_screen_universe computes the S3 blend
    # over the full universe BEFORE any return-based filtering
    # and its admitted set IS the screen; the incumbent block
    # below (vendor pre-filter, 800 cap, precise 1y test) runs
    # only as the fail-safe — when the S3 pass returns None (it
    # never screens on a partial population) or the switch is
    # off. The incumbent block is verbatim, reindented only.
    _s3_done = False
    if _S3_FUNNEL:
        _s3_res = _s3_screen_universe(cache, universe, bench_closes,
                                      args.benchmark)
        if _s3_res is not None:
            outperformers, closes = _s3_res
            _s3_done = True
    if not _s3_done:
        # 3) Beat-the-benchmark filter (your rule: else just buy the benchmark).
        # Pre-filter on the screener's 52w % with a little slack (methodology differs
        # slightly from our adjusted-close calc), then verify precisely from prices.
        bench_pct = bench_ret * 100
        cands = [u for u in universe if u["pct_52w"] > bench_pct - 5]
        cands.sort(key=lambda d: d["pct_52w"], reverse=True)
        if args.test:
            cands = cands[:60]
        elif len(cands) > args.max_outperformers:
            log(f"Capping outperformers at {args.max_outperformers} (safety cap)")
            cands = cands[:args.max_outperformers]
        print(f"\n{len(cands)} candidate outperformers from {len(universe)}-stock universe "
              f"(screener 52w% > {bench_pct - 5:.0f}%)")
        log(f"universe: {len(universe)} stocks pulled from yfinance screener "
            f"(mcap>=${args.min_mcap:.0f}B, price>=${args.min_price:.0f})")
        log(f"benchmark {args.benchmark}: 1y={bench_ret:+.1%} -> 52w% cutoff "
            f">{bench_pct - 5:.0f}% (5pp slack for methodology drift)")
        log(f"candidate outperformers: {len(cands)} (sorted by screener 52w%)")
        log("raw input top 20 by screener 52w%: " +
            ", ".join(f"{c['ticker']}({c['pct_52w']:.0f}%)" for c in cands[:20]))
        log(f"all candidates by screener 52w% ({len(cands)}): " +
            ", ".join(f"{c['ticker']}({c['pct_52w']:.0f}%)" for c in cands))

        cand_tickers = [c["ticker"] for c in cands if c["ticker"] not in BENCHMARK_CHOICES]
        prices_key = "prices_" + StepCache.tickers_key(cand_tickers)
        closes = cache.get(prices_key)
        if closes is None:
            closes = download_prices(cand_tickers, period="1y")
            cache.put(prices_key, closes)
            _cache_put_px(cache, closes)

        # Precise 1y return check vs benchmark, same methodology
        outperformers = []
        n_priced = 0
        for c in cands:
            t = c["ticker"]
            s = closes.get(t)
            r = calc_return(s) if s is not None else np.nan
            if not pd.isna(r):
                n_priced += 1
            if not pd.isna(r) and r > bench_ret:
                c["ret_1y"] = r
                outperformers.append(c)
        # Outage gate: a 429 storm that yields few closes must not degrade into a
        # false methodological conclusion ("just buy the benchmark"). If we
        # couldn't price most candidates, the data is broken, not the market.
        if cands:
            price_cov = n_priced / len(cands)
            log(f"price coverage: {price_cov:.0%} ({n_priced}/{len(cands)} candidates priced)")
            if price_cov < 0.5:
                print(f"ABORT: only {price_cov:.0%} of candidates priced — likely "
                      f"a Yahoo outage. Not publishing a false 'buy the benchmark' run.")
                sys.exit(2)
        outperformers.sort(key=lambda d: d["ret_1y"], reverse=True)
        # UNIVERSE SNAPSHOT (2026-11-14): the incumbent funnel prices
        # only its candidate subset, so the fallback snapshot covers
        # the priced candidates with the one relative window this
        # path computes (1y vs the benchmark); the S3 window/z/blend
        # fields stay null. Recording only — the writer never
        # raises, and the per-name returns are recomputed from the
        # closes already in hand so this block touches no selection
        # state.
        _fb_admitted = {c["ticker"] for c in outperformers}
        _fb_rows = []
        for c in cands:
            t = c["ticker"]
            s = closes.get(t)
            r = calc_return(s) if s is not None else np.nan
            if pd.isna(r):
                continue
            _fb_rows.append({
                "ticker": str(t),
                "ret_1y": _safe(r),
                "ret_6m_skip1m": None,
                "ret_3m": None,
                "rel_1y": _safe(r - bench_ret),
                "rel_6m_skip1m": None,
                "rel_3m": None,
                "z_1y": None,
                "z_6m_skip1m": None,
                "z_3m": None,
                "s3_blend": None,
                "admitted": t in _fb_admitted})
        _write_universe_snapshot(_fb_rows, args.benchmark,
                                 len(universe), len(_fb_rows),
                                 len(outperformers), "fallback")
        print(f"{len(outperformers)} confirmed outperformers beat {args.benchmark} ({bench_ret:+.1%} 1y)")
        log(f"confirmed outperformers (precise 1y from prices) beat {args.benchmark} "
            f"({bench_ret:+.1%} 1y): {len(outperformers)}")
        log("confirmed outperformer tickers: " +
            ", ".join(f"{c['ticker']}({c['ret_1y']:+.0%})" for c in outperformers))
        if not outperformers:
            print(f"No stocks beat the benchmark. Per your rule: just buy {args.benchmark}.")
            sys.exit(0)
        print("Top 5 outperformers:")
        for c in outperformers[:5]:
            print(f"  {c['ticker']:8s} {c['ret_1y']:+.0%}  {c['name'][:45]}")
        log("confirmed top 10 by precise 1y return: " +
            ", ".join(f"{c['ticker']}({c['ret_1y']:+.0%})" for c in outperformers[:10]))

    # 4) Fundamentals for ALL outperformers (this is where trash gets identified)
    out_tickers = [c["ticker"] for c in outperformers]
    fund_key = "fundamentals_" + StepCache.tickers_key(out_tickers)
    infos = cache.get(fund_key) or {}
    missing = [t for t in out_tickers if t not in infos]
    if missing:
        log(f"fundamentals: {len(infos)} cached, fetching {len(missing)} missing")
        fresh = get_fundamentals(missing, cache_root=cache.root)
        infos.update(fresh)
        cache.put(fund_key, infos)
    else:
        log(f"fundamentals: all {len(infos)} from cache")
    infos = {t: i for t, i in infos.items() if t in closes}

    # Outage gate: if Yahoo's .info endpoint is down, every candidate looks
    # like it has $0 volume and gets trash-filtered as "illiquid" — a total
    # outage masquerading as a clean "no picks" day. Fail loud instead.
    if out_tickers:
        cov = len([t for t in out_tickers if infos.get(t)]) / len(out_tickers)
        log(f"fundamentals coverage: {cov:.0%} ({len([t for t in out_tickers if infos.get(t)])}/{len(out_tickers)})")
        if cov < 0.5:
            print(f"ABORT: fundamentals coverage only {cov:.0%} — likely a "
                  f"Yahoo outage, not an empty market. Not publishing a "
                  f"false 'no picks' run.")
            sys.exit(2)

    # 5) Hard trash filters (transparent rules, reported below)
    kept, trash_report = apply_trash_filters(outperformers, closes, infos,
                                               us_only=args.us_only)
    log(f"Trash filter: {trash_report['dropped_total']} dropped, {trash_report['kept']} kept")
    for k, v in trash_report.items():
        if k not in ("kept", "dropped_total", "dropped_names") and v:
            log(f"  trash reason - {k}: {v}")
    for k, names in trash_report.get("dropped_names", {}).items():
        # full name lists for the interesting (small) reasons; foreign_domicile
        # is large and uninteresting, so cap it
        shown = names if k != "foreign_domicile" else names[:20]
        suffix = f" (+{len(names) - 20} more)" if k == "foreign_domicile" and len(names) > 20 else ""
        log(f"  trash dropped[{k}]: {shown}{suffix}")
    print(f"\nTrash filter: {trash_report['dropped_total']} dropped, {trash_report['kept']} kept")
    for k, v in trash_report.items():
        if k not in ("kept", "dropped_total", "dropped_names") and v:
            print(f"  - {k}: {v}")
    if not kept:
        print("Everything was filtered as trash. Loosen filters and retry.")
        sys.exit(0)

    # 6) Score all survivors for your goal: continuation + minimum post-buy drawdown risk
    keep_tickers = [c["ticker"] for c in kept]
    infos = {t: i for t, i in infos.items() if t in keep_tickers}
    df = build_scores(closes, infos)
    if df.empty:
        print("Scoring produced no results (data issues). Try again later.")
        sys.exit(1)
    print(f"Scored {len(df)} stocks. Top 5 pre-news:")
    for _, r in df.head(5).iterrows():
        print(f"  {r['ticker']:8s} {r['sector'][:22]:22s} base={r['base_score']:+.2f} 1y={r['ret_1y']:+.0%}")
    log(f"base_score stats: {df['base_score'].describe().to_dict()}")
    log_score_breakdown(df.head(args.n_stock_research), f"stocks (research pool: top {args.n_stock_research})",
                        _STOCK_SCORE_GROUPS)
    log_character_breakdown(df.head(args.n_stock_research), f"stocks (research pool: top {args.n_stock_research})",
                            _CHAR_PARTS_STOCK)

    # 6b) Enrich top 100 with insider + earnings signals, adjust scores
    enrich_n = min(100, len(df))
    enr_tickers = df.head(enrich_n)["ticker"].tolist()
    enr_key = "enrich_" + StepCache.tickers_key(enr_tickers)
    enr = cache.get(enr_key) or {}
    enr_missing = [t for t in enr_tickers if t not in enr]
    if enr_missing:
        log(f"enrichment: {len(enr)} cached, fetching {len(enr_missing)} missing")
        enr.update(enrich_candidates(enr_missing, cache=cache))
        cache.put(enr_key, enr)
    else:
        log(f"enrichment: all {len(enr)} from cache")
    df["insider_ratio"] = df["ticker"].map(lambda t: enr.get(t, {}).get("insider_ratio"))
    df["earnings_in_days"] = df["ticker"].map(lambda t: enr.get(t, {}).get("earnings_in_days"))
    mask = df["ticker"].isin(enr.keys())
    df.loc[mask, "z_insider"] = zscore(
        -pd.to_numeric(df.loc[mask, "insider_ratio"], errors="coerce").fillna(0)).values
    df["z_insider"] = df["z_insider"].fillna(0)
    df["earn_soon"] = df["earnings_in_days"].apply(
        lambda d: 1.0 if d is not None and 0 <= d <= 14 else 0.0)
    n_earn_soon = int(df["earn_soon"].sum())
    log(f"earnings within 14d: {n_earn_soon} of top {enrich_n} "
        f"({df[df['earn_soon'] == 1.0]['ticker'].tolist()[:10]})")
    df["base_score"] = df["base_score"] + 0.06 * df["z_insider"]
    # earn_soon dock REMOVED 2026-10-18 (Dan's call — fix 1): the -0.25 dock
    # acted as a veto across half the pool's score range and fired before the
    # researcher could judge. Earnings risk is now the researcher's job via
    # event_dependence (EARNINGS-RISK RULE in the daily cron); earn_soon and
    # days-to-earnings still flow into the research bundle as flags.
    df = df.sort_values("base_score", ascending=False)
    log("base_score adjusted for insider; re-sorted (earn_soon dock removed 2026-10-18)")

    # 6c) Absolute risk gates before research/final selection
    df, gate_report = apply_risk_gates(df, max_vol=args.max_vol, min_dd=args.min_dd)
    df, stock_cap = winsorize_base(df)
    df["kind"] = "stock"
    df["base_cap"] = stock_cap
    log(f"stocks winsorize cap={stock_cap:+.2f}")
    # dedupe share classes: keep the best-scoring listing per company
    # (e.g. GOOG vs GOOGL) so the final chart never holds the same firm twice
    _n0 = len(df)
    df["_ckey"] = df["name"].str.lower().str.replace(
        r"\b(class [a-c]|inc\.?|corp\.?|corporation|company|co\.?|ltd\.?|plc|holdings?|group)\b",
        "", regex=True).str.replace(r"[^a-z0-9]", "", regex=True)
    df = df.sort_values("base_score", ascending=False).drop_duplicates("_ckey")
    df = df.drop(columns=["_ckey"])
    if len(df) < _n0:
        log(f"share-class dedupe: {_n0 - len(df)} duplicate listings removed")

    # 6d) ETF leg: separate universe + scorer (different fundamentals)
    edf = run_etf_pipeline(args, cache, etf_bench_ret, _eb)

    # research pool. STOCKS (consolidated design, 2026-11-23, Dan's
    # ship directive): the step-2 fence screen runs over the whole
    # scored funnel first, then admission is funnel score order
    # among screen-passers up to STOCK_RESEARCH_BUDGET — the lane
    # guarantees of the 2026-11-06 pool package are retired as
    # admission devices for stocks. FUNDS keep the lane pool
    # unchanged. The unseated tail is recorded into the bundle meta
    # and onward into the run manifest for the audit.
    _persist = _persistence_tickers()
    _screen_results, df = _fence_screen_stocks(df, cache)
    _pool_stocks, _tail_s = _build_pool_screened(
        df, STOCK_RESEARCH_BUDGET)
    _screen_meta = {
        "design": "consolidated-2026-11-23",
        # the step-2 price stability screen was removed 2026-11-24
        # (Dan's directive); recorded as None so the run record
        # never claims a price screen that no longer exists.
        "price_stability_screen": None,
        "budget": STOCK_RESEARCH_BUDGET,
        "n_screened": len(_screen_results),
        "n_pass": sum(1 for v in _screen_results.values() if v["pass"]),
        "n_admitted": len(_pool_stocks),
    }
    try:
        import json as _sjson
        _snap_path = os.path.join(
            "snapshots",
            f"fence_screen_{run_date()}.json")
        with open(_snap_path, "w") as _sf:
            _sjson.dump({t: {"pass": v["pass"], "fails": v["fails"],
                            "undetermined": v["undetermined"],
                            "strike_count": v["strike_count"]}
                        for t, v in _screen_results.items()},
                       _sf, indent=1)
        log(f"fence screen record: {_snap_path}")
    except Exception as _se:
        log(f"fence screen record: skipped ({_se})")
    if not edf.empty:
        _pool_etfs, _tail_e = _build_pool(edf, args.n_etf_research,
                                          "etf", _persist)
    else:
        _pool_etfs, _tail_e = edf, []
    _pool_tail = _tail_s + _tail_e
    pool = pd.concat([_pool_stocks, _pool_etfs], ignore_index=True)
    _lane_counts = (pool["_pool_lane"].value_counts().to_dict()
                    if "_pool_lane" in pool.columns else {})
    log(f"research pool: {len(_pool_stocks)} stocks + "
        f"{len(_pool_etfs)} ETFs (lanes: {_lane_counts}); "
        f"persistence seats: "
        f"{[t for t in _persist if t in set(pool['ticker'].astype(str))]}; "
        f"tail logged: {len(_pool_tail)} names")

    # Surge candidates: fast movers (10d return >= threshold) outside the
    # quant pool get pulled in for fresh assessment. This is the "good news,
    # buy quickly" path — the surge only buys an EVALUATION. Risk gates
    # already applied above; the dep>=0.7 event veto and EV floor still
    # decide. A meme spike gets researched and vetoed; a genuine repricing
    # gets a fair EV within 24h instead of waiting for its base_score rank
    # to climb.
    if args.n_surge > 0:
        _pool_tickers = set(pool["ticker"])
        _surge_frames = []
        # CONSOLIDATED DESIGN (2026-11-23): surge seats are retired
        # for stocks — a stock enters the pool on score plus screen,
        # nothing else. Funds are unchanged, so the surge still
        # draws from the ETF frame only.
        for _sdf in (edf,):
            if _sdf is not None and not _sdf.empty and "ret_2w" in _sdf.columns:
                _surge_frames.append(_sdf)
        if _surge_frames:
            _sall = pd.concat(_surge_frames, ignore_index=True)
            _surg = _sall[(_sall["ret_2w"].fillna(0) >= args.surge_min_10d) &
                          (~_sall["ticker"].isin(_pool_tickers))] \
                .sort_values("ret_2w", ascending=False).head(args.n_surge)
            if len(_surg):
                for _, _r in _surg.iterrows():
                    log(f"SURGE: {_r['ticker']} (+{_r['ret_2w']:.1%} 10d) — "
                        f"added to research pool for fresh assessment")
                _surg = _surg.copy()
                _surg["_surge"] = True
                pool = pd.concat([pool, _surg], ignore_index=True)
                log(f"research pool after surge: {len(pool)} "
                    f"({len(_surg)} surge added)")

    # 7) News/research layer on top scorers (stocks + ETFs)
    if args.with_llm:
        # ---- LLM research stack (replaces the rules-based news layer) ----
        import json as _json
        from llm_research import build_research_bundle, run_auto_layers, \
            apply_llm_outputs, NoLLMBackend
        top = pool
        log("LLM layer: fetching headlines for research pool...")
        market_headlines = cache.get("market_headlines")
        if market_headlines is None:
            market_headlines = fetch_market_headlines()
            cache.put("market_headlines", market_headlines)
        # risk themes needed for news-triggered invalidation scoring
        risk_themes = discover_risk_themes(cache)
        cands = []
        _hl = fetch_headlines_threaded(
            [(r["ticker"], r["name"]) for _, r in top.iterrows()],
            cache=cache, label="research headlines")
        for _, r in top.iterrows():
            t = r["ticker"]
            headlines = _hl.get(t, [])
            # News-triggered invalidation: if today's headlines carry
            # significant bad news OR significant fundamental good news,
            # any carried assessment is stale — flag it so the researcher
            # does fresh research instead of carrying forward. The 7-day
            # rule assumes "no significant news"; a score spike violates
            # that assumption in either direction.
            _bad = news_risk_penalty(headlines, risk_themes)
            _good = positive_news_score(headlines)
            _trig = None
            if _bad >= args.news_invalidate_threshold:
                _trig = f"bad:{_bad:.2f}"
            elif _good >= args.news_invalidate_threshold:
                _trig = f"good:{_good:.2f}"
            if _trig:
                log(f"NEWS INVALIDATION: {t} ({_trig}) — forcing fresh assessment")
            _sv = r.get("_surge")
            _is_surge = bool(_sv) and not (isinstance(_sv, float) and _sv != _sv)  # not NaN
            cand = {
                "ticker": r["ticker"], "name": r["name"], "sector": r["sector"],
                "kind": r.get("kind", "stock"),
                "ret_1y": float(r["ret_1y"]), "ret_6m": _safe(r.get("ret_6m")),
                "ret_6m_skip1m": _safe(r.get("ret_6m_skip1m")),
                "ret_3m": _safe(r.get("ret_3m")), "ret_2w": _safe(r.get("ret_2w")),
                "vol60": float(r["vol60"]),
                "maxdd": float(r["maxdd"]),
                "dd_freq": _safe(r.get("dd_freq")),
                "character": _safe(r.get("character")),
                "beta": _safe(r.get("beta")), "roe": _safe(r.get("roe")),
                "margin": _safe(r.get("margin")), "fpe": _safe(r.get("fpe")),
                "base_score": float(r["base_score"]),
                "base_w": float(r["base_w"]) if "base_w" in r and pd.notna(r["base_w"]) else float(r["base_score"]),
                "base_cap": _safe(r.get("base_cap")),
                "z": _z_of(r),
                "earnings_in_days": _safe(r.get("earnings_in_days")),
                "earn_soon": bool(r.get("earn_soon", 0.0)),
                "insider_ratio": _safe(r.get("insider_ratio")),
                "headlines": headlines[:12],
                "news_trigger": _trig,
                "surge": _is_surge,
                "pool_lane": (r.get("_pool_lane")
                              if isinstance(r.get("_pool_lane"), str)
                              else ("surge" if _is_surge else "core")),
            }
            if r.get("kind") == "etf":
                cand["expense_ratio"] = _safe(r.get("expense_ratio"))
                cand["aum"] = _safe(r.get("aum"))
                cand["spike"] = _safe(r.get("spike"))
            if r.get("kind") == "stock":
                # CONSOLIDATED DESIGN (2026-11-23): the step-2
                # screen stamps ride the bundle so Phase B's walk
                # reads the pre-research fence values from the row
                # (see _apply_fence_screen) instead of re-checking
                # them. Every admitted stock was screened in
                # Phase A; the flag says so on the record.
                cand["scr_screened"] = bool(r.get("scr_screened"))
                for _ff in _FENCE_SCREEN_VALUE_FIELDS:
                    cand["scr_" + _ff] = _safe(r.get("scr_" + _ff))
                cand["scr_strike_count"] = _safe(
                    r.get("scr_strike_count"))
            cands.append(cand)

        # REGIME STAMP (logging package, 2026-11-13): the benchmark's
        # trailing returns as computed here in Phase A (same window
        # expressions the S3 screen uses), stamped into the bundle
        # meta so Phase B can copy them into the frame's meta regime
        # block. Recording only; None when the series is unusable.
        _regime = None
        try:
            _bpx = (bench_closes or {}).get(args.benchmark)
            if _bpx is not None and len(_bpx.dropna()) >= 2:
                _regime = {
                    "benchmark": args.benchmark,
                    "bench_ret_1y": _safe(calc_return(_bpx)),
                    "bench_ret_6m_skip1m": (
                        _safe(calc_return(_bpx.iloc[:-21], 126))
                        if len(_bpx.dropna()) > 21 else None),
                    "bench_ret_3m": _safe(calc_return(_bpx, 63)),
                }
        except Exception:
            _regime = None

        if args.llm_backend == "agent":
            # Phase A: write bundle, stop. An agent fills llm_outputs.json,
            # then: python3 screener.py --llm-apply <bundle> <outputs>
            bundle = build_research_bundle(
                cands, market_headlines,
                {"benchmark": args.benchmark,
                 "etf_benchmark": _eb,
                 "regime": _regime,
                 "fence_screen": _screen_meta,
                 "pool_tail": _pool_tail,
                 "pool_lane_counts": {str(k): int(v) for k, v in
                                      Counter(c.get("pool_lane")
                                              for c in cands).items()},
                 "phase_a_log": os.path.abspath(LOG_FILE) if LOG_FILE else None,
                 "note": "quant base scores included; LLM decides event_dependence/continuation. "
                         "Stocks were filtered vs the stock benchmark; ETFs vs the ETF benchmark. "
                         "phase_a_log: Phase B must append to this file so one run = one log."},
                fetch_market_internals(cache))
            bp = f"research_bundle_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{args.benchmark}.json"
            with open(bp, "w") as f:
                _json.dump(bundle, f, indent=1, default=str)
            log(f"Phase A complete. Bundle: {bp}")
            print("\n" + "=" * 70)
            print("LLM RESEARCH BUNDLE WRITTEN (agent backend)")
            print("=" * 70)
            print(f"Bundle: {bp}")
            print("Next: have your research agent (e.g. Muse) read the bundle,")
            print("research the web, and write llm_outputs.json per the schema")
            print("inside the bundle. Then run:")
            _eb_flag = f" --etf-benchmark {_eb}" if _eb != args.benchmark else ""
            print(f"  python3 screener.py --llm-apply {bp} llm_outputs.json "
                  f"--benchmark {args.benchmark}{_eb_flag}")
            return

        # auto backend: API failover chain, graceful fallback to rules
        try:
            outputs = run_auto_layers(cands, market_headlines, log=log)
            adj = apply_llm_outputs(top, outputs,
                                    w_down=args.w_down, w_up=args.w_up,
                                    w_outlier=args.w_outlier)
            llm_path = True
        except NoLLMBackend as e:
            log(f"No LLM backend available ({e}) — falling back to rules-based news layer")
            risk_themes = discover_risk_themes(cache)
            adj = apply_news_adjustment(pool, risk_themes, top_k=len(pool),
                                        cache=cache, w_outlier=args.w_outlier)
            adj = adj.rename(columns={"adj_score": "final_score"})
            llm_path = False
    else:
        # ---- default: rules-based dynamic news risk layer ----
        risk_themes = discover_risk_themes(cache)
        adj = apply_news_adjustment(pool, risk_themes, top_k=len(pool),
                                    cache=cache, w_outlier=args.w_outlier)
        adj = adj.rename(columns={"adj_score": "final_score"})
        llm_path = False

    # 7b) Log biggest rank movers (quant base -> news/LLM adjusted)
    if llm_path:
        adj = adj.copy()
        adj["base_rank"] = adj["base_score"].rank(ascending=False, method="min").astype(int)
        adj["final_rank"] = adj["final_score"].rank(ascending=False, method="min").astype(int)
        adj["rank_delta"] = adj["base_rank"] - adj["final_rank"]  # + = moved up
        movers = adj.sort_values("rank_delta")
        log("Biggest DOWN-movers (research downgraded):")
        for _, r in movers.head(5).iterrows():
            log(f"  {r['ticker']:8s} base_rank={r['base_rank']} -> final_rank={r['final_rank']} "
                f"(dep={r.get('llm_event_dependence', '?')}, cont={r.get('llm_continuation', '?')})")
        log("Biggest UP-movers (research upgraded):")
        for _, r in movers.tail(5).iterrows():
            log(f"  {r['ticker']:8s} base_rank={r['base_rank']} -> final_rank={r['final_rank']} "
                f"(dep={r.get('llm_event_dependence', '?')}, cont={r.get('llm_continuation', '?')})")

    # 8) Final picks: most-confident stocks + most-confident ETFs
    adj = attach_earnings_gap_inputs(adj, cache)
    adj = attach_implied_upside(adj, cache)
    final_stocks, final_etfs = pick_final(adj, args, llm_path)
    final = pd.concat([final_stocks, final_etfs], ignore_index=True)

    def _print_group(title, g):
        print(f"\n{title}")
        print("-" * 70)
        lines = []
        for i, (_, r) in enumerate(g.iterrows(), 1):
            try:
                cf = f"{float(r['llm_confidence']):.0%}"
            except Exception:
                cf = "n/a"
            line = (
                f"{i:2d}. {r['ticker']:8s} | {r['sector'][:20]:20s} | "
                f"1y {r['ret_1y']:+.0%} | est next 1y {r['est_next_1y']:+.1%} | "
                f"conf {cf} | vol {r['vol60']:.0%} | dd {r['maxdd']:.0%} | "
                f"stab {r.get('stability', '?')} | score {r['final_score']:+.2f}"
            )
            print(line)
            lines.append(line)
            print(f"    {r['name'][:60]}")
            extra = r.get("llm_rationale") or r.get("news_sample", "")
            if extra:
                print(f"    note: {str(extra)[:140]}")
        return lines

    print("\n" + "=" * 70)
    print(f"TOP PICKS vs {args.benchmark} — {args.n_stocks} stocks + {args.n_etfs} ETFs "
          f"(floor {args.min_score:+.1f})")
    print("=" * 70)
    final_lines = _print_group(f"STOCKS (max {args.max_per_sector} per sector)", final_stocks)
    final_lines += _print_group(f"ETFs (max {args.max_per_etf_category} per theme)", final_etfs)
    log("FINAL PICKS:\n" + "\n".join(final_lines))
    if len(final_stocks) < args.n_stocks or len(final_etfs) < args.n_etfs:
        log("NOTE: some slots intentionally left empty (floor/veto)")
        print("\nNOTE: some slots intentionally left empty (quality floor / veto).")
    print("\nNote: past performance doesn't predict future returns. This is a")
    print("screening tool, not financial advice. Consider position sizing,")
    print("diversification, and your own risk tolerance.")

    # Save CSV (stocks + ETFs, kind column)
    tag = "_llm" if args.with_llm else ""
    out = f"screener_results_{datetime.now().strftime('%Y%m%d')}_{args.benchmark}{tag}.csv"
    final.to_csv(out, index=False)
    print(f"\nSaved: {out}")

    # Chart: 5+5 with 1y bars + estimated next-1y bars
    chart_path = f"chart_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{args.benchmark}{tag}.html"
    make_chart_html(final_stocks, final_etfs, chart_path,
                    {"benchmark": args.benchmark,
                     "etf_benchmark": etf_benchmark(args),
                     "asof": run_stamp()})
    print(f"Chart: {chart_path}")

    # ---- automatic post-run validation (the "analyze" half of self-correction) ----
    checks, fails = run_self_check(final, args, out)
    if fails:
        print("\n!!! SELF-CHECK FAILURES — review the log before trusting results:")
        for c in fails:
            print(f"    FAIL: {c['name']} {c['detail']}")
        log_error(f"SELF-CHECK failed: {[c['name'] for c in fails]}")

    # ---- machine-readable run summary for analysis ----
    summary = {
        "timestamp": datetime.now().isoformat(),
        "args": {k: v for k, v in vars(args).items()},
        "log_file": LOG_FILE,
        "stages": {
            "universe": len(universe),
            "candidates": len(cands),
            "outperformers": len(outperformers),
            "trash_kept": trash_report.get("kept"),
            "trash_dropped": trash_report.get("dropped"),
            "gated": gate_report.get("gated_total"),
            "final_stocks": len(final_stocks),
            "final_etfs": len(final_etfs),
        },
        "trash_breakdown": {k: v for k, v in trash_report.items()
                            if k not in ("kept", "dropped")},
        "gate_report": gate_report,
        "cache": cache.report(),
        "base_score_stats": df["base_score"].describe().to_dict(),
        "self_check": checks,
        "final_picks": [
            {"ticker": r["ticker"], "kind": r.get("kind"), "name": r["name"],
             "sector": r["sector"],
             "ret_1y": round(float(r["ret_1y"]), 4),
             "vol60": round(float(r["vol60"]), 4),
             "maxdd": round(float(r["maxdd"]), 4),
             "base_score": round(float(r["base_score"]), 3),
             "final_score": round(float(r["final_score"]), 3),
             "est_next_1y": round(float(r["est_next_1y"]), 4),
             "confidence": _safe(r.get("llm_confidence")),
             "stability": r.get("stability"),
             "event_dependence": _safe(r.get("llm_event_dependence")),
             "continuation": _safe(r.get("llm_continuation"))}
            for _, r in final.iterrows()
        ],
        "chart": chart_path,
    }
    summary_path = f"run_summary_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{args.benchmark}{tag}.json"
    write_run_summary(summary_path, summary)

    log(f"Run complete. Results: {out} | Log: {LOG_FILE} | Summary: {summary_path}")
    log(f"cache: {cache.report()}")
    log(f"STATS universe={len(universe)} candidates={len(cands)} "
        f"outperformers={len(outperformers)} kept={trash_report['kept']} "
        f"gated={gate_report['gated_total']} final_picks={len(final)}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log_error(f"FATAL unhandled exception: {e}")
        raise
