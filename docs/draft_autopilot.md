# Draft: plans, autopilot, the clock by round and draft days

How the 20-round draft runs without anyone having to sit through it. Code:
`services/draft_auto.py` (the rules), `services/draft.py` (the draft itself),
`services/discord_draft.py` (what it posts). The older guide,
`docs/draft_frontend_guide.md`, still describes the endpoints that have not
changed (state, board, pick, trades, signing).

## Turning it on

Run `migrations/season2_draft_autopilot.sql` (two tables, idempotent). Until
it has run, the draft behaves exactly as before: one clock length, rounds
marked live or auto, auto picks by the consensus ranking. `GET /draft/state`
says which with `plans_installed`.

## How a pick is made

Every round runs on the clock. When a club is on the clock:

| The club is... | What happens |
|---|---|
| on autopilot (its own switch, no owner or GM, or the admin's "automate all") | its automatic pick is made at once |
| anyone else | it has the round's clock; if the clock runs out, its automatic pick is made |

The automatic pick is, in order:

1. **The board.** The first player still available on the club's ordered
   list (`draft_player_queue`). The board overrides everything.
2. **The plan.** The best player who fills a need the plan still has open.
   Among open needs, the one whose best player rates highest wins.
3. **Best available.**

"Best" is always the club's own scouts' view (the fogged ratings and
potentials that club is shown), never the true values. A need is ranked by
the rating for that need: a reliever by his relief rating, a starter by his
starting rating, a middle infielder by the better of second base and
shortstop.

### A plan

```json
{
  "targets": [
    {"group": "MI", "count": 2, "ready": false},
    {"group": "COF", "count": 1, "ready": true},
    {"group": "SP", "count": 5, "ready": false}
  ],
  "lean": 1,
  "age": "younger",
  "source": "any",
  "avoid": []
}
```

- `group`: `SP RP P C 1B 2B 3B SS LF CF RF MI CI IF COF OF BAT`.
- `ready`: only players with the positional experience to play one of the
  need's spots at once (effective familiarity at or over the ready line of
  the level draftees start at). Ignored for pitching needs.
- A position player fills a need he rates within 5 points of his best spot
  at. Any pitcher fills a pitching need.
- A pick counts once, toward the first need in the plan's order it fills.
- `lean`: -2 (what he is today) to 2 (ceiling): the weight of the shown
  potentials against the shown rating.
- `age`: `any`, `younger`, `older`. `source`: `any`, `college`, `hs` (ignored
  when nobody from that source is left).

## The clock and the draft days

Stored per draft in `draft_settings`; the defaults:

| | |
|---|---|
| Round 1 | 300 seconds a pick |
| Rounds 2 and 3 | 180 seconds |
| Every other round | 90 seconds |
| Day 1 | rounds 1-2 |
| Day 2 | rounds 3-5 |
| Day 3 | rounds 6-20 |

After the last pick of a draft day the draft goes to `PAUSED` with
`day_break: true` and waits. The next day starts with the **Draft: start the
next draft day** job (`draft_start_day`, for the league calendar) or
`POST /draft/admin/resume`. `draft_start` still starts day 1.

Picks for clubs on autopilot are made by the draft clock thread
(`services/draft_clock.py`, every 3 seconds, up to 100 a pass) and, straight
after a human pick, in the same request. With every club on autopilot a
30-pick round takes a few seconds.

## Signing

A drafted player always signs for his slot value: an offer at or above it
is accepted. His ask is never above his slot. A lower offer is the earlier
gamble (class willingness, three offers, then he goes back to school).

## Endpoints

New:

| | |
|---|---|
| `GET /draft/prospects` | The pool as `viewing_org_id`'s scouts see it. `page`, `per_page` (max 100), `sort` (`rank`, `name`, `age`, `best`, `potential`, `need:<group>`, any shown rating or potential key), `dir`, `search`, `source`, `ptype`, `need`, `ready`, `status` (`board`, `scouted`, `unscouted`), `available_only`. Covers the top 1,500 by consensus rank plus the club's board and everyone it has scouted; a `search` reaches the whole pool. |
| `GET /draft/prospects/by-id?ids=` | Named prospects, in the order asked (a board). |
| `GET /draft/plan/<org>` | `{installed, autopilot, plan, board, needs}`. |
| `POST /draft/plan` | `{league_year_id, org_id, plan?, autopilot?, board?, updated_by?}`. What is left out stays. Allowed until the picks are over. Org-token checked. |
| `GET /draft/plan/<org>/preview?count=` | The club's next automatic picks as things stand, each with its reason, and how far each need is filled. |
| `POST /draft/admin/autopilot` | `{league_year_id, on, org_id?}`: one club, or every club ("automate all") without `org_id`. |
| `POST /draft/admin/settings` | `{league_year_id, clock?, clock_default?, days?, announce_rounds?}`. |

Changed:

- `GET /draft/state` adds `plans_installed`, `round_clock_seconds`, `clock`,
  `days`, `day`, `day_break`, `automate_all`, `autopilot_org_ids`,
  `on_clock_org_id`.
- `POST /draft/admin/initialize` makes every round a clocked round when no
  `live_rounds` is given (it was rounds 1-3). Rounds marked `auto` still work
  as before, with `run-auto-rounds`.
- WebSocket: `draft_autopilot_changed`, and `draft_state_change` carries
  `day_break: true` at the end of a draft day.

## Discord

Three messages in the catalogue (Discord, Bot & Routing), each routed and
switched like the others:

| Message | When | What |
|---|---|---|
| Draft picks | As each pick of the first rounds is made | A card for each pick (`draft_pick` card) of the announced rounds: 2 unless `announce_rounds` says otherwise. |
| Draft round round-ups | When each later round finishes | Every pick of the round on list cards. |
| Draft classes | When the last pick is made | Each club's whole class, a message a club. |

The draft clock posts what is due every 15 seconds while posting is live.
The **Draft: post to Discord** job (`draft_post_discord`) does the same by
hand, and is how to see a dry run. Nothing posts twice: what has gone out
is in `discord_posts` (season = league year id, week = round).

The `draft_pick` card is new in the clip service (`viewer/service/cards.ts`),
so the `clips` container has to be rebuilt with the API.

## Not done

- No draft lottery: the order is the reverse of the standings.
- The `/draft/eligible` endpoint is unchanged and still orders by the
  consensus ranking; the interface no longer uses it.
