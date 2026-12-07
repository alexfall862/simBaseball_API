"""
Injury report and history views extended for the interface rewrite
(2026-12-07): each row carries what the injury does to the player, and the
league-wide history can be filtered and paged.

These checks need no database: they cover reading an event's stored effects
and the request validation that runs before any query.
"""
from flask import Flask

from stats import _injury_effects, stats_bp


def test_effects_read_from_stored_json():
    assert _injury_effects('{"contact": 0.7, "speed": 0.5}') == {"contact": 0.7, "speed": 0.5}
    assert _injury_effects({"power": 0.9}) == {"power": 0.9}


def test_effects_missing_or_unreadable_are_empty():
    assert _injury_effects(None) == {}
    assert _injury_effects("") == {}
    assert _injury_effects("not json") == {}
    assert _injury_effects("[1, 2]") == {}


def test_history_rejects_an_unknown_status_before_querying():
    app = Flask(__name__)
    app.register_blueprint(stats_bp)
    response = app.test_client().get("/injuries/history?status=hurt")
    assert response.status_code == 400
    assert response.get_json()["error"] == "validation"
