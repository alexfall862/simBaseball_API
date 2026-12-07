"""Regenerate viewer/reference/views/*.json from the API's view builder.

Run from the repo root:  python viewer/scripts/export-samples.py

Uses the real-game fixture tests/fixtures/replay_game.pbz, with made-up
teams, jersey numbers and the default face settings in place of what the
database would supply.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from services import replay_view as V                      # noqa: E402
from services.pbp_codec import decode_blob                 # noqa: E402
from services.replay_plate import build_pitch              # noqa: E402

OUT = os.path.join(ROOT, "viewer", "reference", "views")
CDN = "https://calebrose.io/simfba-logo-cdn"
GAME = {
    "game_id": 9631,
    "home": {"id": 6, "abbrev": "MIA", "name": "Miami Marlins",
             "colors": ["#000000", "#00A4E1", "#EF3340"], "logo_url": f"{CDN}/logos/MiamiMarlins.png"},
    "away": {"id": 12, "abbrev": "NYY", "name": "New York Yankees",
             "colors": ["#0C2340", "#C4CED3", "#FFFFFF"], "logo_url": f"{CDN}/logos/NewYorkYankees.png"},
    "home_score": 7, "away_score": 5, "league_level": 9,
}


def main():
    acts = decode_blob(open(os.path.join(ROOT, "tests", "fixtures", "replay_game.pbz"), "rb").read())
    manifest = V.build_manifest(acts, GAME)
    # The whole game, for the full-game and highlight-reel demo: reference/game/.
    game_dir = os.path.join(os.path.dirname(OUT), "game")
    os.makedirs(game_dir, exist_ok=True)
    json.dump(manifest, open(os.path.join(game_dir, "manifest.json"), "w"))
    json.dump(V.build_highlights(acts, GAME), open(os.path.join(game_dir, "highlights.json"), "w"))
    picked = {}
    for e in manifest["matchups"]:
        view = V.build_view(acts, GAME, e["n"])
        for p in view["people"]:
            p["jersey_number"] = str((p["id"] * 7) % 99 + 1)
        V.attach_faces(view)
        json.dump(view, open(os.path.join(game_dir, f"{e['n']}.json"), "w"))
        kinds = [b["kind"] for b in view["beats"]]
        last = view["beats"][-1]
        events = (last.get("in_play") or {}).get("events") or []
        key = None
        if e["result"] == "home_run": key = "home_run"
        elif e["result"] == "strikeout" and e["pitches"] >= 5: key = "strikeout"
        elif "double_play" in e["tags"]: key = "double_play"
        elif e["result"] == "groundout": key = "groundout"
        elif events and events[0]["type"] == "catch" and events[0].get("result") == "out": key = "flyout"
        elif (e.get("play") or "").startswith("Out at"): key = "thrown_out"   # batter thrown out on the bases
        elif e["result"] == "double": key = "double"
        elif e["result"] == "single" and e["runs"]: key = "rbi_single"
        elif e["result"] == "walk" and e["pitches"] >= 6: key = "walk"
        if "steal" in kinds: key = "steal"
        if "pickoff" in kinds: key = "pickoff"
        if key and key not in picked:
            picked[key] = e["n"]
            json.dump(view, open(os.path.join(OUT, f"{key}.json"), "w"))
    print(picked)

    # One of each pitch family, same pitcher and batter, for the pitch-type gallery.
    gallery = []
    for i, (name, loc) in enumerate([
        ("Four-Seam Fastball", "Inside"), ("Sinker", "Inside"), ("Cutter", "Inside"),
        ("Slider", "Outside"), ("Curveball", "Outside"), ("Change Up", "Inside"),
        ("Splitter", "Outside"), ("Sweeper", "Outside"),
    ]):
        gallery.append(build_pitch(game_id=1, action_id=100 + i, pitch_type=name,
                                   result="Strike", descriptor="Swinging" if loc == "Outside" else "Looking",
                                   final_location=loc, batter_hand="R", pitcher_hand="R",
                                   arm_angle="3/4''s", throw_power=62))
    json.dump(gallery, open(os.path.join(os.path.dirname(OUT), "pitch_gallery.json"), "w"))


if __name__ == "__main__":
    main()
