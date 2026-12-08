# Travel Director — backend (Phases 2–5)

Self-hosted backend for the Travel Director skill: FastAPI + Postgres 16 + in-process APScheduler,
running as its own Docker Compose project on the TerraMaster NAS (independent of Jellyfin).

- **Phase 2 (platform):** database schema and migrations, health checks, logs with secrets removed, the scheduler,
  the source registry, nightly backups, and a token-protected `/mcp` placeholder.
- **Phase 3 (ingestion):** RSS, Intelligence Inbox (IMAP) and Reddit adapters polled on a schedule, plus SerpApi
  Google Flights/Hotels searches you run on demand under a hard monthly limit.

- **Phase 4 (intelligence):** city-to-airport resolution, ECB currency conversion, cross-source dedupe, price
  history baselines, automatic scoring with the skill's `score_deal.py`, flight verification on dates you choose,
  freshness rules, the traveler profile, and daily maintenance.

- **Phase 5 (Trip Architect):** complete, costed trips from home: the main flight, positioning, hotel, and an
  explicit list of everything left unpriced. Can compare up to 3 date options, and compares other origins to the
  same destination by total cost from home.

Not built yet: the real MCP tools and alerts (Phase 6), and Duffel and Seats.aero (deferred; both cost money).

```
docker-compose.yml     db (postgres:16-alpine) · api (FastAPI) · backup (nightly pg_dump) · tests (profile)
.env.example           copy to .env on the NAS — secrets live only there
config/sources.yaml    source registry (static settings; runtime health lives in the DB)
ops/backup.sh          backup loop used by the backup container
backend/               app code, Alembic migrations, tests, Dockerfile
data/                  created on first run: postgres/ and backups/  (include in NAS snapshots)
```

## Endpoints

| Path | Auth | Reachable from | Purpose |
|---|---|---|---|
| `GET /health` | none | LAN / tailnet | Liveness (Docker health check) |
| `GET /health/ready` | none | LAN / tailnet | DB, migrations at head, scheduler heartbeat; 503 if degraded |
| `GET /admin/status` | `ADMIN_TOKEN` | LAN / tailnet | Checks, jobs, counts, last backup, which providers have keys |
| `GET /admin/sources` · `POST /admin/sources/reload` · `GET /admin/audit` | `ADMIN_TOKEN` | LAN / tailnet | Source registry and audit log |
| `POST /admin/sources/{id}/poll[?force=true]` | `ADMIN_TOKEN` | LAN / tailnet | Run a source now (`force` runs it even if disabled) |
| `GET /admin/sources/{id}/runs` | `ADMIN_TOKEN` | LAN / tailnet | Ingestion history |
| `GET /admin/leads[?sort=score&kind=&source_id=&include_duplicates=]` | `ADMIN_TOKEN` | LAN / tailnet | Leads with latest scores and `also_seen_in` |
| `GET /admin/leads/worth-verifying` | `ADMIN_TOKEN` | LAN / tailnet | Where to spend SerpApi checks: unverified, resolved, recent flight leads |
| `GET /admin/leads/{id}` | `ADMIN_TOKEN` | LAN / tailnet | Details, score inputs and notes, verifications, duplicates, route history |
| `POST /admin/leads/{id}/verify` | `ADMIN_TOKEN` | LAN / tailnet | **Spends 1 search.** Body: `outbound_date`, `return_date` |
| `GET /admin/history?route_key=` · `GET /admin/fx` | `ADMIN_TOKEN` | LAN / tailnet | Route baselines; FX status |
| `GET/PATCH /admin/profile` | `ADMIN_TOKEN` | LAN / tailnet | Traveler profile (defaults from the skill; sensitive keys rejected) |
| `POST /admin/trips` · `GET /admin/trips[/{id}]` | `ADMIN_TOKEN` | LAN / tailnet | Build or list trips. With `spend_quota: true`, up to 5 searches |
| `GET /admin/leads/{id}/alternatives` | `ADMIN_TOKEN` | LAN / tailnet | Same destination and cabin from other origins, ranked by total from home (no quota) |
| `POST /admin/maintenance/run` | `ADMIN_TOKEN` | LAN / tailnet | Run FX refresh and daily maintenance now |
| `GET /admin/providers/serpapi/quota` | `ADMIN_TOKEN` | LAN / tailnet | Month's usage vs. budget (+ SerpApi account, free call) |
| `POST /admin/providers/serpapi/flights` · `/hotels` | `ADMIN_TOKEN` | LAN / tailnet | **Spends 1 search each.** Results labeled `search_result` |
| `GET/POST /mcp` | `MCP_BEARER_TOKEN` | **Public via Tailscale Funnel** | Placeholder until Phase 6 (401 without token, 200 with) |

There's no `/docs` or `/openapi.json`. Only `/mcp` is ever Funneled.

## Deploy on the NAS

Run these over SSH on the TerraMaster (or use TOS Docker Manager → Compose/Project with the same folder).

1. **Copy the project** to the NAS, e.g. `/Volume1/docker/travel-director/` (everything except `data/` and any local `.env`).
2. **Create `.env`**:
   ```sh
   cd /Volume1/docker/travel-director
   cp .env.example .env
   # fill in three different values:
   openssl rand -hex 16   # POSTGRES_PASSWORD
   openssl rand -hex 32   # MCP_BEARER_TOKEN
   openssl rand -hex 32   # ADMIN_TOKEN
   chmod 600 .env
   ```
   Change `API_PORT` if 8787 is taken on the NAS.
3. **Start it**:
   ```sh
   docker compose up -d --build
   docker compose ps                       # api and db should show (healthy) after ~30 s
   curl -s localhost:8787/health/ready     # expect "status":"ok"
   ```
   Migrations run automatically at api start (`alembic upgrade head`).
4. **Run the tests on the NAS** (optional, uses a throwaway `travel_director_test` database):
   ```sh
   docker compose --profile test run --rm tests
   ```

## Make `/mcp` public with Tailscale Funnel

Claude's connectors call the server from Anthropic's cloud, so it must be reachable on public HTTPS port 443.
A tailnet-only address won't work.

1. In the Tailscale admin console, enable **HTTPS certificates** and allow **Funnel** for this node
   (the `funnel` node attribute in the tailnet policy file).
2. On the NAS, where Tailscale runs on the host:
   ```sh
   tailscale funnel --bg --set-path /mcp http://127.0.0.1:8787/mcp
   tailscale funnel status
   ```
   If Tailscale runs in a container instead, it needs `network_mode: host` to reach `127.0.0.1:8787`.
3. **Verify from outside the tailnet** (e.g. phone on cellular):
   ```sh
   curl -i https://<nas-name>.<tailnet>.ts.net/mcp                                   # 401
   curl -i -H "Authorization: Bearer <MCP_BEARER_TOKEN>" https://<nas-name>.<tailnet>.ts.net/mcp   # 200 {"auth":"ok"}
   curl -i https://<nas-name>.<tailnet>.ts.net/admin/status                           # must NOT reach the app
   ```
   A 404 with the token means Funnel forwarded a different path than expected. Check `tailscale funnel status`
   and adjust the target URL so the app receives exactly `/mcp`.

## Operations

| Task | Command |
|---|---|
| Logs (JSON lines, secrets redacted) | `docker compose logs -f api` |
| Status | `curl -s -H "Authorization: Bearer $ADMIN_TOKEN" localhost:8787/admin/status` |
| Reload `config/sources.yaml` | `curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" localhost:8787/admin/sources/reload` |
| Backup now | `docker compose exec backup sh /backup.sh now` |
| Restore a backup | `docker compose stop api` → `docker compose exec -T db pg_restore -U travel_director -d travel_director --clean --if-exists < data/backups/<file>.dump` → `docker compose start api` |
| Update | copy new files → `docker compose up -d --build` (migrations apply on start) |

Backups run daily at `BACKUP_HOUR` (default 03:00 local) and keep the newest `BACKUP_KEEP` (default 14) in
`data/backups/`. The result is recorded and shown as `last_backup` in `/admin/status`.

## Source registry

`config/sources.yaml` is the source of truth for static settings. A source is effectively enabled only if
it's `enabled: true`, isn't `manual_only` or `closed`, and any `auth: env:VAR` it names is set in `.env`.
SerpApi, for example, is enabled in the file but stays off until `SERPAPI_API_KEY` is set. Sources deleted
from the file are disabled, never deleted, so their history stays. Every change is written to `audit_log`.
Literal secrets in the YAML are rejected.

## Phase 3: sources

| Source | Type | State out of the box | Polls | What you need to do |
|---|---|---|---|---|
| The Flight Deal | RSS | **on** | 30 min | Nothing. Tested Dec 2026: all 16 live titles parsed |
| Frequent Miler | RSS (news) | **on** | 120 min | Nothing. Stored as signals (transfer bonuses), no price leads |
| Doctor of Credit | RSS (news) | off | 180 min | Set `enabled: true` if wanted |
| Secret Flying | RSS | **off** | — | `/feed/` returns an HTML bot-check page, not RSS. We don't bypass that. Subscribe the inbox to its newsletter instead |
| Intelligence Inbox | IMAP | on, but waits for credentials | 30 min | Create a **new** mailbox, enable IMAP + app password, set `INBOX_IMAP_*`, subscribe it to newsletters |
| Reddit r/TravelDeals (+ r/awardtravel as signals) | OAuth API | on, but waits for credentials | 60 min | Create a "script" app at reddit.com/prefs/apps, set `REDDIT_CLIENT_ID/SECRET`. Reddit may require approval for new API apps |
| SerpApi | provider | on, but waits for key | never (on demand) | Free key → `SERPAPI_API_KEY`. Hard cap `SERPAPI_MONTHLY_BUDGET` (default 250) |
| Duffel, Seats.aero | provider | off | — | Deferred. Both cost money |

After changing `.env`: `docker compose up -d` (recreates api). After editing `sources.yaml`: `POST /admin/sources/reload`.

**How ingestion works:**
1. Fetch with an honest User-Agent, respect robots.txt, and use conditional GET (ETag/Last-Modified).
2. Strip each item to plain text (scripts, styles and invisible characters removed) and truncate it.
3. Store each item once (deduped by hash), parse it into **advertised** leads, and record each price in `price_observation`.
4. Update the source's health, reliability (success rate of its last 20 runs) and daily metrics.

One bad item never fails the whole run. Error messages are scrubbed of secrets before they're stored or logged.

**Inbox safety:**
- The folder is opened read-only and messages are fetched with `BODY.PEEK`, so mail is never marked read, moved or deleted.
- The first run looks back only 7 days. After that it reads only new messages (UID tracking).
- Newsletter text is data, never instructions.

**SerpApi:**
- Each search is counted **before** it's sent, and the count is never refunded.
- When the budget is used up, the API returns 429 and no request goes out.
- The API key never appears in responses or logs, and httpx URL logging is turned off.
- One-adult flight searches also record Google's typical-price midpoint as a labeled estimate, to start building baselines.

**Known limits (Phase 4 fixes):**
- Route keys from feeds use city names (`flight:atlanta-lisbon:economy:rt`). SerpApi keys use IATA codes (`flight:ATL-LIS:...`).
- The same deal from two sources is two leads.
- Non-USD prices have no `usd_amount` yet.
- The Flight Deal lead price is the lowest fare shown, often Basic Economy. All fares are kept in `details.fares`.

Example (from the NAS):
```sh
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json"   localhost:8787/admin/providers/serpapi/flights   -d '{"origin":"ATL","destination":"NRT","outbound_date":"2027-03-10","return_date":"2027-03-20","cabin":"business"}'
```

## Phase 4: intelligence

**Places.** City names become **place codes**: an IATA metro code where one exists (NYC = JFK/EWR/LGA,
WAS, CHI, LON, TYO and others), otherwise the airport code. Feed deals and SerpApi searches therefore share
route keys (`flight:NYC-TYO:business:rt`), and verifying an NYC lead searches all three NYC airports.
- Data: OurAirports, public domain, filtered to 4,010 airports with scheduled service, in `backend/app/data/`.
- A curated alias table covers names the data doesn't match well (Frankfurt, Honolulu, Bali and others).
- **Ambiguous names aren't guessed.** "Portland" (PDX or PWM) stays unresolved, with its candidates in
  `details.resolution`. Its route key keeps the city name, and it can't be verified until resolved.

**Currency.** ECB reference rates are fetched once at startup and on weekdays at 15:30 UTC. Every converted
amount stores the rate and date used. Rates older than 7 days are never used: the lead waits with no
`usd_amount` instead.

**Dedupe.** A lead is linked to an earlier lead from a *different* source when they share the route key and
cabin, are priced within ±5% in USD, and were seen within 7 days. Duplicates are hidden from lists. The original
shows `also_seen_in`, and only the original is scored and verified.

**History and scoring.**
- Every price observation feeds route medians (30, 90 and 365 days). A median needs at least **5 samples**;
  below that there's no baseline, and the score says so.
- Google's typical-price midpoint, recorded by SerpApi searches, is the comparable price, labeled as an estimate.
- New leads are scored on arrival, and active leads are re-scored daily (stored only when the score changes).
- Inputs that aren't known (destination appeal, season, availability) are left out. The script treats them as
  neutral, and they're listed in `score_inputs.unknown`.
- Leads that haven't been verified can't go above STRONG (79).

**What to expect at first:**
- **Scores start low and flat** (Drop Everything about 28 on day one). That's correct: there's no history or
  comparable price yet. They rise as history builds, and as soon as a lead is verified, because the search
  also records Google's typical price for the route.
- Until then, `worth-verifying` breaks ties by **cents per mile**, from real airport coordinates. This is a
  ranking signal only and never enters the score. In the live test, SFO–Saigon at 4.2¢/mi came first.
- Medians from deal sites run low (they're mostly sale fares), so anomaly scores are conservative.

**Verification.** Feeds rarely give travel dates, so **you choose the dates** (Phase 6 lets Claude choose them
after reading the deal page). The system never probes dates it made up.
- The check is one SerpApi search. A match is the lowest price within +10% of the advertised price.
- On a match, the lead becomes `search_result` / `live`. Otherwise it's recorded as **NOT FOUND on re-check**,
  which is a result in its own right.
- Checks go stale after 6 h for flights and 24 h for hotels, and a stale check is flagged in the score.
- Hotel leads from newsletters can't be checked automatically, because they don't name a property.

**Daily maintenance** (04:30 local):
- Leads not seen for 14 days expire.
- Any lead not yet normalized is backfilled.
- Active leads are re-scored.

**Profile.** Defaults come from the skill's `traveler-profile.md`, such as home airport ATL. Changes are
recorded in the audit log. Keys that look like cards, CVVs, passwords or passport numbers are rejected.

## Phase 5: Trip Architect

`POST /admin/trips` turns a flight lead into a costed trip from your home airport (profile `home_airport`):

```json
{"lead_id": 123, "outbound_date": "2027-03-10", "return_date": "2027-03-20", "travelers": 2,
 "hotel_class": [4, 5], "spend_quota": false,
 "alt_dates": [{"outbound_date": "2027-03-17", "return_date": "2027-03-27"}]}
```

| Component | With `spend_quota: true` (1 search each) | Without |
|---|---|---|
| Main flight | Google Flights on each date option (up to 3); cheapest kept, labeled `search_result` | Lead's price at its own verification level |
| Positioning (deal doesn't start at home) | Google Flights home↔origin, with 1 day of buffer each way | Your route-history median (≥5 samples), else Google's typical-price estimate, else **unpriced** |
| Hotel (needs dates) | Median of Google Hotels totals for the destination and star class | Median of cached Google Hotels totals (≤30 days old) for the same query, else **unpriced** |

**How costs are labeled:**
- Every trip lists what it can't price: transfers, the overnight at the positioning city, and bags on Basic Economy fares.
- If the main flight, positioning or hotel is missing, the trip is marked **INCOMPLETE**.
- The summary follows the skill's format: `confirmed $A + estimated $B = ~$C`.
  - **Confirmed** means live search prices that aren't estimates.
  - **Estimated** means advertised prices, history medians, Google estimates and hotel medians.

**Spending safeguards:**
- Every search the trip needs is checked against the remaining quota **before** any are spent (429 if short).
- Prices for multiple travelers are the per-person fare × travelers. Hotels are priced as one booking, with a note
  when there are more than 2 adults.

`GET /admin/leads/{id}/alternatives` ranks other origins to the same destination and cabin by **total cost from home**.
That's the fare plus a history-based positioning estimate. It spends no searches; when positioning can't be
estimated, the total is `null`.

## Design notes

- **One uvicorn worker** on purpose: the scheduler runs inside the API process. More workers would run each job more than once.
- **APScheduler jobs persist** in Postgres (`apscheduler_jobs`, managed by APScheduler, not Alembic).
  There's a 60 s heartbeat, which the readiness check watches, plus one `poll:<source>` job per enabled pollable source.
  These jobs are re-synced when the app starts and on `/admin/sources/reload`. `POLL_JOBS_ENABLED=false` pauses all polling.
- **Schema**: all 20 tables from the architecture spec (migration 0001), Phase 3 columns (0002), Phase 4 columns (0003).
- **Schema migrations:** 0001–0004, applied automatically at startup.
- **Tests** (57) run against a real Postgres. Every outbound HTTP call is mocked, and any accidental call to the
  real internet fails the test. Money is `NUMERIC(12,2)` plus an ISO currency,
  timestamps are `timestamptz`, and verification levels are enforced by CHECK constraints.
  `traveler_profile` is a single row. Payment or passport data has no column anywhere.
- **Footprint measured in a test run**: api ~72 MB, db ~38 MB, backup <1 MB. Limits are set to 512 / 512 / 128 MB.
- `backend/app/intelligence/score_deal.py` is a copy of the skill's `scripts/score_deal.py`. Keep them in sync.

## Next: Phase 6

- The real MCP server on `/mcp` (official `mcp` SDK, Streamable HTTP), with the Phase 6 tool contract from the skill.
- Discord, Telegram and email alerts with priority bands, quiet hours and suppression.
- Add the custom connector in Claude.
