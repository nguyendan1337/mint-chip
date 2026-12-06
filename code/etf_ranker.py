#!/usr/bin/env python3
"""ETF RANKER (shipped 2026-12-06, Dan's word) — Experiment 5 arm C
as the daily run's fund-slate ordering mechanism.

Frozen construction (SPEC.md in the ship folder;
etf_expected_return_program_2026-12-06/exp5_constrained_ranker/
PREDECLARE.md for the tested design this module ports verbatim):

- RETURN MODEL: closed-form ridge on the pool-mean-relative target
  y = fwd252 - (mean fwd252 over the row's own date's pool rows),
  NM features [expense, spike, trail_vol, log1p(aum)], penalty
  grid {0.1, 1, 10, 100, 1000} chosen by 5-fold date-blocked CV.
- BLOWUP MODEL: logistic ridge on 1[fwd252 < -15%], same features
  and discipline, penalty grid {1, 10, 100, 1000} chosen by the
  same blocked CV on log-loss, Newton fit.
- TRAINING: expanding window over the versioned panel
  (etf_ranker_panel_v1.csv.gz in the screener tree); a row trains
  only when its 252-trading-day label matured strictly before the
  decision date; a fit needs >= 5 matured dates and >= 400 rows.
- p_max: pooled realized blowup rate among the panel's recorded
  production picks at the matured training dates.
- ORDER: cap-eligible funds (predicted blowup <= p_max) by
  predicted relative return desc, then the rest by predicted
  blowup probability asc (ticker asc breaks ties throughout).

Outcomes are computed at fit time from closes: the merged
research price panels (the bed's own source) with the production
price cache overlaid strictly after the panels' last date.

FAIL-SAFE CONTRACT: fit_predict never raises. Any failure returns
{"status": "fallback", "reason": ...} and the caller keeps
today's score ordering for the run. append_snapshot never raises
either; panel writes are atomic (temp file + os.replace) and an
append failure never fails a run.
"""
import os

import numpy as np
import pandas as pd

VERSION = "etf-ranker-v1-2026-12-06"
PANEL_FILENAME = "etf_ranker_panel_v1.csv.gz"
FEATURES = ["expense", "spike", "trail_vol", "log_aum"]
MIN_TRAIN_DATES = 5
MIN_TRAIN_ROWS = 400
HORIZON = 252
BLOWUP_LINE = -0.15

_CLOSES_MEMO = {}


# ---------------- ridge machinery (exp5 frozen spec, verbatim) ----------------
ALPHAS = [0.1, 1.0, 10.0, 100.0, 1000.0]


def ridge_fit(X, y, alpha):
    mu = np.nanmedian(X, axis=0)
    mu = np.where(np.isnan(mu), 0.0, mu)
    Xf = np.where(np.isnan(X), mu, X)
    xm = Xf.mean(axis=0)
    xs = Xf.std(axis=0)
    keep = xs > 0
    Xs = (Xf[:, keep] - xm[keep]) / xs[keep]
    ym = y.mean()
    yc = y - ym
    p = Xs.shape[1]
    beta = (np.linalg.solve(Xs.T @ Xs + alpha * np.eye(p), Xs.T @ yc)
            if p else np.zeros(0))
    return {"mu": mu, "xm": xm, "xs": xs, "keep": keep, "ym": ym,
            "beta": beta}


def ridge_pred(model, X):
    mu = model["mu"]
    Xf = np.where(np.isnan(X), mu, X)
    keep = model["keep"]
    if keep.sum() == 0:
        return np.full(len(X), model["ym"])
    Xs = (Xf[:, keep] - model["xm"][keep]) / model["xs"][keep]
    return model["ym"] + Xs @ model["beta"]


def _date_blocks(dates_arr):
    uniq = sorted(set(dates_arr))
    blocks = [list(b) for b in np.array_split(np.array(uniq), 5)
              if len(b)]
    return blocks if len(blocks) == 5 else None


def cv_alpha(dates_arr, X, y):
    blocks = _date_blocks(dates_arr)
    if blocks is None:
        return None
    mses = {a: [] for a in ALPHAS}
    for blk in blocks:
        te = np.isin(dates_arr, blk)
        tr = ~te
        if tr.sum() < 50 or te.sum() == 0:
            continue
        for a in ALPHAS:
            m = ridge_fit(X[tr], y[tr], a)
            mses[a].append(float(np.mean((ridge_pred(m, X[te])
                                          - y[te]) ** 2)))
    if not mses[ALPHAS[0]]:
        return None
    means = {a: float(np.mean(v)) for a, v in mses.items()}
    best = min(means.values())
    cands = [a for a in ALPHAS if means[a] <= best * (1 + 1e-9)]
    return max(cands)


# ---------------- logistic ridge (exp5 frozen spec, verbatim) ----------------
LAMBDAS = [1.0, 10.0, 100.0, 1000.0]


def _sigmoid(z):
    return 0.5 * (1.0 + np.tanh(0.5 * np.clip(z, -500, 500)))


def logit_fit(X, y, lam):
    mu = np.nanmedian(X, axis=0)
    mu = np.where(np.isnan(mu), 0.0, mu)
    Xf = np.where(np.isnan(X), mu, X)
    xm = Xf.mean(axis=0)
    xs = Xf.std(axis=0)
    keep = xs > 0
    Xs = (Xf[:, keep] - xm[keep]) / xs[keep]
    n, p = Xs.shape
    Xd = np.column_stack([np.ones(n), Xs])
    beta = np.zeros(p + 1)
    pen = np.concatenate([[0.0], np.ones(p)])

    def loss_grad_hess(b):
        z = Xd @ b
        pr = _sigmoid(z)
        ll = (np.sum(np.logaddexp(0.0, z) - y * z)
              + lam * np.sum(pen * b * b))
        g = Xd.T @ (pr - y) + 2.0 * lam * pen * b
        w = np.maximum(pr * (1.0 - pr), 1e-10)
        H = ((Xd * w[:, None]).T @ Xd + 2.0 * lam * np.diag(pen)
             + 1e-10 * np.eye(p + 1))
        return ll, g, H

    ll, g, H = loss_grad_hess(beta)
    for _ in range(100):
        try:
            step = np.linalg.solve(H, g)
        except np.linalg.LinAlgError:
            break
        t = 1.0
        improved = False
        for _h in range(30):
            b_new = beta - t * step
            ll_new, g_new, H_new = loss_grad_hess(b_new)
            if ll_new <= ll + 1e-12:
                improved = True
                break
            t *= 0.5
        if not improved:
            break
        delta = abs(ll - ll_new)
        beta, ll, g, H = b_new, ll_new, g_new, H_new
        if delta < 1e-10 * (1.0 + abs(ll)):
            break
    return {"mu": mu, "xm": xm, "xs": xs, "keep": keep, "beta": beta}


def logit_pred(model, X):
    mu = model["mu"]
    Xf = np.where(np.isnan(X), mu, X)
    keep = model["keep"]
    Xs = (Xf[:, keep] - model["xm"][keep]) / model["xs"][keep]
    Xd = np.column_stack([np.ones(len(X)), Xs])
    return _sigmoid(Xd @ model["beta"])


def logit_logloss(model, X, y):
    pr = np.clip(logit_pred(model, X), 1e-12, 1 - 1e-12)
    return float(-np.mean(y * np.log(pr) + (1 - y) * np.log(1 - pr)))


def cv_lambda(dates_arr, X, y):
    blocks = _date_blocks(dates_arr)
    if blocks is None:
        return None
    losses = {l: [] for l in LAMBDAS}
    for blk in blocks:
        te = np.isin(dates_arr, blk)
        tr = ~te
        if tr.sum() < 50 or te.sum() == 0:
            continue
        if y[tr].sum() < 5 or (1 - y[tr]).sum() < 5:
            continue
        for l in LAMBDAS:
            m = logit_fit(X[tr], y[tr], l)
            losses[l].append(logit_logloss(m, X[te], y[te]))
    if not losses[LAMBDAS[0]]:
        return None
    means = {l: float(np.mean(v)) for l, v in losses.items()}
    best = min(means.values())
    cands = [l for l in LAMBDAS
             if means[l] <= best * (1 + 1e-9) + 1e-12]
    return max(cands)


# ---------------- panel ----------------
def panel_path(root):
    return os.path.join(root, PANEL_FILENAME)


def load_panel(root):
    """The training panel DataFrame, or None when unavailable."""
    p = panel_path(root)
    if not os.path.exists(p):
        return None
    try:
        df = pd.read_csv(p)
    except Exception:
        return None
    need = {"date", "ticker", "theme", "category", "expense",
            "spike", "trail_vol", "aum", "is_pick"}
    if not need.issubset(set(df.columns)) or not len(df):
        return None
    return df


def _feature_matrix(df):
    """NM feature matrix [expense, spike, trail_vol, log1p(aum)]."""
    aum = pd.to_numeric(df["aum"], errors="coerce").to_numpy(float)
    log_aum = np.where(np.isfinite(aum) & (aum > 0), np.log1p(
        np.where(np.isfinite(aum) & (aum > 0), aum, 1.0)), np.nan)
    return np.column_stack([
        pd.to_numeric(df["expense"], errors="coerce").to_numpy(float),
        pd.to_numeric(df["spike"], errors="coerce").to_numpy(float),
        pd.to_numeric(df["trail_vol"], errors="coerce"
                      ).to_numpy(float),
        log_aum])


# ---------------- closes (fit-time outcome source) ----------------
def _load_closes(root, tickers):
    """Merged daily closes for the requested tickers.

    Historical backbone: the research price panels, merged exactly
    as Experiment 5 built its calendar frame. Overlay: production
    price_cache closes strictly after the panels' last date.
    Returns (values ndarray [dates x tickers], calendar Index,
    colpos {ticker: col}) or None.
    """
    tickers = sorted({str(t) for t in tickers if t})
    key = (root, tuple(tickers))
    if key in _CLOSES_MEMO:
        return _CLOSES_MEMO[key]
    try:
        pdir = os.path.join(root, "research_data", "prices")
        old = pd.read_pickle(os.path.join(
            pdir, "etf_prices_2015-06_2023-01.pkl"))["close"]
        new = pd.read_pickle(os.path.join(
            pdir, "etf_prices_2020-09_2026-11.pkl"))["close"]
        old.index = pd.to_datetime(old.index)
        new.index = pd.to_datetime(new.index)
        ko = [c for c in tickers if c in old.columns]
        kn = [c for c in tickers if c in new.columns]
        cols = sorted(set(ko) | set(kn))
        if not cols:
            _CLOSES_MEMO[key] = None
            return None
        px = old[ko].reindex(columns=cols).copy()
        later = new[new.index > old.index.max()].reindex(
            columns=cols)
        px = pd.concat([px, later])
        for c in kn:
            if c not in ko:
                s = new[c]
                px.loc[s.index, c] = s.to_numpy()
        px = px.sort_index()
        panel_max = px.index.max()
        # overlay: production price cache, strictly after panel_max
        cache_dir = os.path.join(root, "price_cache")
        extra = {}
        for c in cols:
            cp = os.path.join(cache_dir, f"{c}.pkl")
            if not os.path.exists(cp):
                continue
            try:
                s = pd.read_pickle(cp)
                if not isinstance(s, pd.Series) or not len(s):
                    continue
                s.index = pd.DatetimeIndex(s.index).tz_localize(
                    None).normalize()
                s = s[~s.index.duplicated(keep="last")].sort_index()
                s = s[s.index > panel_max].dropna()
                if len(s):
                    extra[c] = s.astype(float)
            except Exception:
                continue
        if extra:
            ex = pd.DataFrame(extra).reindex(columns=cols)
            px = pd.concat([px, ex]).sort_index()
        out = (px.to_numpy(float), px.index,
               {t: i for i, t in enumerate(px.columns)})
        _CLOSES_MEMO[key] = out
        return out
    except Exception:
        _CLOSES_MEMO[key] = None
        return None


def _outcomes(panel, closes_pack):
    """fwd252 and maturity per panel row (NaN / NaT when the label
    cannot be computed). Mirrors exp5's pos_of / maturity rules."""
    values, calendar, colpos = closes_pack
    cal_pos = {d: i for i, d in enumerate(calendar)}
    n = len(calendar)
    fwd = np.full(len(panel), np.nan)
    mat = np.full(len(panel), np.datetime64("NaT"), dtype="datetime64[ns]")
    tick = panel["ticker"].astype(str).to_numpy()
    dat = panel["date"].astype(str).to_numpy()
    for i in range(len(panel)):
        c = colpos.get(tick[i])
        if c is None:
            continue
        ts = pd.Timestamp(dat[i])
        p = cal_pos.get(ts)
        if p is None:
            p = int(calendar.searchsorted(ts, side="right") - 1)
        if p < 0 or p + HORIZON >= n:
            continue
        mat[i] = calendar[p + HORIZON]
        a, b = values[p, c], values[p + HORIZON, c]
        if np.isfinite(a) and np.isfinite(b) and a > 0:
            fwd[i] = b / a - 1.0
    return fwd, mat


# ---------------- the fit ----------------
def fit_predict(root, panel, decision_date, candidates):
    """Fit both models on the panel's matured rows and predict the
    candidate rows. Never raises.

    candidates: DataFrame with columns ticker, expense, spike,
    trail_vol, aum (raw live stamps; the module derives log_aum).
    Returns a dict: on success {"status": "active", "p_max": ...,
    "alpha": ..., "lambda": ..., "training": {...},
    "predictions": DataFrame[ticker, pred_ret, pred_blow,
    eligible], "order": [tickers in ranker order]}; on any failure
    {"status": "fallback", "reason": ...}.
    """
    try:
        return _fit_predict(root, panel, decision_date, candidates)
    except Exception as e:  # fail-safe contract: never raise
        return {"status": "fallback",
                "reason": f"ranker exception: {type(e).__name__}: {e}"}


def _fit_predict(root, panel, decision_date, candidates):
    if panel is None or not len(panel):
        return {"status": "fallback", "reason": "panel missing/empty"}
    if candidates is None or not len(candidates):
        return {"status": "fallback", "reason": "no candidates"}
    t = pd.Timestamp(decision_date)
    tickers = sorted(set(panel["ticker"].astype(str))
                     | set(candidates["ticker"].astype(str)))
    pack = _load_closes(root, tickers)
    if pack is None:
        return {"status": "fallback",
                "reason": "closes unavailable"}
    pan = panel.copy()
    fwd, mat = _outcomes(pan, pack)
    pan["fwd252"] = fwd
    pan["maturity"] = mat
    tr = pan[(pan["maturity"].notna()) & (pan["maturity"] < t)
             & np.isfinite(pan["fwd252"])].copy()
    n_dates = int(tr["date"].nunique())
    if n_dates < MIN_TRAIN_DATES or len(tr) < MIN_TRAIN_ROWS:
        return {"status": "fallback",
                "reason": (f"training window thin: {n_dates} matured "
                           f"dates, {len(tr)} rows (need "
                           f"{MIN_TRAIN_DATES}/{MIN_TRAIN_ROWS})"),
                "training": {"n_dates": n_dates, "n_rows": int(len(tr))}}
    # pool-mean-relative target, the row's own date's panel rows
    tr["y_ret"] = (tr["fwd252"]
                   - tr.groupby("date")["fwd252"].transform("mean"))
    tr["y_blow"] = (tr["fwd252"] < BLOWUP_LINE).astype(float)
    X = _feature_matrix(tr)
    darr = tr["date"].to_numpy()
    alpha = cv_alpha(darr, X, tr["y_ret"].to_numpy(float))
    if alpha is None:
        return {"status": "fallback",
                "reason": "return-model CV selected no penalty"}
    lam = cv_lambda(darr, X, tr["y_blow"].to_numpy(float))
    if lam is None:
        return {"status": "fallback",
                "reason": "blowup-model CV selected no penalty"}
    picks = tr[tr["is_pick"].astype(float) > 0]
    if not len(picks):
        return {"status": "fallback",
                "reason": "no production picks in training window"}
    p_max = float(picks["y_blow"].mean())
    m_ret = ridge_fit(X, tr["y_ret"].to_numpy(float), alpha)
    m_blow = logit_fit(X, tr["y_blow"].to_numpy(float), lam)
    Xc = _feature_matrix(candidates)
    pred_ret = ridge_pred(m_ret, Xc)
    pred_blow = logit_pred(m_blow, Xc)
    if not (np.all(np.isfinite(pred_ret))
            and np.all(np.isfinite(pred_blow))):
        return {"status": "fallback",
                "reason": "non-finite prediction"}
    out = pd.DataFrame({
        "ticker": candidates["ticker"].astype(str).to_numpy(),
        "pred_ret": pred_ret, "pred_blow": pred_blow})
    out["eligible"] = out["pred_blow"] <= p_max
    tier0 = out[out["eligible"]].sort_values(
        ["pred_ret", "ticker"], ascending=[False, True])
    tier1 = out[~out["eligible"]].sort_values(
        ["pred_blow", "ticker"], ascending=[True, True])
    order = list(tier0["ticker"]) + list(tier1["ticker"])
    latest_mat = str(pd.Timestamp(tr["date"].max()).date())
    return {"status": "active", "p_max": p_max, "alpha": alpha,
            "lambda": lam,
            "training": {"n_dates": n_dates, "n_rows": int(len(tr)),
                         "latest_matured_date": latest_mat},
            "predictions": out, "order": order}


# ---------------- panel append (live snapshots) ----------------
def append_snapshot(root, date_str, rows, picks):
    """Upsert one live date's pool snapshot into the panel.

    rows: list of dicts with ticker, theme, category, expense,
    spike, trail_vol, aum. picks: iterable of picked tickers.
    Replaces any existing live rows for date_str (same-day re-runs
    never duplicate); bed rows are never touched. Atomic write.
    Returns True on success, False on any failure. Never raises.
    """
    try:
        panel = load_panel(root)
        if panel is None:
            return False
        pick_set = {str(t) for t in (picks or [])}
        new = pd.DataFrame([{
            "panel_version": VERSION, "source": "live",
            "date": str(date_str), "ticker": str(r.get("ticker")),
            "theme": r.get("theme"), "category": r.get("category"),
            "expense": r.get("expense"), "spike": r.get("spike"),
            "trail_vol": r.get("trail_vol"), "aum": r.get("aum"),
            "is_pick": 1 if str(r.get("ticker")) in pick_set else 0,
        } for r in rows if r.get("ticker")])
        if not len(new):
            return False
        keep = panel[~((panel["source"] == "live")
                       & (panel["date"].astype(str) == str(date_str)))]
        out = pd.concat([keep, new], ignore_index=True)
        path = panel_path(root)
        tmp = f"{path}.tmp{os.getpid()}"
        out.to_csv(tmp, index=False, compression="gzip")
        os.replace(tmp, path)
        return True
    except Exception:
        return False
