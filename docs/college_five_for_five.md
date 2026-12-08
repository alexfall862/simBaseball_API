# College five-for-five

College is five seasons of eligibility for every player, with no redshirt.
Classes are FR, SO, JR, SR, GR.

Code: `services/college_classes.py` (the rules and the one-time conversion),
tests in `tests/test_college_classes.py`.

## The rule

A player's class is the seasons he has left out of five, this one included:
five left is a freshman, one left a graduate. It is **not** his contract year,
because a transfer signs a new, shorter contract: a player with two seasons
left is a senior whether his contract reads year 4 of 5 or year 1 of 2.

| Seasons left (this one included) | Class |
|---|---|
| 5 | FR |
| 4 | SO |
| 3 | JR |
| 2 | SR |
| 1 | GR |

`contracts.isExtension` no longer means anything on a college contract.

## What changed

- New college contracts are five years (`graduation.COLLEGE_YEARS`): high
  school commits, walk-ons, roster top-ups and seeded players.
- `POST /transactions/redshirt` always answers 400: "Redshirts are gone".
- The transfer portal allows up to five seasons, names classes by seasons left
  ("Graduate" with one) and no longer carries a redshirt onto a new contract.
  `transfer_portal_entries.redshirted` stays in the table and is written 0.
- The draft's class is by seasons left **after** this one, and its leverage
  shifted with it:

| Left after this season | `class_year` | Asks (x slot) | Willingness |
|---|---|---|---|
| 0 | `graduate` | 1.00 | 1.0 |
| 1 | `senior` | 1.15 | 0.6 |
| 2 | `junior` | 1.35 | 0.35 |
| 3 | `sophomore` | 1.60 | 0.2 |
| 4 | `freshman` | 1.60 | 0.2 |

  A player whose class is unknown negotiates as a graduate (no leverage).
  A player whose eligibility ran out enters the pool as `graduate`.
- The recruit finder's roster needs count five classes.

## Converting the league (once)

1. Run `migrations/season2_college_five_for_five.sql`. It only creates
   `college_five_year_conversion`, the record of what the conversion did.
2. In the admin panel, **Market -> Amateur Seeding -> College five-for-five**,
   press **Check (dry run)** and read the counts, then **Convert**.
   (`POST /admin/college-five-for-five`, body `dry_run`, default `true`.)

What it does to every unfinished college contract held by a college program:

- never redshirted: `years + 1`, with the new season's contract detail and
  holder share added;
- redshirted (already five seasons): years unchanged, `isExtension` cleared.

Each contract handled is written to `college_five_year_conversion`, so a
second run does nothing, and the table says what to undo if it ever must be.

It then relabels the current league year's college players in
`draft_eligible_players` (and any signing already opened for them in
`draft_signing`): a player still in school gets the class his seasons left now
give him; one with no college contract is a `graduate`.

Deploy the API, run the conversion and deploy the interface together: until
the conversion runs, a four-year senior reads as GR and nobody can be given the
fifth season the interface shows.

**Not done by the conversion:** players whose college contracts had already
finished (last year's seniors, once end-of-season has run) are not brought back
for a fifth season. They stay in the draft pool as graduates.
