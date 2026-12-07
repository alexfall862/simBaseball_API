# Discord posts, clips and cards: setup

How the API posts highlight clips and news cards to Discord, what to set, and
how to move the Coolify deployment to Docker Compose. Design notes are in
`docs/game_replay_plan.md` (phase 6).

## What runs

| Piece | What it does |
|---|---|
| `api` | Decides what to post, asks the clip service to draw it, uploads it to Discord, records the post. |
| `clips` | Draws MP4 clips and PNG cards with the same drawing code as the interface. No database, no Discord. Not public. |

Secrets and addresses are environment variables. **Everything else is set in
the admin panel, under Discord → Bot & Routing**: the mode, the thresholds, and
for each message whether it posts and to which channel or thread.

## What is posted

Each message exists once for MLB and once for college where it applies, and
each has its own channel setting.

| Message | When | What |
|---|---|---|
| Home runs | After each subweek | A clip of the subweek's best home runs (10 by default). |
| Plays of the week | After each week | A reel of the week's biggest plays (10, at most two from one game). |
| Hitters and pitchers of the week | After each week | Two cards: five best hitters, five best pitchers. |
| Slumping hitters and pitchers | After each week | Two cards: the five regulars who cost the most runs at the plate, and the five roughest weeks on the mound. |
| Hot and cold teams | After each week | Five hottest and five coldest teams over their last ten games. |
| Standings and playoff odds (MLB) | After each regular-season week | Division standings with each team's chance of a playoff place. |
| Free-agent signings (MLB) | When signings happen | A card per signing at or above the value threshold; the rest on one round-up card. |
| Recruiting commitments (college) | After each recruiting week | A card per recruit at or above the star threshold (4 by default); the rest on a commitments-this-week card. |
| Recruiting class rankings (college) | After each recruiting week | Top eight classes. |
| Draft picks (MLB) | As each pick of the first two rounds is made | A card per pick. |
| Draft round round-ups (MLB) | When each later round finishes | Every pick of the round. |
| Draft classes (MLB) | When the last pick is made | Each club's class, a message a club. See `docs/draft_autopilot.md`. |

How the lists are chosen (`services/discord_cards.py`):

- **Hitters of the week**: regulars only (plate appearances of at least 2.7 per
  team game that week, and at least 8), ranked by OPS.
- **Slumping hitters**: the same regulars, ranked by batting runs against an
  average hitter (linear weights, with a double play and a caught stealing
  costing extra). A bench bat who went 0-for-3 cannot appear; an everyday hitter
  who went 2-for-22 ranks below one who went 0-for-11.
- **Pitchers of the week**: game score above its base, summed over the week's
  appearances: 2 per out, +1 per strikeout, −2 per walk, −2 per hit, −3 per run,
  −6 per home run.
- **Rough weeks on the mound**: the same score, lowest first, with a blown save
  costing 5 more. At least five batters faced.
- **Playoff odds**: the remaining schedule played out 3,000 times; a team's
  strength is its record pulled toward .500. Three division winners and three
  wild cards per league.
- **Class rankings**: the average ranking score of each school's five best
  recruits. A class of three counts two zeros, so size alone does not win.
- **Signings** are the free-agent auctions won in the last seven days. Direct
  signings outside an auction are not announced.

Every post is made once (table `discord_posts`, created on first use). Without
a week named, a game-based message only posts while its games are under 72
hours old, so switching the bot on in the offseason does not announce last
season's final week.

## One job

**Discord: post what is due** (`discord_post`, group **discord** on the admin
jobs page) posts everything that is due and has not gone out. Schedule it every
10 minutes. One message failing does not stop the others. The **Post now**
button beside a message on the Discord page runs the same job for that message
alone.

## Environment variables

| Variable | Value |
|---|---|
| `DISCORD_BOT_TOKEN` | The bot's token. Secret. |
| `DISCORD_APP_ID` | The application id. Only builds the invite link. |
| `DISCORD_MODE` | The starting mode: `off` (default), `dry_run`, or `live`. The admin panel's Mode setting overrides it. |
| `CLIP_SERVICE_TOKEN` | Any long random string. Both containers read it. Secret. |
| `PUBLIC_SITE_URL` | The interface's address, e.g. `https://www.simsn.com`. Optional: with it each play in a clip post links to its replay. |

Set by the Compose file, not by you: `CLIP_SERVICE_URL` (`http://clips:4100`)
and, for the clip service, `API_BASE_URL` (`http://api:8080`) and `PORT`.

Modes: `off` does nothing. `dry_run` selects and draws everything and writes
it to the application log instead of Discord; nothing is recorded as posted.
`live` posts.

## The bot

1. In the Discord Developer Portal, open the application → **Bot**. No
   privileged intents are needed. Put the token in `DISCORD_BOT_TOKEN`.
2. Open the admin panel → **Discord**. The **invite link** there adds the bot
   to a server with View Channel, Send Messages, Send Messages in Threads,
   Embed Links and Attach Files.
3. Reload the page. Each message now has a list of the server's channels and
   active threads. Pick one and press **Save**; **Test** sends a test message
   there. "All MLB messages → channel → Apply" sets a whole league at once.

A message that is on but has no channel does not post. The bot shows as
offline in Discord. That is normal: it only uses the REST API.

## Moving Coolify to Docker Compose (once)

The API is a single Dockerfile application today. To run the clip service
beside it:

1. Back up the application's environment variables (Developer view → copy).
2. On the application: **General → Build Pack → Docker Compose**. Base
   directory `/`, Compose file `/docker-compose.yaml`.
3. Coolify now shows two services. Under **Domains**, give `api` the domain it
   has today with the port, e.g. `https://simbaseball.afwh.app:8080`. Leave
   `clips` empty.
4. Check that **Connect To Predefined Network** is on, so `api` still reaches
   the database and the game engine by their internal names.
5. Add the variables above. Start with `DISCORD_MODE=dry_run`. `DISCORD_CHANNELS` is no longer used.
6. Deploy. The first build of `clips` installs its dependencies and takes a
   few minutes.

After that it is push, and variables when they change.

**Check on the first deploy:** the Compose file passes every variable from
Coolify's Environment Variables page to both containers through `env_file`.
Open `https://<api>/readyz`; if it reports the database as unavailable, the
variables did not arrive. In that case tell me and I will list them explicitly
in the Compose file instead.

## Trying it

1. With the mode on **Dry run**, press **Post now** beside a message. The job's
   result shows what was picked; the application log (Jobs → Logs) has the text
   that would be posted. Nothing is sent or recorded.
2. Pick the test server's channels, press **Test** on one, then set the mode to
   **Live** and press **Post now**. Posts appear under Discord → **Post Log**.
3. Schedule **Discord: post what is due** once the output looks right.

Locally, without containers:

```
cd viewer && npm install
PORT=4100 API_BASE_URL=http://127.0.0.1:8090 CLIP_SERVICE_TOKEN=<secret> npm run service
# and in the API's environment:
CLIP_SERVICE_URL=http://127.0.0.1:4100  CLIP_SERVICE_TOKEN=<secret>  DISCORD_MODE=dry_run
```

## If something goes wrong

| You see | Cause |
|---|---|
| Job skipped: "Discord posting is off" | Set the mode on the Discord page to Dry run or Live. |
| A message shows `not_routed` | It is on but has no channel. Pick one on the Discord page. |
| "The bot is not in any server yet" | Use the invite link on the Discord page, then reload it. |
| "skipped: no box scores for that week" | No batting or pitching lines are stored for that week's games. |
| "skipped: the latest finished games are over 72 hours old" | Nothing recent to announce. Name a week in the job to post about an older one. |
| "CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN must both be set" | The secret is missing from the API's environment. |
| "the clip service answered 401" | The two containers have different `CLIP_SERVICE_TOKEN` values. |
| "the clip service answered 409: view version ... is newer" | The API was deployed without the clip service. Redeploy both. |
| "Discord answered 403 ... lacks permission" | The bot is missing Send Messages or Attach Files in that channel. |
| "Discord answered 404" | Wrong channel id, or the bot cannot see the channel. |
| "skipped: nothing to show" | No home runs (or no plays) with a stored replay in that subweek or week. |
| "skipped: no finished subweek" | Some game of the latest subweek has no result yet. |
