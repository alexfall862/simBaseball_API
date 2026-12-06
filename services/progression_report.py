# services/progression_report.py
"""
Offseason progression report and roster explorer (admin only).

Built on the end-season rating snapshot pair (``player_rating_snapshots``,
stages ``pre_progression`` / ``post_progression``) for one league year. One
row per player who is in both snapshots:

  identity    player_id, name, ptype, pos, age (after aging), pot (mean
              potential grade over the attributes that matter for his ptype)
  placement   season_org / season_level: the org and level that held his
              contract in the season that just ended (the pre snapshot is
              taken after end-season contract processing, so expired
              players have no org there; this falls back to the contract
              in force during the season). cur_org / cur_level: who holds
              him now (live; changes through FA, the draft, trades).
  movement    raw_pre, raw_post, delta (raw_ovr, absolute), z (delta against
              players of the same age and season level), dovr_pre / dovr_post
              / dovr_delta (cohort percentile, 20-80: shown for reference, it
              cannot show a trend), n_up / n_down, the biggest single
              attribute gain and loss among the attributes that matter for
              his ptype, and every attribute delta (``deltas``) for slice
              profiles.
  tags        notable developments (see TAG_RULES).

The dataset is built once per worker per league year and cached for
``CACHE_TTL`` seconds, keyed by a fingerprint of the snapshot rows, so a new
end-season run or a camp re-snapshot invalidates it immediately.

Pure helpers (``derive_row``, ``tag_row``, ``filter_rows``, ``summarize``,
``movers``) take plain dicts so they can be tested without a database.
"""
import csv
import io
import json
import logging
import statistics
import threading
import time
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import text

from player_engine.constants import ALL_ABILITIES, PITCH_SLOTS, PITCH_SUB_ABILITIES
from services.org_constants import (INTAM_ORG_ID, MLB_ORG_MAX, MLB_ORG_MIN, USHS_ORG_ID,
                                    is_college_org)

log = logging.getLogger("app")

CACHE_TTL = 300.0

BASE_COLS: List[str] = [f"{a}_base" for a in ALL_ABILITIES] + \
    [f"{s}_{sub}_base" for s in PITCH_SLOTS for sub in PITCH_SUB_ABILITIES]
POT_COLS: List[str] = [c[:-5] + "_pot" for c in BASE_COLS]

_PITCHER_ATTRS = {"pendurance", "pgencontrol", "pickoff", "psequencing", "pthrowpower"}


def is_pitching_col(col: str) -> bool:
    name = col[:-5] if col.endswith("_base") else col
    return name.startswith("pitch") or name in _PITCHER_ATTRS


def relevant_cols(ptype: Optional[str]) -> List[str]:
    """Attributes that drive the player's value: pitching ones for pitchers,
    everything else for position players."""
    if ptype == "Pitcher":
        return [c for c in BASE_COLS if is_pitching_col(c)]
    return [c for c in BASE_COLS if not is_pitching_col(c)]


GRADE_LADDER: Tuple[str, ...] = ("N", "F", "D-", "D", "D+", "C-", "C", "C+",
                                 "B-", "B", "B+", "A-", "A", "A+")
_GRADE_INDEX = {g: i for i, g in enumerate(GRADE_LADDER)}


def mean_grade(grades: Iterable[Any]) -> Optional[str]:
    idx = [_GRADE_INDEX[str(g).strip()] for g in grades
           if g is not None and str(g).strip() in _GRADE_INDEX]
    if not idx:
        return None
    return GRADE_LADDER[int(round(statistics.fmean(idx)))]


def grade_index(g: Optional[str]) -> int:
    return _GRADE_INDEX.get(g or "", -1)


# Notable-development rules. Returned with every response so the UI can
# explain the tags; tune here.
TAG_RULES: Dict[str, Dict[str, Any]] = {
    "breakout":       {"label": "Breakout", "kind": "good",
                       "rule": "raw_ovr gain at least 2 SD above players of the same age and level"},
    "collapse":       {"label": "Collapse", "kind": "bad",
                       "rule": "raw_ovr change at least 2 SD below players of the same age and level"},
    "attr_spike":     {"label": "Attribute spike", "kind": "good",
                       "rule": "one relevant attribute up 15 or more"},
    "attr_crater":    {"label": "Attribute crater", "kind": "bad",
                       "rule": "one relevant attribute down 10 or more"},
    "prospect_stall": {"label": "Prospect stalled", "kind": "bad",
                       "rule": "age 23 or under, mean potential B- or better, change 1 SD or more below his cohort"},
    "late_bloomer":   {"label": "Late bloomer", "kind": "good",
                       "rule": "age 27 or over and raw_ovr up 2 or more (the growth table is flat from 29)"},
    "steep_decline":  {"label": "Steep decline", "kind": "bad",
                       "rule": "age 33 or over and raw_ovr down 4 or more"},
    "dovr_jump":      {"label": "OVR jump", "kind": "good",
                       "rule": "displayovr up 15 or more (percentile within level and position)"},
    "dovr_drop":      {"label": "OVR drop", "kind": "bad",
                       "rule": "displayovr down 15 or more"},
}


def _f(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _pct(sorted_vals: Sequence[float], p: float) -> Optional[float]:
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def _r(v: Optional[float], d: int = 2) -> Optional[float]:
    return None if v is None else round(float(v), d)


# ---------------------------------------------------------------------------
# Row derivation (pure)
# ---------------------------------------------------------------------------

def derive_row(pre: Dict[str, Any], post: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
    """One explorer row from a pre and post snapshot row (``attrs`` already
    parsed to dicts) plus ``meta`` (name, pos, season/current placement,
    retirement)."""
    ptype = post.get("ptype") or pre.get("ptype")
    pre_b = (pre.get("attrs") or {}).get("bases") or {}
    post_b = (post.get("attrs") or {}).get("bases") or {}
    pots = (post.get("attrs") or {}).get("pots") or {}
    rel = set(relevant_cols(ptype))

    deltas: List[Optional[float]] = []
    best = (None, 0.0)
    worst = (None, 0.0)
    n_up = n_down = 0
    for col in BASE_COLS:
        a, b = _f(pre_b.get(col)), _f(post_b.get(col))
        d = None if a is None or b is None else round(b - a, 2)
        deltas.append(d)
        if d is None or col not in rel:
            continue
        if d > 0:
            n_up += 1
        elif d < 0:
            n_down += 1
        if d > best[1]:
            best = (col, d)
        if d < worst[1]:
            worst = (col, d)

    raw_pre, raw_post = _f(pre.get("raw_ovr")), _f(post.get("raw_ovr"))
    dovr_pre, dovr_post = _f(pre.get("displayovr")), _f(post.get("displayovr"))
    season_level = meta.get("season_level")
    if season_level is None:
        season_level = pre.get("level")
    return {
        "player_id": int(post["player_id"]),
        "name": meta.get("name") or f"#{post['player_id']}",
        "ptype": ptype,
        "pos": meta.get("pos"),
        "age": int(post.get("age") or 0),
        "pot": mean_grade(pots.get(c[:-5] + "_pot") for c in rel),
        "season_org_id": meta.get("season_org_id"),
        "season_org": meta.get("season_org"),
        "season_org_kind": org_kind(meta.get("season_org_id")),
        "season_level": None if season_level is None else int(season_level),
        "cur_org_id": meta.get("cur_org_id"),
        "cur_org": meta.get("cur_org"),
        "cur_org_kind": org_kind(meta.get("cur_org_id")),
        "cur_level": meta.get("cur_level"),
        "retired": meta.get("retired"),
        "raw_pre": _r(raw_pre), "raw_post": _r(raw_post),
        "delta": None if raw_pre is None or raw_post is None else round(raw_post - raw_pre, 2),
        "dovr_pre": None if dovr_pre is None else int(dovr_pre),
        "dovr_post": None if dovr_post is None else int(dovr_post),
        "dovr_delta": None if dovr_pre is None or dovr_post is None else int(dovr_post - dovr_pre),
        "n_up": n_up, "n_down": n_down,
        "top_gain_attr": best[0][:-5] if best[0] else None, "top_gain": _r(best[1]) if best[0] else None,
        "top_loss_attr": worst[0][:-5] if worst[0] else None, "top_loss": _r(worst[1]) if worst[0] else None,
        "deltas": tuple(deltas),
        "z": None, "cohort_mean": None, "tags": [],
    }


def score_cohorts(rows: List[Dict[str, Any]]) -> None:
    """Fill ``z`` / ``cohort_mean``: delta against players of the same age and
    season level (in place)."""
    groups: Dict[Tuple[int, Optional[int]], List[float]] = defaultdict(list)
    for r in rows:
        if r["delta"] is not None:
            groups[(r["age"], r["season_level"])].append(r["delta"])
    stats = {}
    for k, v in groups.items():
        sd = statistics.pstdev(v) if len(v) > 1 else 0.0
        stats[k] = (statistics.fmean(v), sd)
    for r in rows:
        if r["delta"] is None:
            continue
        mean, sd = stats[(r["age"], r["season_level"])]
        r["cohort_mean"] = round(mean, 2)
        r["z"] = round((r["delta"] - mean) / sd, 2) if sd > 1e-9 else 0.0


def tag_row(r: Dict[str, Any]) -> List[str]:
    tags: List[str] = []
    z, d, age = r.get("z"), r.get("delta"), r.get("age") or 0
    if z is not None and z >= 2:
        tags.append("breakout")
    if z is not None and z <= -2:
        tags.append("collapse")
    if (r.get("top_gain") or 0) >= 15:
        tags.append("attr_spike")
    if (r.get("top_loss") or 0) <= -10:
        tags.append("attr_crater")
    if age <= 23 and grade_index(r.get("pot")) >= _GRADE_INDEX["B-"] and z is not None and z <= -1:
        tags.append("prospect_stall")
    if age >= 27 and d is not None and d >= 2:
        tags.append("late_bloomer")
    if age >= 33 and d is not None and d <= -4:
        tags.append("steep_decline")
    dd = r.get("dovr_delta")
    if dd is not None and dd >= 15:
        tags.append("dovr_jump")
    if dd is not None and dd <= -15:
        tags.append("dovr_drop")
    return tags


# ---------------------------------------------------------------------------
# Filtering, grouping, movers (pure)
# ---------------------------------------------------------------------------

def _num(params: Dict[str, Any], key: str) -> Optional[float]:
    v = params.get(key)
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")


def _org_key(basis: str) -> Tuple[str, str]:
    return ("cur_org_id", "cur_org") if basis == "current" else ("season_org_id", "season_org")


def _level_key(basis: str) -> str:
    return "cur_level" if basis == "current" else "season_level"


ORG_KINDS: Dict[str, str] = {"pro": "Pro org", "college": "College program",
                             "amateur": "Amateur pool (HS / international)", "none": "No org"}


def org_kind(org_id: Optional[int]) -> str:
    """pro (MLB orgs and their affiliates), college, amateur (the USHS and
    INTAM pools) or none (no contract)."""
    if org_id is None:
        return "none"
    oid = int(org_id)
    if MLB_ORG_MIN <= oid <= MLB_ORG_MAX:
        return "pro"
    if oid in (INTAM_ORG_ID, USHS_ORG_ID):
        return "amateur"
    if is_college_org(oid):
        return "college"
    return "none"


def _list(params: Dict[str, Any], key: str) -> List[str]:
    """A filter value as a list: comma-separated string or a list."""
    v = params.get(key)
    if v is None or v == "":
        return []
    items = v if isinstance(v, (list, tuple)) else str(v).split(",")
    return [str(x).strip() for x in items if str(x).strip()]


def _int_set(params: Dict[str, Any], key: str) -> set:
    try:
        return {int(x) for x in _list(params, key)}
    except ValueError:
        raise ValueError(f"{key} must be a comma list of integers")


def filter_rows(rows: Iterable[Dict[str, Any]], params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Apply explorer filters. ``basis`` = season (default) or current picks
    which org/level the org, org kind and level filters read.

    Set filters take a comma list and match any of their values: level,
    org_id, org_kind (pro, college, amateur, none), ptype, pos, pot (exact
    mean-potential grades), tag (a player with any of the tags). Different
    filters combine with AND."""
    basis = params.get("basis") or "season"
    org_id_key, _ = _org_key(basis)
    kind_key = "cur_org_kind" if basis == "current" else "season_org_kind"
    level_key = _level_key(basis)
    levels = _int_set(params, "level")
    org_ids = _int_set(params, "org_id")
    kinds = set(_list(params, "org_kind"))
    bad = kinds - set(ORG_KINDS)
    if bad:
        raise ValueError(f"org_kind must be from {sorted(ORG_KINDS)}")
    ptypes = set(_list(params, "ptype"))
    pos = {p.lower() for p in _list(params, "pos")}
    tags = set(_list(params, "tag"))
    pots = set(_list(params, "pot"))
    q = (params.get("q") or "").strip().lower()
    retired = params.get("retired")  # None = all, "0" = active only, "1" = retired only
    bounds = {k: _num(params, k) for k in (
        "age_min", "age_max", "delta_min", "delta_max", "z_min", "z_max",
        "raw_min", "raw_max", "dovr_min", "dovr_max")}
    out = []
    for r in rows:
        if levels and r.get(level_key) not in levels:
            continue
        if org_ids and r.get(org_id_key) not in org_ids:
            continue
        if kinds and r.get(kind_key) not in kinds:
            continue
        if ptypes and r.get("ptype") not in ptypes:
            continue
        if pos and str(r.get("pos") or "").lower() not in pos:
            continue
        if tags and not tags.intersection(r.get("tags", ())):
            continue
        if pots and r.get("pot") not in pots:
            continue
        if q and q not in str(r.get("name") or "").lower() and q != str(r.get("player_id")):
            continue
        if retired == "0" and r.get("retired"):
            continue
        if retired == "1" and not r.get("retired"):
            continue
        ok = True
        for key, field in (("age", "age"), ("delta", "delta"), ("z", "z"),
                           ("raw", "raw_post"), ("dovr", "dovr_post")):
            v = r.get(field)
            lo, hi = bounds[f"{key}_min"], bounds[f"{key}_max"]
            if (lo is not None or hi is not None) and v is None:
                ok = False
                break
            if lo is not None and v < lo:
                ok = False
                break
            if hi is not None and v > hi:
                ok = False
                break
        if ok:
            out.append(r)
    return out


AGE_BANDS: Tuple[Tuple[int, int, str], ...] = (
    (0, 17, "≤17"), (18, 20, "18-20"), (21, 23, "21-23"), (24, 26, "24-26"),
    (27, 29, "27-29"), (30, 32, "30-32"), (33, 35, "33-35"), (36, 200, "36+"))


def _age_band(age: int) -> str:
    for lo, hi, label in AGE_BANDS:
        if lo <= age <= hi:
            return label
    return "?"


GROUP_BYS = ("level", "org_kind", "org", "age", "age_band", "ptype", "pos", "pot", "tag")


def _group_keys(r: Dict[str, Any], group_by: str, basis: str) -> List[Tuple[Any, str]]:
    if group_by == "level":
        lv = r.get(_level_key(basis))
        return [(-1 if lv is None else lv, "No contract" if lv is None else str(lv))]
    if group_by == "org":
        oid_k, oab_k = _org_key(basis)
        oid = r.get(oid_k)
        return [(oid if oid is not None else -1, r.get(oab_k) or ("No org" if oid is None else f"org {oid}"))]
    if group_by == "org_kind":
        k = r.get("cur_org_kind" if basis == "current" else "season_org_kind") or "none"
        return [(list(ORG_KINDS).index(k), ORG_KINDS[k])]
    if group_by == "age":
        return [(r["age"], str(r["age"]))]
    if group_by == "age_band":
        b = _age_band(r["age"])
        return [([x[2] for x in AGE_BANDS].index(b) if b != "?" else 99, b)]
    if group_by == "ptype":
        return [(r.get("ptype") or "?", r.get("ptype") or "?")]
    if group_by == "pos":
        return [(r.get("pos") or "?", (r.get("pos") or "?").upper())]
    if group_by == "pot":
        g = r.get("pot")
        return [(grade_index(g), g or "?")]
    if group_by == "tag":
        return [(t, TAG_RULES[t]["label"]) for t in r.get("tags", ())] or [("", "No tag")]
    raise ValueError(f"group_by must be one of {GROUP_BYS}")


def _brief(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"player_id": r["player_id"], "name": r["name"], "age": r["age"],
            "delta": r["delta"], "z": r["z"], "org": r.get("season_org"),
            "level": r.get("season_level")}


def _stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    ds = sorted(r["delta"] for r in rows if r["delta"] is not None)
    zs = [r["z"] for r in rows if r["z"] is not None]
    raws = [r["raw_post"] for r in rows if r["raw_post"] is not None]
    dd = [r["dovr_delta"] for r in rows if r["dovr_delta"] is not None]
    ages = [r["age"] for r in rows]
    scored = [r for r in rows if r["delta"] is not None]
    best = max(scored, key=lambda r: r["delta"]) if scored else None
    worst = min(scored, key=lambda r: r["delta"]) if scored else None
    tag_counts: Dict[str, int] = defaultdict(int)
    for r in rows:
        for t in r.get("tags", ()):
            tag_counts[t] += 1
    return {
        "n": len(rows),
        "mean_age": _r(statistics.fmean(ages)) if ages else None,
        "mean_raw_post": _r(statistics.fmean(raws)) if raws else None,
        "mean_delta": _r(statistics.fmean(ds)) if ds else None,
        "median_delta": _r(_pct(ds, 0.5)),
        "p10_delta": _r(_pct(ds, 0.1)),
        "p90_delta": _r(_pct(ds, 0.9)),
        "share_up": _r(sum(1 for d in ds if d > 0) / len(ds), 3) if ds else None,
        "mean_z": _r(statistics.fmean(zs)) if zs else None,
        "sum_z": _r(sum(zs)) if zs else None,
        "mean_dovr_delta": _r(statistics.fmean(dd)) if dd else None,
        "good_tags": sum(v for k, v in tag_counts.items() if TAG_RULES[k]["kind"] == "good"),
        "bad_tags": sum(v for k, v in tag_counts.items() if TAG_RULES[k]["kind"] == "bad"),
        "tags": dict(tag_counts),
        "best": _brief(best) if best else None,
        "worst": _brief(worst) if worst else None,
    }


def attribute_profile(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mean delta per attribute over the slice, counting each player only on
    the attributes that matter for his ptype."""
    acc: Dict[int, List[float]] = defaultdict(list)
    rel_cache: Dict[Optional[str], set] = {}
    for r in rows:
        pt = r.get("ptype")
        rel = rel_cache.get(pt)
        if rel is None:
            rel = rel_cache[pt] = {i for i, c in enumerate(BASE_COLS) if c in set(relevant_cols(pt))}
        for i, d in enumerate(r.get("deltas") or ()):
            if d is not None and i in rel:
                acc[i].append(d)
    out = []
    for i, vals in sorted(acc.items()):
        if not vals:
            continue
        s = sorted(vals)
        out.append({"attr": BASE_COLS[i][:-5], "n": len(vals),
                    "mean": _r(statistics.fmean(vals)), "p10": _r(_pct(s, 0.1)),
                    "p90": _r(_pct(s, 0.9)),
                    "share_up": _r(sum(1 for v in vals if v > 0) / len(vals), 3)})
    return out


def histogram(values: Iterable[float], width: float = 1.0) -> List[Dict[str, Any]]:
    counts: Dict[int, int] = defaultdict(int)
    for v in values:
        counts[int((v // width))] += 1
    return [{"lo": _r(k * width), "hi": _r((k + 1) * width), "n": counts[k]}
            for k in range(min(counts), max(counts) + 1)] if counts else []


def summarize(rows: List[Dict[str, Any]], group_by: Optional[str] = None,
              basis: str = "season") -> Dict[str, Any]:
    out: Dict[str, Any] = {"overall": _stats(rows),
                           "histogram": histogram(r["delta"] for r in rows if r["delta"] is not None),
                           "attributes": attribute_profile(rows)}
    if group_by:
        if group_by not in GROUP_BYS:
            raise ValueError(f"group_by must be one of {GROUP_BYS}")
        buckets: Dict[Any, Tuple[str, List[Dict[str, Any]]]] = {}
        for r in rows:
            for key, label in _group_keys(r, group_by, basis):
                buckets.setdefault(key, (label, []))[1].append(r)

        def sort_key(k):
            return (0, k) if isinstance(k, (int, float)) else (1, str(k))
        out["groups"] = [{"key": k, "label": lab, **_stats(rs)}
                         for k, (lab, rs) in sorted(buckets.items(), key=lambda kv: sort_key(kv[0]))]
    return out


def movers(rows: List[Dict[str, Any]], n: int = 25, by: str = "delta") -> Dict[str, Any]:
    if by not in ("delta", "z", "dovr_delta"):
        raise ValueError("by must be delta, z or dovr_delta")
    scored = [r for r in rows if r.get(by) is not None]
    scored.sort(key=lambda r: r[by])
    losers = scored[:n]
    gainers = list(reversed(scored[-n:])) if n else []
    # Biggest single-attribute moves among relevant attributes.
    singles: List[Tuple[float, Dict[str, Any], str]] = []
    for r in rows:
        if r.get("top_gain_attr"):
            singles.append((r["top_gain"], r, r["top_gain_attr"]))
        if r.get("top_loss_attr"):
            singles.append((r["top_loss"], r, r["top_loss_attr"]))
    singles.sort(key=lambda x: x[0])

    def single(x):
        return {**strip(x[1]), "attr": x[2], "attr_delta": x[0]}
    return {
        "by": by,
        "gainers": [strip(r) for r in gainers],
        "losers": [strip(r) for r in losers],
        "attr_gains": [single(x) for x in reversed(singles[-n:]) if x[0] > 0],
        "attr_losses": [single(x) for x in singles[:n] if x[0] < 0],
    }


def strip(r: Dict[str, Any]) -> Dict[str, Any]:
    """Row for JSON: without the per-attribute delta tuple."""
    return {k: v for k, v in r.items() if k != "deltas"}


def player_detail_attrs(r: Dict[str, Any]) -> List[Dict[str, Any]]:
    rel = set(relevant_cols(r.get("ptype")))
    return [{"attr": c[:-5], "delta": d, "relevant": c in rel}
            for c, d in zip(BASE_COLS, r.get("deltas") or ()) if d is not None]


SORTABLE = ("delta", "z", "raw_post", "raw_pre", "dovr_post", "dovr_delta", "age",
            "name", "top_gain", "top_loss", "season_level", "cur_level", "pot")


def sort_rows(rows: List[Dict[str, Any]], sort: str, desc: bool) -> List[Dict[str, Any]]:
    if sort not in SORTABLE:
        raise ValueError(f"sort must be one of {SORTABLE}")
    key = (lambda r: grade_index(r.get("pot"))) if sort == "pot" else (lambda r: r.get(sort))
    present = [r for r in rows if key(r) is not None]
    missing = [r for r in rows if key(r) is None]
    present.sort(key=key, reverse=desc)
    return present + missing


CSV_FIELDS = ("player_id", "name", "ptype", "pos", "age", "pot", "season_org", "season_org_kind", "season_level",
              "cur_org", "cur_org_kind", "cur_level", "retired", "raw_pre", "raw_post", "delta", "z",
              "cohort_mean", "dovr_pre", "dovr_post", "dovr_delta", "n_up", "n_down",
              "top_gain_attr", "top_gain", "top_loss_attr", "top_loss", "tags")


def to_csv(rows: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_FIELDS + tuple(c[:-5] for c in BASE_COLS))
    for r in rows:
        w.writerow([";".join(r[f]) if f == "tags" else ("" if r.get(f) is None else r.get(f))
                    for f in CSV_FIELDS] + ["" if d is None else d for d in (r.get("deltas") or ())])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Loading (database) and cache
# ---------------------------------------------------------------------------

_cache: Dict[int, Dict[str, Any]] = {}
_cache_lock = threading.Lock()


def _fingerprint(conn, league_year_id: int) -> Tuple:
    rows = conn.execute(text("""
        SELECT stage, COUNT(*) AS n, MAX(created_at) AS at
        FROM player_rating_snapshots
        WHERE league_year_id = :ly AND stage IN ('pre_progression', 'post_progression')
        GROUP BY stage ORDER BY stage
    """), {"ly": int(league_year_id)}).all()
    return tuple((str(s), int(n), str(at)) for s, n, at in rows)


def _load_stage(conn, league_year_id: int, stage: str) -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(text("""
        SELECT player_id, age, level, org_id, ptype, raw_ovr, displayovr, attrs
        FROM player_rating_snapshots WHERE league_year_id = :ly AND stage = :st
    """), {"ly": int(league_year_id), "st": stage}).mappings():
        d = dict(r)
        a = d.get("attrs")
        d["attrs"] = json.loads(a) if isinstance(a, (str, bytes)) else (a or {})
        out[int(d["player_id"])] = d
    return out


def _load_meta(conn, league_year_id: int, player_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    ly_row = conn.execute(text("SELECT league_year FROM league_years WHERE id = :ly"),
                          {"ly": int(league_year_id)}).first()
    if not ly_row:
        raise ValueError(f"league year {league_year_id} not found")
    year = int(ly_row[0])
    meta: Dict[int, Dict[str, Any]] = {int(p): {} for p in player_ids}
    orgs = {int(i): ab for i, ab in conn.execute(text("SELECT id, org_abbrev FROM organizations")).all()}

    for pid, fn, ln in conn.execute(text("SELECT id, firstName, lastName FROM simbbPlayers")).all():
        m = meta.get(int(pid))
        if m is not None:
            m["name"] = f"{fn or ''} {ln or ''}".strip()

    # Listed position in the season that just ended (one per player; any team).
    for pid, code in conn.execute(text("""
        SELECT player_id, MIN(position_code) FROM player_listed_position
        WHERE league_year_id = :ly GROUP BY player_id
    """), {"ly": int(league_year_id)}).all():
        m = meta.get(int(pid))
        if m is not None:
            m["pos"] = str(code).lower()

    # Contract in force during season `year` (latest one if several).
    for pid, org, lvl in conn.execute(text("""
        SELECT c.playerID, cts.orgID, c.current_level
        FROM contracts c
        JOIN (SELECT playerID, MAX(id) AS cid FROM contracts
              WHERE leagueYearSigned <= :y AND leagueYearSigned + years - 1 >= :y
              GROUP BY playerID) m ON m.cid = c.id
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = :y - c.leagueYearSigned + 1
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
    """), {"y": year}).all():
        m = meta.get(int(pid))
        if m is not None:
            m["season_org_id"] = int(org)
            m["season_org"] = orgs.get(int(org))
            m["season_level"] = int(lvl)

    # Current holder (live).
    for pid, org, lvl in conn.execute(text("""
        SELECT c.playerID, cts.orgID, c.current_level
        FROM contracts c
        JOIN (SELECT playerID, MAX(id) AS cid FROM contracts
              WHERE isActive = 1 AND isFinished = 0 GROUP BY playerID) m ON m.cid = c.id
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
    """)).all():
        m = meta.get(int(pid))
        if m is not None:
            m["cur_org_id"] = int(org)
            m["cur_org"] = orgs.get(int(org))
            m["cur_level"] = int(lvl)

    try:
        for pid, reason in conn.execute(text("SELECT player_id, reason FROM player_retirements")).all():
            m = meta.get(int(pid))
            if m is not None:
                m["retired"] = str(reason)
    except Exception:
        log.warning("progression_report: player_retirements unavailable")
    return meta


def build_dataset(conn, league_year_id: int) -> List[Dict[str, Any]]:
    pre = _load_stage(conn, league_year_id, "pre_progression")
    post = _load_stage(conn, league_year_id, "post_progression")
    ids = [pid for pid in post if pid in pre]
    meta = _load_meta(conn, league_year_id, ids)
    rows = [derive_row(pre[pid], post[pid], meta.get(pid, {})) for pid in ids]
    score_cohorts(rows)
    for r in rows:
        r["tags"] = tag_row(r)
    return rows


def get_dataset(conn, league_year_id: int) -> Dict[str, Any]:
    """Cached dataset: {rows, built_at, fingerprint, build_seconds}."""
    ly = int(league_year_id)
    fp = _fingerprint(conn, ly)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(ly)
        if hit and hit["fingerprint"] == fp and now - hit["built_at"] < CACHE_TTL:
            return hit
    t0 = time.monotonic()
    rows = build_dataset(conn, ly) if fp else []
    entry = {"rows": rows, "built_at": now, "fingerprint": fp,
             "build_seconds": round(time.monotonic() - t0, 2)}
    with _cache_lock:
        _cache[ly] = entry
    log.info("progression_report: built %d rows for league year %d in %.1fs",
             len(rows), ly, entry["build_seconds"])
    return entry


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------------------
# Endpoint bodies
# ---------------------------------------------------------------------------

def _meta_block(ds: Dict[str, Any], league_year_id: int) -> Dict[str, Any]:
    return {"league_year_id": int(league_year_id), "players": len(ds["rows"]),
            "built_at": ds["built_at"], "build_seconds": ds["build_seconds"],
            "stages": [{"stage": s, "players": n, "taken_at": at} for s, n, at in ds["fingerprint"]],
            "tag_rules": TAG_RULES, "group_bys": list(GROUP_BYS), "org_kinds": ORG_KINDS}


def report_summary(conn, league_year_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
    ds = get_dataset(conn, league_year_id)
    rows = filter_rows(ds["rows"], params)
    return {**_meta_block(ds, league_year_id), "matched": len(rows),
            **summarize(rows, params.get("group_by") or None, params.get("basis") or "season")}


def report_movers(conn, league_year_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
    ds = get_dataset(conn, league_year_id)
    rows = filter_rows(ds["rows"], params)
    n = int(_num(params, "n") or 25)
    return {**_meta_block(ds, league_year_id), "matched": len(rows),
            **movers(rows, max(1, min(n, 200)), params.get("by") or "delta")}


def report_players(conn, league_year_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
    ds = get_dataset(conn, league_year_id)
    rows = filter_rows(ds["rows"], params)
    rows = sort_rows(rows, params.get("sort") or "delta", str(params.get("dir") or "desc") != "asc")
    limit = int(_num(params, "limit") or 100)
    offset = int(_num(params, "offset") or 0)
    limit = max(1, min(limit, 2000))
    return {**_meta_block(ds, league_year_id), "matched": len(rows), "offset": offset, "limit": limit,
            "rows": [strip(r) for r in rows[offset:offset + limit]]}


def report_players_csv(conn, league_year_id: int, params: Dict[str, Any]) -> str:
    ds = get_dataset(conn, league_year_id)
    rows = filter_rows(ds["rows"], params)
    rows = sort_rows(rows, params.get("sort") or "delta", str(params.get("dir") or "desc") != "asc")
    return to_csv(rows)


def report_player(conn, league_year_id: int, player_id: int) -> Dict[str, Any]:
    ds = get_dataset(conn, league_year_id)
    for r in ds["rows"]:
        if r["player_id"] == int(player_id):
            return {"player": strip(r), "attributes": player_detail_attrs(r)}
    raise ValueError(f"player {player_id} has no snapshot pair for league year {league_year_id}")


def report_orgs(conn, league_year_id: int, basis: str = "season") -> Dict[str, Any]:
    """Org options for the selector: orgs that appear in the dataset."""
    ds = get_dataset(conn, league_year_id)
    oid_k, oab_k = _org_key(basis)
    seen: Dict[int, str] = {}
    for r in ds["rows"]:
        if r.get(oid_k) is not None:
            seen[r[oid_k]] = r.get(oab_k) or f"org {r[oid_k]}"
    return {"org_kinds": ORG_KINDS,
            "orgs": [{"id": k, "abbrev": v, "kind": org_kind(k)}
                     for k, v in sorted(seen.items(), key=lambda kv: kv[1] or "")]}
