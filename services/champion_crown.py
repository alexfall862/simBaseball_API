# services/champion_crown.py
"""
The champions' crown: a graphic the World Series winners made, which each
season's champion adds one item to.

The artwork is drawn off-site and uploaded by an admin, one version per
season. The reigning champion club may switch on showing it over its players'
faces. A player wears it only when both hold:

  * he earned the ring: he has that season's `world_series` award, and
  * he is on that club's MLB roster now.

Until the reigning season's artwork is uploaded, the newest earlier version
is shown, so a new champion wears the crown as the last one left it.

Needs migrations/season2_champion_crown.sql; see is_installed().

Public API:
    is_installed(conn)
    get_crown(conn)                         - the reigning crown, for the interface
    set_enabled(conn, org_id, enabled)      - the champion club's switch
    save_image(conn, league_year_id, data)  - admin upload of a season's artwork
    get_image(conn, league_year_id)         - the stored artwork
"""
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from services.awards import (
    DEFAULT_AWARD_LEVEL,
    ensure_awards_schema,
    get_team_roster_player_ids,
)

log = logging.getLogger("app")

RING_AWARD = "world_series"
MAX_IMAGE_BYTES = 2 * 1024 * 1024

_INSTALLED = False


def is_installed(conn) -> bool:
    """True once migrations/season2_champion_crown.sql has been applied."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        n = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'champion_crowns'
        """)).scalar()
        _INSTALLED = bool(n)
    except Exception:  # noqa: BLE001
        return False
    return _INSTALLED


def _require_installed(conn) -> None:
    if not is_installed(conn):
        raise ValueError("the champions' crown is not set up "
                         "(apply migrations/season2_champion_crown.sql)")


def image_mime(data: bytes) -> Optional[str]:
    """The image type by its leading bytes: PNG or WebP (both carry
    transparency), else None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def reigning_champion(conn) -> Optional[Dict[str, Any]]:
    """The newest season with a World Series winner and the club that won it."""
    ensure_awards_schema(conn)
    row = conn.execute(text("""
        SELECT pa.league_year_id, ly.league_year, pa.team_id,
               t.orgID AS org_id, t.team_abbrev, t.team_city, t.team_name
        FROM player_awards pa
        JOIN league_years ly ON ly.id = pa.league_year_id
        JOIN teams t ON t.id = pa.team_id
        WHERE pa.award_code = :code AND pa.league_level = :lvl
        ORDER BY ly.league_year DESC, pa.id DESC
        LIMIT 1
    """), {"code": RING_AWARD, "lvl": DEFAULT_AWARD_LEVEL}).mappings().first()
    if not row:
        return None
    return {
        "league_year_id": int(row["league_year_id"]),
        "league_year": int(row["league_year"]),
        "team_id": int(row["team_id"]),
        "org_id": int(row["org_id"]),
        "team_abbrev": row["team_abbrev"],
        "team_city": row["team_city"],
        "team_name": row["team_name"],
    }


def crowned_player_ids(conn, league_year_id: int, team_id: int) -> List[int]:
    """Players who earned that season's ring with the club and are on its
    MLB roster now."""
    ring_holders = conn.execute(text("""
        SELECT player_id FROM player_awards
        WHERE award_code = :code AND league_level = :lvl
          AND league_year_id = :ly AND team_id = :team
    """), {"code": RING_AWARD, "lvl": DEFAULT_AWARD_LEVEL,
           "ly": int(league_year_id), "team": int(team_id)}).scalars().all()
    on_roster = set(get_team_roster_player_ids(conn, team_id))
    return sorted(int(p) for p in ring_holders if int(p) in on_roster)


def _artwork_version(conn, league_year: int) -> Optional[Dict[str, Any]]:
    """The newest uploaded artwork from this season or an earlier one."""
    row = conn.execute(text("""
        SELECT cc.league_year_id, ly.league_year, cc.image_updated_at
        FROM champion_crowns cc
        JOIN league_years ly ON ly.id = cc.league_year_id
        WHERE cc.image IS NOT NULL AND ly.league_year <= :y
        ORDER BY ly.league_year DESC
        LIMIT 1
    """), {"y": int(league_year)}).mappings().first()
    if not row:
        return None
    stamp = row["image_updated_at"]
    return {
        "league_year_id": int(row["league_year_id"]),
        "league_year": int(row["league_year"]),
        "version": stamp.strftime("%Y%m%d%H%M%S") if stamp else "0",
    }


def get_crown(conn) -> Dict[str, Any]:
    """
    The reigning crown for the interface.

    {"installed": bool, "crown": None | {
        league_year_id, league_year, org_id, team_id, team_abbrev, team_city,
        team_name, enabled,
        image: None | {league_year_id, league_year, version, path},
        player_ids: [...]   # who wears it; listed whether or not it is on
    }}
    `image.path` is relative to /api/v1.
    """
    if not is_installed(conn):
        return {"installed": False, "crown": None}
    champ = reigning_champion(conn)
    if not champ:
        return {"installed": True, "crown": None}
    enabled = conn.execute(
        text("SELECT enabled FROM champion_crowns WHERE league_year_id = :ly"),
        {"ly": champ["league_year_id"]}).scalar()
    art = _artwork_version(conn, champ["league_year"])
    if art:
        art["path"] = f"/awards/crown/image/{art['league_year_id']}?v={art['version']}"
    return {"installed": True, "crown": {
        **champ,
        "enabled": bool(enabled),
        "image": art,
        "player_ids": crowned_player_ids(conn, champ["league_year_id"], champ["team_id"]),
    }}


def set_enabled(conn, org_id: int, enabled: bool) -> Dict[str, Any]:
    """The champion club switches its crown on or off. Only the reigning
    champion has one to switch: PermissionError for any other club."""
    _require_installed(conn)
    champ = reigning_champion(conn)
    if not champ:
        raise ValueError("no World Series champion is recorded yet")
    if int(org_id) != champ["org_id"]:
        raise PermissionError("only the reigning World Series champion can show the crown")
    conn.execute(text("""
        INSERT INTO champion_crowns (league_year_id, enabled, enabled_updated_at)
        VALUES (:ly, :on, CURRENT_TIMESTAMP)
        ON DUPLICATE KEY UPDATE enabled = VALUES(enabled),
                                enabled_updated_at = VALUES(enabled_updated_at)
    """), {"ly": champ["league_year_id"], "on": 1 if enabled else 0})
    log.info("crown: org %d turned the crown %s (season %d)",
             champ["org_id"], "on" if enabled else "off", champ["league_year"])
    return get_crown(conn)


def save_image(conn, league_year_id: int, data: bytes) -> Dict[str, Any]:
    """Store a season's artwork (admin). PNG or WebP, at most MAX_IMAGE_BYTES."""
    _require_installed(conn)
    if not data:
        raise ValueError("no image was sent")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(
            f"the image is {len(data) // 1024} KB; the limit is {MAX_IMAGE_BYTES // 1024} KB")
    mime = image_mime(data)
    if not mime:
        raise ValueError("the image must be a PNG or WebP file")
    known = conn.execute(text("SELECT 1 FROM league_years WHERE id = :ly"),
                         {"ly": int(league_year_id)}).first()
    if not known:
        raise ValueError(f"unknown league_year_id {league_year_id}")
    conn.execute(text("""
        INSERT INTO champion_crowns (league_year_id, image, image_mime, image_updated_at)
        VALUES (:ly, :img, :mime, CURRENT_TIMESTAMP)
        ON DUPLICATE KEY UPDATE image = VALUES(image), image_mime = VALUES(image_mime),
                                image_updated_at = VALUES(image_updated_at)
    """), {"ly": int(league_year_id), "img": data, "mime": mime})
    log.info("crown: stored %d bytes of %s for league year id %d",
             len(data), mime, league_year_id)
    return {"league_year_id": int(league_year_id), "bytes": len(data), "mime": mime}


def get_image(conn, league_year_id: int) -> Optional[Tuple[bytes, str]]:
    """(bytes, mime) of a season's artwork, or None."""
    if not is_installed(conn):
        return None
    row = conn.execute(text("""
        SELECT image, image_mime FROM champion_crowns
        WHERE league_year_id = :ly AND image IS NOT NULL
    """), {"ly": int(league_year_id)}).first()
    if not row:
        return None
    return bytes(row[0]), str(row[1] or "image/png")
