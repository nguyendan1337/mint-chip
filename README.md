# Mint (Chip)

*Straight from the Mint.*

Finds last year's top performers that beat your benchmark, then picks the
stocks and ETFs most likely to **keep doing well without going negative** —
with downside protection as the first priority. See
[PHILOSOPHY.md](PHILOSOPHY.md) for the investment principles every run serves.

Free data only: yfinance for prices (through a local cache, `price_store.py`),
SEC EDGAR filings for the mechanical fact feeds (insider buying, buyback
execution, earnings yield, fund expenses and assets), and web news search for
the research layer. No API keys, no paid data.

**Live pages:** [Mint (Chip)](https://nguyendan1337.github.io/mint-chip/) ·
[Watchlist](https://nguyendan1337.github.io/mint-chip/watchlist.html)

## Repo layout

```
├── index.html, watchlist.html   # the published pages (GitHub Pages serves from root)
├── README.md, PHILOSOPHY.md
├── watchlist.json               # versioned record of the watchlist's tickers
├── code/                        # the pipeline: screener.py, research_store.py, the SEC feeds, requirements.txt
├── ledgers/                     # thesis_ledger.jsonl, rejected_ledger.jsonl — the permanent outcome record
├── frames/, manifests/          # each run's full evaluated candidate frame + run manifest (the audit's replay dataset)
└── audits/                      # monthly audit reports (audit_report_YYYY-MM.md)
```

## How it runs

A daily job runs the full pipeline after US market close and publishes the
pages. The pipeline has two phases, because the research layer is an agent
(Muse), not an API:

**Phase A — quant screen + research bundle**
```bash
python3 screener.py --benchmark VGT --etf-benchmark VOO --with-llm
```
Pulls the universe (US-listed, ≥$2B market cap, ≥$5 price), keeps names that
beat the benchmark (stocks vs VGT, ETFs vs VOO — the split keeps the ETF leg
from concentrating in tech), applies trash filters (US-only, liquid, no
religious-themed securities), and scores every name. Then the fences run
*before* research (the consolidated design, 2026-11-23): for stocks, the
mechanical fences — analyst implied upside ≥ 0 and the four filing-fact legs
below — screen the whole funnel, and the first 175 screen-passers in
base-score order form the research pool. For funds, the pool is the top 150
by the momentum composite, plus persistence seats for recent picks and a
small overflow lane. Phase A writes a research bundle for the pool.

**Research (agent)** — reads the bundle, researches each candidate against
current news and filings, and writes assessments into the shared research
store (`research_store.json`, via `research_store.py put-assessment`). Per
ticker: `event_dependence` (0–1), `continuation` (0–1), `confidence` (0–1),
risks, rationale — plus, for stocks, a 14-fact checklist coded only from
named evidence (dividend raises, announced buybacks, big acquisitions, beats
and misses, and so on), and for funds, flow facts and event facts (including
closure notices). Mechanical filing feeds stamp the facts headlines can't
carry: Form 4 insider buying, buyback execution, earnings yield, fund
expenses and assets. An evidence ledger and a mechanical pre-fill check the
coding before it lands; a store guard refuses fact flips that contradict
in-window evidence.

**Phase B — apply research, pick, chart**
```bash
python3 screener.py --llm-apply research_bundle_<ts>_VGT.json research_store.json --benchmark VGT --etf-benchmark VOO --ev-mode live
```
Computes each stock's expected return and each fund's ETF Score (next
section), then applies the pick gates: the filing fences, the stability
grade (A/B only — the grade blends dependence, volatility, and drawdown),
the two-strike risk gate, the +5% expected-return floor for stocks and the
50-point score floor for funds, a cap of 2 picks per sector (stocks) or per
theme (funds), and — since 2026-12-04 — a bar on any fund that has announced
it will close. It writes the chart: top 10 stocks by expected return + top
10 funds by ETF Score, plus the top 10 near-misses of each kind as honorable
mentions. Empty slots stay empty — filler never earns a place. A picked fund
also keeps its seat while its score stays within 5 points of the cutoff
(the retention band).

**Watchlist mode** (`--watchlist` / `--watchlist-apply`) runs Dan's own
tickers through the same research with no benchmark, no fences, and no
picking: every name is scored and rated BUY / HOLD / SELL (the rating rules
are summarized at the end of the next section).

## How the figures work

Stocks print an **expected return**; funds print an **ETF Score**. Both are
heuristics, **not predictions**.

**Stocks — expected return** (the fact-based form, live since 2026-11-16):

```
expected return = (0.5 + 0.5 × confidence)
                  × (8.2% base + fact terms) − 2% dependence haircut
fact terms = +4.4% × dividend_up + 4.6% × buyback
             − 7.1% × big_acquisition + 3.5% × insider_buying (Form 4)
             − 5.0% × buyback-executed-but-shares-rose (exec_only)
```

- **The base** (8.2%) is what a screened past winner is assumed to earn
  before name-specific facts; the fact terms are half the measured one-year
  return gaps for each coded event, so a name with no coded facts prints
  near the base, shrunk by confidence.
- **confidence** — the researcher's confidence shrinks the estimate toward
  the base when headlines are thin or contradictory (the 0.5 + 0.5 × conf
  factor runs from 0.5 to 1.0).
- **The dependence haircut** — event dependence used to gate and re-price
  names individually; its name-specific content measured at zero, so since
  2026-12-03 every stock takes the same flat 2-point markdown (dep-blind)
  and coded dependence no longer decides who is barred or discounted. It is
  still assessed and recorded for every name, and still feeds the stability
  grade.
- **character** — a composure grade (quality / entry-timing / structure)
  is still computed and stamped on every row, but it no longer multiplies
  the expected return (removed 2026-12-01: it graded each name against the
  run's own field, so the same name printed different figures on different
  pages).
- A separate **research score** (dividend/buyback/beat-streak/acquisition
  weights) is recorded for the audit and the watchlist ratings; it carries
  no weight in the expected return itself. A name whose coded checklist
  fired nothing is flagged `no_signal` rather than filled with a judgment
  estimate.

**The filing fences** (stocks; barred names keep their expected return and
stay honorable-mention eligible): analyst implied upside below zero; an
earnings yield (operating income / enterprise value, from SEC filings) in
the frozen slightly-negative band; cash at or above ~35% of assets; debt
below ~4% of assets (the wide low-debt construction); and net income /
enterprise value inside its frozen band.

**Funds — ETF Score** (0–100, an absolute grade, not a return): a weighted
blend of three graded legs — **expense ratio (weight 2)**, **blowoff
calm** (weight 1; penalizes vertical spikes), and **trailing realized
volatility** (weight 0.5, graded against the run's own fund field) — with a
completeness correction (F8) so a score can never rise because a leg's data
is missing. Fund size is graded and recorded but no longer enters the
score. Research never adjusts a fund's score; it can only reject (the
strike gate, the closure bar, the big-inflows rating cap). Fund confidence
is pinned at 0.65 and plays no part in the score.

**Watchlist ratings** (BUY / HOLD / SELL, as shipped 2026-12-04). A stock
rates BUY only if it passes the pick test — stability A/B, at most one risk
strike, thesis not on watch, research score not negative, a live signal,
expected return at or above +5% on the current print — and its trailing
P/E is outside the richest fifth of the run's rated set (the valuation
veto). SELL requires a broken thesis, or continuation below 0.30, or
continuation in [0.30, 0.40) together with a verified thesis-breaking event
on the record (a liquidation or bankruptcy filing, a going-concern
disclosure, exposed fraud, a regulator seizure). Dependence and the old
confidence gate no longer decide ratings. A fund that has announced
liquidation is TERMINATING: it cannot rate BUY, rates HOLD while the
payout comes, and rates SELL only when its sponsor is also in trouble.

## The accountability loop

- **Thesis ledger** (`ledgers/thesis_ledger.jsonl`): every pick with its
  price, expected value, dep/cont/conf, character, and rationale.
  Append-only, never rewritten.
- **Rejected ledger** (`ledgers/rejected_ledger.jsonl`): the control group —
  vetoed, excluded, and EV-floor-failed names, so the audit can ask whether
  the nos were right.
- **Daily thesis check**: price-checks every pick from the last 90 days
  (intact / watch at −8% / broken at −15% from pick price); the agent
  re-verifies the news behind watch/broken names.
- **Monthly audit** (`audits/`): measures predictions against realized
  outcomes — calibration, short-horizon downside stats, probability
  calibration, autopsies on broken theses — and *proposes* formula changes
  from the evidence. It proposes; Dan disposes. Weights are never auto-tuned.
  Stock accuracy is always reported three ways (against VOO, against VGT,
  and against each name's own sector benchmark); no single yardstick is
  quoted alone.
- **Portfolio record** (`PORTFOLIO_RECORD.md` in the project repo): a
  pre-registered, portfolio-level track record of the published slates —
  weekly rebalancing, equal weights, trading costs charged — computed on
  demand by `portfolio_record.py` and reported by the monthly audit from
  January 2027. Its rules were frozen on 2026-12-04, before the record's
  inception on 2026-12-07; anything computed over earlier picks is a
  labeled backfill, never the record.

## Storage design

Run logs (~300KB each) are archived as immutable GitHub Release assets (one
per run, tag `run-YYYY-MM-DD-HHMM`) and **never enter git history**. Git
holds only code, the pages, ledgers, audits, and docs — tiny forever.
A monthly janitor enforces this (pack <100MB, no logs in history, release
coverage) and prunes local intermediates older than 120 days.

## Setup notes

```bash
pip3 install --break-system-packages -r requirements.txt
```

The runtime environment is occasionally replaced, which wipes pip packages.
If a run fails with `ModuleNotFoundError`, reinstall from
`requirements.txt` before debugging further.

## Notes

- Not financial advice. Past performance doesn't predict future returns.
- yfinance is free but rate-limited; if you see timeouts, wait and re-run.
