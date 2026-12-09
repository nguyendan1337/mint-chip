"""Unified ticker-keyed research store shared by the Mint (Chip) main and
watchlist pipelines.

Problem: the main flow researches into llm_outputs.json and the watchlist
flow into watchlist_outputs.json. The same ticker gets assessed twice, an
hour apart, often with different scores -> divergent EVs/blurbs across the
two pages, and duplicated web-research cost (research is the long pole).

This module is PURE PLUMBING. It stores and serves researcher assessments;
it does not score, rank, gate, or select anything. The EV formula, gates,
floors, weights, benchmarks, compute_rating, and z-score normalization are
untouched — methodology changes remain the monthly audit's job.

Schema v1:
    {"meta": {"version": 1, "updated": "YYYY-MM-DD"},
     "tickers": {TICKER: {
        "assessment": {"event_dependence": 0..1, "continuation": 0..1,
                       "confidence": 0..1, "risks": [...], "rationale": "...",
                       "assessed_date": "YYYY-MM-DD",
                       "assessed_by": "mint-chip-daily" | "mint-chip-watchlist-daily",
                       ...optional "exclude"/"exclude_reason"},
        "blurb": {"what": "...", "why": "...",
                  "written_date": "YYYY-MM-DD",
                  "based_on_assessment": "YYYY-MM-DD"}}},
     "worlds": {FLOW: {"world": {"drivers": [...], "risk_events": [...], ...},
                       "written_date": "YYYY-MM-DD"}}}

FLOW is "mint-chip-daily" or "mint-chip-watchlist-daily". Each flow keeps
its own world/macro layer (the drivers + risk events its researcher wrote);
the adapter serves the calling flow's world so log_world_layer() keeps
working exactly as it did with the legacy files.
"""

import argparse
import contextlib
import json
import os
import sys
import tempfile
from datetime import datetime, date

STORE_VERSION = 1
STORE_FILENAME = "research_store.json"

BY_DAILY = "mint-chip-daily"
BY_WATCHLIST = "mint-chip-watchlist-daily"

# Assessment fields carried over from the legacy files. Unknown extra keys
# are dropped on write so the store keeps a stable, auditable shape.
_ASSESSMENT_FIELDS = ("event_dependence", "continuation", "confidence",
                      "risks", "rationale", "assessed_date",
                      "news_checked_through", "earnings_note",
                      "exclude", "exclude_reason",
                      "facts", "facts_evidence",
                      # LOGGING PACKAGE (2026-11-13): "news_sweep" carries
                      # the daily flow's pre-pick news-sweep outcome
                      # (searched/found/changed) written on a re-score;
                      # it must survive the store round-trip so Phase B
                      # can pass it through to the pick's ledger event.
                      # "coder" is not payload data — _clean_assessment
                      # stamps it from the writer (--by), like
                      # assessed_by below.
                      "news_sweep", "coder",
                      # MECHANICAL PRE-FILL (2026-11-19): "mech_prefill"
                      # carries mech_prefill.py's output for the name
                      # (dividend_up_mech check value, big_acq_5pct
                      # attention flag, as-filed dates) exactly as the
                      # coder saw it, so disagreements between the coded
                      # facts and the mechanical values are auditable.
                      # Recording only — nothing scores, gates, or ranks
                      # from it.
                      "mech_prefill",
                      # FACT-FLIP GUARD (2026-12-01, WMT buyback miss
                      # fix): "fact_retractions" carries the researcher's
                      # recorded reasons for turning OFF a windowed fact
                      # whose prior supporting evidence is still inside
                      # that fact's trailing window: a list of
                      # {"fact": ..., "reason": ..., "date": ...}.
                      # put_assessment refuses an in-window flip with no
                      # retraction on file (see check_fact_flips).
                      # Recording only — nothing scores, gates, or ranks
                      # from it.
                      "fact_retractions",
                      # DEAL DETAIL CODING (2026-12-05, parked-program
                      # instrumentation): "deal_details" carries the
                      # structured record of the deal behind a coded
                      # big_acquisition fact — status, announcement /
                      # completion / termination dates, acquirer and
                      # target, consideration type, and the financing
                      # fields (method, amount, evidence, confidence)
                      # exactly as the coder established them from the
                      # evidence — so the announced-vs-completed and
                      # financing distinctions the 2026-12-04 follow-up
                      # study found uncodable become testable on future
                      # assessments. Optional: present only when
                      # big_acquisition is coded. Recording only —
                      # nothing scores, gates, or ranks from it.
                      "deal_details",
                      # NEAR-LINE SELL GOVERNANCE (shipped in the rating
                      # formula 2026-12-04; whitelisted 2026-12-05 when
                      # the deal-status prep found it missing): the
                      # coder's verified_event value (one of
                      # liquidation_or_bankruptcy_filing,
                      # going_concern_disclosure, exposed_fraud,
                      # regulator_seizure) is what lets a continuation
                      # in [0.30, 0.40) rate SELL. Before this entry the
                      # field was silently dropped on write, so the
                      # governance leg could never fire from a coded
                      # assessment. screener.py validates the value.
                      "verified_event",
                      # DEP EVENT NAMING (2026-12-08, Dan's
                      # directive): "dep_event" carries the
                      # researcher's short plain phrase naming the
                      # single event or driver behind a material
                      # event_dependence score (e.g. "oil prices"),
                      # so why-not-picked reasons can name the event
                      # instead of saying "a single event". Recording
                      # and reader display only — nothing scores,
                      # gates, or ranks from it.
                      "dep_event")
_COMPARE_FIELDS = ("event_dependence", "continuation", "confidence",
                   "risks", "rationale", "assessed_date",
                   "news_checked_through", "earnings_note",
                   "exclude", "exclude_reason",
                   "facts", "facts_evidence",
                   "news_sweep", "coder", "mech_prefill", "fact_retractions",
                   "deal_details", "verified_event", "dep_event")


def _today_str():
    return date.today().strftime("%Y-%m-%d")


def blank_store():
    return {"meta": {"version": STORE_VERSION, "updated": _today_str()},
            "tickers": {},
            "worlds": {},
            "themes": {}}


def is_store(obj):
    """True if obj looks like a research-store document (vs a legacy file).

    Lenient on purpose: stores built before the "worlds" key existed are
    still stores (world accessors default it in).
    """
    return (isinstance(obj, dict)
            and isinstance(obj.get("meta"), dict)
            and isinstance(obj.get("tickers"), dict))


def load_store(path=STORE_FILENAME):
    """Load the store; return a blank store if the file does not exist.

    A corrupt/unreadable file raises — silently clobbering researcher work
    would be worse than failing loudly.
    """
    if not os.path.exists(path):
        return blank_store()
    with open(path) as f:
        obj = json.load(f)
    if not is_store(obj):
        raise ValueError(f"{path} exists but is not a research-store document")
    return obj


def save_store(store, path=STORE_FILENAME):
    """Atomic save: write temp file + os.replace, so a crash can never leave
    a torn JSON document behind."""
    path = str(path)
    store.setdefault("meta", {})["version"] = STORE_VERSION
    store["meta"]["updated"] = _today_str()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".research_store.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(store, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def locked_store(path=STORE_FILENAME):
    """Serialize read-modify-write cycles across concurrent CLI invocations.

    The atomic rename in save_store already prevents torn writes; the lock
    additionally prevents two processes from interleaving load/save and
    losing each other's puts. Best-effort: if flock is unavailable we still
    proceed (rename atomicity holds).
    """
    try:
        import fcntl
    except ImportError:
        fcntl = None
    lock_path = str(path) + ".lock"
    if fcntl is None:
        yield
        return
    with open(lock_path, "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX)
        except OSError:
            pass
        try:
            yield
        finally:
            try:
                fcntl.flock(lf, fcntl.LOCK_UN)
            except OSError:
                pass


def _clean_assessment(assessment, by):
    a = dict(assessment or {})
    # "coder" (logging package, 2026-11-13) is the canonical who-wrote-it
    # stamp Phase B copies onto frame rows; it always carries the --by
    # writer, never a payload-supplied value. "assessed_by" is kept for
    # backward compatibility with existing store entries and readers.
    return {k: a.get(k) for k in _ASSESSMENT_FIELDS
            } | {"assessed_by": by, "coder": by}


def _assessments_equal(a, b):
    # "coder" is excluded from the identity comparison: _clean_assessment
    # restamps it from the writer (--by) on every put, and the field
    # contract at _ASSESSMENT_FIELDS defines it as provenance, not
    # payload data — the same reason "assessed_by" is not a compare
    # field, and the same exclusion the tie branch's stamp-merge check
    # below already applies. With coder compared, an identical payload
    # re-put by the other flow missed this noop determination and fell
    # through to the tie branch, returning 'kept-tie' for a put that
    # changed nothing (label only; the stored record was identical
    # either way, since neither path writes on a tie/noop).
    return all((a or {}).get(k) == (b or {}).get(k)
               for k in _COMPARE_FIELDS if k != "coder")


def get_assessment(store, ticker):
    """Return the stored assessment dict for TICKER, or None."""
    if not ticker:
        return None
    entry = (store.get("tickers") or {}).get(str(ticker).upper()) or {}
    return entry.get("assessment")


# ---------------------------------------------------------------------
# FACT-FLIP GUARD (added 2026-12-01 — WMT buyback miss fix).
#
# The failure this prevents: on 2026-12-01 a fresh WMT assessment coded
# buyback 0 with no evidence and no comment, silently erasing a fact the
# 2026-11-23 assessment had coded 1 on a February 2026 authorization
# announcement still inside the fact's trailing 12 months. The flip cost
# WMT its pick (expected return +15.2% -> +11.2%, sector cap filled by
# lower names). Nothing anywhere compared the new facts to the stored
# ones: the store overwrote silently, the freshness report shows only
# dates, and the store keeps no history. A blast-radius diff of that
# run found 79 unjustified in-window 1->0 flips across 54 names.
#
# The guard compares, on any put that would REPLACE the stored
# assessment (newer assessed_date), the windowed facts old vs new:
#   * Turning OFF a fact whose recorded supporting evidence is still
#     inside the fact's trailing window (at the new assessed_date) is
#     REFUSED unless the new assessment carries a "fact_retractions"
#     entry for that fact with a non-empty reason (the event was
#     mis-coded before, was rescinded, the evidence was wrong, ...).
#   * Turning a fact ON with no named evidence in the new assessment's
#     facts_evidence is REFUSED (the standing "no evidence, no fact"
#     rule, now enforced at the write).
#   * Flips whose prior evidence has aged out of the window, and flips
#     of facts the prior coding never supported with evidence, are
#     ALLOWED and reported as notices on stderr — visible, not silent.
# miss_recent is deliberately unwindowed: it describes the most recent
# reported quarter and turns over on new prints, not on a clock.

FACT_WINDOW_DAYS = {
    "guidance_raised": 183, "guidance_cut": 183, "beat_streak": 274,
    "buyback": 365, "insider_buying": 183, "contract_win": 183,
    "customer_problem": 365, "regulatory_overhang": 365,
    "management_upheaval": 365, "debt_stress": 365, "dividend_up": 365,
    "sector_tailwind": 92, "big_acquisition": 365,
}


class FactFlipViolation(ValueError):
    """A put tried to contradict the stored record's windowed facts
    without a recorded basis. The write is refused; nothing is stored."""


def _parse_iso_date(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _fact_value(facts, fact):
    try:
        return int((facts or {}).get(fact) or 0)
    except (TypeError, ValueError):
        return 0


def _fact_is_set(fact, value):
    if fact == "sector_tailwind":
        return value in (-1, 1)
    return value == 1


def check_fact_flips(old, new):
    """Compare OLD (stored) vs NEW (incoming) windowed facts. Returns
    (violations, notices): two lists of human-readable strings.
    Violations block the write; notices are printed so allowed flips
    stay on the record. Pure function of the two assessment dicts."""
    violations, notices = [], []
    if not isinstance((old or {}).get("facts"), dict):
        return violations, notices
    old_facts = old["facts"]
    new_facts = new.get("facts") if isinstance(new.get("facts"), dict) \
        else {}
    old_ev = old.get("facts_evidence") \
        if isinstance(old.get("facts_evidence"), dict) else {}
    new_ev = new.get("facts_evidence") \
        if isinstance(new.get("facts_evidence"), dict) else {}
    ref = (_parse_iso_date(new.get("assessed_date"))
           or _parse_iso_date(old.get("assessed_date"))
           or date.today())
    retractions = {}
    for r in new.get("fact_retractions") or []:
        if (isinstance(r, dict) and r.get("fact")
                and str(r.get("reason") or "").strip()):
            retractions[str(r["fact"])] = r
    for fact, window in FACT_WINDOW_DAYS.items():
        ov = _fact_value(old_facts, fact)
        nv = _fact_value(new_facts, fact)
        if _fact_is_set(fact, ov) and nv != ov:
            entries = [e for e in (old_ev.get(fact) or [])
                       if isinstance(e, dict)]
            dates = [d for d in (_parse_iso_date(e.get("date"))
                                 for e in entries) if d]
            if not entries:
                notices.append(
                    f"{fact} {ov}->{nv}: prior coding recorded no "
                    f"evidence; flip allowed (the prior coding was "
                    f"unsupported, so there is nothing to retract)")
            elif not dates:
                if fact in retractions:
                    notices.append(
                        f"{fact} {ov}->{nv}: retraction on file (prior "
                        f"evidence dates unparseable)")
                else:
                    violations.append(
                        f"{fact} {ov}->{nv}: prior evidence entries "
                        f"carry no parseable date, so aging out of the "
                        f"{window}-day window cannot be shown; restore "
                        f"the fact or add a fact_retractions entry")
            elif (ref - max(dates)).days <= window:
                if fact in retractions:
                    notices.append(
                        f"{fact} {ov}->{nv}: in-window flip WITH a "
                        f"retraction on file")
                else:
                    violations.append(
                        f"{fact} {ov}->{nv}: prior evidence dated "
                        f"{max(dates)} is still inside the {window}-day "
                        f"window at {ref}; restore the fact or add a "
                        f"fact_retractions entry "
                        f"({{\"fact\": \"{fact}\", \"reason\": \"...\", "
                        f"\"date\": \"{ref}\"}})")
            else:
                notices.append(
                    f"{fact} {ov}->{nv}: prior evidence dated "
                    f"{max(dates)} aged out of the {window}-day window; "
                    f"flip allowed")
        elif not _fact_is_set(fact, ov) and _fact_is_set(fact, nv):
            if not (new_ev.get(fact) or []):
                violations.append(
                    f"{fact} {ov}->{nv}: fact set without named "
                    f"evidence in facts_evidence (no evidence, no fact)")
    return violations, notices


def put_assessment(store, ticker, assessment, by, enforce_fact_guard=True):
    """Store an assessment. Conflict rule: newer assessed_date wins; on a
    tie the existing entry is kept (first writer wins) and the collision is
    reported. One tie exception: a re-save that differs only in the
    "news_sweep" stamp merges the stamp in ('kept-tie-stamped'; see the
    tie branch below). Returns one of: 'added', 'replaced', 'kept-newer',
    'kept-tie', 'kept-tie-stamped', 'noop-identical'.

    FACT-FLIP GUARD (2026-12-01): on the replace path (newer
    assessed_date), check_fact_flips compares the windowed facts against
    the stored record; an unjustified contradiction raises
    FactFlipViolation and NOTHING is written. enforce_fact_guard=False
    exists only for the legacy migration merge, whose files predate the
    guard; every production writer (both flows' CLIs) enforces it.
    """
    t = str(ticker).upper()
    tickers = store.setdefault("tickers", {})
    entry = tickers.setdefault(t, {})
    new = _clean_assessment(assessment, by)
    old = entry.get("assessment")
    new_date = str(new.get("assessed_date") or "")
    if not old:
        entry["assessment"] = new
        return "added"
    # SWEEP-STAMP CARRY (2026-11-20, defect fix): the daily flow's
    # pre-pick news sweep stamps "news_sweep" on the assessment it
    # re-scores; a later put for the same ticker (a fresh re-score
    # on a republication day) used to drop the stamp, because the
    # new record simply did not carry the field. When the incoming
    # record has no stamp and the stored record does, the stored
    # stamp carries into the new record. A new record carrying its
    # own stamp always wins; a stamp is never invented.
    if not new.get("news_sweep") and old.get("news_sweep"):
        new["news_sweep"] = old["news_sweep"]
    # DEP-EVENT CARRY (2026-12-09, defect fix): the same class as
    # the sweep-stamp carry above. dep_event is an additive
    # recording/display phrase, and a fresh assessment that omits
    # it (the 2026-12-09 daily batches carried no dep_event key at
    # all) silently erased the phrase the 2026-12-08 backfill had
    # recorded -- XLE/VDE lost "oil prices" this way and their
    # why-not-picked reasons fell back to "a single event". When
    # the incoming record has no phrase, the stored one does, and
    # the event_dependence score itself is unchanged (so the
    # phrase still describes the same coded dependence), the
    # stored phrase carries into the new record. A changed dep
    # score never inherits a stale driver, and a new record
    # carrying its own phrase always wins.
    if not new.get("dep_event") and old.get("dep_event"):
        try:
            _same_dep = (float(new.get("event_dependence"))
                         == float(old.get("event_dependence")))
        except (TypeError, ValueError):
            _same_dep = False
        if _same_dep:
            new["dep_event"] = old["dep_event"]
    if _assessments_equal(old, new):
        return "noop-identical"
    old_date = str(old.get("assessed_date") or "")
    # FACT-FLIP GUARD (2026-12-01): checked before the replace below,
    # so a refused write leaves the stored record untouched. Notices
    # print to stderr — in the run logs they are the visible record
    # that a windowed fact changed and why it was allowed to.
    if enforce_fact_guard and new_date > old_date:
        _violations, _notices = check_fact_flips(old, new)
        for _n in _notices:
            print(f"FACT-FLIP GUARD [{t}]: {_n}", file=sys.stderr)
        if _violations:
            raise FactFlipViolation(
                f"{t}: put refused — the {new_date} assessment "
                f"contradicts the stored {old_date} record without a "
                f"recorded basis:\n  - " + "\n  - ".join(_violations))
    if new_date > old_date:
        entry["assessment"] = new
        return "replaced"
    if new_date == old_date:
        # SWEEP-STAMP TIE MERGE (2026-11-21, defect fix): the daily
        # flow's pre-pick news sweep re-saves a pick's current
        # assessment with ONLY "news_sweep" added and the original
        # assessed_date kept (the recording re-save must never make an
        # old assessment look freshly researched). That put always
        # landed here and the stamp was silently discarded: in the
        # 2026-11-21 run 19 of 20 stamps were lost this way, and the
        # one apparent survivor (XLV "changed") was a 2026-11-19
        # re-score that carried a newer date and took the "replaced"
        # path above. When the incoming record carries a stamp and is
        # otherwise identical to the stored one on every compare field
        # except the stamp itself (and "coder", which
        # _clean_assessment restamps from --by on every put, so a
        # faithful re-save of the other flow's assessment differs
        # there without any score changing), merge just the stamp
        # into the stored record — first writer's scores and
        # provenance stand. A same-date put that changes any score
        # still loses the tie exactly as before.
        if new.get("news_sweep") and new["news_sweep"] != old.get("news_sweep"):
            stamp_only = all(
                old.get(k) == new.get(k)
                for k in _COMPARE_FIELDS if k not in ("news_sweep", "coder"))
            if stamp_only:
                merged = dict(old)
                merged["news_sweep"] = new["news_sweep"]
                entry["assessment"] = merged
                return "kept-tie-stamped"
        # VERIFIED-EVENT TIE MERGE (2026-12-05, wiring audit W-1): the
        # same defect class as the sweep stamp. verified_event is an
        # additive governance recording (a documented thesis-breaking
        # event), not a score: when a same-date put is otherwise
        # identical on every compare field except verified_event (and
        # "coder"), merge the event into the stored record instead of
        # discarding it with the tie. Without this, a watchlist coding
        # that adds a verified event to a name the daily flow assessed
        # the same day is silently lost and the near-line SELL rule
        # cannot fire. A same-date put that changes any score still
        # loses the tie exactly as before.
        if new.get("verified_event") and new["verified_event"] != old.get("verified_event"):
            event_only = all(
                old.get(k) == new.get(k)
                for k in _COMPARE_FIELDS if k not in ("verified_event", "coder"))
            if event_only:
                merged = dict(old)
                merged["verified_event"] = new["verified_event"]
                entry["assessment"] = merged
                return "kept-tie-stamped"
        # DEP-EVENT TIE MERGE (2026-12-08, dep_event ship): the
        # same defect class as the verified-event merge above.
        # dep_event is an additive recording/display field, not a
        # score: when a same-date put is otherwise identical on
        # every compare field except dep_event (and "coder"), merge
        # the phrase into the stored record instead of discarding
        # it with the tie. A same-date put that changes any score
        # still loses the tie exactly as before.
        if new.get("dep_event") and new["dep_event"] != old.get("dep_event"):
            dep_only = all(
                old.get(k) == new.get(k)
                for k in _COMPARE_FIELDS if k not in ("dep_event", "coder"))
            if dep_only:
                merged = dict(old)
                merged["dep_event"] = new["dep_event"]
                entry["assessment"] = merged
                return "kept-tie-stamped"
        return "kept-tie"
    return "kept-newer"


def is_fresh(assessment, today_str):
    """Fresh iff assessed_date is within the last 7 days (inclusive).

    Mirrors the standing 7-day research-freshness rule both flows use.
    Malformed/missing dates are not fresh.
    """
    try:
        d0 = datetime.strptime(str((assessment or {}).get("assessed_date")
                                   or ""), "%Y-%m-%d").date()
        d1 = datetime.strptime(str(today_str), "%Y-%m-%d").date()
        return 0 <= (d1 - d0).days <= 7
    except (ValueError, TypeError):
        return False


def get_blurb(store, ticker):
    if not ticker:
        return None
    entry = (store.get("tickers") or {}).get(str(ticker).upper()) or {}
    return entry.get("blurb")


def put_blurb(store, ticker, blurb):
    """Store a page blurb. blurb = {what, why, written_date,
    based_on_assessment}. Overwrites unconditionally — blurbs are cheap to
    regenerate and the writer always has the latest assessment in hand."""
    t = str(ticker).upper()
    b = dict(blurb or {})
    tickers = store.setdefault("tickers", {})
    tickers.setdefault(t, {})["blurb"] = {
        "what": b.get("what", ""),
        "why": b.get("why", ""),
        "written_date": b.get("written_date", _today_str()),
        "based_on_assessment": b.get("based_on_assessment", ""),
    }
    return True


def _check_flow(flow):
    if flow not in (BY_DAILY, BY_WATCHLIST):
        raise ValueError(f"unknown flow: {flow!r} "
                         f"(expected {BY_DAILY!r} or {BY_WATCHLIST!r})")
    return flow


def put_world(store, flow, world_dict):
    """Store a flow's world/macro layer. Overwrites unconditionally — the
    writer always has the latest world in hand. Each flow keeps its own
    world (drivers + risk events + internals as the researcher wrote them);
    the adapter serves the calling flow's copy. Returns True."""
    _check_flow(flow)
    store.setdefault("worlds", {})[flow] = {
        "world": dict(world_dict or {}),
        "written_date": _today_str(),
    }
    return True


def get_world(store, flow):
    """Return the stored world dict for FLOW, or None if absent."""
    if not flow:
        return None
    entry = (store.get("worlds") or {}).get(flow) or {}
    return entry.get("world")


# ---------------------------------------------------------------------
# Theme layer (2026-11-10, record-only hybrid, Dan-approved): checkable
# facts coded per ETF category (the Morningstar category), shared across
# flows, next to the world layer. RECORDING ONLY: nothing in the EV
# formula, the gates, or the ratings reads themes; Phase B stamps them
# onto ETF frame rows so a future audit can judge them on the live
# record. Sunset: judged at the February 2027 audit against the same
# graduation standards as the 2026-11-10 studies; if no theme fact has
# graduated by then, recording stops.

THEME_SIGNED_KEYS = ("theme_flows", "earnings_revisions",
                     "policy_event", "industry_shock")
THEME_FACT_KEYS = THEME_SIGNED_KEYS + ("theme_hype",)


def normalize_theme_facts(facts):
    """Clamp a theme-facts dict to the study rubric: the four signed
    facts in {-1, 0, 1}, theme_hype in {0, 1}, missing keys default to
    0. Mirrors llm_research.normalize_facts for stock facts."""
    src = facts if isinstance(facts, dict) else {}
    out = {}
    for k in THEME_SIGNED_KEYS:
        try:
            v = int(src.get(k) or 0)
        except (TypeError, ValueError):
            v = 0
        out[k] = max(-1, min(1, v))
    try:
        h = int(src.get("theme_hype") or 0)
    except (TypeError, ValueError):
        h = 0
    out["theme_hype"] = 1 if h else 0
    return out


def put_theme(store, category, theme_dict, by):
    """Store one category's coded theme facts. Overwrites
    unconditionally (the writer has the latest coding in hand), like
    put_world. Facts are normalized on the way in. Returns True."""
    payload = dict(theme_dict or {})
    store.setdefault("themes", {})[str(category)] = {
        "facts": normalize_theme_facts(payload.get("facts")),
        "facts_evidence": payload.get("facts_evidence") or {},
        "coded_date": payload.get("coded_date") or _today_str(),
        "news_checked_through": payload.get("news_checked_through"),
        "by": by,
    }
    return True


def get_theme(store, category):
    """Return the stored theme entry for CATEGORY, or None if absent."""
    if not category:
        return None
    return (store.get("themes") or {}).get(str(category))


def _world_written_date(data):
    """Provenance date for a migrated world layer: the max assessed_date
    among the file's stock assessments; if none are stamped, fall back to
    the file's own top-level assessed_date (the watchlist file carries one),
    then to today."""
    dates = [str(a.get("assessed_date"))
             for a in ((data or {}).get("stocks") or {}).values()
             if (a or {}).get("assessed_date")]
    if dates:
        return max(dates)
    return str((data or {}).get("assessed_date") or _today_str())


def migrate_from_legacy(llm_path, watchlist_path):
    """Merge both legacy research files into a fresh store.

    Migration order is main flow first, then watchlist; per put_assessment's
    conflict rule, newer assessed_date wins and ties keep the first writer
    (the main flow's assessment). Each file's "world" layer is migrated into
    worlds[<that file's flow>] with its provenance date. Returns (store,
    report) where report maps outcome -> count and lists tie collisions.
    """
    store = blank_store()
    report = {"added": 0, "replaced": 0, "kept-newer": 0, "kept-tie": 0,
              "noop-identical": 0, "tie_collisions": [],
              "worlds_migrated": [],
              "per_source": {BY_DAILY: 0, BY_WATCHLIST: 0}}
    for path, by in ((llm_path, BY_DAILY), (watchlist_path, BY_WATCHLIST)):
        if not path or not os.path.exists(path):
            continue
        with open(path) as f:
            data = json.load(f)
        for t, a in ((data or {}).get("stocks") or {}).items():
            # The legacy files predate the fact-flip guard (2026-12-01)
            # and were coded under the same era's protocol on both
            # sides; the merge is a one-off historical import, not a
            # fresh research write, so the guard does not apply.
            outcome = put_assessment(store, t, a, by,
                                     enforce_fact_guard=False)
            report[outcome] = report.get(outcome, 0) + 1
            if outcome == "added":
                report["per_source"][by] += 1
            if outcome == "kept-tie":
                old = get_assessment(store, t) or {}
                report["tie_collisions"].append({
                    "ticker": str(t).upper(),
                    "kept_assessed_by": old.get("assessed_by"),
                    "dropped_assessed_by": by,
                    "assessed_date": old.get("assessed_date"),
                })
        world = (data or {}).get("world")
        if isinstance(world, dict) and world:
            store.setdefault("worlds", {})[by] = {
                "world": world,
                "written_date": _world_written_date(data),
            }
            report["worlds_migrated"].append(by)
    return store, report


def to_outputs_format(store, flow=None):
    """Adapt the store to the legacy research-outputs shape that
    apply_llm_outputs() / validate_outputs() / log_world_layer() consume:
        {"stocks": {TICKER: {event_dependence, ..., assessed_date}},
         "world": <this flow's world dict, or {} if none stored>}

    flow is "mint-chip-daily" or "mint-chip-watchlist-daily". Each flow
    keeps its own world layer (migrated from its own legacy file), so the
    Phase B log shows the same macro context the researcher wrote — never
    the other flow's, never a spurious "NOT PROVIDED".
    """
    import copy
    stocks = {}
    for t, entry in (store.get("tickers") or {}).items():
        a = (entry or {}).get("assessment") or {}
        rec = {k: a.get(k) for k in _ASSESSMENT_FIELDS if k in a}
        # LOGGING PACKAGE (2026-11-13): entries written before the
        # "coder" stamp existed carry only "assessed_by"; forward it as
        # the coder so frame-row provenance covers the whole store.
        if not rec.get("coder") and a.get("assessed_by"):
            rec["coder"] = a.get("assessed_by")
        stocks[str(t).upper()] = rec
    world = {}
    if flow:
        w = get_world(store, flow)
        if isinstance(w, dict):
            world = copy.deepcopy(w)
    return {"stocks": stocks, "world": world}


def adapt_if_store(obj, flow=None):
    """If obj is a research-store document, adapt it to research-outputs
    shape (serving the given flow's world layer); otherwise return it
    unchanged (legacy passthrough)."""
    if is_store(obj):
        return to_outputs_format(obj, flow)
    return obj


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _parse_args(argv):
    p = argparse.ArgumentParser(
        description="Unified Mint research store (ticker-keyed assessments).")
    p.add_argument("--store", default=STORE_FILENAME,
                   help="store file path (default: ./research_store.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("get-assessment", help="print an assessment as JSON")
    g.add_argument("ticker")

    g = sub.add_parser("put-assessment", help="store an assessment")
    g.add_argument("ticker")
    g.add_argument("--json", required=True, help="assessment JSON object")
    g.add_argument("--by", required=True,
                   choices=[BY_DAILY, BY_WATCHLIST],
                   help="which flow produced it")

    g = sub.add_parser("get-blurb", help="print a blurb as JSON")
    g.add_argument("ticker")

    g = sub.add_parser("put-blurb", help="store a blurb")
    g.add_argument("ticker")
    g.add_argument("--json", required=True, help="blurb JSON object")

    g = sub.add_parser("put-world", help="store a flow's world/macro layer")
    g.add_argument("--flow", required=True,
                   choices=[BY_DAILY, BY_WATCHLIST],
                   help="which flow's world layer this is")
    g.add_argument("--json", required=True, help="world JSON object")

    g = sub.add_parser("get-world", help="print a flow's world as JSON")
    g.add_argument("--flow", required=True,
                   choices=[BY_DAILY, BY_WATCHLIST])

    g = sub.add_parser("put-theme", help="store a category's theme facts")
    g.add_argument("category")
    g.add_argument("--json", required=True, help="theme JSON object")
    g.add_argument("--by", required=True,
                   choices=[BY_DAILY, BY_WATCHLIST],
                   help="which flow produced the coding")

    g = sub.add_parser("get-theme", help="print a category's theme entry")
    g.add_argument("category")

    g = sub.add_parser("migrate", help="merge legacy files into a store")
    g.add_argument("--llm", default="llm_outputs.json")
    g.add_argument("--watchlist", default="watchlist_outputs.json")
    g.add_argument("--out", default=STORE_FILENAME)

    g = sub.add_parser("to-outputs",
                       help="print the store adapted to research-outputs "
                            "shape (what Phase B consumes)")
    g.add_argument("--flow", default=None,
                   choices=[BY_DAILY, BY_WATCHLIST],
                   help="serve this flow's world layer (default: none)")
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv or sys.argv[1:])
    if args.cmd == "migrate":
        store, report = migrate_from_legacy(args.llm, args.watchlist)
        with locked_store(args.out):
            save_store(store, args.out)
        print(json.dumps({"out": args.out,
                          "tickers": len(store["tickers"]),
                          "report": report}, indent=1))
        return 0

    if args.cmd == "to-outputs":
        store = load_store(args.store)
        print(json.dumps(to_outputs_format(store, args.flow), indent=1))
        return 0

    if args.cmd == "get-world":
        store = load_store(args.store)
        w = get_world(store, args.flow)
        print(json.dumps(w, indent=1) if w is not None else "null")
        return 0 if w is not None else 1

    if args.cmd == "put-world":
        try:
            payload = json.loads(args.json)
        except json.JSONDecodeError as e:
            print(f"bad --json: {e}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("--json must be a JSON object", file=sys.stderr)
            return 2
        with locked_store(args.store):
            store = load_store(args.store)
            put_world(store, args.flow, payload)
            save_store(store, args.store)
        print(json.dumps({"flow": args.flow, "stored": True}))
        return 0

    if args.cmd == "get-theme":
        store = load_store(args.store)
        t = get_theme(store, args.category)
        print(json.dumps(t, indent=1) if t is not None else "null")
        return 0 if t is not None else 1

    if args.cmd == "put-theme":
        try:
            payload = json.loads(args.json)
        except json.JSONDecodeError as e:
            print(f"bad --json: {e}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("--json must be a JSON object", file=sys.stderr)
            return 2
        with locked_store(args.store):
            store = load_store(args.store)
            put_theme(store, args.category, payload, args.by)
            save_store(store, args.store)
        print(json.dumps({"category": args.category, "stored": True}))
        return 0

    if args.cmd == "get-assessment":
        store = load_store(args.store)
        a = get_assessment(store, args.ticker)
        print(json.dumps(a, indent=1) if a is not None else "null")
        return 0 if a is not None else 1

    if args.cmd == "get-blurb":
        store = load_store(args.store)
        b = get_blurb(store, args.ticker)
        print(json.dumps(b, indent=1) if b is not None else "null")
        return 0 if b is not None else 1

    if args.cmd == "put-assessment":
        try:
            payload = json.loads(args.json)
        except json.JSONDecodeError as e:
            print(f"bad --json: {e}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("--json must be a JSON object", file=sys.stderr)
            return 2
        with locked_store(args.store):
            store = load_store(args.store)
            try:
                outcome = put_assessment(store, args.ticker, payload,
                                         args.by)
            except FactFlipViolation as e:
                # Refused BEFORE any write: the store file is untouched
                # (save_store below never runs). Exit 3 so the calling
                # flow sees a hard failure, not a silent skip.
                print(f"put-assessment REFUSED: {e}", file=sys.stderr)
                return 3
            save_store(store, args.store)
        print(json.dumps({"ticker": args.ticker.upper(),
                          "outcome": outcome}))
        return 0

    if args.cmd == "put-blurb":
        try:
            payload = json.loads(args.json)
        except json.JSONDecodeError as e:
            print(f"bad --json: {e}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("--json must be a JSON object", file=sys.stderr)
            return 2
        with locked_store(args.store):
            store = load_store(args.store)
            put_blurb(store, args.ticker, payload)
            save_store(store, args.store)
        print(json.dumps({"ticker": args.ticker.upper(), "stored": True}))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
