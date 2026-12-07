"""Visual game replay, phase 0: migration and one-off data steps.

Targets $DATABASE_URL (falls back to .env). Every step is a dry run unless
--apply is given. Take a database backup before applying to the live league.

  python scripts/game_replay_phase0.py check              what is and is not in place (read-only)
  python scripts/game_replay_phase0.py migrate [--apply]  migrations/game_replay_phase0.sql
  python scripts/game_replay_phase0.py seed-logos [--apply] [--overwrite]
  python scripts/game_replay_phase0.py backfill-pbp [--apply] [--batch 200]
  python scripts/game_replay_phase0.py assign-jerseys [--apply]
  python scripts/game_replay_phase0.py slim-boxscores [--apply] [--batch 20]

Order: migrate, then deploy the code, then the other three in any order.

  seed-logos      sets teams.logo_url from seeding/team_logos.json (taken from
                  the interface's BaseballLogos / CBLLogos), matched on team
                  abbreviation: the pro map for levels 4-9, the college map
                  for levels 1-3. National (WBC) teams are skipped. Lists
                  teams with no match.
  backfill-pbp    compresses existing play_by_play_json rows into
                  play_by_play_z and NULLs the text. Each row is decoded again
                  and compared before the text is cleared.
  assign-jerseys  gives every rostered player a jersey number
                  (services.jersey_numbers.reconcile_jersey_numbers).
  slim-boxscores  older rows carry a full copy of the game's action list
                  inside boxscore_json (stats.playbyplay, ~800 KB a game).
                  Moves that copy, compressed, to play_by_play_archive_z and
                  rewrites boxscore_json without it. Nothing reads the archive
                  column and readers of boxscore_json only use stats.batting /
                  stats.fielding, so what the interface shows is unchanged.
                  Each row is verified before it is written: the archive
                  decodes to the same list, and the slim boxscore equals the
                  old one with only that key removed.
"""
import argparse
import json
import os
import re
import sys

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MIGRATION = os.path.join(ROOT, "migrations", "game_replay_phase0.sql")
LOGOS = os.path.join(ROOT, "seeding", "team_logos.json")
# Team abbreviations that are not valid keys in the interface's logo maps.
LOGO_KEY_ALIASES = {"W&M": "WandM"}


def database_url():
    url = os.getenv("DATABASE_URL", "")
    if not url:
        env = os.path.join(ROOT, ".env")
        if os.path.exists(env):
            for line in open(env, encoding="utf-8"):
                if line.startswith("DATABASE_URL="):
                    url = line.split("=", 1)[1].strip().strip('"').strip("'")
    return url


def connect():
    url = database_url()
    m = re.match(r"mysql\+pymysql://([^:]+):([^@]*)@([^:/]+):?(\d+)?/(\w+)", url)
    if not m:
        sys.exit("DATABASE_URL not found or not a mysql+pymysql URL")
    user, pw, host, port, db = m.groups()
    print(f"target: {user}@{host}:{port or 3306}/{db}")
    return pymysql.connect(host=host, port=int(port or 3306), user=user, password=pw,
                           database=db, connect_timeout=10, read_timeout=600,
                           write_timeout=600, autocommit=True)


def has_column(cur, table, column):
    cur.execute("SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (table, column))
    return cur.fetchone()[0] > 0


def has_table(cur, table):
    cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = %s", (table,))
    return cur.fetchone()[0] > 0


# ------------------------------------------------------------------- check
def cmd_check(conn, args):
    cur = conn.cursor()
    z = has_column(cur, "game_results", "play_by_play_z")
    logo = has_column(cur, "teams", "logo_url")
    jersey = has_table(cur, "player_jersey")
    print(f"game_results.play_by_play_z : {'present' if z else 'MISSING'}")
    print(f"teams.logo_url              : {'present' if logo else 'MISSING'}")
    print(f"player_jersey table         : {'present' if jersey else 'MISSING'}")
    cur.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(play_by_play_json)), 0) FROM game_results "
                "WHERE play_by_play_json IS NOT NULL")
    n, size = cur.fetchone()
    print(f"play-by-play rows still as text : {n} ({int(size) / 1048576:.1f} MB)")
    if z:
        cur.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(play_by_play_z)), 0) FROM game_results "
                    "WHERE play_by_play_z IS NOT NULL")
        n, size = cur.fetchone()
        print(f"play-by-play rows compressed    : {n} ({int(size) / 1048576:.1f} MB)")
    if logo:
        cur.execute("SELECT COUNT(*), SUM(logo_url IS NOT NULL) FROM teams")
        n, k = cur.fetchone()
        print(f"teams with a logo_url           : {int(k or 0)} of {n}")
    if jersey:
        cur.execute("SELECT COUNT(*), SUM(preferred_number IS NOT NULL) FROM player_jersey")
        n, k = cur.fetchone()
        print(f"players with a jersey row       : {n} ({int(k or 0)} with a preferred number)")


# ----------------------------------------------------------------- migrate
def split_statements(sql):
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def cmd_migrate(conn, args):
    statements = split_statements(open(MIGRATION, encoding="utf-8").read())
    print(f"{len(statements)} statements in {os.path.basename(MIGRATION)}")
    if not args.apply:
        cmd_check(conn, args)
        print("dry run: nothing changed (add --apply)")
        return
    cur = conn.cursor()
    for s in statements:
        cur.execute(s)
    print("applied")
    cmd_check(conn, args)


# -------------------------------------------------------------- seed-logos
def cmd_seed_logos(conn, args):
    cur = conn.cursor()
    if not has_column(cur, "teams", "logo_url"):
        sys.exit("teams.logo_url is missing: run migrate first")
    maps = json.load(open(LOGOS, encoding="utf-8"))
    cur.execute("SELECT id, team_abbrev, team_level, logo_url FROM teams ORDER BY team_level DESC, id")
    updates, unmatched, kept = [], [], 0
    for team_id, abbrev, level, current in cur.fetchall():
        level = int(level)
        if level > 9:
            # National (WBC) teams reuse abbreviations such as COL; the
            # interface maps hold no logos for them, so never match these.
            unmatched.append((team_id, abbrev, level))
            continue
        table = maps["pro"] if level >= 4 else maps["college"]
        url = table.get(LOGO_KEY_ALIASES.get(abbrev, abbrev) or "")
        if not url:
            unmatched.append((team_id, abbrev, level))
        elif current and not args.overwrite:
            kept += 1
        elif current != url:
            updates.append((url, team_id))
    print(f"to set: {len(updates)}   already set (kept): {kept}   no match: {len(unmatched)}")
    if unmatched:
        print("teams with no logo in the interface map (id, abbrev, level):")
        for row in unmatched:
            print("  ", row)
    if not args.apply:
        print("dry run: nothing changed (add --apply)")
        return
    cur.executemany("UPDATE teams SET logo_url = %s WHERE id = %s", updates)
    print(f"updated {len(updates)} teams")


# ------------------------------------------------------------ backfill-pbp
def cmd_backfill_pbp(conn, args):
    from services.pbp_codec import decode_blob, encode_pbp

    cur = conn.cursor()
    if not has_column(cur, "game_results", "play_by_play_z"):
        sys.exit("game_results.play_by_play_z is missing: run migrate first")
    cur.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(play_by_play_json)), 0) FROM game_results "
                "WHERE play_by_play_json IS NOT NULL AND play_by_play_z IS NULL")
    total, size = cur.fetchone()
    print(f"rows to compress: {total} ({int(size) / 1048576:.1f} MB as text)")
    if not args.apply or not total:
        print("dry run: nothing changed (add --apply)" if total else "nothing to do")
        return
    done = skipped = 0
    before = after = 0
    last = 0
    while True:
        cur.execute("SELECT game_id, play_by_play_json FROM game_results "
                    "WHERE play_by_play_json IS NOT NULL AND play_by_play_z IS NULL "
                    "AND game_id > %s ORDER BY game_id LIMIT %s", (last, args.batch))
        rows = cur.fetchall()
        if not rows:
            break
        for game_id, text in rows:
            last = game_id
            try:
                actions = json.loads(text)
                blob = encode_pbp(actions)
                if blob is None or decode_blob(blob) != actions:
                    raise ValueError("round-trip mismatch or empty")
            except Exception as e:
                skipped += 1
                print(f"  skipped game {game_id}: {e}")
                continue
            cur.execute("UPDATE game_results SET play_by_play_z = %s, play_by_play_json = NULL "
                        "WHERE game_id = %s", (blob, game_id))
            done += 1
            before += len(text)
            after += len(blob)
        print(f"  {done} compressed, {skipped} skipped")
    print(f"done: {done} rows, {before / 1048576:.1f} MB -> {after / 1048576:.1f} MB; {skipped} left as text")


# ---------------------------------------------------------- assign-jerseys
def cmd_assign_jerseys(conn, args):
    from sqlalchemy import create_engine
    from services.jersey_numbers import reconcile_jersey_numbers

    cur = conn.cursor()
    if not has_table(cur, "player_jersey"):
        sys.exit("player_jersey is missing: run migrate first")
    engine = create_engine(database_url())
    with engine.connect() as sa_conn:
        tx = sa_conn.begin()
        result = reconcile_jersey_numbers(sa_conn)
        print(f"players needing a number: {result['assigned']}")
        if args.apply:
            tx.commit()
            print("assigned")
        else:
            tx.rollback()
            print("dry run: nothing changed (add --apply)")


# ---------------------------------------------------------- slim-boxscores
def cmd_slim_boxscores(conn, args):
    from services.pbp_codec import decode_blob, encode_pbp, split_boxscore

    cur = conn.cursor()
    if not has_column(cur, "game_results", "play_by_play_archive_z"):
        sys.exit("game_results.play_by_play_archive_z is missing: run migrate first")
    # JSON_CONTAINS_PATH is evaluated server-side, so only rows that still
    # carry the copy are ever fetched.
    where = ("boxscore_json IS NOT NULL "
             "AND JSON_CONTAINS_PATH(boxscore_json, 'one', '$.stats.playbyplay')")
    cur.execute(f"SELECT COUNT(*), COALESCE(SUM(LENGTH(boxscore_json)), 0) FROM game_results WHERE {where}")
    total, size = cur.fetchone()
    print(f"boxscores carrying a play-by-play copy: {total} ({int(size) / 1048576:.1f} MB)")
    if not args.apply or not total:
        print("dry run: nothing changed (add --apply)" if total else "nothing to do")
        return
    batch = min(args.batch, 50)
    done = skipped = 0
    before = after_box = after_arch = 0
    last = 0
    while True:
        cur.execute(f"SELECT game_id, boxscore_json, play_by_play_archive_z FROM game_results "
                    f"WHERE {where} AND game_id > %s ORDER BY game_id LIMIT %s", (last, batch))
        rows = cur.fetchall()
        if not rows:
            break
        for game_id, text, existing in rows:
            last = game_id
            try:
                box = json.loads(text) if isinstance(text, (str, bytes, bytearray)) else text
                slim, actions = split_boxscore(box)
                # The slim boxscore must be the old one minus exactly that key.
                check = json.loads(json.dumps(slim))
                check["stats"]["playbyplay"] = box["stats"]["playbyplay"]
                if check != box:
                    raise ValueError("slim boxscore does not match the original")
                blob = encode_pbp(actions) if actions else None
                if blob is not None and decode_blob(blob) != actions:
                    raise ValueError("archive round-trip mismatch")
                if existing and blob is not None and decode_blob(existing) != actions:
                    raise ValueError("an archive copy already exists and differs")
                slim_text = json.dumps(slim)
            except Exception as e:
                skipped += 1
                print(f"  skipped game {game_id}: {e}")
                continue
            cur.execute("UPDATE game_results SET boxscore_json = %s, "
                        "play_by_play_archive_z = COALESCE(%s, play_by_play_archive_z) "
                        "WHERE game_id = %s", (slim_text, blob, game_id))
            done += 1
            before += len(text)
            after_box += len(slim_text)
            after_arch += len(blob or b"")
        print(f"  {done} slimmed, {skipped} skipped")
    print(f"done: {done} rows, {before / 1048576:.1f} MB -> "
          f"{after_box / 1048576:.1f} MB boxscores + {after_arch / 1048576:.1f} MB archive; "
          f"{skipped} left as they were")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "migrate", "seed-logos", "backfill-pbp",
                                        "assign-jerseys", "slim-boxscores"])
    ap.add_argument("--apply", action="store_true", help="make the change (default is a dry run)")
    ap.add_argument("--overwrite", action="store_true", help="seed-logos: replace logo_url values already set")
    ap.add_argument("--batch", type=int, default=200,
                    help="rows per batch (backfill-pbp; slim-boxscores uses at most 50)")
    args = ap.parse_args()
    conn = connect()
    {"check": cmd_check, "migrate": cmd_migrate, "seed-logos": cmd_seed_logos,
     "backfill-pbp": cmd_backfill_pbp, "assign-jerseys": cmd_assign_jerseys,
     "slim-boxscores": cmd_slim_boxscores}[args.command](conn, args)


if __name__ == "__main__":
    main()
