# League calendar

One schedule of everything the league does, in real date and time. It comes from the admin scheduler and feeds:

- the public schedule page;
- calendar subscriptions (`.ics`);
- the admin *Jobs → League Calendar* view and the admin Timeline;
- any service that needs to know when something happens next.

The engine is `services/league_events.py`. The public endpoints are in `calendar_feed/__init__.py`.

## How events are produced

Every league action is a **job type** (`services/jobs`), so every action can be scheduled. A **scheduled job** has one of these schedules:

| Schedule | Fires automatically | On the calendar |
|---|---|---|
| `cron`, `interval`, `once` | yes | each fire, as `scheduled` |
| `planned` | **no**, the admin runs it by hand ("Run now") | at its date, as `planned`. Once the date passes without a successful run it shows `delayed` |
| `manual` | no | not shown |

A job of type `milestone` does nothing. Use it with `planned` or `once` to put a date on the calendar with no action behind it, such as the trade deadline, a lineup lock or an announcement.

**Projection.** Future fires are replayed in time order against the league's current state:

- The daily sim's fires become "Week 14 games (subweek c)". The labels include "Opening day", "Regular season ends", "Postseason begins" and postseason weeks.
- "Free agency round N" is numbered from the current round.
- Recruiting and IFA weeks are shown as "N of total".
- Phase changes count. A planned "Open free agency" on Dec 10 means the daily FA-round job is projected only from Dec 10 onward.
- A fire that the job's phase guard would skip in the projected state is left off.

The **time** of an event comes from the schedule and is reliable. The **label** can depend on how the season plays out; when it does, the event has `tentative: true`. This applies to postseason weeks that are not scheduled yet, and to games beyond the generated schedule.

Past events are the job runs that finished in the window (`status: done`).

## Public API (read-only, no auth)

### `GET /api/v1/calendar`

| Param | Default | |
|---|---|---|
| `from`, `to` | 7 days ago, 60 days ahead | ISO 8601. The window can be at most 400 days. |
| `categories` | all public | Comma list, e.g. `games,free_agency` |
| `include_past` | `1` | `0` drops finished events |

```json
{
  "generated_at": "2026-12-06T15:00:00Z",
  "window": {"start": "...", "end": "..."},
  "league_timezone": "America/New_York",
  "now": {"phase": "FREE_AGENCY", "league_year": 2027, "week": 0, "subweeks_done": []},
  "categories": {"games": {"label": "Games", "public": true}, "...": {}},
  "events": [
    {
      "id": "j12-1765371600-0",
      "title": "Free agency round 3 processes",
      "category": "free_agency",
      "start": "2026-12-10T13:00:00Z",
      "end": "2026-12-10T13:30:00Z",
      "status": "scheduled",
      "tentative": false,
      "public": true,
      "job_id": 12,
      "job_type": "fa_advance_round",
      "detail": {"round": 3},
      "note": null
    }
  ]
}
```

Event fields:

- `start` and `end` are UTC. Render them in the user's own zone; `league_timezone` is the admin's zone, for reference only.
  - `end` is a display length (30–60 min by category), not a real duration. Most actions take seconds.
- `status` is one of:
  - `done`: finished, from run history
  - `running`: in progress
  - `scheduled`: the scheduler will fire it at `start`
  - `planned`: an announced date that the admin runs by hand, so it may move
  - `delayed`: a planned date that has passed without a run
- `tentative: true`: the label is a projection. Show "projected" or similar.
- `detail` may contain:
  - `year`, `week`, `subweek`, `games` (number of games scheduled)
  - `round` (FA)
  - `week` and `total` (recruiting, IFA)
  - `level` (postseason)
  - `event_id` and `step` (WBC)
- `note` is text the admin wrote for users.
- `id` is stable for a given job and time. It changes when the admin moves the job, so use it as a React key, not as a permanent reference. Past events have ids `r<run_id>`.

**Categories:**

| Key | Label | Public by default |
|---|---|---|
| `games` | Games | yes |
| `postseason` | Postseason | yes |
| `special_events` | All-Star & WBC | yes |
| `season` | Season milestones | yes |
| `free_agency` | Free agency | yes |
| `draft` | Draft | yes |
| `recruiting` | Recruiting | yes |
| `ifa` | International signing | yes |
| `finance` | Finance | no, never public unless a job is set to show |
| `admin` | League admin | no, never public unless a job is set to show |

### `GET /api/v1/calendar/next`

Returns `{"next": {"free_agency": <event>, "games": <event>, ...}}`, the next upcoming event in each category. Use it for countdowns: "Next FA round in 3h 12m" on the FA page, "Recruiting week 7 processes Friday 7:00 PM" on the recruiting board, and "Next game day" on the dashboard.

### `GET /api/v1/calendar.ics`

An iCalendar feed covering 30 days back to 180 days ahead. It accepts `categories` and `name`, and is cached for 5 minutes.

- Users subscribe with the URL in Google Calendar (*Other calendars → From URL*), Apple Calendar or Outlook. Their calendar then updates on its own; most clients poll every few hours.
- Offer one link per interest, for example `…/calendar.ics?categories=games,postseason&name=Game%20days` or `…?categories=free_agency,draft`.
- Projected and planned events are marked `STATUS:TENTATIVE`.

### Live updates

Clients on the existing websocket get `{"type": "calendar_updated", "at": "..."}` in two cases: when the admin creates, edits, toggles or deletes a scheduled job, and after a public job runs. Refetch on that message. Phase changes made outside the scheduler appear within 60 s, because the server cache lasts that long.

## Suggested schedule page

- An agenda list grouped by day, or a month grid. Use the category for colour and a filter.
- Show a "projected" mark for `tentative` events, and "date announced, may move" for `planned`.
- Show `delayed` events as "running late".
- Keep the next 2–3 events pinned at the top using `/calendar/next`.
- Add a "Subscribe" button that copies the `.ics` URL.

## For services (Python)

```python
from services.league_events import get_calendar, next_event, next_events

next_event(engine, category="free_agency")      # next FA event or None (includes private jobs)
next_event(engine, job_type="recruiting_advance_week")
next_events(engine)                              # {category: event} for public categories
get_calendar(engine, start=..., end=..., public_only=False, categories=["games"])
```

Results are cached for 60 s per process and the cache is cleared on job changes, so calling these from a request handler is cheap. The admin Timeline gets its week-to-date projection from `get_calendar`.

## Admin: putting things on the calendar

In *Jobs → Scheduled Jobs*, create or edit a job:

- **Schedule.** Use cron, interval or once for automatic actions. Use **Planned date** for anything you run by hand but want users to see coming, such as opening free agency, draft day or end of season.
- **League calendar section:**
  - Show or hide it on the public calendar (the default follows the category).
  - Override the category.
  - Set a custom title, e.g. `Game day: week {week}`.
  - Add a note for users.
- **Presets** include *Open free agency (planned)*, *Draft day (planned)* and *Trade deadline (milestone)*.

*Jobs → League Calendar* shows the result. *What users see* is the public view; *Everything* adds private categories, and *Show skipped fires* adds fires a phase guard would drop.

Job types added with the calendar:

| Job type | Action | Skips (instead of failing) when |
|---|---|---|
| `draft_start` | start the initialized draft | draft not in SETUP |
| `draft_run_auto_rounds` | pick the current run of auto rounds | not in progress / live round |
| `draft_advance_signing` | close picks, open signing | not in progress or paused |
| `draft_complete` | end signing | not in SIGNING |
| `playoffs_generate` | seed and create a level's bracket (MLB, MiLB 5–8, college 64-team field) | the bracket exists |
| `playoffs_advance` | next round when the current one is complete | nothing to advance |
| `conf_tournaments_generate` / `_advance` | college conference tournaments | already exist / nothing to do |
| `recruiting_rankings_regenerate` | rebuild HS star rankings | — |
| `allstar_simulate` | play an All-Star event whose rosters are set | event not ready |
| `wbc_step` | one WBC stage (rosters → pool games → pool results → knockout → advance) | event not at that stage, or the knockout round is unfinished |
| `milestone` | nothing; a date on the calendar | — |

All-Star rosters are picked by hand, so creating the event stays in the All-Star tab and only the game itself is schedulable. IFA auctions are started by clubs, not the league, so they are not a job.

Draft picks are not projected one by one: the clock gives the current pick a deadline, and CPU teams pick instantly. Schedule the draft's start and the auto rounds, and the calendar shows those.

## Schema

`scheduled_jobs` gains `calendar_public`, `calendar_title`, `calendar_category` and `calendar_note`. They are added lazily by `job_scheduler.ensure_schema`; `migrations/scheduled_jobs_calendar.sql` is the same DDL. `schedule_kind` also accepts `planned`.
