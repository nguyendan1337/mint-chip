"""Persistent per-ticker adjusted-close store for Mint (2026-12-02).

Design (Dan directed 2026-12-02, download_cache_fix Part 1):
- One file per ticker under price_cache/ at project root, holding the
  full adjusted-close history ever fetched (pd.Series, tz-naive
  DatetimeIndex). Files are only extended / overlap-corrected, never
  shrunk to a requested window; windows are sliced at read time.
- Writes are atomic (tmp file + os.replace) under an O_EXCL lock file
  (price_cache/.lock, business_summaries.json.lock pattern; filelock is
  NOT in requirements.txt, so no new dependency).
- get_closes() is the single entry point used by download_prices.
  It fetches only the missing gap: tickers whose cache reaches the
  window start and whose last bar is fresh (see _is_fresh) cost zero
  Yahoo requests. Stale tickers are batched (80) in ONE yf.download
  start/end call per batch spanning the gap plus a 15-trading-day
  overlap; the overlap detects Yahoo retroactive dividend/split
  adjustment revisions (median fresh/cached ratio; if it deviates
  from 1.0 by >1e-4, all older cached bars are rescaled by it).
- Holiday rule: a tail is complete when the ticker's last bar is >=
  the latest last-bar seen across the batch's fetched tickers
  (market consensus), or when it was already fetched today and Yahoo
  gave nothing newer. No bars are ever fabricated.
- Stooq fallback after the batch fetch + one per-ticker retry round:
  https://stooq.com/q/d/l/?s=<ticker>.us&i=d ; Stooq closes are NOT
  dividend-adjusted like Yahoo auto_adjust, so the fallback segment
  is scaled by the median Yahoo/Stooq ratio over up to 5 overlapping
  dates and only dates after the last Yahoo date are appended.
  Every fallback is logged and appended to
  price_cache/fallback_log.jsonl.
- Counters (module level, for verification): get_counters() /
  reset_counters() expose yf_download_calls, yf_tickers_requested,
  per_ticker_retry_calls, stooq_calls.
- Test hooks (env): PRICE_CACHE_DIR overrides the store dir;
  PRICE_STORE_FORCE_STOOQ=1 skips Yahoo (exercises the fallback);
  PRICE_STORE_NO_STOOQ=1 disables the fallback.
"""
import io, json, os, time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pandas as pd

try:
    from dateutil.relativedelta import relativedelta
except Exception:  # pragma: no cover
    relativedelta = None

# --- yfinance period -> start mapping -------------------------------------
# Verified against installed yfinance 1.8.0 source (2026-12-02):
# yfinance/utils.py _interval_to_timedelta() maps a period string via
# dateutil.relativedelta (d->days, wk->weeks, mo->months, y->years);
# yfinance/scrapers/history.py uses it as end_dt - period_td when a
# start must be derived. When only `period` is passed, Yahoo's chart
# API interprets the same range server-side. We replicate the
# relativedelta mapping locally so a cached series sliced at
# (today - relativedelta) is bar-for-bar what a fresh period download
# returns (first bar >= start; Yahoo returns the first trading day
# on/after its server-side start, which our >= slice reproduces).
def _relativedelta_for(period):
    if relativedelta is None:
        raise RuntimeError("dateutil is required (yfinance dependency)")
    p = str(period).lower()
    if p == "ytd":
        return None  # special-cased in period_start
    if p == "max":
        return None
    if p.endswith("mo"):
        return relativedelta(months=int(p[:-2]))
    if p.endswith("wk"):
        return relativedelta(weeks=int(p[:-2]))
    if p.endswith("d"):
        return relativedelta(days=int(p[:-1]))
    if p.endswith("y"):
        return relativedelta(years=int(p[:-1]))
    raise ValueError(f"unsupported period: {period!r}")

def period_start(period, today=None):
    """tz-naive Timestamp of the window start for `period`.

    Calendar periods (1mo+): Yahoo's server computes the range from
    ITS current timestamp (UTC), verified live 2026-12-02: at
    2026-12-03 03:59 UTC every calendar period's first bar was the
    first trading day >= (UTC date - relativedelta) — e.g. 1y ->
    2025-12-03, 3y -> 2023-12-04 (Dec 3 was a Sunday). So the start
    is computed from the UTC date, not the process-local (PT) date.
    Day periods (1d/5d) are NOT calendar windows on Yahoo: 5d
    returned the last 5 TRADING bars (2026-11-25..12-02, spanning
    Thanksgiving), so they are handled by _slice_period as a bar
    count, and period_start returns a far-past sentinel for them.
    """
    p = str(period).lower()
    if p in ("1d", "5d"):
        return pd.Timestamp("1900-01-01")
    utc_today = pd.Timestamp(today or datetime.now(timezone.utc).date()).normalize()
    if p == "max":
        return pd.Timestamp("1900-01-01")
    if p == "ytd":
        return pd.Timestamp(year=utc_today.year, month=1, day=1)
    return (utc_today - _relativedelta_for(p)).normalize()

def _slice_period(series, period):
    """Slice a cached series to exactly what a fresh Yahoo `period`
    download returns: last N bars for 1d/5d, bars >= period_start
    for calendar periods."""
    p = str(period).lower()
    if p in ("1d", "5d"):
        return series.iloc[-int(p[:-1]):].copy()
    start = period_start(period)
    return series[series.index >= start].copy()

PERIODS = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "3y", "5y", "10y", "ytd", "max")

# --- counters ---------------------------------------------------------------
_COUNTERS = {"yf_download_calls": 0, "yf_tickers_requested": 0,
             "per_ticker_retry_calls": 0, "stooq_calls": 0,
             "cache_hits": 0, "cache_misses": 0, "rescales": 0}
def get_counters():
    return dict(_COUNTERS)
def reset_counters():
    for k in _COUNTERS:
        _COUNTERS[k] = 0

# --- paths / lock -------------------------------------------------------------
def _cache_dir():
    d = os.environ.get("PRICE_CACHE_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "price_cache")
    os.makedirs(d, exist_ok=True)
    return d

def _ticker_path(ticker):
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(ticker))
    return os.path.join(_cache_dir(), safe + ".pkl")

def _lock_is_stale(lock_path):
    """(stale, why): a lock whose owner process is dead, or an
    unreadable lock older than an hour, can never be released by its
    owner. Added 2026-12-16 after a run that died on Dec 10 left its
    lock behind and froze the store for four trading days (every run
    timed out, fell back to fresh downloads, and could not save new
    benchmark prices, so the overlay note read Dec 10 data through
    Dec 16). A live owner's lock is never stolen, however old."""
    try:
        st = os.stat(lock_path)
    except OSError:
        return False, ""
    try:
        with open(lock_path) as f:
            pid = int(f.read().strip())
    except Exception:
        pid = None
    if pid is not None and pid != os.getpid():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True, f"owner pid {pid} is dead"
        except PermissionError:
            return False, ""  # alive, owned by someone else
        except OSError:
            return False, ""
        return False, ""  # owner alive
    if pid is None and time.time() - st.st_mtime > 3600:
        return True, "unreadable lock older than 1h"
    return False, ""


@contextmanager
def _lock(timeout=30.0):
    lock_path = os.path.join(_cache_dir(), ".lock")
    fd, waited = None, 0.0
    while fd is None:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
        except FileExistsError:
            stale, why = _lock_is_stale(lock_path)
            if stale:
                # Re-check identity right before unlinking so a lock
                # recreated by a racing stealer is never removed.
                try:
                    before = os.stat(lock_path)
                    stale2, _ = _lock_is_stale(lock_path)
                    after = os.stat(lock_path)
                    if stale2 and (before.st_ino, before.st_mtime) == \
                            (after.st_ino, after.st_mtime):
                        os.unlink(lock_path)
                        continue
                except OSError:
                    continue
            if waited >= timeout:
                raise TimeoutError(f"price_cache lock timeout: {lock_path}")
            time.sleep(0.1); waited += 0.1
    try:
        yield
    finally:
        try: os.close(fd)
        except Exception: pass
        try: os.unlink(lock_path)
        except Exception: pass

# --- persistence --------------------------------------------------------------
def _load(ticker):
    p = _ticker_path(ticker)
    if not os.path.exists(p):
        return None
    try:
        s = pd.read_pickle(p)
        if not isinstance(s, pd.Series) or len(s) == 0:
            return None
        s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
        s = s[~s.index.duplicated(keep="last")].sort_index().dropna()
        return s.astype(float) if len(s) else None
    except Exception:
        return None

def _save(ticker, series):
    p = _ticker_path(ticker)
    tmp = f"{p}.tmp{os.getpid()}"
    series.to_pickle(tmp)
    os.replace(tmp, p)

def cache_metrics(max_mb=500):
    """Report price-cache size against cap; history is evidence and is not
    shrunk automatically. Exceeding cap is an audit flag, not deletion."""
    d=_cache_dir(); total=0; files=0
    for name in os.listdir(d):
        path=os.path.join(d,name)
        if os.path.isfile(path):
            total+=os.path.getsize(path); files+=1
    return {"bytes": total, "files": files, "max_mb": max_mb, "over_cap": total > max_mb*1024*1024}


def _meta_path():
    return os.path.join(_cache_dir(), "_meta.json")
def _load_meta():
    try:
        return json.load(open(_meta_path()))
    except Exception:
        return {}
def _save_meta(meta):
    tmp = _meta_path() + f".tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(meta, f)
    os.replace(tmp, _meta_path())

def _expected_last_trading_day(today=None):
    """Latest weekday <= today (PT-pinned process clock). Holidays are
    handled by the fetched-today / consensus rule, not here."""
    d = pd.Timestamp(today or datetime.now().date()).normalize()
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d

def _is_fresh(ticker, cached, meta, today=None):
    if cached is None or len(cached) == 0:
        return False
    last = cached.index[-1]
    if last >= _expected_last_trading_day(today):
        return True
    # Fetched today and Yahoo gave nothing newer (holiday / halt):
    # the cached tail IS the market consensus for today.
    m = (meta or {}).get(ticker) or {}
    return m.get("last_fetch_on") == str(pd.Timestamp(today or datetime.now().date()).date())

# --- Yahoo extraction (mirrors original download_prices.extract) -------------
def _extract(data, batch):
    out = {}
    if data is None or len(data) == 0:
        return out
    if isinstance(data.columns, pd.MultiIndex):
        for t in batch:
            try:
                s = data[t]["Close"].dropna()
                if len(s):
                    out[t] = s
            except Exception:
                continue
    else:
        try:
            s = data["Close"].dropna()
            if isinstance(s, pd.DataFrame):
                s = s.iloc[:, 0].dropna()
            if len(s):
                out[batch[0]] = s
        except Exception:
            pass
    return out

def _clean(series):
    s = series.copy()
    s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize() \
        if getattr(s.index, "tz", None) is not None else pd.DatetimeIndex(s.index).normalize()
    return s[~s.index.duplicated(keep="last")].sort_index().dropna().astype(float)

def _merge(cached, fresh, log):
    """Overlap-rescale merge; returns (merged_series, rescaled_bool)."""
    fresh = _clean(fresh)
    if cached is None or len(cached) == 0:
        return fresh, False
    overlap = cached.index.intersection(fresh.index)
    rescaled = False
    base = cached
    if len(overlap):
        ratios = (fresh.loc[overlap] / cached.loc[overlap]).replace([float("inf"), float("-inf")], pd.NA).dropna()
        if len(ratios):
            med = float(ratios.median())
            if abs(med - 1.0) > 1e-4:
                older_mask = ~cached.index.isin(fresh.index)
                base = cached.copy()
                base.loc[older_mask] = base.loc[older_mask] * med
                rescaled = True
                _COUNTERS["rescales"] += 1
                if log: log(f"  price_store: overlap rescale x{med:.6f} on {len(overlap)} bars")
    merged = pd.concat([base[~base.index.isin(fresh.index)], fresh]).sort_index()
    merged = merged[~merged.index.duplicated(keep="last")]
    return merged, rescaled

def _yf_download(batch, log, **kw):
    import yfinance as yf
    _COUNTERS["yf_download_calls"] += 1
    _COUNTERS["yf_tickers_requested"] += len(batch)
    return yf.download(batch, auto_adjust=True, progress=False,
                       threads=True, group_by="ticker", **kw)

# --- Stooq --------------------------------------------------------------------
def _stooq_fetch(ticker, log):
    import requests
    sym = str(ticker).lower().replace("-", ".")  # Stooq class-share style; plain tickers unaffected except BRK-B->brk.b
    # NOTE: Yahoo tickers use '-' (BRK-B); Stooq uses '.' (brk.b). Indices (^VIX) are not covered.
    url = f"https://stooq.com/q/d/l/?s={sym}.us&i=d"
    _COUNTERS["stooq_calls"] += 1
    resp = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    if "Date" not in resp.text[:200] or "<html" in resp.text[:200].lower():
        # Stooq served its JavaScript proof-of-work bot challenge
        # (observed live 2026-12-02 from this host: HTTP 200 HTML,
        # /__verify POST unreachable through the proxy). Treat as a
        # failed fetch — the caller keeps the Yahoo fail-safe.
        raise ValueError("stooq returned a bot-challenge page, not CSV")
    df = pd.read_csv(io.StringIO(resp.text))
    if "Close" not in df.columns or "Date" not in df.columns or len(df) == 0:
        return None
    s = pd.Series(df["Close"].values, index=pd.DatetimeIndex(pd.to_datetime(df["Date"])).normalize(), name="Close")
    return s.dropna().astype(float)

def _stooq_splice(ticker, cached, window_start, log):
    """Scale Stooq segment by median Yahoo/Stooq ratio on <=5 overlap
    dates; append only dates after the last Yahoo date. Returns merged
    series or None. Logs + appends fallback_log.jsonl on any use."""
    if str(ticker).startswith("^"):
        return None
    try:
        stooq = _stooq_fetch(ticker, log)
    except Exception as e:
        if log: log(f"  price_store: stooq failed for {ticker} ({e})")
        return None
    if stooq is None or len(stooq) == 0:
        return None
    ratio = 1.0
    if cached is not None and len(cached):
        overlap = cached.index.intersection(stooq.index)[-5:]
        if len(overlap):
            r = (cached.loc[overlap] / stooq.loc[overlap]).dropna()
            if len(r):
                ratio = float(r.median())
        new = stooq[stooq.index > cached.index[-1]] * ratio
        merged = pd.concat([cached, new]).sort_index() if len(new) else cached
        first_new = str(new.index[0].date()) if len(new) else None
        last_new = str(new.index[-1].date()) if len(new) else None
    else:
        # No Yahoo anchor at all: ratio is undefined (1.0); the whole
        # Stooq series is the fallback segment. Recorded as such.
        merged = stooq[stooq.index >= window_start]
        first_new = str(merged.index[0].date()) if len(merged) else None
        last_new = str(merged.index[-1].date()) if len(merged) else None
    rec = {"ticker": ticker, "source": "stooq", "ratio": ratio,
           "appended_from": first_new, "appended_to": last_new,
           "ts": datetime.now().isoformat()}
    if log: log(f"  price_store: STOOQ FALLBACK {ticker} ratio={ratio:.6f} append {first_new}..{last_new}")
    try:
        with open(os.path.join(_cache_dir(), "fallback_log.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass
    return merged if merged is not None and len(merged) else None

# --- main API -------------------------------------------------------------------
def get_closes(tickers, period="1y", min_rows=50, log=None, batch_size=80):
    """Return {ticker: adjusted-close Series sliced to `period`}.

    Sliced series shorter than min_rows count as missing, exactly as
    the original download_prices treated a short download.
    """
    log = log or (lambda m: None)
    tickers = list(dict.fromkeys(str(t) for t in tickers if t))
    if not tickers:
        return {}
    start = period_start(period)
    today = pd.Timestamp(datetime.now().date())
    force_stooq = os.environ.get("PRICE_STORE_FORCE_STOOQ") == "1"
    no_stooq = os.environ.get("PRICE_STORE_NO_STOOQ") == "1"

    with _lock():
        meta = _load_meta()
        cached = {}
        need = []
        if len(tickers) > 32:
            # Parallel pickle loads (read-only; the store lock is already
            # held): 2,500 loads take ~8 s serially, ~3 s at 8 threads.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as _ex:
                _loaded = list(_ex.map(_load, tickers))
            cached = dict(zip(tickers, _loaded))
        else:
            for t in tickers:
                cached[t] = _load(t)
        for t in tickers:
            s = cached[t]
            if s is None:
                _COUNTERS["cache_misses"] += 1; need.append(t); continue
            _COUNTERS["cache_hits"] += 1
            m = meta.get(t) or {}
            deepest = pd.Timestamp(m["deepest_start"]) if m.get("deepest_start") else None
            if str(period).lower() in ("1d", "5d"):
                n_bars = int(str(period).lower()[:-1])
                history_short = len(s) < n_bars and m.get("last_fetch_on") != str(today.date())
            else:
                history_short = deepest is None or deepest > start
                # A first-ever bar after the window start (recent IPO) is
                # NOT short once we have fetched that window before.
                if history_short and s.index[0] > start and deepest is not None and deepest <= start:
                    history_short = False
            if history_short or not _is_fresh(t, s, meta, today):
                need.append(t)
        log(f"price_store: {period} {len(tickers)} tickers: {len(tickers)-len(need)} fresh in cache, {len(need)} to fetch")

        fetched_last_dates = []
        if need and not force_stooq:
            for i in range(0, len(need), batch_size):
                batch = need[i:i + batch_size]
                # Cold / short-history tickers in the batch -> fetch the
                # full window with period= (the original call style).
                # Pure tail batches -> ONE start/end call spanning the
                # gap plus the 15-trading-day overlap.
                def _cold(t):
                    s = cached.get(t); m = meta.get(t) or {}
                    d = pd.Timestamp(m["deepest_start"]) if m.get("deepest_start") else None
                    return s is None or d is None or d > start
                if any(_cold(t) for t in batch):
                    try:
                        data = _yf_download(batch, log, period=period)
                        got = _extract(data, batch)
                    except Exception as e:
                        log(f"  price_store: batch fetch failed ({e})")
                        got = {}
                else:
                    starts = []
                    for t in batch:
                        idx = cached[t].index
                        starts.append(idx[max(0, len(idx) - 16)])
                    bstart = min(starts)
                    bend = (pd.Timestamp(datetime.now(timezone.utc).date()) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                    try:
                        data = _yf_download(batch, log, start=bstart.strftime("%Y-%m-%d"), end=bend)
                        got = _extract(data, batch)
                    except Exception as e:
                        log(f"  price_store: batch fetch failed ({e})")
                        got = {}
                for t in batch:
                    if t in got and len(got[t]):
                        fetched_last_dates.append(got[t].index[-1])
                        merged, _ = _merge(cached.get(t), got[t], log)
                        cached[t] = merged
                        _save(t, merged)
                    m = dict(meta.get(t) or {})
                    prev = pd.Timestamp(m["deepest_start"]) if m.get("deepest_start") else None
                    m["deepest_start"] = str((min(prev, start) if prev is not None else start).date())
                    m["last_fetch_on"] = str(today.date())
                    if cached.get(t) is not None and len(cached[t]):
                        m["last_bar"] = str(cached[t].index[-1].date())
                    meta[t] = m
                _save_meta(meta)
                log(f"price_store: fetch round batch {i}-{i+len(batch)} got {len(got)}/{len(batch)} (yf calls={_COUNTERS['yf_download_calls']}, tickers requested={_COUNTERS['yf_tickers_requested']}, stooq={_COUNTERS['stooq_calls']})")
                time.sleep(0.25)

            # ONE per-ticker retry round (the original code's last resort,
            # preserved inside the store flow) for still-missing/short.
            def _short(t):
                s = cached.get(t)
                return s is None or len(_slice_period(s, period)) < min_rows
            retry = [t for t in need if _short(t)]
            if retry:
                time.sleep(2)
                for t in retry:
                    try:
                        _COUNTERS["per_ticker_retry_calls"] += 1
                        data = _yf_download([t], log, period=period, threads=False)
                        got = _extract(data, [t])
                        if t in got and len(got[t]):
                            merged, _ = _merge(cached.get(t), got[t], log)
                            cached[t] = merged; _save(t, merged)
                    except Exception:
                        continue
                    time.sleep(0.3)
                _save_meta(meta)

        # Market-consensus holiday check is informational: _is_fresh's
        # fetched-today rule already prevents refetch loops; here we
        # only note tickers whose tail lags the batch consensus.
        if fetched_last_dates:
            consensus = max(fetched_last_dates)
            lag = [t for t in need if cached.get(t) is not None and len(cached[t]) and cached[t].index[-1] < consensus]
            if lag:
                log(f"  price_store: tail lag vs batch consensus {consensus.date()}: {lag} (kept as-is; no bars fabricated)")

        # Stooq fallback for still missing/short
        if not no_stooq:
            def _short2(t):
                s = cached.get(t)
                return s is None or len(_slice_period(s, period)) < min_rows
            targets = list(tickers) if force_stooq else [t for t in need if _short2(t)]
            # Circuit breaker (2026-12-21 timing fix): Stooq can fail
            # wholesale (proxy/bot challenge); 22 serial 20s timeouts
            # delayed the pre-run past the final stage. After 3 failed
            # splices in one call, skip the rest. A single-ticker
            # forced test still exercises the path (breaker cannot
            # trip on one target).
            stooq_failures = 0
            for i, t in enumerate(targets):
                merged = _stooq_splice(t, cached.get(t), start, log)
                if merged is not None and len(merged):
                    cached[t] = merged; _save(t, merged)
                else:
                    stooq_failures += 1
                    if stooq_failures >= 3 and i + 1 < len(targets):
                        log(f"  price_store: stooq circuit breaker tripped after {stooq_failures} failures; skipping {len(targets) - i - 1} remaining stooq targets")
                        break

        out = {}
        for t in tickers:
            s = cached.get(t)
            if s is None:
                continue
            sliced = _slice_period(s, period)
            if len(sliced) >= min_rows:
                out[t] = sliced
        log(f"price_store: returning {len(out)}/{len(tickers)} for {period} (yf calls={_COUNTERS['yf_download_calls']}, tickers requested={_COUNTERS['yf_tickers_requested']}, stooq={_COUNTERS['stooq_calls']})")
        return out

def ingest_series(ticker, series, log=None):
    """Merge an externally fetched adjusted-close series into the store.

    Exists for the Phase A benchmark series: benchmarks are served by
    the date-partitioned StepCache on most runs, so they never flow
    through get_closes and would never persist here (VOO was absent
    from the store entirely until 2026-12-02 for exactly this reason).
    Phase A ingests the series it actually used, on a cache hit or
    miss alike, so the store always carries the benchmarks. Uses the
    same overlap-rescale merge and meta bookkeeping as get_closes;
    returns the stored series, or None for an empty input.
    """
    log = log or (lambda m: None)
    if series is None or len(series) == 0:
        return None
    fresh = _clean(series)
    if len(fresh) == 0:
        return None
    with _lock():
        merged, _ = _merge(_load(ticker), fresh, log)
        _save(ticker, merged)
        meta = _load_meta()
        m = dict(meta.get(ticker) or {})
        prev = pd.Timestamp(m["deepest_start"]) if m.get("deepest_start") else None
        first = merged.index[0]
        m["deepest_start"] = str((min(prev, first) if prev is not None else first).date())
        m["last_fetch_on"] = str(pd.Timestamp(datetime.now().date()).date())
        m["last_bar"] = str(merged.index[-1].date())
        meta[ticker] = m
        _save_meta(meta)
        log(f"price_store: ingested {ticker}: {len(merged)} bars "
            f"{merged.index[0].date()}..{merged.index[-1].date()}")
        return merged
