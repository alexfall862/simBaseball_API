# League calendar: guide for the interface team

**For:** the developers of `simsn-interface-v2` building schedule pages, countdowns and calendar subscriptions for **baseball** (SimMLB / college baseball) and **volleyball** (SimCVB / SimPVB).
**Written:** 2026-12-06. Both backends serve this today. Where this guide and an API disagree, the API wins: baseball `docs/LEAGUE_CALENDAR.md`; volleyball `docs/interface-handoff/02-api-reference.md` section 23.

## What it is

Each sport's API can now say **what the league will do next, and when, in real date and time**: game days, free-agency rounds, recruiting weeks, the draft, tournament rounds, offseason steps and announced dates. Before this, the site could only show the current week and phase.

The calendar is projected from the league's real schedule. Baseball projects from its scheduled admin jobs, volleyball from its real-time league clock. So a time is a commitment, not a guess, unless the event is marked as projected (see "Statuses and marks").

Three things to build, each with its own section below:

1. **A calendar page per sport:** an agenda or month view of upcoming league events.
2. **Countdowns** on the pages that need them: "Next FA round in 3h 12m", "Next match day Tue 7:00 PM".
3. **A Subscribe button:** a calendar feed users add to Google, Apple or Outlook, which updates on its own.

## The two APIs at a glance

They follow the same idea but have **different response shapes**. Write one frontend type and one adapter per sport (section 4); don't let the raw shapes reach components.

| | Baseball | Volleyball |
|---|---|---|
| Base | `baseballUrl` (`https://simbaseball.afwh.app/api/v1/`, trailing slash) | volleyball API base, as set up for the handoff |
| Scope | One calendar for the whole baseball world: MLB and college together | Per league: `/leagues/:LeagueID/...`. A college **or** pro league id returns both leagues' events, each tagged with its own `LeagueID` |
| Calendar | `GET calendar?from&to&categories&include_past` | `GET leagues/:LeagueID/calendar?From&To&Categories` |
| Next per category | `GET calendar/next` → `{ next: {cat: event} }` | `GET leagues/:LeagueID/calendar/next` → `{ Next: {Cat: event} }` |
| Feed | `GET calendar.ics?categories&name` | `GET leagues/:LeagueID/calendar.ics?Categories&Name` |
| Key style | lowercase snake | PascalCase |
| Default window | 7 days back to 60 ahead (the past is included) | now to 60 ahead (upcoming only) |
| Window limit | 400 days (else 400) | 400 days (else 400 `BAD_WINDOW`) |
| Past events | yes, `status: "done"` | no. Past results stay on the schedule and results pages |
| Freshness | `Cache-Control: max-age=60`; websocket message `calendar_updated` (see section 5) | `ETag` and `Cache-Control: max-age=60`; polling only |
| Auth | none | none, but a stale token returns 401 (handoff ground rule 5) |

## Concepts

**Times.** Every time is ISO 8601 **UTC**. Always render in the viewer's own zone. The league zone in the response (`league_timezone` / `TimeZone`) is for reference only, e.g. a small "league time: ET" hint.

**What the time of a game event means differs by sport:**

- **Baseball:** when the sim runs that slate and results post. There is no live viewing; a "Week 14 games (subweek c)" event at 11:00 means results land at 11:00.
- **Volleyball:** when the match day **starts airing**, its first start window. `Windows` lists every start window that day (e.g. 16:00–21:00 local), and `EndsAt` is the last window plus 45 minutes. Show "Matches from 4:00 PM" and, where there is room, the window list.

**End times.** A baseball `end` is a display length only (15–60 minutes by category); the actions themselves take seconds. Use it for calendar block height, not as information.

**Statuses and marks.** Show these words, or close equivalents, consistently:

| Value | Sport | Meaning | Suggested display |
|---|---|---|---|
| `done` | baseball | Already happened (from the run log) | Muted or ticked; within the window only |
| `running` | baseball | In progress right now | "In progress" pill |
| `next` | volleyball | The committed next step | Highlight. If its time is already past, the league is a few minutes late; show "Any minute now" rather than a negative countdown |
| `scheduled` | both | Will happen at that time | Normal |
| `planned` | baseball (volleyball later) | A date the commissioner announced and will carry out by hand. It can move | "Announced date" mark |
| `delayed` | baseball (volleyball later) | An announced date has passed and it has not happened yet | "Running late" mark |
| `on_hold` | volleyball | The league is paused or real time is off. The order is known but the times are not (`StartsAt` is null), and only the rest of the current season is listed | List under a "League paused, dates to be announced" header, without times |
| `tentative: true` | baseball | The **label** is a projection, e.g. postseason weeks before the bracket exists. The time is still the schedule's | Small "projected" tag |
| `Projected: true` | volleyball | The event is in a **later season**, and its dates move if the league is held between seasons | Small "projected" tag |

**Categories.** Use them for colour, filters and subscription presets. Read the labels from the response; don't hard-code them.

- **Baseball:** `games`, `postseason`, `special_events` (All-Star, WBC), `season` (opening day, season end, milestones such as the trade deadline), `free_agency`, `draft`, `recruiting`, `ifa`. `finance` and `admin` exist but are not in the public feed. Baseball does not split MLB from college games: `games` covers every level.
- **Volleyball:** `college_matches`, `pro_matches`, `recruiting`, `college_postseason`, `pro_postseason`, `offseason`, `pro_offseason`, `season`. Filter by the event's `LeagueID` to separate SimCVB from SimPVB where a category could hold either.

**Event ids.** An event's id (`id` / `EventID`) is stable for the same step across calls. Use it as the React key. Don't store it long-term: a baseball id changes if the commissioner moves the job.

## One frontend type and two adapters

Put this in a shared models file (e.g. `src/models/leagueCalendar.ts`), and each adapter in its sport's service file.

```ts
export type CalendarStatus = 'done' | 'running' | 'next' | 'scheduled' | 'planned' | 'delayed' | 'on_hold';

export interface LeagueCalendarEvent {
  id: string;
  title: string;
  category: string;          // the sport's own key
  categoryLabel: string;
  start: Date | null;        // null only for volleyball on_hold
  end: Date | null;
  status: CalendarStatus;
  projected: boolean;        // baseball `tentative`, volleyball `Projected`
  note: string | null;       // commissioner text (baseball today)
  windows: string[];         // volleyball match-day start windows ("16:00", league time); [] otherwise
  leagueId: number | null;   // volleyball only
  week: number | null;
}

export interface LeagueCalendar {
  generatedAt: Date;
  leagueTimeZone: string;
  categories: { key: string; label: string }[];
  events: LeagueCalendarEvent[];
}
```

**Baseball adapter** (`baseballService.ts`):

```ts
getCalendar: async (from?: Date, to?: Date, categories?: string[]): Promise<LeagueCalendar> => {
  const q = new URLSearchParams();
  if (from) q.set('from', from.toISOString());
  if (to) q.set('to', to.toISOString());
  if (categories?.length) q.set('categories', categories.join(','));
  const d = await GetCall<any>(`${baseballUrl}calendar?${q}`);
  const labels: Record<string, string> = Object.fromEntries(Object.entries(d.categories).map(([k, v]: any) => [k, v.label]));
  return {
    generatedAt: new Date(d.generated_at),
    leagueTimeZone: d.league_timezone,
    categories: Object.entries(labels).map(([key, label]) => ({ key, label })),
    events: d.events.map((e: any) => ({
      id: e.id, title: e.title, category: e.category, categoryLabel: labels[e.category] ?? e.category,
      start: new Date(e.start), end: e.end ? new Date(e.end) : null, status: e.status,
      projected: !!e.tentative, note: e.note ?? null, windows: [], leagueId: null,
      week: e.detail?.week ?? null,
    })),
  };
},
```

**Volleyball adapter** (`volleyballService.ts`). Windows arrive as strings in the league's time; the adapter keeps them as they are.

```ts
getCalendar: async (leagueId: number, from?: Date, to?: Date, categories?: string[]): Promise<LeagueCalendar> => {
  const q = new URLSearchParams();
  if (from) q.set('From', from.toISOString());
  if (to) q.set('To', to.toISOString());
  if (categories?.length) q.set('Categories', categories.join(','));
  const d = await GetCall<any>(`${vbUrl}leagues/${leagueId}/calendar?${q}`);
  const labels: Record<string, string> = Object.fromEntries(d.Categories.map((c: any) => [c.Key, c.Label]));
  return {
    generatedAt: new Date(d.GeneratedAt),
    leagueTimeZone: d.TimeZone,
    categories: d.Categories.map((c: any) => ({ key: c.Key, label: c.Label })),
    events: d.Events.map((e: any) => ({
      id: `${e.LeagueID}:${e.EventID}`, title: e.Title, category: e.Category, categoryLabel: labels[e.Category] ?? e.Category,
      start: e.StartsAt ? new Date(e.StartsAt) : null, end: e.EndsAt ? new Date(e.EndsAt) : null,
      status: e.Status, projected: !!e.Projected, note: null, windows: e.Windows ?? [],
      leagueId: e.LeagueID, week: e.Week || null,
    })),
  };
},
```

Do the same for the `next` routes: map `next` / `Next` values with the same per-event function.

## Fetching and keeping it fresh

- **Use the existing `GetCall`.** Nothing special is needed for caching:
  - The browser's HTTP cache honours `Cache-Control: max-age=60`.
  - For volleyball, the browser also revalidates with the `ETag` by itself. A 304 reaches your code as a normal 200 with the cached body.
  - Don't add your own `If-None-Match` header unless you also handle a 304 yourself.
- **Refetch** when the calendar page or a countdown gains focus (`visibilitychange`), and every 2–5 minutes while it is open. That is enough for both sports.
- **Baseball websocket.** The baseball API also sends `{"type": "calendar_updated"}` on its websocket when the schedule changes. The site's `useWebSockets` hook currently **drops it**, because it only accepts timestamp messages with a numeric `ID`. Polling alone is fine. If you want instant updates, have the hook pass `calendar_updated` to a callback that refetches. Don't store it as a timestamp.
- **Never block the dashboard.** Load calendar data in the background, as lacrosse does; a slow or unavailable sport API must not hold up the page. Handle errors locally ("Schedule unavailable"), not with a global error.
- **Volleyball tokens:** always take a fresh token from `getFirebaseIdToken()`. A stale token on a public route returns 401.

## The calendar page

- **Routes ❓.** These need the repository owner's decision:
  - Baseball: `/mlb/calendar` and `/collegebaseball/calendar`. Both show the same feed, and the college view could pre-filter to college-relevant categories.
  - Volleyball: `/cvb/calendar` and `/pvb/calendar`, matching the handoff route table.
- **Layout:**
  - An agenda list grouped by the viewer's **local** day, with the 2–3 next events pinned at the top from the `next` route.
  - A month grid is optional; the agenda is the essential view.
  - Group with `Intl.DateTimeFormat(undefined, { weekday: 'short', month: 'short', day: 'numeric' })`, and format times with `{ hour: 'numeric', minute: '2-digit' }`. No date library is needed.
- **Filters:** category chips built from `categories`, defaulting to all. For volleyball, add a college / pro toggle that filters by `leagueId`.
- **Each row:**
  - time;
  - title;
  - the category label as a coloured chip;
  - the status or mark from the statuses table above;
  - `note` under the title when present;
  - for a volleyball match day, "Matches from 4:00 PM", with the window list on hover or expand.
- **Window controls:** "Next 2 weeks / 30 days / 60 days". For baseball, also offer "Show past week", which uses the `done` events.
- **Empty and paused states:**
  - No events: "Nothing scheduled in this window."
  - Volleyball `on_hold`: "The league is paused. Dates will be announced," with the ordered list below it and no times.
- **Accessibility:** expose the real date and time as text, and the full date as a `title` or `<time dateTime>`, not as a colour only.

## Countdowns

Fetch `next` once per page and tick the countdown on the client every 30–60 seconds. Refetch when it reaches zero, and when focus returns. Suggested placements:

| Page | Baseball category | Volleyball category |
|---|---|---|
| Dashboard / landing | `games` ("Next games") | `college_matches` or `pro_matches` |
| Free agency | `free_agency` ("Next FA round processes in …") | `pro_offseason` (pro free agency) |
| Recruiting board | `recruiting` | `recruiting` ("Next recruiting round Wed 7:00 PM") |
| Draft | `draft` | `pro_offseason` (draft) |
| Playoffs / tournament | `postseason` | `college_postseason`, `pro_postseason` |
| Transfer portal, staff | — | `offseason` |

Countdown text rules:

- Under an hour: "in 42 min". Under a day: "in 5 h 10 min". Further away: "Tue 7:00 PM".
- For `planned` events, prefix "Announced:".
- For a past `next` (volleyball) or a `delayed` event (baseball): "Any minute now" or "Running late". Never show a negative countdown.

## Subscribe

Add a **Subscribe** button on the calendar page that opens a small menu of presets. Each preset is one feed URL.

- **Baseball presets** (`…/api/v1/calendar.ics?categories=…&name=…`):
  - "Game days": `games,postseason`
  - "Offseason: FA, draft, IFA": `free_agency,draft,ifa`
  - "Recruiting": `recruiting`
  - "Everything": no `categories`
- **Volleyball presets** (`…/api/v1/leagues/{id}/calendar.ics?Categories=…&Name=…`):
  - "CVB match days": `college_matches,college_postseason`
  - "PVB match days": `pro_matches,pro_postseason`
  - "Recruiting and offseason": `recruiting,offseason`

  Volleyball parameter names are capitalized; baseball's are lowercase.

Ways to subscribe:

- **Copy link:** the `https://` URL, with a hint: "Google Calendar → Other calendars → From URL; Outlook → Add calendar → Subscribe from web".
- **Apple / one-click:** the same URL with `webcal://` instead of `https://`.
- **Google one-click:** `https://calendar.google.com/calendar/render?cid=` followed by the URL-encoded `webcal://` URL.

Tell users how feeds behave:

- Calendar apps refresh subscriptions on their own schedule: Google every few hours, Apple about hourly. The site is always the most current view.
- Projected and announced events appear as "tentative".
- The feeds have no personal data and need no sign-in, so anyone with a link sees the same public schedule.

## Gotchas

- **Two shapes:** keep the adapters as the only place that knows the raw field names.
- **Time zones:** never format with the league zone unless you label it. The league zone is a hint, not the display zone.
- **`start` can be null** for volleyball `on_hold`. Sort those after the timed ones, and keep the API's order among them.
- **Baseball past events** only come back when the window starts in the past. The default does that; pass `include_past=0` for countdown-only uses.
- **Baseball game events** don't say which levels play. Show the title as given ("Week 14 games (subweek c)"); per-level detail stays on the existing schedule pages.
- **Volleyball league ids:** a pro league id returns the college league's events too. Filter by `leagueId` if a page should show only one league.
- **Polling:** don't poll faster than once a minute. Responses are cached for 60 s anyway.
- **Titles:** treat `title` and `note` as plain text and render them escaped.

## Questions for the repository owner ❓

1. The calendar page routes for each sport (see "The calendar page").
2. Whether the dashboard shows a "Coming up" strip (the next 3 events) for the user's selected league.
3. Whether to extend `useWebSockets` for baseball's `calendar_updated` message, or to stay on polling for both sports, which is simpler and consistent.
4. Category colours shared across sports, e.g. matches blue, postseason gold, market and recruiting green, offseason grey, so the two sports' calendars feel like one product.
