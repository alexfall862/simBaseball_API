"""
Tests for Discord posting (docs/discord_and_clips.md): services.discord_client,
services.discord_config, services.clip_client, the selection and wording in
services.discord_posts and the card rules in services.discord_cards. No network and no database: Discord and the clip
service are replaced by stand-ins.

Runs with pytest or standalone (`python tests/test_discord_posts.py`).
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import clip_client as CC  # noqa: E402
from services import discord_cards as K  # noqa: E402
from services import discord_client as DC  # noqa: E402
from services import discord_config as CFG  # noqa: E402
from services import discord_posts as P  # noqa: E402
from services import replay_view as V  # noqa: E402
from services.pbp_codec import decode_blob  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "replay_game.pbz")
TEAMS = {"home": {"id": 6, "abbrev": "MIA"}, "away": {"id": 12, "abbrev": "NYY"}}
_ENV_KEYS = ("DISCORD_MODE", "DISCORD_BOT_TOKEN", "DISCORD_APP_ID", "PUBLIC_SITE_URL", "CLIP_SERVICE_URL", "CLIP_SERVICE_TOKEN")


class env:
    """Set environment variables for a block, and put them back after."""

    def __init__(self, **values):
        self.values = values

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in self.values.items():
            os.environ[k] = v

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _candidates(game_id=100):
    with open(FIXTURE, "rb") as f:
        actions = decode_blob(f.read())
    game = {"game_id": game_id, "home": TEAMS["home"], "away": TEAMS["away"],
            "home_score": 7, "away_score": 5, "league_level": 9}
    return [{"game_id": game_id, "entry": e, "teams": TEAMS}
            for e in V.manifest_entries(V.group_matchups(actions), game)]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def test_mode_defaults_to_off_and_rejects_nonsense():
    with env():
        assert DC.env_mode() == "off"
    with env(DISCORD_MODE="LIVE"):
        assert DC.env_mode() == "live"
    with env(DISCORD_MODE="dry_run"):
        assert DC.env_mode() == "dry_run"
    with env(DISCORD_MODE="yes please"):
        assert DC.env_mode() == "off"


def test_links_and_invite():
    with env(DISCORD_BOT_TOKEN="secret.token.value", DISCORD_APP_ID="42"):
        assert DC.token_set() is True
        assert DC.invite_url() == \
            f"https://discord.com/oauth2/authorize?client_id=42&scope=bot&permissions={DC.INVITE_PERMISSIONS}"
    with env():
        assert DC.token_set() is False and DC.invite_url() is None and DC.site_url("/x") is None
    with env(PUBLIC_SITE_URL="https://site.example/"):
        assert DC.site_url("/mlb/game/5") == "https://site.example/mlb/game/5"


def test_catalogue_and_settings_validation():
    keys = [m["key"] for m in CFG.catalogue()]
    assert len(keys) == len(set(keys)) == 17   # 14 game and market messages + 3 for the draft
    assert {"mlb_home_runs", "college_home_runs", "mlb_slumps", "college_slumps", "mlb_standings",
            "mlb_signings", "college_commits", "college_classes"} <= set(keys)
    assert "college_standings" not in keys and "mlb_commits" not in keys
    assert all(m["kind"] in P.POSTERS for m in CFG.catalogue())       # every message can be posted
    assert CFG.clean_settings({"mode": "", "commit_min_stars": "5"}) == {"mode": None, "commit_min_stars": 5}
    assert CFG.clean_settings({"mode": "live"}) == {"mode": "live"}
    for bad in ({"mode": "loud"}, {"commit_min_stars": 9}, {"reel_limit": "many"}, {"nonsense": 1}):
        try:
            CFG.clean_settings(bad)
            raise AssertionError(f"{bad} should be refused")
        except ValueError:
            pass


def test_content_is_cut_on_a_line_within_the_limit():
    text = "\n".join(f"{i}. " + "x" * 90 for i in range(60))
    cut = DC.clip_content(text)
    assert len(cut) <= DC.MAX_CONTENT and cut.endswith("…")
    assert cut.split("\n")[-2].startswith(tuple(str(i) for i in range(60)))
    assert DC.clip_content("short") == "short"


# --------------------------------------------------------------------------- #
# Posting
# --------------------------------------------------------------------------- #

class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.content = self.text.encode()

    def json(self):
        return self._body


def test_send_uploads_files_and_pings_no_one():
    seen = {}

    def fake(method, url, headers=None, files=None, timeout=None):
        seen.update(method=method, url=url, headers=headers, files=files)
        return _Response(200, {"id": "999"})

    real = DC.requests.request
    DC.requests.request = fake
    try:
        with env(DISCORD_BOT_TOKEN="tok"):
            assert DC.send("123", "**MLB home runs**", [("hr.mp4", b"video", "video/mp4")]) == "999"
    finally:
        DC.requests.request = real
    assert seen["method"] == "POST" and seen["url"].endswith("/channels/123/messages")
    assert seen["headers"] == {"Authorization": "Bot tok"}
    parts = dict(seen["files"])
    payload = json.loads(parts["payload_json"][1])
    assert payload["content"] == "**MLB home runs**"
    assert payload["allowed_mentions"] == {"parse": []}
    assert payload["flags"] & DC.SUPPRESS_EMBEDS
    assert payload["attachments"] == [{"id": 0, "filename": "hr.mp4"}]
    assert parts["files[0]"] == ("hr.mp4", b"video", "video/mp4")


def test_send_explains_failures_without_the_token():
    real = DC.requests.request
    try:
        with env():
            try:
                DC.send("123", "x")
                raise AssertionError("no token should fail")
            except DC.DiscordError as e:
                assert "DISCORD_BOT_TOKEN" in str(e)
        DC.requests.request = lambda *a, **k: _Response(403, {"message": "Missing Permissions"})
        with env(DISCORD_BOT_TOKEN="tok-secret"):
            try:
                DC.send("123", "x")
                raise AssertionError("403 should fail")
            except DC.DiscordError as e:
                assert "403" in str(e) and "permission" in str(e) and "tok-secret" not in str(e)
    finally:
        DC.requests.request = real


class _Stub:
    """Stand in for the database-backed config, the log and Discord while a block runs."""

    def __init__(self, mode, route, done=False):
        self.mode, self.route, self.already = mode, route, done
        self.sent, self.recorded = [], []

    def __enter__(self):
        self.saved = (CFG.ensure_tables, CFG.mode, CFG.route, CFG.settings, P.Post.done, P.Post.record, DC.send)
        CFG.ensure_tables = lambda conn: None
        CFG.mode = lambda conn: self.mode
        CFG.route = lambda conn, key: dict(self.route)
        CFG.settings = lambda conn: dict(CFG.SETTING_DEFAULTS)
        P.Post.done = lambda post, ref="": self.already and not post.force
        stub = self

        def record(post, status, ref="", message_id=None, detail=""):
            if post.mode == "live":
                stub.recorded.append((post.kind, status, ref, message_id))
        P.Post.record = record
        DC.send = lambda channel, content, files=None: (self.sent.append((channel, content, files or [])), "777")[1]
        return self

    def __exit__(self, *exc):
        (CFG.ensure_tables, CFG.mode, CFG.route, CFG.settings, P.Post.done, P.Post.record, DC.send) = self.saved


ON = {"enabled": True, "channel_id": "123456789012345678", "channel_name": "#highlights", "guild_id": "1"}


def test_a_post_respects_mode_and_routing():
    with _Stub("off", ON):
        assert P.Post(None, "home_runs", 9).blocked() == {"status": "off"}
    with _Stub("live", dict(ON, enabled=False)):
        assert P.Post(None, "home_runs", 9).blocked()["status"] == "disabled"
    with _Stub("live", dict(ON, channel_id=None)):
        assert P.Post(None, "home_runs", 9).blocked()["status"] == "not_routed"
    with _Stub("dry_run", dict(ON, channel_id=None)):
        assert P.Post(None, "home_runs", 9).blocked() is None          # a dry run needs no channel

    with _Stub("dry_run", ON) as stub:
        post = P.Post(None, "leaders", 3).at(2, 5)
        assert post.key == "college_leaders"
        assert post.send("hi", [("a.png", b"1", "image/png")]) is False
        assert post.skip("nothing")["status"] == "skipped"
        assert stub.sent == [] and stub.recorded == []                 # dry runs leave no trace

    with _Stub("live", ON) as stub:
        post = P.Post(None, "signings", 9).at(4, 2)
        assert post.send("hello", ref="455", detail="x") is True
        assert stub.sent == [("123456789012345678", "hello", [])]
        assert stub.recorded == [("signings", "posted", "455", "777")]
        assert post.result(True, cards=1) == {"status": "posted", "cards": 1, "season": 4, "week": 2, "subweek": ""}


def test_a_failed_live_post_is_logged_and_raised():
    with _Stub("live", ON) as stub:
        def boom(*a, **k):
            raise DC.DiscordError("Discord answered 403: Missing Permissions")
        DC.send = boom
        post = P.Post(None, "hot_cold", 9).at(1, 3)
        try:
            post.send("x")
            raise AssertionError("should raise")
        except DC.DiscordError:
            pass
        assert stub.recorded == [("hot_cold", "failed", "", None)]


def test_cards_need_the_clip_service_only_when_live():
    with env(), _Stub("dry_run", ON):
        assert P.Post(None, "hot_cold", 9).card("hot_cold", {}, "x") is None
    with env(), _Stub("live", ON):
        try:
            P.Post(None, "hot_cold", 9).card("hot_cold", {}, "x")
            raise AssertionError("live without a clip service should fail")
        except CC.ClipError as e:
            assert "CLIP_SERVICE_URL" in str(e)


def test_clip_request_shape_and_errors():
    item = CC.clip_item(7, 3, title="Ruth · NYY", subtitle="NYY 0 · BOS 0", field_tail_ms=1200)
    assert item == {"game_id": 7, "n": 3, "last_beat_only": True, "card_ms": 1300,
                    "card": {"title": "Ruth · NYY", "subtitle": "NYY 0 · BOS 0"}, "field_tail_ms": 1200}
    assert "card" not in CC.clip_item(7, 3) and "field_tail_ms" not in CC.clip_item(7, 3)
    with env():
        assert CC.configured() is False
        try:
            CC.render_clip([item])
            raise AssertionError("unconfigured should fail")
        except CC.ClipError as e:
            assert "CLIP_SERVICE_URL" in str(e)

    seen = {}

    class _Clip:
        status_code = 200
        content = b"mp4-bytes"
        headers = {"x-clip-seconds": "12.5", "x-clip-items": "1"}

    def fake_post(url, json=None, timeout=None, headers=None):
        seen.update(url=url, json=json, headers=headers)
        return _Clip()

    real = CC.requests.post
    CC.requests.post = fake_post
    try:
        with env(CLIP_SERVICE_URL="http://clips:4100/", CLIP_SERVICE_TOKEN="shared"):
            assert CC.configured() is True
            out = CC.render_clip([item, item], final={"title": "A", "subtitle": "B"}, max_seconds=80)
    finally:
        CC.requests.post = real
    assert out == {"mp4": b"mp4-bytes", "seconds": 12.5, "items": 1}
    assert seen["url"] == "http://clips:4100/clips"
    assert seen["headers"] == {"Authorization": "Bearer shared"}
    assert seen["json"]["max_seconds"] == 80 and len(seen["json"]["items"]) == 2


# --------------------------------------------------------------------------- #
# Selection and wording
# --------------------------------------------------------------------------- #

def test_home_runs_are_picked_best_first():
    cands = _candidates()
    picks = P.pick_home_runs(cands)
    assert picks and all("home_run" in c["entry"]["tags"] for c in picks)
    scores = [c["entry"]["highlight_score"] for c in picks]
    assert scores == sorted(scores, reverse=True)
    assert len(P.pick_home_runs(cands * 30, limit=10)) <= 10
    assert P.pick_home_runs([c for c in cands if "home_run" not in c["entry"]["tags"]]) == []


def test_weekly_reel_spreads_across_games():
    a, b, c = _candidates(100), _candidates(200), _candidates(300)
    picks = P.pick_reel(a + b + c, limit=10, per_game=2)
    per_game = {}
    for p in picks:
        per_game[p["game_id"]] = per_game.get(p["game_id"], 0) + 1
    assert len(picks) == 6 and set(per_game.values()) == {2}      # three games, two each
    scores = [p["entry"]["highlight_score"] for p in picks]
    assert scores == sorted(scores, reverse=True)
    assert len(P.pick_reel(a, limit=10, per_game=20)) == 10


def test_cards_and_lines_read_properly():
    cands = _candidates()
    homer = P.pick_home_runs(cands)[0]
    e = homer["entry"]
    title, subtitle = P.card_for(homer)
    bat = "NYY" if e["half"] == "top" else "MIA"
    assert title.endswith(f"· {bat}") and e["batter"]["name"].split(" ")[-1] in title
    assert f"NYY {e['score_before']['away']}" in subtitle and f"MIA {e['score_before']['home']}" in subtitle
    assert ("Top" in subtitle) == (e["half"] == "top")

    with env():
        line = P.line_for(homer, P.LEAGUES[9], 1, home_run=True)
    assert line.startswith(f"1. **{e['batter']['name']}** ({bat}): ")
    assert "home run" in line or "grand slam" in line
    assert "watch" not in line                                  # no site configured, no link
    with env(PUBLIC_SITE_URL="https://site.example"):
        linked = P.line_for(homer, P.LEAGUES[9], 1, home_run=True)
        college = P.line_for(homer, P.LEAGUES[3], 2, home_run=True)
    assert f"[watch](https://site.example/mlb/game/100/replay/{e['n']})" in linked
    assert f"https://site.example/collegebaseball/game/100/replay/{e['n']}" in college

    # A reel line names the play.
    play = next(c for c in cands if c["entry"]["play"] and c["entry"]["runs"]
                and "home_run" not in c["entry"]["tags"])
    with env():
        text = P.line_for(play, P.LEAGUES[9], 3, home_run=False)
    assert play["entry"]["play"] in text and "score" in text


def test_ordinals_and_labels():
    assert [P._ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22)] == \
        ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd"]
    assert CFG.message_key("home_runs", 9) == "mlb_home_runs" and CFG.message_key("commits", 3) == "college_commits"


def test_the_job_is_registered():
    from services.jobs import get_job
    spec = get_job("discord_post")
    assert spec.group == "discord" and spec.long_running
    assert set(spec.params["message"]["choices"]) == set(CFG.MESSAGE_KEYS)


# --------------------------------------------------------------------------- #
# Card rules
# --------------------------------------------------------------------------- #

def _bat(pid, team=1, pa=16, ab=None, h=0, d=0, t=0, hr=0, bb=0, k=0, gidp=0, **more):
    ab = pa - bb if ab is None else ab
    row = {"player_id": pid, "team_id": team, "pa": pa, "ab": ab, "h": h, "d": d, "t": t, "hr": hr, "rbi": 0,
           "r": 0, "bb": bb, "k": k, "hbp": 0, "sf": 0, "gidp": gidp, "sb": 0, "cs": 0}
    row.update(more)
    return row


def test_hitters_of_the_week_are_regulars_by_ops():
    games = {1: 4}                                    # four team games: 2.7 * 4 = 10.8 plate appearances
    rows = [_bat(1, pa=16, h=8, hr=3), _bat(2, pa=16, h=6, d=2), _bat(3, pa=4, h=4, hr=4),   # 3: a bench bat
            _bat(4, pa=11, h=5, bb=2), _bat(5, pa=10, h=9)]                                   # 5: one short
    best = K.rank_hitters(rows, games)
    assert [r["player_id"] for r in best] == [1, 4, 2]
    assert best[0]["line"] == "8-for-16" and best[0]["stats"][0] == ["AVG", ".500"]
    assert best[0]["stats"][-1][0] == "OPS"
    assert K.is_regular(_bat(9, pa=8), {1: 1}) and not K.is_regular(_bat(9, pa=7), {1: 1})


def test_slumping_hitters_need_playing_time_and_cost_runs():
    games = {1: 4}
    everyday = _bat(1, pa=18, h=1, k=9, gidp=2)       # 1-for-18 with two double plays
    quiet = _bat(2, pa=12, h=2, k=3)
    bench = _bat(3, pa=3, h=0, k=3)                   # 0-for-3: hitless, but not a slump
    fine = _bat(4, pa=16, h=7, hr=2)
    worst = K.rank_hitters([fine, bench, quiet, everyday], games, worst=True)
    assert [r["player_id"] for r in worst] == [1, 2]  # no bench bat, no one who hit
    assert worst[0]["stats"][-1][0] == "RUNS" and worst[0]["stats"][-1][1].startswith("-")
    assert K.batting_runs(everyday) < K.batting_runs(quiet) < 0 < K.batting_runs(fine)
    # Playing through it counts for more than a short hitless spell.
    assert K.batting_runs(_bat(8, pa=20, h=2)) < K.batting_runs(_bat(9, pa=11, h=0))


def _pit(pid, outs, h=0, r=0, bb=0, k=0, hr=0, bf=None, **more):
    row = {"player_id": pid, "team_id": 1, "g": 1, "outs": outs, "h": h, "r": r, "er": r, "bb": bb, "k": k,
           "hr": hr, "bf": outs + h + bb if bf is None else bf, "w": 0, "l": 0, "sv": 0, "bs": 0}
    row.update(more)
    return row


def test_pitchers_are_ranked_by_summed_game_score():
    ace = _pit(1, outs=27, h=3, k=11, w=1)            # 54 + 11 - 6 = 59
    closer = _pit(2, outs=9, k=5, sv=3, g=3)          # 18 + 5 = 23
    shelled = _pit(3, outs=6, h=9, r=8, bb=3, hr=2, l=1)
    blown = _pit(4, outs=3, h=4, r=3, bb=1, bs=1)
    cup = _pit(5, outs=1, h=1, r=1, bf=2)             # two batters: too little to judge
    best = K.rank_pitchers([shelled, closer, ace, blown, cup])
    assert [r["player_id"] for r in best][:2] == [1, 2]
    assert best[0]["stats"][0] == ["IP", "9.0"] and best[0]["line"] == "1-0" and best[1]["line"] == "3 SV"
    worst = K.rank_pitchers([shelled, closer, ace, blown, cup], worst=True)
    assert [r["player_id"] for r in worst] == [3, 4]
    assert worst[1]["line"] == "1 BS" and worst[0]["stats"][-1] == ["HR", "2"]
    assert K.pitching_score(blown, worst=True) == K.pitching_score(blown) - 5


def test_form_and_playoff_odds():
    log = [(True, 3)] * 6 + [(False, -2)] * 3 + [(True, 1)] * 4
    row = K.form_row(log)
    assert (row["w"], row["l"], row["streak"], row["season"]) == (7, 3, "W4", "10-3")
    assert row["diff"] == 3 * 3 - 2 * 3 + 4

    groups = {t: ("AL", d) for t, d in ((1, "East"), (2, "East"), (3, "Central"), (4, "Central"),
                                         (5, "West"), (6, "West"), (7, "West"), (8, "East"))}
    records = {1: (90, 60), 2: (70, 80), 3: (85, 65), 4: (60, 90), 5: (88, 62), 6: (80, 70), 7: (50, 100), 8: (75, 75)}
    left = [(a, b) for a in records for b in records if a != b]
    odds = K.playoff_odds(records, left, groups, seed=1, runs=400)
    assert odds == K.playoff_odds(records, left, groups, seed=1, runs=400)      # repeatable
    assert odds[1] > 0.95 and odds[7] < 0.02 and odds[6] > odds[4]
    assert abs(sum(odds.values()) - 6) < 1e-9                                    # six places
    done = K.playoff_odds(records, [], groups, seed=1, runs=50)                  # season over: certain
    assert sorted(t for t, p in done.items() if p == 1.0) == [1, 2, 3, 5, 6, 8] and done[4] == 0


def test_classes_rank_by_their_best_five_not_their_size():
    def commit(pid, team, score, stars=3, rank=None):
        return {"player_id": pid, "team_id": team, "score": score, "star_rating": stars, "rank_overall": rank}
    big = [commit(i, 1, 10, 2, 200 + i) for i in range(14)]                      # fourteen ordinary recruits
    elite = [commit(100 + i, 2, 30, 5, 1 + i) for i in range(5)]                 # five great ones
    thin = [commit(200 + i, 3, 36, 5, 10 + i) for i in range(3)]                 # three: two places count zero
    ranked = K.rank_classes(big + elite + thin)
    assert [c["team_id"] for c in ranked] == [2, 3, 1]
    assert ranked[0]["score"] == 30 and abs(ranked[1]["score"] - 21.6) < 1e-9 and ranked[2]["commits"] == 14
    assert ranked[0]["top"] == {"player_id": 100, "rank": 1}


def test_round_up_cards_are_capped_and_say_what_is_left():
    people = {i: {"name": f"P{i}", "ptype": "Pitcher", "pitch_hand": "R", "city": "X", "area": "Y"} for i in range(40)}
    teams = {1: {"abbrev": "AAA"}}
    commits = [{"player_id": i, "team_id": 1, "star_rating": 3 if i < 5 else 1, "rank_overall": i + 1} for i in range(40)]
    cards = K.commit_list_cards(commits, commits + [{"star_rating": 5}], people, teams, week=6, year=2027)
    assert len(cards) == K.LIST_CARDS and all(len(c["rows"]) == K.LIST_ROWS for c in cards)
    assert cards[-1]["footer"] == "and 16 more" and cards[0]["footer"] == ""
    assert cards[0]["chips"][0] == ["Commitments", "41"] and ["5-star", "1"] in cards[0]["chips"]
    assert cards[0]["rows"][0]["stars"] == 3 and cards[0]["rows"][0]["value_sub"] == "#1"
    assert K._fix_name("Na''Shan  ") == "Na'Shan"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {e!r}")
    sys.exit(1 if failed else 0)
