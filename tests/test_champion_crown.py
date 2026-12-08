"""
The champions' crown (services/champion_crown.py and its /awards/crown routes).

The database scenarios need SIMBB_TEST_DATABASE_URL pointing at a copy of the
league database with migrations/season2_champion_crown.sql applied; they run
inside one transaction that is rolled back, and are skipped otherwise.
"""
import io
import os

import pytest
from flask import Flask

from services import champion_crown as crown

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 16


def test_image_type_is_read_from_the_bytes():
    assert crown.image_mime(PNG) == "image/png"
    assert crown.image_mime(WEBP) == "image/webp"
    assert crown.image_mime(b"\xff\xd8\xff\xe0 jpeg") is None
    assert crown.image_mime(b"<svg onload='x()'>") is None
    assert crown.image_mime(b"") is None


# ── routes, with the service stubbed ──────────────────────────────────

class _FakeEngine:
    class _Ctx:
        def __enter__(self):
            return object()

        def __exit__(self, *exc):
            return False

    def begin(self):
        return self._Ctx()

    connect = begin


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ORG_TOKEN_MODE", "off")
    import awards
    monkeypatch.setattr(awards, "get_engine", lambda: _FakeEngine())
    app = Flask(__name__)
    app.register_blueprint(awards.awards_bp, url_prefix="/api/v1")
    return app.test_client()


def test_display_needs_an_org_and_a_true_or_false(client):
    assert client.post("/api/v1/awards/crown/display", json={"enabled": True}).status_code == 400
    assert client.post("/api/v1/awards/crown/display",
                       json={"org_id": 3, "enabled": "yes"}).status_code == 400


def test_display_refuses_a_club_that_is_not_the_champion(client, monkeypatch):
    def refuse(conn, org_id, enabled):
        raise PermissionError("only the reigning World Series champion can show the crown")
    monkeypatch.setattr(crown, "set_enabled", refuse)
    r = client.post("/api/v1/awards/crown/display", json={"org_id": 3, "enabled": True})
    assert r.status_code == 403
    assert r.get_json()["error"] == "forbidden"


def test_display_is_checked_by_the_club_token(client, monkeypatch):
    monkeypatch.setenv("ORG_TOKEN_MODE", "enforce")
    called = []
    monkeypatch.setattr(crown, "set_enabled", lambda *a: called.append(a) or {})
    r = client.post("/api/v1/awards/crown/display", json={"org_id": 3, "enabled": True})
    assert r.status_code == 401
    assert not called


def test_upload_needs_a_file_and_passes_it_on(client, monkeypatch):
    assert client.post("/api/v1/awards/crown/image/2").status_code == 400
    got = {}

    def save(conn, league_year_id, data):
        got.update(ly=league_year_id, data=data)
        return {"league_year_id": league_year_id, "bytes": len(data), "mime": "image/png"}
    monkeypatch.setattr(crown, "save_image", save)
    r = client.post("/api/v1/awards/crown/image/2",
                    data={"image": (io.BytesIO(PNG), "crown.png")},
                    content_type="multipart/form-data")
    assert r.status_code == 201
    assert got == {"ly": 2, "data": PNG}


def test_image_is_served_with_its_type_and_kept_when_versioned(client, monkeypatch):
    monkeypatch.setattr(crown, "get_image", lambda conn, ly: (PNG, "image/png") if ly == 2 else None)
    assert client.get("/api/v1/awards/crown/image/9").status_code == 404
    r = client.get("/api/v1/awards/crown/image/2?v=20261207")
    assert r.status_code == 200
    assert r.mimetype == "image/png"
    assert r.data == PNG
    assert "immutable" in r.headers["Cache-Control"]
    assert "immutable" not in client.get("/api/v1/awards/crown/image/2").headers["Cache-Control"]


def test_upload_is_on_the_admin_guard(monkeypatch):
    import importlib
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.delenv("ADMIN_ROUTE_GUARD", raising=False)
    import services.admin_auth as aa
    importlib.reload(aa)
    app = Flask(__name__)
    app.secret_key = "t"
    app.add_url_rule("/api/v1/awards/crown/image/<int:ly>", "up", lambda ly: "ok", methods=["POST", "GET"])
    app.add_url_rule("/api/v1/awards/crown/display", "disp", lambda: "ok", methods=["POST"])
    aa.install_admin_route_guard(app)
    c = app.test_client()
    assert c.post("/api/v1/awards/crown/image/2").status_code == 401
    assert c.post("/api/v1/awards/crown/image/2", headers={"X-Admin-Password": "pw"}).status_code == 200
    assert c.get("/api/v1/awards/crown/image/2").status_code == 200
    assert c.post("/api/v1/awards/crown/display").status_code == 200


# ── database scenarios ────────────────────────────────────────────────

DB_URL = os.getenv("SIMBB_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="SIMBB_TEST_DATABASE_URL not set")


@pytest.fixture
def ctx():
    """A champion with ring holders on its roster, made if the copy has none."""
    from sqlalchemy import create_engine, text
    from services.awards import get_team_roster_player_ids, record_team_award
    eng = create_engine(DB_URL, pool_pre_ping=True)
    with eng.connect() as conn:
        tx = conn.begin()
        try:
            if not crown.is_installed(conn):
                pytest.skip("apply migrations/season2_champion_crown.sql first")
            champ = crown.reigning_champion(conn)
            if not champ or not crown.crowned_player_ids(conn, champ["league_year_id"], champ["team_id"]):
                ly = conn.execute(text(
                    "SELECT id FROM league_years ORDER BY league_year DESC LIMIT 1")).scalar()
                team = conn.execute(text(
                    "SELECT id FROM teams WHERE team_level = 9 ORDER BY id LIMIT 1")).scalar()
                if ly is None or team is None or not get_team_roster_player_ids(conn, team):
                    pytest.skip("needs a league year and an MLB club with a roster")
                conn.execute(text(
                    "DELETE FROM player_awards WHERE award_code = 'world_series' AND league_year_id = :ly"),
                    {"ly": ly})
                record_team_award(conn, ly, team, "world_series", created_by="test")
                champ = crown.reigning_champion(conn)
            yield conn, champ
        finally:
            tx.rollback()


@needs_db
def test_only_ring_holders_still_on_the_club_wear_it(ctx):
    from sqlalchemy import bindparam, text
    from services.awards import get_team_roster_player_ids
    conn, champ = ctx
    roster = set(get_team_roster_player_ids(conn, champ["team_id"]))
    wearers = crown.get_crown(conn)["crown"]["player_ids"]
    assert wearers and set(wearers) <= roster

    # A ring holder who has left the club does not wear it.
    gone = conn.execute(text(
        "SELECT id FROM simbbPlayers WHERE id NOT IN :ids ORDER BY id LIMIT 1"
    ).bindparams(bindparam("ids", expanding=True)),
        {"ids": sorted(roster)}).scalar()
    conn.execute(text("""
        INSERT IGNORE INTO player_awards
            (player_id, league_year_id, league_level, award_code, team_id)
        VALUES (:p, :ly, 9, 'world_series', :t)
    """), {"p": gone, "ly": champ["league_year_id"], "t": champ["team_id"]})
    # A teammate without the ring does not wear it either.
    no_ring = wearers[0]
    conn.execute(text("""
        DELETE FROM player_awards
        WHERE player_id = :p AND award_code = 'world_series' AND league_year_id = :ly
    """), {"p": no_ring, "ly": champ["league_year_id"]})

    after = crown.get_crown(conn)["crown"]["player_ids"]
    assert gone not in after
    assert no_ring not in after
    assert set(after) == set(wearers) - {no_ring}


@needs_db
def test_only_the_champion_switches_it(ctx):
    conn, champ = ctx
    other = champ["org_id"] % 30 + 1
    with pytest.raises(PermissionError):
        crown.set_enabled(conn, other, True)
    assert crown.set_enabled(conn, champ["org_id"], True)["crown"]["enabled"] is True
    assert crown.set_enabled(conn, champ["org_id"], False)["crown"]["enabled"] is False


@needs_db
def test_artwork_is_stored_checked_and_handed_down(ctx):
    from sqlalchemy import text
    conn, champ = ctx
    conn.execute(text("DELETE FROM champion_crowns"))
    assert crown.get_crown(conn)["crown"]["image"] is None

    with pytest.raises(ValueError):
        crown.save_image(conn, champ["league_year_id"], b"not an image")
    with pytest.raises(ValueError):
        crown.save_image(conn, champ["league_year_id"], PNG + b"\x00" * crown.MAX_IMAGE_BYTES)
    with pytest.raises(ValueError):
        crown.save_image(conn, -1, PNG)

    # An earlier season's artwork is worn until this season's is uploaded.
    earlier = conn.execute(text("""
        SELECT id FROM league_years WHERE league_year < :y ORDER BY league_year DESC LIMIT 1
    """), {"y": champ["league_year"]}).scalar()
    if earlier is not None:
        crown.save_image(conn, earlier, PNG)
        assert crown.get_crown(conn)["crown"]["image"]["league_year_id"] == earlier

    crown.save_image(conn, champ["league_year_id"], WEBP)
    image = crown.get_crown(conn)["crown"]["image"]
    assert image["league_year_id"] == champ["league_year_id"]
    assert image["path"].startswith(f"/awards/crown/image/{champ['league_year_id']}?v=")
    assert crown.get_image(conn, champ["league_year_id"]) == (WEBP, "image/webp")
    # Uploading artwork does not switch the crown on.
    assert crown.get_crown(conn)["crown"]["enabled"] is False


def test_an_admin_may_switch_it_for_the_champion(client, monkeypatch):
    monkeypatch.setenv("ORG_TOKEN_MODE", "enforce")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    called = []
    monkeypatch.setattr(crown, "set_enabled", lambda conn, org, on: called.append((org, on)) or {})
    r = client.post("/api/v1/awards/crown/display", json={"org_id": 19, "enabled": True},
                    headers={"X-Admin-Password": "pw"})
    assert r.status_code == 200
    assert called == [(19, True)]
