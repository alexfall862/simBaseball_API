"""Positional familiarity from a terminal, against $DATABASE_URL (falls back to .env).

  python scripts/familiarity_backfill.py --status        what has run and what is missing (read-only)
  python scripts/familiarity_backfill.py --backfill      one-time seeding of every player (asks to confirm)
  python scripts/familiarity_backfill.py --backfill --yes
  python scripts/familiarity_backfill.py --intensity 0.25   set the penalty dial (0 to 1)

The same actions are on the admin page (Player Engine -> Positional
Familiarity). Apply migrations/season2_position_familiarity.sql first
(python scripts/season2_camp_migration.py --apply).
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _database_url():
    url = os.getenv("DATABASE_URL", "")
    env = os.path.join(ROOT, ".env")
    if not url and os.path.exists(env):
        for line in open(env, encoding="utf-8"):
            if line.startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not url:
        sys.exit("DATABASE_URL not set")
    return url


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--force", action="store_true", help="backfill again (fills only players with no familiarity)")
    ap.add_argument("--intensity", type=float)
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    a = ap.parse_args()
    if not (a.status or a.backfill or a.intensity is not None):
        ap.error("use --status, --backfill or --intensity")

    from sqlalchemy import create_engine
    from services import familiarity as fam

    engine = create_engine(_database_url(), pool_pre_ping=True)
    print(f"target: {engine.url.render_as_string(hide_password=True)}")
    with engine.connect() as conn:
        if not fam.is_installed(conn):
            sys.exit("not installed: run python scripts/season2_camp_migration.py --apply first")

    if a.backfill:
        if not a.yes and input("Seed every player's positional familiarity? Type BACKFILL: ").strip() != "BACKFILL":
            sys.exit("aborted")
        with engine.begin() as conn:
            print(json.dumps(fam.backfill(conn, force=a.force), indent=2, default=str))

    if a.intensity is not None:
        with engine.begin() as conn:
            out = fam.set_admin_config(conn, {"intensity": a.intensity})
        print(f"intensity set to {out['intensity']:.2f}")

    with engine.connect() as conn:
        st = fam.admin_status(conn)
        cfg = fam.admin_config(conn)
    print(json.dumps({
        "intensity": cfg["intensity"],
        "backfill": st.get("backfill"),
        "players_with_familiarity": st.get("players_with_rows"),
        "rows": st.get("rows"),
        "league_year_id": st.get("league_year_id"),
        "practice_weeks_run": st.get("practice_weeks_run"),
        "practice_weeks_missing": st.get("practice_weeks_missing"),
        "camp_drill": st.get("camp_drill"),
        "decay_this_year": st.get("decay"),
    }, indent=2, default=str))


if __name__ == "__main__":
    main()
