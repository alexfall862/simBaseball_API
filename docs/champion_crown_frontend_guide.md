# Champions' crown — frontend guide

Code: `services/champion_crown.py`, routes in `awards/__init__.py`.
Base URL `/api/v1`. Needs `migrations/season2_champion_crown.sql`; until it is
applied `GET /awards/crown` answers `installed: false` and the writes answer 400.

## What it is

The World Series winners made a crown graphic. Each season's champion adds one
item to it. The artwork is drawn off-site and uploaded by an admin, one version
per season. The reigning champion club may switch on showing the crown over its
players' faces.

A player wears it only when both hold:

- he earned the ring: he has that season's `world_series` award with the club, and
- he is on that club's MLB (level 9) roster now.

The server works that out and returns the ids, so the interface only checks
`enabled`, `image` and whether the player's id is in `player_ids`.

The reigning champion is the newest season with a `world_series` award: the
crown is worn through the season after the title (the 2026 champions wear it in
2027) until the next World Series is won. Artwork is uploaded under the season
the title was won. When a new champion is crowned the switch starts off for them, and until their artwork
is uploaded `image` is the newest earlier version.

## `GET /awards/crown`

```json
{
  "installed": true,
  "crown": {
    "league_year_id": 1, "league_year": 2026,
    "org_id": 7, "team_id": 7,
    "team_abbrev": "CHC", "team_city": "Chicago", "team_name": "Cubs",
    "enabled": true,
    "image": {
      "league_year_id": 1, "league_year": 2026,
      "version": "20261207183000",
      "path": "/awards/crown/image/1?v=20261207183000"
    },
    "player_ids": [101, 102, 103]
  }
}
```

`crown` is null when no World Series has been won. `image` is null when no
artwork has been uploaded. `player_ids` is filled whether or not the crown is
on. `image.path` is relative to the base URL.

## `GET /awards/crown/image/{league_year_id}`

The artwork (PNG or WebP). With `?v=` the reply may be cached for good: new
artwork has a new version. 404 when that season has none.

## `POST /awards/crown/display`

Body `{ "org_id": 7, "enabled": true }`. Answers the same shape as the GET.

A club action: checked by the club token (`X-Org-Token`, `ORG_TOKEN_MODE`) like
free agency offers. `403 forbidden` for any club but the reigning champion.
Admin credentials may switch it too (send the champion's `org_id`); the admin
panel's Awards tab has the button.

## `POST /awards/crown/image/{league_year_id}` (admin)

`multipart/form-data`, file in `image`. PNG or WebP with a transparent
background, at most 2 MB. On the admin route guard. The admin panel's Awards
section has an upload card for it. `201 { league_year_id, bytes, mime }`.

Uploading artwork does not switch the crown on; that is the club's choice.
