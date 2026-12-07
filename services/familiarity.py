# services/familiarity.py
"""
Positional familiarity: a 0-100 score per player per defensive position that
decides how much of a fielding penalty he carries there.

Model (docs/position_familiarity.md has the full description):

  * Score. ``player_position_experience.familiarity``; one row per position a
    player has any points at. Nine positions: c fb sb tb ss lf cf rf p ("p" is
    fielding while pitching, not pitch quality). DH has no score.
  * Levels. Each league level has a *ready line* and a *cap*. Playing at a
    level can raise a score only to that level's cap; the penalty is the
    shortfall below that level's ready line.
  * Transfer. Effective familiarity at a position is the best of the player's
    own score there and a related position's score times a transfer factor.
    Learning starts from the effective value, not from zero.
  * Gains. Defensive innings (per subweek), the in-season practice position
    (weekly, a share of a starter's rate) and the camp position drill (flat).
    Younger players learn faster.
  * Decay. At end-season, positions idle for two or more seasons lose a
    percentage that grows with the gap, plus one flat point. Only the last
    active season is stored.
  * Penalty. shortfall x position severity x intensity, 0..1 per position. It
    never goes below 0: familiarity removes a penalty, it never adds a bonus.
    ``familiarity_intensity`` (league_config) is the admin dial; at 0 the
    system records everything and penalises nothing.

In-season practice also carries one attribute per player: weeks on it build a
fractional potential-grade step that end-season progression applies to that
attribute's die (player_engine.player_progression).

Resolution steps and where they run:
  per subweek   accrue_from_results        game_payload phase 2
  per week      run_weekly_practice        timestamp.advance_week
  end-season    practice_fractions         progress_all_players
                apply_decay                timestamp.end_regular_season
  preseason     apply_camp_drills          training_camp.apply_camp
  one time      backfill                   admin endpoint / job
Each run-once step claims a row in ``familiarity_runs``.
"""
import json
import logging
import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import text

from player_engine.constants import ALL_ABILITIES, PITCH_SLOTS
from services.league_config import get_league_config, cfg_float

log = logging.getLogger("app")

POSITIONS: Tuple[str, ...] = ("c", "fb", "sb", "tb", "ss", "lf", "cf", "rf", "p")
FIELD_POSITIONS: Tuple[str, ...] = POSITIONS[:-1]
POSITION_LABELS = {"c": "C", "fb": "1B", "sb": "2B", "tb": "3B", "ss": "SS",
                   "lf": "LF", "cf": "CF", "rf": "RF", "p": "P"}
MIN_PRACTICE_LEVEL = 3          # college and up, same as training camp
WBC_LEVEL = 99
NO_ACCRUAL_GAME_TYPES = {"allstar", "wbc"}

# (ready line, cap from play, full-time games in a season) per league level.
LEVEL_DEFAULTS: Dict[int, Tuple[float, float, float]] = {
    1: (0, 30, 0),      # high school: no games simulated, no penalty
    2: (0, 30, 0),      # international amateur
    3: (25, 55, 56),    # college
    4: (40, 60, 120),
    5: (45, 65, 120),   # A
    6: (50, 72, 120),   # High-A
    7: (58, 80, 120),   # AA
    8: (66, 90, 120),   # AAA
    9: (75, 100, 162),  # MLB
}

# How hard an unready player is hit, by position (1.0 = full).
SEVERITY: Dict[str, float] = {
    "c": 1.0, "ss": 0.9, "cf": 0.85, "sb": 0.8, "tb": 0.8,
    "rf": 0.65, "lf": 0.6, "p": 0.6, "fb": 0.5,
}

# TRANSFER[from][to]: share of a score at ``from`` that counts at ``to``.
# These are the defaults; any cell can be overridden from the admin panel
# (league_config key ``familiarity_transfer_{from}_{to}``) and Settings.transfer
# holds the matrix in force.
TRANSFER: Dict[str, Dict[str, float]] = {
    "c":  {"fb": 0.50, "tb": 0.30, "sb": 0.20, "ss": 0.15, "lf": 0.25, "cf": 0.15, "rf": 0.25, "p": 0.15},
    "fb": {"c": 0.10, "sb": 0.35, "tb": 0.45, "ss": 0.25, "lf": 0.45, "cf": 0.25, "rf": 0.40, "p": 0.15},
    "sb": {"c": 0.10, "fb": 0.75, "tb": 0.75, "ss": 0.80, "lf": 0.50, "cf": 0.45, "rf": 0.45, "p": 0.20},
    "tb": {"c": 0.10, "fb": 0.80, "sb": 0.70, "ss": 0.65, "lf": 0.50, "cf": 0.35, "rf": 0.50, "p": 0.20},
    "ss": {"c": 0.10, "fb": 0.75, "sb": 0.85, "tb": 0.75, "lf": 0.55, "cf": 0.50, "rf": 0.55, "p": 0.20},
    "lf": {"c": 0.05, "fb": 0.55, "sb": 0.30, "tb": 0.30, "ss": 0.25, "cf": 0.70, "rf": 0.90, "p": 0.15},
    "cf": {"c": 0.05, "fb": 0.55, "sb": 0.40, "tb": 0.35, "ss": 0.35, "lf": 0.90, "rf": 0.90, "p": 0.15},
    "rf": {"c": 0.05, "fb": 0.55, "sb": 0.30, "tb": 0.35, "ss": 0.25, "lf": 0.90, "cf": 0.70, "p": 0.15},
    "p":  {"c": 0.05, "fb": 0.30, "sb": 0.20, "tb": 0.25, "ss": 0.20, "lf": 0.25, "cf": 0.20, "rf": 0.25},
}

# Learning speed by age: (oldest age the multiplier applies to, multiplier).
AGE_MULTS: Tuple[Tuple[int, float], ...] = ((22, 1.25), (27, 1.0), (31, 0.75), (999, 0.5))

# Yearly loss by seasons idle (idle 0 or 1: none), plus DECAY_FLAT points.
DECAY_PCT: Dict[int, float] = {2: 0.05, 3: 0.08, 4: 0.10, 5: 0.12}
DECAY_PCT_MAX = 0.15            # 6 or more idle seasons
DECAY_FLAT = 1.0

SEASON_CLOSURE = 0.90           # share of the gap to the cap a full-time season closes
PITCHER_UNITS_PER_SEASON = 45.0  # a pitcher's season in units of (1 + innings/9) per appearance
ACTIVE_MIN_GAME_EQ = 0.5        # field innings in a subweek that count as "played" for decay

# Amateur (synthetic) experience: primary-position weights. High school
# players tend toward the premium positions but are not limited to them.
HS_PRIMARY_WEIGHTS: Dict[str, float] = {
    "ss": 0.30, "cf": 0.22, "c": 0.15, "tb": 0.09, "sb": 0.08, "rf": 0.06, "fb": 0.05, "lf": 0.05,
}
HS_PITCHER_SECONDARY_WEIGHTS: Dict[str, float] = {
    "ss": 0.25, "cf": 0.20, "fb": 0.15, "rf": 0.10, "tb": 0.10, "lf": 0.10, "sb": 0.05, "c": 0.05,
}
HS_PRIMARY_RANGE = (20.0, 30.0)
HS_SECONDARY_RANGE = (6.0, 15.0)
HS_PITCH_RANGE = (5.0, 12.0)

TIERS = ("Unfamiliar", "Learning", "Capable", "Proficient")

# Abilities an automatic practice pick may choose, by player type.
_PITCHER_ABILITIES = ("pthrowpower", "pgencontrol", "psequencing", "pendurance", "pickoff")
_POSITION_ABILITIES = ("contact", "power", "eye", "discipline", "speed", "fieldreact",
                       "fieldcatch", "fieldspot", "throwacc", "throwpower", "baserunning",
                       "basereaction")
_GRADE_ORDER = ["N", "F", "D-", "D", "D+", "C-", "C", "C+", "B-", "B", "B+", "A-", "A", "A+"]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass
class LevelCfg:
    line: float
    cap: float
    games: float


@dataclass
class Settings:
    intensity: float = 0.0
    intensity_by_level: Dict[int, float] = field(default_factory=dict)
    levels: Dict[int, LevelCfg] = field(default_factory=dict)
    practice_share: float = 0.25
    camp_points: float = 12.0
    lineup_weight: float = 0.25
    practice_attr_steps: float = 1.0
    transfer: Dict[str, Dict[str, float]] = field(
        default_factory=lambda: {src: dict(row) for src, row in TRANSFER.items()})

    def level(self, level: Optional[int]) -> LevelCfg:
        lv = self.levels.get(int(level)) if level is not None else None
        if lv:
            return lv
        if level is not None and int(level) >= 9:        # WBC and anything above MLB
            return self.levels[9]
        return LevelCfg(0.0, 0.0, 0.0)

    def intensity_for(self, level: Optional[int]) -> float:
        if level is not None and int(level) in self.intensity_by_level:
            return self.intensity_by_level[int(level)]
        return self.intensity

    @property
    def any_penalty(self) -> bool:
        return self.intensity > 0 or any(v > 0 for v in self.intensity_by_level.values())


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def settings_from_config(cfg: Dict[str, Any]) -> Settings:
    s = Settings(
        intensity=_clamp01(cfg_float(cfg, "familiarity_intensity", 0.0)),
        practice_share=max(0.0, cfg_float(cfg, "familiarity_practice_share", 0.25)),
        camp_points=max(0.0, cfg_float(cfg, "familiarity_camp_points", 12.0)),
        lineup_weight=_clamp01(cfg_float(cfg, "familiarity_lineup_weight", 0.25)),
        practice_attr_steps=max(0.0, cfg_float(cfg, "practice_attr_steps", 1.0)),
    )
    for lvl, (line, cap, games) in LEVEL_DEFAULTS.items():
        cap_v = max(0.0, min(100.0, cfg_float(cfg, f"familiarity_cap_{lvl}", cap)))
        line_v = max(0.0, min(cap_v if cap_v else 100.0, cfg_float(cfg, f"familiarity_line_{lvl}", line)))
        s.levels[lvl] = LevelCfg(line_v, cap_v, max(0.0, cfg_float(cfg, f"familiarity_games_{lvl}", games)))
        raw = cfg.get(f"familiarity_intensity_{lvl}")
        if raw not in (None, ""):
            try:
                s.intensity_by_level[lvl] = _clamp01(float(raw))
            except (TypeError, ValueError):
                pass
    for src in POSITIONS:
        for dst in POSITIONS:
            if src == dst:
                continue
            raw = cfg.get(transfer_key(src, dst))
            if raw not in (None, ""):
                try:
                    s.transfer[src][dst] = _clamp01(float(raw))
                except (TypeError, ValueError):
                    pass
    return s


def transfer_key(src: str, dst: str) -> str:
    return f"familiarity_transfer_{src}_{dst}"


def load_settings(conn) -> Settings:
    return settings_from_config(get_league_config(conn))


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def age_mult(age: Optional[int]) -> float:
    a = int(age) if age is not None else 25
    for limit, mult in AGE_MULTS:
        if a <= limit:
            return mult
    return AGE_MULTS[-1][1]


def effective(own: Dict[str, float],
              transfer: Optional[Dict[str, Dict[str, float]]] = None) -> Dict[str, float]:
    """Effective familiarity at every position: own score or the best
    transferred score, whichever is higher. ``transfer`` is the matrix in
    force (Settings.transfer); None means the code defaults."""
    matrix = TRANSFER if transfer is None else transfer
    out: Dict[str, float] = {}
    for pos in POSITIONS:
        best = float(own.get(pos, 0.0) or 0.0)
        for src, score in own.items():
            if src == pos or not score:
                continue
            t = matrix.get(src, {}).get(pos, 0.0)
            if t and score * t > best:
                best = score * t
        out[pos] = best
    return out


def gain(current: float, cap: float, game_eq: float, season_games: float, age: Optional[int]) -> float:
    """Score after ``game_eq`` game-equivalents at a level. Diminishing
    returns toward the level's cap: a full-time season closes SEASON_CLOSURE
    of the gap. A score already at or above the cap is unchanged."""
    if cap <= 0 or season_games <= 0 or game_eq <= 0 or current >= cap:
        return current
    k = -math.log(1.0 - SEASON_CLOSURE) / season_games
    return cap - (cap - current) * math.exp(-k * game_eq * age_mult(age))


def shortfall(eff: float, line: float) -> float:
    if line <= 0:
        return 0.0
    return max(0.0, min(1.0, (line - eff) / line))


def penalties(own: Dict[str, float], level: Optional[int], s: Settings) -> Dict[str, float]:
    """{position: penalty 0..1} at ``level``. 0 = plays to his attributes,
    1 = the full unfamiliarity effect. Never negative. DH is always 0."""
    out = {pos: 0.0 for pos in POSITIONS}
    out["dh"] = 0.0
    intensity = s.intensity_for(level)
    line = s.level(level).line
    if intensity <= 0 or line <= 0:
        return out
    eff = effective(own, s.transfer)
    for pos in POSITIONS:
        out[pos] = round(shortfall(eff[pos], line) * SEVERITY[pos] * intensity, 4)
    return out


def xp_mod_from_penalty(pen: Dict[str, float], lineup_weight: float) -> Dict[str, float]:
    """Rating multiplier offset (<= 0) the auto-lineup uses for each position."""
    return {pos: (-float(v) * lineup_weight if v else 0.0) for pos, v in pen.items()}


def decay_value(value: float, idle_seasons: int) -> float:
    """Score after one end-season with ``idle_seasons`` since it was active."""
    if idle_seasons < 2 or value <= 0:
        return value
    pct = DECAY_PCT.get(int(idle_seasons), DECAY_PCT_MAX)
    return max(0.0, round(value * (1.0 - pct) - DECAY_FLAT, 2))


def tier(eff: float, level: Optional[int], s: Settings) -> str:
    """Readiness tier against the player's level (college line below it)."""
    line = s.level(level).line or s.levels[3].line or 25.0
    r = eff / line if line > 0 else 1.0
    if r >= 1.0:
        return TIERS[3]
    if r >= 0.75:
        return TIERS[2]
    if r >= 0.40:
        return TIERS[1]
    return TIERS[0]


def _weighted_pick(rng: random.Random, weights: Dict[str, float]) -> str:
    keys = list(weights)
    return rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]


def synth_amateur(player_id: int, ptype: Optional[str], listed: Optional[str] = None) -> Dict[str, float]:
    """Synthetic pre-college experience, reproducible per player. Position
    players tend toward SS / CF / C; pitchers get "p" and usually a field
    position. ``listed`` (the player's best-rated position, when known)
    triples that position's weight."""
    rng = random.Random(f"fam:{int(player_id)}")
    is_pitcher = (ptype or "").strip().lower() == "pitcher"
    out: Dict[str, float] = {}
    if is_pitcher:
        out["p"] = round(rng.uniform(*HS_PRIMARY_RANGE), 2)
        if rng.random() < 0.60:
            out[_weighted_pick(rng, HS_PITCHER_SECONDARY_WEIGHTS)] = round(rng.uniform(*HS_SECONDARY_RANGE), 2)
        return out
    weights = dict(HS_PRIMARY_WEIGHTS)
    if listed in weights:
        weights[listed] *= 3.0
    primary = _weighted_pick(rng, weights)
    out[primary] = round(rng.uniform(*HS_PRIMARY_RANGE), 2)
    if rng.random() < 0.70:
        rest = {k: v for k, v in HS_PRIMARY_WEIGHTS.items() if k != primary}
        out[_weighted_pick(rng, rest)] = round(rng.uniform(*HS_SECONDARY_RANGE), 2)
    if rng.random() < 0.15:
        out["p"] = round(rng.uniform(*HS_PITCH_RANGE), 2)
    return out


def seed_from_usage(usage: Dict[str, float], cap: float) -> Dict[str, float]:
    """Backfill rule: the most-played position is seeded at ``cap``; the
    others at cap x sqrt(their share of the top position's time)."""
    used = {p: float(v) for p, v in usage.items() if p in POSITIONS and v and v > 0}
    if not used or cap <= 0:
        return {}
    top = max(used.values())
    return {p: round(cap * math.sqrt(v / top), 2) for p, v in used.items()}


def listed_to_position(listed: Optional[str], ptype: Optional[str]) -> Optional[str]:
    code = (listed or "").strip().lower()
    if code in ("sp", "rp", "p"):
        return "p"
    if code in FIELD_POSITIONS:
        return code
    if (ptype or "").strip().lower() == "pitcher":
        return "p"
    return None


def default_practice_attr(ptype: Optional[str], pots: Dict[str, Any],
                          player_id: int = 0) -> Optional[str]:
    """Automatic practice attribute: the best potential grade among the
    abilities that matter for the player's type. Ties are broken by a pick
    that is fixed per player, so automatic picks are spread across skills."""
    pool = _PITCHER_ABILITIES if (ptype or "").strip().lower() == "pitcher" else _POSITION_ABILITIES
    graded = [(a, _GRADE_ORDER.index(pots.get(f"{a}_pot")) if pots.get(f"{a}_pot") in _GRADE_ORDER else -1)
              for a in pool]
    top = max(idx for _a, idx in graded)
    best = [a for a, idx in graded if idx == top]
    return random.Random(f"practice:{int(player_id)}").choice(best)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

_INSTALLED = False


def is_installed(conn) -> bool:
    """True once migrations/season2_position_familiarity.sql has been applied."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        n = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'player_position_experience'
              AND COLUMN_NAME = 'familiarity'
        """)).scalar()
        t = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN
                  ('player_practice', 'player_practice_attr_weeks', 'familiarity_runs')
        """)).scalar()
    except Exception:
        return False
    _INSTALLED = bool(n) and int(t or 0) == 3
    return _INSTALLED


def _chunks(seq: Sequence[int], size: int = 1000) -> Iterable[Sequence[int]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _ids(chunk: Sequence[int]) -> str:
    return ",".join(str(int(x)) for x in chunk)


def league_year_info(conn, league_year_id: int) -> Tuple[int, int]:
    """(league year number, weeks in season)."""
    row = conn.execute(text(
        "SELECT league_year, weeks_in_season FROM league_years WHERE id = :ly"
    ), {"ly": int(league_year_id)}).first()
    if not row:
        raise ValueError(f"league_years has no id {league_year_id}")
    return int(row[0]), int(row[1] or 52)


def claim_run(conn, run_key: str) -> bool:
    """Idempotency claim: True the first time a key is seen."""
    return conn.execute(text(
        "INSERT IGNORE INTO familiarity_runs (run_key) VALUES (:k)"
    ), {"k": run_key}).rowcount == 1


def _finish_run(conn, run_key: str, summary: Dict[str, Any]) -> None:
    conn.execute(text("UPDATE familiarity_runs SET summary = :s WHERE run_key = :k"),
                 {"k": run_key, "s": json.dumps(summary, default=str)})


def load_own(conn, player_ids: Iterable[int]) -> Dict[int, Dict[str, float]]:
    """{player_id: {position: familiarity}} for rows with any points."""
    pids = sorted({int(p) for p in player_ids})
    out: Dict[int, Dict[str, float]] = {}
    for chunk in _chunks(pids):
        for pid, pos, fam in conn.execute(text(f"""
            SELECT player_id, position_code, familiarity FROM player_position_experience
            WHERE player_id IN ({_ids(chunk)})
        """)).all():
            if pos in POSITIONS:
                out.setdefault(int(pid), {})[pos] = float(fam or 0.0)
    return out


def load_levels(conn, player_ids: Iterable[int]) -> Dict[int, Tuple[int, int]]:
    """{player_id: (level, holder org)} from active contracts."""
    pids = sorted({int(p) for p in player_ids})
    out: Dict[int, Tuple[int, int]] = {}
    for chunk in _chunks(pids):
        for pid, org, lvl in conn.execute(text(f"""
            SELECT c.playerID, cts.orgID, c.current_level
            FROM contracts c
            JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
            JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
            WHERE c.isFinished = 0 AND c.playerID IN ({_ids(chunk)})
        """)).all():
            pid = int(pid)
            if pid not in out or int(lvl) > out[pid][0]:
                out[pid] = (int(lvl), int(org))
    return out


def _load_ages(conn, player_ids: Iterable[int]) -> Dict[int, int]:
    pids = sorted({int(p) for p in player_ids})
    out: Dict[int, int] = {}
    for chunk in _chunks(pids):
        for pid, age in conn.execute(text(
            f"SELECT id, age FROM simbbPlayers WHERE id IN ({_ids(chunk)})"
        )).all():
            out[int(pid)] = int(age or 25)
    return out


_UPSERT = text("""
    INSERT INTO player_position_experience (player_id, position_code, familiarity, last_active_year)
    VALUES (:pid, :pos, :fam, :year)
    ON DUPLICATE KEY UPDATE
        familiarity = VALUES(familiarity),
        last_active_year = COALESCE(VALUES(last_active_year), last_active_year)
""")


def _write_rows(conn, rows: List[Dict[str, Any]]) -> int:
    for i in range(0, len(rows), 2000):
        conn.execute(_UPSERT, rows[i:i + 2000])
    return len(rows)


def apply_credits(conn, credits: Dict[int, Dict[str, float]], level_by_pid: Dict[int, int],
                  year: int, s: Settings, active: Optional[Set[Tuple[int, str]]] = None) -> int:
    """Apply game-equivalent credits. ``credits``: {player: {position: game_eq}}
    at the player's level. ``active``: (player, position) pairs that count as
    played this season for decay (None = all of them). Returns rows written."""
    if not credits:
        return 0
    pids = list(credits)
    own_all = load_own(conn, pids)
    ages = _load_ages(conn, pids)
    rows: List[Dict[str, Any]] = []
    for pid, by_pos in credits.items():
        lv = s.level(level_by_pid.get(pid))
        own = own_all.get(pid, {})
        eff = effective(own, s.transfer)
        for pos, game_eq in by_pos.items():
            if pos not in POSITIONS:
                continue
            is_active = active is None or (pid, pos) in active
            base = eff[pos]                       # learning starts from the transferred value
            new = gain(base, lv.cap, game_eq, lv.games, ages.get(pid))
            have = own.get(pos)
            if new > (have or 0.0) + 1e-9 or (is_active and (have is not None or new > 0)):
                rows.append({"pid": pid, "pos": pos, "fam": round(max(new, have or 0.0), 2),
                             "year": int(year) if is_active else None})
    return _write_rows(conn, rows)


# ---------------------------------------------------------------------------
# Per subweek: experience from games
# ---------------------------------------------------------------------------

def credits_from_results(results: List[Dict[str, Any]], lv: LevelCfg,
                         game_type_by_id: Optional[Dict[int, str]] = None
                         ) -> Tuple[Dict[int, Dict[str, float]], Set[Tuple[int, str]]]:
    """Game-equivalent credit per (player, position) from engine results.
    Field positions: innings / 9. Pitcher: (1 + innings / 9) per appearance,
    scaled so a full season of starting or relieving is about one season.
    Innings come from the engine's ``outs`` (outs / 3) when present; older
    engine builds only send whole ``innings``."""
    from services.stat_accumulator import _FIELDING_POS_NORMALIZE
    game_type_by_id = game_type_by_id or {}
    credits: Dict[int, Dict[str, float]] = {}
    active: Set[Tuple[int, str]] = set()
    for game_result in results or []:
        nested = game_result.get("result") or {}
        stats = game_result.get("stats") or nested.get("stats")
        if not stats:
            continue
        game_id = game_result.get("game_id") or nested.get("game_id")
        if game_id is not None and game_type_by_id.get(int(game_id), "regular") in NO_ACCRUAL_GAME_TYPES:
            continue
        for key, f in (stats.get("fielders") or {}).items():
            try:
                if "_" in key:
                    pid_part, pos_part = key.rsplit("_", 1)
                else:
                    pid_part, pos_part = key, str(f.get("position_code", ""))
                pid = int(pid_part)
                pos = _FIELDING_POS_NORMALIZE.get(pos_part.lower(), pos_part.lower())
                if pos not in POSITIONS:
                    continue
                if f.get("outs") is not None:
                    innings = max(0, int(f.get("outs") or 0)) / 3.0
                else:
                    innings = max(0, int(f.get("innings", 0) or 0))
            except (TypeError, ValueError, AttributeError):
                continue
            if pos == "p":
                game_eq = (1.0 + innings / 9.0) * lv.games / PITCHER_UNITS_PER_SEASON
                active.add((pid, pos))
            else:
                game_eq = innings / 9.0
                if game_eq >= ACTIVE_MIN_GAME_EQ:
                    active.add((pid, pos))
            if game_eq > 0:
                by_pos = credits.setdefault(pid, {})
                by_pos[pos] = by_pos.get(pos, 0.0) + game_eq
    return credits, active


def accrue_from_results(conn, results: List[Dict[str, Any]], league_year_id: int, level: int,
                        game_type_by_id: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    """Credit one level's subweek of games. All-Star and WBC games earn nothing."""
    if not is_installed(conn):
        return {"skipped": "not installed"}
    s = load_settings(conn)
    lv = s.levels.get(int(level))
    if not lv or lv.games <= 0 or lv.cap <= 0:
        return {"skipped": f"level {level} earns no familiarity"}
    credits, active = credits_from_results(results, lv, game_type_by_id)
    if not credits:
        return {"players": 0, "rows": 0}
    year, _weeks = league_year_info(conn, league_year_id)
    rows = apply_credits(conn, credits, {pid: int(level) for pid in credits}, year, s, active)
    return {"players": len(credits), "rows": rows}


# ---------------------------------------------------------------------------
# Per week: in-season practice
# ---------------------------------------------------------------------------

def _resolve_practice_defaults(conn, league_year_id: int, need: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fill the gaps in players' standing assignments. A pick made by the
    player's current org is kept. Otherwise: position = that org's camp
    drill, else his listed position; attribute = that org's camp focus,
    else the best potential grade for his player type."""
    pids = [r["pid"] for r in need]
    listed: Dict[int, str] = {}
    focus: Dict[int, Tuple[int, str]] = {}
    pots: Dict[int, Dict[str, Any]] = {}
    pot_cols = ", ".join(f"{a}_pot" for a in ALL_ABILITIES)
    for chunk in _chunks(pids):
        ids = _ids(chunk)
        for pid, pos, src in conn.execute(text(f"""
            SELECT player_id, position_code, source FROM player_listed_position
            WHERE league_year_id = :ly AND player_id IN ({ids})
        """), {"ly": int(league_year_id)}).all():
            if int(pid) not in listed or src == "override":
                listed[int(pid)] = pos
        for pid, org, attr in conn.execute(text(f"""
            SELECT player_id, org_id, attr FROM training_camp_focus
            WHERE league_year_id = :ly AND player_id IN ({ids})
        """), {"ly": int(league_year_id)}).all():
            focus[int(pid)] = (int(org), attr)
        for row in conn.execute(text(
            f"SELECT id, {pot_cols} FROM simbbPlayers WHERE id IN ({ids})"
        )).mappings().all():
            pots[int(row["id"])] = dict(row)
    own_all = load_own(conn, pids)
    out = []
    for r in need:
        pid = r["pid"]
        same_org = r["pp_org"] is not None and int(r["pp_org"]) == r["org"]
        # A pick the current org already made is kept; only gaps are filled.
        pos = r["position_code"] if same_org and r["position_code"] in POSITIONS else None
        if pos is None:
            pos = (r["camp_position"] if same_org and r["camp_position"] in POSITIONS
                   else listed_to_position(listed.get(pid), r["ptype"]))
        if pos is None and own_all.get(pid):      # listed at DH: his most familiar position
            pos = max(own_all[pid], key=own_all[pid].get)
        attr = r["attr"] if same_org and r["attr"] else None
        if attr is None:
            f = focus.get(pid)
            attr = (f[1] if f and f[0] == r["org"]
                    else default_practice_attr(r["ptype"], pots.get(pid, {}), pid))
        out.append({"pid": pid, "ly": int(league_year_id), "org": r["org"], "pos": pos, "attr": attr})
    return out


def run_weekly_practice(conn, league_year_id: int, week: int) -> Dict[str, Any]:
    """Resolve one regular-season week of practice for every rostered player
    at college level or above: one week of credit on his practice attribute
    and a share of a starter's week at his practice position. Injured players
    earn nothing. Once per (league year, week)."""
    if not is_installed(conn):
        return {"skipped": "not installed"}
    year, weeks_in_season = league_year_info(conn, league_year_id)
    week = int(week)
    if week < 1 or week > weeks_in_season:
        return {"skipped": f"week {week} is outside the regular season"}
    key = f"practice:{int(league_year_id)}:{week}"
    if not claim_run(conn, key):
        return {"already_ran": True, "run_key": key}
    s = load_settings(conn)

    players: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(text("""
        SELECT c.playerID AS pid, cts.orgID AS org, c.current_level AS lvl, p.ptype,
               pp.player_id AS pp_pid, pp.org_id AS pp_org, pp.position_code, pp.attr,
               pp.camp_position, pp.source,
               (COALESCE(pis.status, 'healthy') = 'injured') AS injured
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN simbbPlayers p ON p.id = c.playerID
        LEFT JOIN player_practice pp ON pp.player_id = p.id AND pp.league_year_id = :ly
        LEFT JOIN player_injury_state pis ON pis.player_id = p.id
        WHERE c.isFinished = 0 AND c.current_level >= :lvl
    """), {"ly": int(league_year_id), "lvl": MIN_PRACTICE_LEVEL}).mappings().all():
        d = dict(r)
        d["pid"], d["org"], d["lvl"] = int(d["pid"]), int(d["org"]), int(d["lvl"])
        if d["pid"] not in players or d["lvl"] > players[d["pid"]]["lvl"]:
            players[d["pid"]] = d

    # Players without a standing assignment from their current org get the
    # automatic one (new arrivals, traded players, anyone never set).
    need = [d for d in players.values()
            if d["pp_pid"] is None or d["pp_org"] is None or int(d["pp_org"]) != d["org"]
            or d["position_code"] is None or d["attr"] is None]
    defaults = _resolve_practice_defaults(conn, league_year_id, need) if need else []
    for i in range(0, len(defaults), 2000):
        conn.execute(text("""
            INSERT INTO player_practice (player_id, league_year_id, org_id, position_code, attr, source)
            VALUES (:pid, :ly, :org, :pos, :attr, 'auto')
            ON DUPLICATE KEY UPDATE
                source = IF(org_id <=> VALUES(org_id), source, 'auto'),
                set_by = IF(org_id <=> VALUES(org_id), set_by, NULL),
                camp_position = IF(org_id <=> VALUES(org_id), camp_position, NULL),
                org_id = VALUES(org_id), position_code = VALUES(position_code), attr = VALUES(attr)
        """), defaults[i:i + 2000])
    for d in defaults:
        players[d["pid"]]["position_code"], players[d["pid"]]["attr"] = d["pos"], d["attr"]

    attr_rows: List[Dict[str, Any]] = []
    credits: Dict[int, Dict[str, float]] = {}
    levels: Dict[int, int] = {}
    injured = 0
    for pid, d in players.items():
        if d["injured"]:
            injured += 1
            continue
        if d["attr"]:
            attr_rows.append({"pid": pid, "ly": int(league_year_id), "attr": d["attr"]})
        pos = d["position_code"]
        lv = s.level(d["lvl"])
        if pos in POSITIONS and lv.games > 0:
            credits[pid] = {pos: s.practice_share * lv.games / weeks_in_season}
            levels[pid] = d["lvl"]
    for i in range(0, len(attr_rows), 2000):
        conn.execute(text("""
            INSERT INTO player_practice_attr_weeks (player_id, league_year_id, attr, weeks)
            VALUES (:pid, :ly, :attr, 1)
            ON DUPLICATE KEY UPDATE weeks = weeks + 1
        """), attr_rows[i:i + 2000])
    rows = apply_credits(conn, credits, levels, year, s, active=None)

    summary = {"league_year_id": int(league_year_id), "week": week, "players": len(players),
               "defaults_assigned": len(defaults), "attr_credits": len(attr_rows),
               "position_credits": len(credits), "familiarity_rows": rows, "injured_skipped": injured}
    _finish_run(conn, key, summary)
    log.info("weekly practice %s: %s", key, summary)
    return summary


def practice_fractions(conn, league_year_id: int) -> Dict[int, Dict[str, float]]:
    """{player: {attr: grade steps}} earned by in-season attribute practice in
    ``league_year_id``: weeks on the attribute / weeks in the season, times
    ``practice_attr_steps``. Empty when the tables are not installed."""
    try:
        if not is_installed(conn):
            return {}
        _year, weeks_in_season = league_year_info(conn, league_year_id)
        steps = load_settings(conn).practice_attr_steps
        rows = conn.execute(text("""
            SELECT player_id, attr, weeks FROM player_practice_attr_weeks
            WHERE league_year_id = :ly AND weeks > 0
        """), {"ly": int(league_year_id)}).all()
    except Exception:
        log.exception("practice_fractions failed; progression runs without practice credit")
        return {}
    out: Dict[int, Dict[str, float]] = {}
    if steps <= 0:
        return out
    for pid, attr, weeks in rows:
        frac = min(1.0, float(weeks) / max(1, weeks_in_season)) * steps
        if frac > 0:
            out.setdefault(int(pid), {})[str(attr)] = frac
    return out


# ---------------------------------------------------------------------------
# Preseason: camp position drill
# ---------------------------------------------------------------------------

def apply_camp_drills(conn, league_year_id: int) -> Dict[str, Any]:
    """Grant the camp position drill for the season about to be played: a
    flat chunk of familiarity (scaled by age) at the drilled position, up to
    the cap of the player's level. Only if the org that set it still holds
    the player. Once per league year; called from training_camp.apply_camp."""
    if not is_installed(conn):
        return {"skipped": "not installed"}
    key = f"camp_drill:{int(league_year_id)}"
    if not claim_run(conn, key):
        return {"already_ran": True, "run_key": key}
    s = load_settings(conn)
    year, _weeks = league_year_info(conn, league_year_id)
    picks = conn.execute(text("""
        SELECT player_id, org_id, camp_position FROM player_practice
        WHERE league_year_id = :ly AND camp_position IS NOT NULL
    """), {"ly": int(league_year_id)}).all()
    pids = [int(r[0]) for r in picks]
    holders = load_levels(conn, pids)
    own_all = load_own(conn, pids)
    ages = _load_ages(conn, pids)
    rows: List[Dict[str, Any]] = []
    skipped = 0
    for pid, org, pos in picks:
        pid = int(pid)
        h = holders.get(pid)
        if pos not in POSITIONS or not h or org is None or h[1] != int(org) or h[0] < MIN_PRACTICE_LEVEL:
            skipped += 1
            continue
        cap = s.level(h[0]).cap
        own = own_all.get(pid, {})
        base = effective(own, s.transfer)[pos]
        new = base if base >= cap else min(cap, base + s.camp_points * age_mult(ages.get(pid)))
        rows.append({"pid": pid, "pos": pos, "fam": round(max(new, own.get(pos, 0.0)), 2), "year": year})
    _write_rows(conn, rows)
    summary = {"league_year_id": int(league_year_id), "drills": len(picks),
               "applied": len(rows), "skipped": skipped}
    _finish_run(conn, key, summary)
    log.info("camp position drills %s: %s", key, summary)
    return summary


# ---------------------------------------------------------------------------
# End-season: decay
# ---------------------------------------------------------------------------

def apply_decay(conn, league_year_id: int) -> Dict[str, Any]:
    """End-season decay for the season that just ended. A position last
    active in that season or the one before is untouched; older ones lose a
    percentage by seasons idle plus a flat point. Once per league year."""
    if not is_installed(conn):
        return {"skipped": "not installed"}
    year, _weeks = league_year_info(conn, league_year_id)
    key = f"decay:{year}"
    if not claim_run(conn, key):
        return {"already_ran": True, "run_key": key}
    # Rows with no recorded season start their clock now.
    started = conn.execute(text("""
        UPDATE player_position_experience SET last_active_year = :y
        WHERE last_active_year IS NULL AND familiarity > 0
    """), {"y": year}).rowcount
    whens = " ".join(f"WHEN {idle} THEN {pct}" for idle, pct in sorted(DECAY_PCT.items()))
    decayed = conn.execute(text(f"""
        UPDATE player_position_experience
        SET familiarity = GREATEST(0, ROUND(
                familiarity * (1 - CASE (:y - last_active_year) {whens} ELSE {DECAY_PCT_MAX} END)
                - {DECAY_FLAT}, 2))
        WHERE familiarity > 0 AND last_active_year IS NOT NULL AND (:y - last_active_year) >= 2
    """), {"y": year}).rowcount
    summary = {"year": year, "rows_decayed": int(decayed), "clocks_started": int(started)}
    _finish_run(conn, key, summary)
    log.info("familiarity decay %s: %s", key, summary)
    return summary


# ---------------------------------------------------------------------------
# New amateurs and the one-time backfill
# ---------------------------------------------------------------------------

def seed_amateurs(conn, player_ids: Iterable[int], year: Optional[int] = None) -> int:
    """Synthetic experience for newly generated players (HS / INTAM classes,
    college walk-ons). Players who already have rows are left alone."""
    if not is_installed(conn):
        return 0
    pids = sorted({int(p) for p in player_ids})
    if not pids:
        return 0
    have = set(load_own(conn, pids))
    rows: List[Dict[str, Any]] = []
    for chunk in _chunks([p for p in pids if p not in have]):
        for pid, ptype in conn.execute(text(
            f"SELECT id, ptype FROM simbbPlayers WHERE id IN ({_ids(chunk)})"
        )).all():
            for pos, fam in synth_amateur(int(pid), ptype).items():
                rows.append({"pid": int(pid), "pos": pos, "fam": fam, "year": year})
    return _write_rows(conn, rows)


def backfill(conn, force: bool = False) -> Dict[str, Any]:
    """One-time seeding of every player's familiarity.

      1. Players with recorded fielding time: the position they played most
         is seeded at the cap of the level they played it at; their other
         positions at cap x sqrt(share of the top position's time).
      2. Rostered players (college and up) with no recorded time: their
         listed position at their level's ready line.
      3. Everyone else (HS, INTAM, unsigned): synthetic amateur experience.

    Players who already have rows are not touched, so it is also safe as a
    catch-up for anyone a hook missed. ``force`` re-runs after a first run."""
    if not is_installed(conn):
        raise ValueError("apply migrations/season2_position_familiarity.sql first")
    key = "backfill"
    if not claim_run(conn, key) and not force:
        return {"already_ran": True, "run_key": key}
    s = load_settings(conn)
    year = conn.execute(text(
        "SELECT MAX(league_year) FROM league_years WHERE season_ended_at IS NOT NULL"
    )).scalar()
    if year is None:
        year = conn.execute(text("SELECT MIN(league_year) FROM league_years")).scalar()
    year = int(year) if year is not None else None

    have = {int(r[0]) for r in conn.execute(text(
        "SELECT DISTINCT player_id FROM player_position_experience WHERE familiarity > 0")).all()}

    # 1. Recorded time, by player / position / level. Field positions count
    #    innings / 9; pitcher counts appearances + innings / 9.
    usage: Dict[int, Dict[int, Dict[str, float]]] = {}
    tables = ["player_fielding_stats"]
    if conn.execute(text("""
        SELECT COUNT(*) FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'player_fielding_stats_playoff'
    """)).scalar():
        tables.append("player_fielding_stats_playoff")
    for tbl in tables:
        for pid, lvl, pos, games, innings in conn.execute(text(f"""
            SELECT f.player_id, t.team_level, f.position_code, SUM(f.games), SUM(f.innings)
            FROM {tbl} f JOIN teams t ON t.id = f.team_id
            GROUP BY f.player_id, t.team_level, f.position_code
        """)).all():
            pos = str(pos or "").lower()
            if pos not in POSITIONS or int(pid) in have:
                continue
            amount = float(innings or 0) / 9.0 + (float(games or 0) if pos == "p" else 0.0)
            if amount < 1.0:
                continue
            by_pos = usage.setdefault(int(pid), {}).setdefault(int(lvl), {})
            by_pos[pos] = by_pos.get(pos, 0.0) + amount

    rows: List[Dict[str, Any]] = []
    from_stats = 0
    for pid, by_level in usage.items():
        totals: Dict[str, float] = {}
        for by_pos in by_level.values():
            for pos, amount in by_pos.items():
                totals[pos] = totals.get(pos, 0.0) + amount
        top_pos = max(totals, key=totals.get)
        # Level where the top position was played most.
        top_level = max(by_level, key=lambda lv: by_level[lv].get(top_pos, 0.0))
        cap = s.level(top_level).cap
        seeded = seed_from_usage(totals, cap)
        if seeded:
            from_stats += 1
            rows += [{"pid": pid, "pos": pos, "fam": fam, "year": year} for pos, fam in seeded.items()]
    seeded_pids = have | {r["pid"] for r in rows}

    # 2 + 3. Everyone without rows yet.
    listed: Dict[int, str] = {}
    for pid, pos, src in conn.execute(text("""
        SELECT plp.player_id, plp.position_code, plp.source
        FROM player_listed_position plp
        JOIN (SELECT player_id, MAX(league_year_id) AS ly FROM player_listed_position GROUP BY player_id) m
          ON m.player_id = plp.player_id AND m.ly = plp.league_year_id
    """)).all():
        if int(pid) not in listed or src == "override":
            listed[int(pid)] = str(pos or "").lower()
    levels: Dict[int, int] = {}
    for pid, lvl in conn.execute(text(
        "SELECT playerID, MAX(current_level) FROM contracts WHERE isFinished = 0 GROUP BY playerID"
    )).all():
        levels[int(pid)] = int(lvl)
    from_listed = synthetic = 0
    for pid, ptype in conn.execute(text("SELECT id, ptype FROM simbbPlayers")).all():
        pid = int(pid)
        if pid in seeded_pids:
            continue
        lvl = levels.get(pid)
        pos = listed_to_position(listed.get(pid), ptype)
        line = s.level(lvl).line if lvl is not None else 0.0
        if lvl is not None and lvl >= MIN_PRACTICE_LEVEL and pos and line > 0:
            rows.append({"pid": pid, "pos": pos, "fam": round(line, 2), "year": year})
            from_listed += 1
        else:
            field_listed = listed.get(pid) if listed.get(pid) in FIELD_POSITIONS else None
            for p, fam in synth_amateur(pid, ptype, field_listed).items():
                rows.append({"pid": pid, "pos": p, "fam": fam, "year": year})
            synthetic += 1
    written = _write_rows(conn, rows)
    summary = {"year": year, "rows_written": written, "players_from_stats": from_stats,
               "players_from_listed_position": from_listed, "players_synthetic": synthetic,
               "players_already_seeded": len(have)}
    _finish_run(conn, key, summary)
    log.info("familiarity backfill: %s", summary)
    return summary


# ---------------------------------------------------------------------------
# Engine payload
# ---------------------------------------------------------------------------

def penalties_for_players(conn, player_ids: Iterable[int], default_level: Optional[int]
                          ) -> Dict[int, Dict[str, float]]:
    """{player: {position: penalty 0..1}} for the engine payload and the
    auto-lineup. Each player is judged against the ready line of his own
    contract level (``default_level`` when he has no active contract). A
    player with no familiarity rows at all is treated as neutral, so a
    missed seeding never turns into a silent full penalty."""
    pids = sorted({int(p) for p in player_ids})
    zero = {pos: 0.0 for pos in POSITIONS}
    zero["dh"] = 0.0
    out = {pid: dict(zero) for pid in pids}
    try:
        if not pids or not is_installed(conn):
            return out
        s = load_settings(conn)
        if not s.any_penalty:
            return out
        own_all = load_own(conn, pids)
        levels = load_levels(conn, pids)
    except Exception:
        log.exception("familiarity penalties unavailable; sending neutral values")
        return out
    for pid in pids:
        own = own_all.get(pid)
        if not own:
            continue
        lvl = levels.get(pid, (default_level, 0))[0]
        if lvl is None or int(lvl) == WBC_LEVEL:
            lvl = 9
        out[pid] = penalties(own, lvl, s)
    return out


def xp_mods_for_players(conn, penalties_by_player: Dict[int, Dict[str, float]]) -> Dict[int, Dict[str, float]]:
    try:
        w = load_settings(conn).lineup_weight
    except Exception:
        w = 0.25
    return {pid: xp_mod_from_penalty(pen, w) for pid, pen in penalties_by_player.items()}


def payload_mods(conn, player_ids: Iterable[int], default_level: Optional[int]
                 ) -> Tuple[Dict[int, Dict[str, float]], Dict[int, Dict[str, float]]]:
    """(familiarity_penalty, defensive_xp_mod) per player for the game payload.
    The first goes to the engine; the second is the same information as a
    rating offset for the auto-lineup."""
    pen = penalties_for_players(conn, player_ids, default_level)
    return pen, xp_mods_for_players(conn, pen)


def neutral_mods() -> Tuple[Dict[str, float], Dict[str, float]]:
    zero = {pos: 0.0 for pos in POSITIONS}
    zero["dh"] = 0.0
    return dict(zero), dict(zero)


# ---------------------------------------------------------------------------
# Org-facing: practice picks and familiarity views
# ---------------------------------------------------------------------------

_UNSET = object()


def _validate_attr(attr: Optional[str], roster_row: Dict[str, Any]) -> None:
    if attr is None:
        return
    if attr in ALL_ABILITIES:
        return
    if attr in PITCH_SLOTS:
        if not roster_row.get(f"{attr}_name"):
            raise ValueError(f"player has no {attr}")
        return
    raise ValueError(f"unknown practice attribute '{attr}'")


def set_practice(conn, org_id: int, league_year_id: int, player_id: int,
                 position_code: Any = _UNSET, attr: Any = _UNSET, camp_position: Any = _UNSET,
                 set_by: Optional[str] = None) -> Dict[str, Any]:
    """Set any of a player's picks for the season: the in-season practice
    position and attribute (changeable any time; a week's credit goes to
    whatever is set when the week is resolved) and the camp position drill
    (until camp is applied). Pass None to clear a pick."""
    from services import training_camp as tc
    if not is_installed(conn):
        raise ValueError("position familiarity is not installed on this database")
    roster = tc._roster(conn, org_id)
    r = roster.get(int(player_id))
    if not r:
        raise ValueError("player is not on a roster this org controls (college or pro level)")
    for label, value in (("position_code", position_code), ("camp_position", camp_position)):
        if value is not _UNSET and value is not None and value not in POSITIONS:
            raise ValueError(f"{label} must be one of {', '.join(POSITIONS)}")
    if attr is not _UNSET:
        _validate_attr(attr, r)
    if camp_position is not _UNSET:
        tc._assert_open(conn, league_year_id)
    cur = conn.execute(text("""
        SELECT org_id, position_code, attr, camp_position FROM player_practice
        WHERE player_id = :pid AND league_year_id = :ly
    """), {"pid": int(player_id), "ly": int(league_year_id)}).mappings().first()
    same_org = bool(cur) and cur["org_id"] is not None and int(cur["org_id"]) == int(org_id)
    vals = {
        "pos": (cur["position_code"] if same_org else None) if position_code is _UNSET else position_code,
        "attr": (cur["attr"] if same_org else None) if attr is _UNSET else attr,
        "camp": (cur["camp_position"] if same_org else None) if camp_position is _UNSET else camp_position,
    }
    conn.execute(text("""
        INSERT INTO player_practice (player_id, league_year_id, org_id, position_code, attr,
                                     camp_position, source, set_by)
        VALUES (:pid, :ly, :org, :pos, :attr, :camp, 'user', :by)
        ON DUPLICATE KEY UPDATE org_id = VALUES(org_id), position_code = VALUES(position_code),
                                attr = VALUES(attr), camp_position = VALUES(camp_position),
                                source = 'user', set_by = VALUES(set_by)
    """), {"pid": int(player_id), "ly": int(league_year_id), "org": int(org_id), "by": set_by, **vals})
    return {"player_id": int(player_id), "league_year_id": int(league_year_id),
            "position_code": vals["pos"], "attr": vals["attr"], "camp_position": vals["camp"]}


def _position_rows(own: Dict[str, float], last_active: Dict[str, Optional[int]],
                   level: Optional[int], s: Settings, exact: bool) -> List[Dict[str, Any]]:
    eff = effective(own, s.transfer)
    pen = penalties(own, level, s)
    rows = []
    for pos in POSITIONS:
        if eff[pos] <= 0:
            continue
        row = {"position_code": pos, "label": POSITION_LABELS[pos], "tier": tier(eff[pos], level, s),
               "played": pos in own and own[pos] > 0}
        if exact:
            row.update({"familiarity": round(eff[pos], 1), "own": round(own.get(pos, 0.0), 1),
                        "penalty": pen[pos], "last_active_year": last_active.get(pos)})
        rows.append(row)
    rows.sort(key=lambda r: -eff[r["position_code"]])
    return rows


def _load_detail(conn, pids: Sequence[int]) -> Tuple[Dict[int, Dict[str, float]], Dict[int, Dict[str, Optional[int]]]]:
    own: Dict[int, Dict[str, float]] = {}
    last: Dict[int, Dict[str, Optional[int]]] = {}
    for chunk in _chunks(sorted({int(p) for p in pids})):
        for pid, pos, fam, yr in conn.execute(text(f"""
            SELECT player_id, position_code, familiarity, last_active_year
            FROM player_position_experience WHERE player_id IN ({_ids(chunk)})
        """)).all():
            if pos in POSITIONS:
                own.setdefault(int(pid), {})[pos] = float(fam or 0.0)
                last.setdefault(int(pid), {})[pos] = int(yr) if yr is not None else None
    return own, last


def player_view(conn, player_id: int, viewer_org_id: Optional[int] = None) -> Dict[str, Any]:
    """A player's familiarity. Everyone sees the tier per position; the org
    that holds his contract also sees scores, penalties and last-active years."""
    if not is_installed(conn):
        return {"player_id": int(player_id), "installed": False, "positions": []}
    s = load_settings(conn)
    lvl_org = load_levels(conn, [player_id]).get(int(player_id))
    level = lvl_org[0] if lvl_org else None
    exact = bool(lvl_org) and viewer_org_id is not None and int(viewer_org_id) == lvl_org[1]
    own, last = _load_detail(conn, [player_id])
    return {"player_id": int(player_id), "installed": True, "level": level, "exact": exact,
            "intensity": s.intensity_for(level),
            "ready_line": s.level(level).line if exact else None,
            "level_cap": s.level(level).cap if exact else None,
            "positions": _position_rows(own.get(int(player_id), {}), last.get(int(player_id), {}),
                                        level, s, exact)}


def org_practice(conn, org_id: int, league_year_id: int) -> Dict[str, Any]:
    """The org's roster (college and up) with each player's picks, practice
    weeks by attribute and familiarity by position (exact: it is their player)."""
    from services import training_camp as tc
    roster = tc._roster(conn, org_id)
    pids = list(roster)
    installed = is_installed(conn)
    picks: Dict[int, Dict[str, Any]] = {}
    weeks: Dict[int, Dict[str, int]] = {}
    own: Dict[int, Dict[str, float]] = {}
    last: Dict[int, Dict[str, Optional[int]]] = {}
    s = load_settings(conn)
    if installed and pids:
        for chunk in _chunks(pids):
            ids = _ids(chunk)
            for r in conn.execute(text(f"""
                SELECT player_id, org_id, position_code, attr, camp_position, source
                FROM player_practice WHERE league_year_id = :ly AND player_id IN ({ids})
            """), {"ly": int(league_year_id)}).mappings().all():
                if r["org_id"] is not None and int(r["org_id"]) == int(org_id):
                    picks[int(r["player_id"])] = dict(r)
            for pid, attr, w in conn.execute(text(f"""
                SELECT player_id, attr, weeks FROM player_practice_attr_weeks
                WHERE league_year_id = :ly AND player_id IN ({ids})
            """), {"ly": int(league_year_id)}).all():
                weeks.setdefault(int(pid), {})[str(attr)] = int(w)
        own, last = _load_detail(conn, pids)
    camp_locked = tc.camp_run(conn, league_year_id) is not None
    _year, weeks_in_season = league_year_info(conn, league_year_id)
    players = []
    for pid, r in roster.items():
        p = picks.get(pid) or {}
        level = int(r["current_level"])
        players.append({
            "player_id": pid, "name": f"{r['firstName']} {r['lastName']}", "age": r["age"],
            "ptype": r["ptype"], "level": level,
            "practice_position": p.get("position_code"), "practice_attr": p.get("attr"),
            "camp_position": p.get("camp_position"), "source": p.get("source"),
            "attr_weeks": weeks.get(pid, {}),
            "positions": _position_rows(own.get(pid, {}), last.get(pid, {}), level, s, True),
        })
    return {"org_id": int(org_id), "league_year_id": int(league_year_id), "installed": installed,
            "camp_applied": camp_locked, "weeks_in_season": weeks_in_season,
            "intensity": s.intensity, "players": players}


def options(conn) -> Dict[str, Any]:
    from services import training_camp as tc
    s = load_settings(conn)
    return {
        "positions": [{"position_code": p, "label": POSITION_LABELS[p]} for p in POSITIONS],
        "attributes": tc.options({})["skills"],
        "tiers": list(TIERS),
        "intensity": s.intensity,
        "practice_share": s.practice_share,
        "camp_points": s.camp_points,
        "practice_attr_steps": s.practice_attr_steps,
        "levels": {str(l): {"ready_line": c.line, "cap": c.cap} for l, c in sorted(s.levels.items())},
    }


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

CONFIG_KEYS_SCALAR = ("familiarity_intensity", "familiarity_practice_share", "familiarity_camp_points",
                      "familiarity_lineup_weight", "practice_attr_steps")


def admin_config(conn) -> Dict[str, Any]:
    s = load_settings(conn)
    return {
        "installed": is_installed(conn),
        "intensity": s.intensity,
        "practice_share": s.practice_share, "camp_points": s.camp_points,
        "lineup_weight": s.lineup_weight, "practice_attr_steps": s.practice_attr_steps,
        "levels": [{"level": l, "ready_line": c.line, "cap": c.cap, "season_games": c.games,
                    "intensity_override": s.intensity_by_level.get(l)}
                   for l, c in sorted(s.levels.items())],
        "severity": SEVERITY,
        "transfer": s.transfer, "transfer_default": TRANSFER,
        "transfer_overrides": sorted(f"{a}>{b}" for a, row in s.transfer.items() for b, v in row.items()
                                     if abs(v - TRANSFER.get(a, {}).get(b, 0.0)) > 1e-9),
        "decay": {"pct_by_idle_seasons": DECAY_PCT, "pct_max": DECAY_PCT_MAX, "flat": DECAY_FLAT},
    }


def set_admin_config(conn, body: Dict[str, Any]) -> Dict[str, Any]:
    """Update tunables in league_config. Body keys: intensity, practice_share,
    camp_points, lineup_weight, practice_attr_steps, and
    levels: [{level, ready_line?, cap?, season_games?, intensity_override?}]
    (intensity_override null or "" clears the per-level override),
    transfer: {from: {to: 0..1 | null}} (null, or the default value, goes back
    to the default) and transfer_reset: true (every cell back to its default,
    applied before ``transfer``)."""
    updates: Dict[str, Optional[str]] = {}
    if body.get("transfer_reset"):
        for src in POSITIONS:
            for dst in POSITIONS:
                if src != dst:
                    updates[transfer_key(src, dst)] = None

    def num(v, lo, hi, name):
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number")
        if not lo <= f <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}")
        return f"{f:g}"

    for key, cfg_key, lo, hi in (("intensity", "familiarity_intensity", 0, 1),
                                 ("practice_share", "familiarity_practice_share", 0, 2),
                                 ("camp_points", "familiarity_camp_points", 0, 100),
                                 ("lineup_weight", "familiarity_lineup_weight", 0, 1),
                                 ("practice_attr_steps", "practice_attr_steps", 0, 4)):
        if key in body and body[key] is not None:
            updates[cfg_key] = num(body[key], lo, hi, key)
    for lv in body.get("levels") or []:
        lvl = int(lv["level"])
        if lvl not in LEVEL_DEFAULTS:
            raise ValueError(f"unknown level {lvl}")
        for key, prefix, hi in (("ready_line", "familiarity_line", 100), ("cap", "familiarity_cap", 100),
                                ("season_games", "familiarity_games", 400)):
            if lv.get(key) is not None:
                updates[f"{prefix}_{lvl}"] = num(lv[key], 0, hi, f"level {lvl} {key}")
        if "intensity_override" in lv:
            v = lv["intensity_override"]
            updates[f"familiarity_intensity_{lvl}"] = None if v in (None, "") else num(v, 0, 1, "intensity_override")
    transfer = body.get("transfer") or {}
    if not isinstance(transfer, dict):
        raise ValueError("transfer must be an object {from: {to: share}}")
    for src, row in transfer.items():
        if src not in POSITIONS or not isinstance(row, dict):
            raise ValueError(f"transfer: unknown position {src!r}")
        for dst, v in row.items():
            if dst not in POSITIONS or dst == src:
                raise ValueError(f"transfer: no cell {src} -> {dst}")
            if v in (None, ""):
                updates[transfer_key(src, dst)] = None
                continue
            val = num(v, 0, 1, f"transfer {src} -> {dst}")
            same = abs(float(val) - TRANSFER[src][dst]) < 1e-9
            updates[transfer_key(src, dst)] = None if same else val
    for k, v in updates.items():
        if v is None:
            conn.execute(text("DELETE FROM league_config WHERE config_key = :k"), {"k": k})
        else:
            conn.execute(text("""
                INSERT INTO league_config (config_key, config_value, description)
                VALUES (:k, :v, 'Positional familiarity (set from the admin panel)')
                ON DUPLICATE KEY UPDATE config_value = VALUES(config_value)
            """), {"k": k, "v": v})
    return {"updated": sorted(updates), **admin_config(conn)}


def admin_status(conn, league_year_id: Optional[int] = None) -> Dict[str, Any]:
    """What has been resolved and what is missing: backfill, the season's
    weekly practice runs (with gaps), camp drills and decay."""
    if not is_installed(conn):
        return {"installed": False}
    ts = conn.execute(text(
        "SELECT season, week, is_offseason FROM timestamp_state WHERE id = 1")).mappings().first()
    if league_year_id is None and ts:
        league_year_id = conn.execute(text(
            "SELECT id FROM league_years WHERE league_year = :y"), {"y": ts["season"]}).scalar()
    runs = {r[0]: {"ran_at": str(r[1]), "summary": json.loads(r[2]) if r[2] else None}
            for r in conn.execute(text("SELECT run_key, ran_at, summary FROM familiarity_runs")).all()}
    out: Dict[str, Any] = {"installed": True, "league_year_id": league_year_id,
                           "backfill": runs.get("backfill")}
    if league_year_id:
        year, weeks_in_season = league_year_info(conn, league_year_id)
        done = sorted(int(k.rsplit(":", 1)[1]) for k in runs if k.startswith(f"practice:{int(league_year_id)}:"))
        completed = 0
        if ts and int(ts["season"]) == year and not ts["is_offseason"]:
            completed = min(weeks_in_season, max(0, int(ts["week"] or 0) - 1))
        elif ts and int(ts["season"]) > year:
            completed = weeks_in_season
        out.update({
            "year": year, "weeks_in_season": weeks_in_season,
            "practice_weeks_run": done,
            # Gaps are counted from the first week practice ran, so weeks
            # played before the system was deployed are not flagged.
            "practice_weeks_missing": ([w for w in range(min(done), completed + 1) if w not in done]
                                       if done else []),
            "camp_drill": runs.get(f"camp_drill:{int(league_year_id)}"),
            "decay": runs.get(f"decay:{year}"),
            "previous_decay": runs.get(f"decay:{year - 1}"),
        })
    out["players_with_rows"] = int(conn.execute(text(
        "SELECT COUNT(DISTINCT player_id) FROM player_position_experience WHERE familiarity > 0")).scalar() or 0)
    out["rows"] = int(conn.execute(text(
        "SELECT COUNT(*) FROM player_position_experience WHERE familiarity > 0")).scalar() or 0)
    out["by_position"] = [
        {"position_code": r[0], "players": int(r[1]), "mean": float(r[2] or 0)}
        for r in conn.execute(text("""
            SELECT position_code, COUNT(*), ROUND(AVG(familiarity), 1)
            FROM player_position_experience WHERE familiarity > 0
            GROUP BY position_code ORDER BY COUNT(*) DESC
        """)).all()]
    return out
