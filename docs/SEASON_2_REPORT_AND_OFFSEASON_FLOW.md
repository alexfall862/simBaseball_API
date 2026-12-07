# Season 2: what changed, how the offseason flows, and where the interface needs work

Written 2026-12-06 from the commit range `c2a10ee..HEAD` (2026-10-02 → 2026-12-06, 15 commits, 241 files, +34k / −5.7k lines) and the season-2 docs in `docs/`. Purpose: find the places in the user interface (`simsn-interface-v2`) that need new or updated displays.

**Limits of this report.**
- Most commit messages say nothing useful. Almost all of the backend work landed in one commit, `4779732` (2026-11-08, 204 files, +24k lines), titled "Add unit tests for job scheduler…". So this report is organized by feature, not by commit. The feature history comes from `MASTER_PLAN_SEASON_2.md` §3a, §11–17, and from the file lists of each commit.
- The interface repo is not checked out on this machine. I could not check which items it already handles. Every "UX impact" below is what the API now expects. It is not a confirmed gap in the interface.

---

## Part 1 — What was committed for season 2

### 1.1 Commit map

| Commit | Date | What it actually contains |
|---|---|---|
| `c2a10ee` | 10-02 | Playoff settings migration (baseline for the season-2 audits) |
| `d86d1fe` | 11-08 | Renamed the old admin template to `legacy.html` |
| **`4779732`** | 11-08 | **The bulk of season 2.** Rollover fixes A1–A12, the calendar overhaul, graduation, retirements, new classes, draft completion (ranking, negotiation, server clock, trade proposals), FA end-of-window and pricing, progression snapshots and diagnostics, training camp, job scheduler, timeline, the admin SPA rewrite (≈70 new JS modules), admin auth guard, 6 migrations, 4 test files, and the master plan, runbook, interface change list and draft/camp guides |
| `d61fd63`, `01031a2` | 11-08 | `scripts/season2_camp_migration.py` (one-off data migration for camp and progression) |
| `dc0b146` | 11-08 | Camp moved from end-season to a **preseason replay** step; progression dice are now seeded |
| `c073074` | 11-16 | WebSocket ping interval and connection handling |
| `d696c76` | 11-21 | **Contract extensions**: eligibility rules, pending-extension storage, `extension_eligible` / `has_extension` |
| `3416c4a` | 11-21 | **FA durability** (failed-signing fall-through, offer reservations, falling asks, notifications, club tokens, outcome data, median market rate); **awards history** endpoint; the two **Offseason UX checklists** |
| `71e0585` | 11-21 | **IFA fixes** (bonus charged to cash, per-auction isolation, offseason window as checklist step 10, clubs can start auctions again); **admin seat management** (`/admin/assignments`) |
| `fef5e0d` | 11-22 | **Offer value** (bonus counts ×1.15) and the **veteran minimum** ($1M for 6+ service years) |
| `f81bab8`, `cdaa11a` | 12-06 | Admin UI polish (login gate, `core/live.js`) |

### 1.2 Changes by area

#### A. Calendar and rollover correctness
| Change | Effect on users |
|---|---|
| **End Season now starts the new year at once.** The calendar moves to Y+1, week 0, `OFFSEASON`. FA, the draft, recruiting and IFA all run under the **new** `league_year_id`. | Pages keyed on `current_league_year_id` show an **empty** year all offseason. `SeasonContext` gained `display_league_year_id` / `display_league_year` / `display_season_id` for standings, results, leaders and stats. |
| Contracts expired one season early (A1). Fixed. | Multi-year deals and class years are now correct. |
| Offseason signings are stamped Y+1, with the bonus booked to Y+1 and no game week (A2). | Budgets, payroll projections and the ledger show offseason moves against next season. |
| displayovr is refreshed at end-season and at draft completion (A7 / P1 / P2). Free agents are now included. | Ratings visibly jump twice an offseason. displayovr is a **percentile within level and position**, not a trend. |
| Waiver priority, `game_results.season` lookups and hardcoded 2026 fallbacks are fixed (A9, A10, A12). | No direct UI work. |
| WebSocket timestamp messages carry `type: "timestamp"`. | Route on `type`. The second raw socket in the draft hook can be dropped. |

#### B. Amateur pipeline (all new: `services/graduation.py`)
- **HS seniors graduate.** A committed senior enrolls at his college on a 4-year deal. Every senior enters the draft pool.
- **College seniors** leave school and enter the draft pool. **Every college player** is draft-eligible; nobody declares.
- **INTAM** players re-up until 23, then age out. They are kept as FAs at displayovr ≥ 65, else retired.
- **Retirements**: 36+ unsigned, 33+ unsigned and marginal, never-signed at 25. Players also retire at draft completion (`hs_undrafted`, `college_undrafted`). The rows are kept; `player_retirements` is the only marker.
- **New classes**: HS freshmen and INTAM entrants are generated to refill the pools (8,864 / 6,722).
- **Draft completion**: unsigned HS graduates are placed as walk-ons on programs under 28 players (the rest retire). Programs under 25 get generated walk-ons.
- **New transaction types**: `college_enroll`, `walkon_enroll`, `retirement`, `fa_fallback`, `draft_refused`.
- **Year tables** are created at end-season: scouting budgets, IFA state and pools, recruiting state, listed positions.

#### C. Draft (finished)
- The pool is a ranked snapshot taken at end-season (`draft_rank`, `class_year`).
- The **server-side pick clock** auto-picks expired picks. CPU orgs pick instantly.
- **Signing is a negotiation.** Each pick carries a bonus ask (slot × class × talent). The org gets up to 3 offers, each answered with an accept probability. A refusal sends the player back to school.
- Rookie deals: HS → level 4, college → level 5, 3 years, bonus ledgered at signing.
- **Pick trade proposals** (`propose` / `proposals` / `accept` / `reject`) exist, with WS events.
- Shape changes: `GET /draft/picks/{org}` is a **bare array**, `viewing_org_id` is optional, deadlines end in `Z`.
- Still open: HS players are not scoutable by MLB orgs, and `composite_score` / `star_rating` leak on `/draft/eligible`.

#### D. Free agency (reworked twice: 11-08 and 11-21/22)
- `advance-fa-round` is the offseason auction clock. A bid signs on the third advance after it.
- `end-free-agency` signs every contested auction. Unbid auctions → `expired`, and the player gets a **fallback deal** (AAA or L4, `fa_fallback = 1`) that can be released for free before week 1.
- The server now validates offers (AAV ≥ ask, years within range, levels 4–9). Direct signing of a player in an auction is refused.
- **Offer reservations**: an active offer holds its bonus plus first-season salary against cash.
- **Falling asks**: from the third round without an offer, the ask drops 10% per round, with a $1.6M floor.
- **`failed` offer status**: the offer won but could not complete, so the next-best offer signs.
- **Auctions from every season** appear on the board. Don't filter by year on the client.
- **Club tokens** (`X-Org-Token`) on offer and withdraw. The mode is `warn` today.
- **Notifications** to bidders and fallback clubs, prefixed `Free agency:` / `Free agency closed:`.
- **Offer value** = salaries + bonus × 1.15. **Veteran minimum** = $1M per season for 6+ service years.
- **Pricing**: median $/WAR with a ±15%/season cap and a 50/30/20 blended WAR. Admin outcomes report.

#### E. Contract extensions (11-21)
- Eligible: an MLB contract in its final season, a player with 6+ service years, offered by the holding org, once.
- Unlimited offers. 400 errors carry a `code`. Extensions are open any time of year.
- The extension is stored as **pending** (no second roster row) and activates at End Season.
- New fields: `extension_eligible` and `has_extension` on the contract overview and status.
- **Open issue:** releasing or buying out a player with a pending extension is unhandled (§14c).

#### F. International signing (11-21)
- IFA is now an **offseason window**: 20 weeks, admin-advanced, checklist step 10. It runs alongside FA, the draft and recruiting.
- A signing charges cash at once, as well as the bonus pool. New `failed` status.
- Clubs can start auctions again. Start, offer and withdraw take `X-Org-Token`.

#### G. Progression and training camp
- Progression stays at end-season; its dice are seeded. Rating snapshots are taken pre and post (and post-camp). The growth curve extends to 50. There is no age-only retirement.
- **Training camp** (new `/training-camp/*`): one focus skill and an intensity per player (`regular`, `intense`, `max`, with backfire risk). Focus is open from end-season until the admin applies camp (preseason step 14), then locked. Results show steps and backfires only.
- **Caveat**: camp does almost nothing for players aged 29+.

#### H. Awards
- `GET /awards/history`: every season's winners, championship teams, All-Star selections and career leaderboards in one call. Built for an Awards History page.

#### I. Admin and ops (not user-facing, but it changes how the offseason is run)
- The admin SPA was rewritten (Command Center, Phase, Checklist, Timeline, Jobs, Market, …). The legacy UI is still at `/admin/legacy`.
- **Job scheduler** with jobs for sim, FA round, IFA week, training camp, and more. End-season and archive run as jobs.
- **Seat management** (`/admin/assignments`): assign, move or clear owner/GM/manager/scout and college coach seats, and approve or reject takeover requests. Club tokens are issued per org.
- An admin route guard was added. End-user routes are **still unauthenticated** apart from the club token on FA/IFA writes.

#### J. Known API bugs that affect displays
- `GET /stats/player/{id}/career` returns **500 for every player**: the query reads `league_years.season`. This blocks any career view.
- Backend requests still open (from the UX checklists):
  - fallback flag on roster rows
  - projected renewal salaries
  - retired flag on players
  - held money per club
  - `GET /scouting/config`
  - `season_week` on offers
  - college class year and redshirt on roster rows
  - college program on draft entries
  - redshirt endpoint checks
  - college notifications
  - roster targets and recruiting limits exposed by the API

---

## Part 2 — The offseason flow

### 2.1 Phases

`timestamp.get_current_phase()` returns one of `REGULAR_SEASON`, `OFFSEASON`, `FREE_AGENCY`, `DRAFT`, `RECRUITING`.

- FA, the draft and recruiting are **mutually exclusive sub-phases**. Each one starts from `OFFSEASON` and its end returns to `OFFSEASON`. The runbook order is FA → Draft → Recruiting.
- **IFA, extensions, trades, releases and the training-camp focus are not phases.** They run in parallel across the whole offseason.
- There is no `PRESEASON` phase. Camp is an admin step inside `OFFSEASON`.

```
REGULAR_SEASON ──(WS done)──▶ [End Season] ──▶ OFFSEASON (Y+1, week 0)
                                              │
     ┌────────────────────────────────────────┼─────────────────────────┐
     ▼                                        ▼                         ▼
 FREE_AGENCY ──end──▶ OFFSEASON ──▶ DRAFT ──end──▶ OFFSEASON ──▶ RECRUITING ──end──▶ OFFSEASON
 (rounds, admin)                   (clock, signing)              (20 weeks, admin)
     ║ IFA window: 20 admin-advanced weeks, runs alongside all of the above ║
     ║ Training-camp focus open the whole time ║ Extensions / trades / releases ║
                                              │
                         [Schedule] ─▶ [Apply camp] ─▶ [Start New Season] ─▶ REGULAR_SEASON (Y+1, week 1)
```

### 2.2 Step by step: who acts, and what the interface must show

"Admin" is the commissioner. "Club" is an MLB org seat (owner, GM, manager, scout). "Program" is a college coach.

| # | Step (runbook) | Phase | What happens automatically | Admin action | Club actions / sees | Program actions / sees | UX surfaces affected |
|---|---|---|---|---|---|---|---|
| 0 | **Before End Season** | REGULAR_SEASON (postseason) | — | Sim playoff brackets | **Extend** final-year 6+ yr players (last chance; End Season expires them); release / buyout; set training-camp focus for next year only after step 5 | Redshirt; NCAA tournament | Extension flow, contract-status chips, "what happens at season end" view, brackets |
| 1–2 | WS complete, postseason awards | REGULAR_SEASON | Pennant and WS awards written on clinch | Backfill awards; enter MVP / Cy / SS / GG by hand | See champions and awards | — | Awards page, **Awards History** (new endpoint), player award shelf |
| 3–4 | Playoff revenue, interest | REGULAR_SEASON | Ledger entries | Run buttons | Ledger / finances change | — | Finances page |
| **5** | **End Season** (one-shot, ~2 min) | → **OFFSEASON, Y+1 week 0** | Waivers resolved; contracts expire / advance; pre-arb and arb renewals; FA-eligible players into auctions; graduation; retirements; aging and progression; displayovr refresh; 16-week injury tick; new HS / INTAM classes; draft pool built and ranked; Y+1 year tables; extensions activate | Run (job) | **Roster turns over**: renewals, arb salaries, departures to FA, ratings change; payroll moves to Y+1; landing page must switch to `display_*` | **Roster turns over**: seniors gone, committed freshmen arrive, class years advance; HS commits from earlier years enroll | Offseason hub, phase banner, `display_*` vs `current_*` everywhere, transaction feed labels, ratings-changed notice, turnover summary, retired players |
| 6 | Archive season | OFFSEASON | Per-game detail deleted | Run once (job) | Box scores / PBP for Y disappear | Same | Game pages must handle archived games |
| **7** | **Free agency** | **FREE_AGENCY** | Each round: phases advance (open → listening → final 3 → signed), asks fall, failed signings fall through, notifications sent | `start-free-agency`, `advance-fa-round` ×N, `end-free-agency` | Browse pool / board; offer (token, reservation check, value per year, veteran minimum); withdraw only while open; improve-only after; direct-sign non-auction tiers; read round results; at close: signings, losses, **fallback players** (free release before week 1) | Undrafted seniors 65+ may appear in the pool | FA board, stage stepper, offer modal, money panel, status chips (`failed`), falling-ask display, notifications, close summary, fallback badges, market dashboard |
| **8** | **Draft** | **DRAFT** | Server clock auto-picks; CPU orgs pick instantly; at Complete: CPU signs at ask, others `passed` / `refused`, walk-ons placed, undrafted seniors kept or retired, displayovr refresh | `start-draft`, Draft Admin, `end-draft` | Draft room (rank / class sort, `Z` countdown); **pick trade proposals**; **signing negotiation** (ask, 3 offers, refused → back to school); must offer before Complete or lose the pick | Watch own players picked, signed or returned; walk-ons arrive after Complete | Draft room, My Picks, signing tab, trade proposals UI, college "my players in the draft", turnover summary #2 |
| **9** | **Recruiting** | **RECRUITING** | Commitments resolve each week; week 20: top investor wins | `start-recruiting`, `advance-week` ×20, `end-recruiting` | — | Board, 100 pts/week (≤20 per player), commitments, scouting | Recruiting hub, "week X of 20", point allocator, commitments feed, week-20 warning |
| **10** | **IFA window** (parallel) | any offseason phase | Week 1 opens and ranks stars; 3-week stages; week 20 settles | Advance IFA week ×20 (button or job) | Start auction, offer, withdraw (token); pool remaining; cash charged at signing | — | IFA page as an offseason activity, "week X of 20", `failed` chip, cash refresh |
| 11–12 | Retirements / init Y+1 | — | Already done by step 5 | Nothing (optional early init) | — | — | — |
| 13 | Schedule Y+1 | OFFSEASON | — | Generate per level | Schedule for Y+1 appears | Same | Schedule page: next season vs last season |
| **14** | **Training camp** (one-shot) | OFFSEASON | Focus applied, results written, focus locked, displayovr refresh | Apply camp (button or job) | Before: set focus and intensity per player; after: read-only results with backfire marker | Same, for college roster | **Training Camp tab** (new), roster camp badge, ratings change notice #3 |
| 15 | Start New Season | → REGULAR_SEASON Y+1 wk 1 | Year-start books (media, bonuses) | Start | Fallback free-release window closes; `display_*` = `current_*` again | — | Hub returns to in-season mode; FA continues in season (a round = a game week) |

### 2.3 Actions available across the whole offseason (not tied to a phase)

| Action | Who | Window | Notes for UI |
|---|---|---|---|
| Contract extension | Club | Any time; deadline is End Season | Only where `extension_eligible`; badge `has_extension`; don't release or buy out while pending |
| Trades | Club | Any time | Pending extensions move with the player |
| Release / waivers | Club | Any time | Fallback players: free release, no waivers, before week 1 |
| Buyout | Club | Any time | Confirm the cost |
| Direct FA signing (non-auction tiers) | Club | Any time FA is open, and in season | Hide for `has_auction` |
| Training-camp focus | Club, Program | End Season → camp applied | Locked after |
| IFA | Club | IFA window | Token required |
| Redshirt | Program | Any time | Backend checks missing (cg-03) |
| Program takeover request | User | Any time | Admin approves in `/admin/assignments` |
| Notifications | Club | Always | FA prefixes; college notifications not built |

---

## Part 3 — Where the interface needs updating (prioritized)

This list maps Parts 1–2 onto `OFFSEASON_UX_CHECKLIST.md` (pro) and `COLLEGE_OFFSEASON_UX_CHECKLIST.md` (college). Those two docs hold the item-level detail. IDs in brackets refer to them.

### P1 — Pages that show wrong or broken data now
1. **Season context switch** [base-03]. Standings, results, leaders, team stats and the schedule must read `display_*` during the offseason. Without it they show an empty Y+1 from the moment End Season runs. **The highest-impact single change.**
2. **Draft room contract changes** [dr-01, dr-02]. `picks` is now a bare array, plus the dual draftee shape, `Z` deadlines, no client auto-pick, and the four trade-proposal calls now exist.
3. **FA offer modal** [fa-05, fa-06, fa-07]. Years capped at `max_years`, AAV floor, veteran minimum default, value vs cash display, reservation check, token header [base-09], 400 messages shown.
4. **WS routing on `type`** [base-02]. Plus the `GameCRan` → `GamesCRan` typo.
5. **Status vocabularies**: offer `failed`, auction `expired`, draft `refused`; transaction types `college_enroll`, `walkon_enroll`, `retirement`, `fa_fallback`, `draft_refused` [base-06, fa-09].
6. **Career stats**: the API returns 500 (backend fix needed first).

### P2 — New features with no display yet
7. **Offseason hub + phase-aware actions** [base-01, base-04, cp-01]. The single most useful modernization: one page saying "Free agency, round 3 · IFA week 6 of 20 · Camp focus open", with links to each.
8. **Draft signing negotiation tab** [dr-03] and **pick trade proposals** [dr-04].
9. **Training Camp tab** [pre-01, pr-01]. Brand new. Mention the 29+ caveat.
10. **Extensions** [con-03] with eligibility gating and the pending badge.
11. **FA close summary and fallback players** [fa-11, con-07]. Needs backend request gap-01 for a clean badge.
12. **Falling ask display, stage stepper, round timing copy** [fa-01, fa-02, fa-03].
13. **IFA as an offseason page** with a "week X of 20" display [am-02].
14. **Awards History page** (`GET /awards/history`). Not in either checklist; add it.
15. **Retired players** [con-08]. Needs backend request gap-03.

### P3 — Explaining the new mechanics (UX modernization)
16. **Offseason turnover summaries** for programs and clubs, after End Season and again after the draft [cp-02, am-03, cr-05, cr-06, cd-03].
17. **Ratings-changed notices.** displayovr is a percentile, refreshed at End Season, draft completion and camp; never draw it as a trend [pre-02, pr-02].
18. **Money panel**: cash, held by offers, committed Y+1 payroll [base-07]. Needs gap-04.
19. **Contract-status chips** and the "what happens at season end" view [con-01, con-02, con-04].
20. **College class year / redshirt** [cr-01, cr-02, cr-03]. Needs cg-01, cg-03, cg-05.
21. Market dashboard [fa-12]; "how this player chooses" [fa-10]; scouting costs from the API (gap-05).

### Backend work that blocks interface items
`GET /stats/player/{id}/career` 500 · fallback flag (gap-01) · retired flag (gap-03) · held money (gap-04) · `GET /scouting/config` (gap-05) · college class year (cg-01) · college program on draft entries (cg-02) · redshirt checks (cg-03) · college notifications (cg-04) · roster targets / recruiting limits (cg-05) · HS scouting gating for MLB orgs · release/buyout with a pending extension (§14c) · `ORG_TOKEN_MODE=enforce` once the interface sends tokens.
