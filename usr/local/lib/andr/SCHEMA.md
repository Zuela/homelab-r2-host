# andr-data schema cheat sheet (read before writing queries)

Live Postgres: CT 221, container `andr-data-postgres-1`, db `andr`, at migration 0043. Query it read only with
`andr-sql` (see `andr-sql --help`). Look up the shape with `--describe` / `--profile`. Never paste rows into chat.
Deeper docs: `/tank/andr/andr-data/docs/RUNBOOK.md`, migrations in `/tank/andr/andr-data/db/migrations/`.
Counts below are from 2026-12-04 and are only a rough guide.

## Schemas
| Schema | What |
|---|---|
| `catalogue` | public facts: artists, ids, metrics, shows. `catalogue_read` = client-safe views of it |
| `ops` | company master, team links (roster), people, contacts, best POC, routes, tracked artists. Writes via functions only |
| `gtm` | score runs, targeting calls + Dan's decisions, review decisions, role checks, ways in, conversations |
| `review_src` | the queries behind the review app (one view per app panel). **Start here for most act/company questions** |
| `review` | the same, served to role review_app through `gtm.review_<name>()` functions |
| `intel` / `dream_read` | research and dreams (signals, theses, source items) |
| `crud` | 0058 seed archive (frozen company/pair/route). Don't read for current state |
| `raw`, `meta` | loader landing and migration bookkeeping |

## Start-here views (one row per)
| View | One row per | Rows | Key columns |
|---|---|---|---|
| `review_src.act` | act in the store | 1940 | artist_id, name, country, latest_call (rules), dan_call, why, listeners, lastfm, shows_24m, upcoming, uk, has_manager/agent/contact |
| `review_src.act_ids` | act + external id | 3545 | artist_id, id_source (soundcharts 1940, spotify 1574, musicbrainz 31), source_id |
| `review_src.act_links` | act + company + role | 1799 | company_id, company_name, market, role (management/agency/label/other), status (current/unclear/not managed/former) |
| `review_src.act_genres` | act + genre | 1867 | |
| `review_src.company_people` | person at company | 1819 | company_id, person_id, name, title, email, linkedin_url, acts |
| `review_src.ways_in` | way in (app "Ways in") | 108 | company_id, artist_id, target_name, how, strength, status |
| `gtm.targeting_current` | act, latest rules call | 1237 | call (fit/maybe/not fit/your call), why, rule_version |
| `gtm.targeting_decision_current` | act, Dan's latest decision | 980 | call, note, decided_by, decided_at |
| `gtm.artist_score_current` | act in a score run | 954 | fit_judgement, genre, home_country, market |
| `ops.roster_current` | company + artist + role (survivor) | 1790 | identity_status, role, status |
| `ops.company_current` | company | 367 | name, market_id, company_type, website (always empty) |
| `ops.person_current` | person | 248 | name, linkedin_url, email, title |
| `ops.artist_contact_current` | act + person + role + territory | 472 | contact_role, territory, is_best_poc, stale_best_poc |
| `ops.route_current` | route, latest status | 96 | status, rating, target/via person |
| `ops.tracked_artist` | act we refresh | 1239 | refresh_tier, last_refreshed_at |
| `catalogue.metric_history` | act + metric + date | 57K | metric: spotify_monthly_listeners (soundcharts), lastfm_listeners (lastfm) |
| `catalogue_read.metric_latest` | act + metric, latest | 1053 | value, as_of |

Join key everywhere: `artist_id` (uuid). Companies: `company_id`. Merged artist ids resolve via `catalogue_read.artist_id_map`.
Final call for an act = `coalesce(dan_call, latest_call)` (Dan's decision wins). The outreach lists: `andr-routes-export`.

## Gotchas (add to this when a query bites you)
1. No numeric score exists. "Score" means `fit_judgement` from `gtm.artist_score_current`; many acts were never scored.
2. `review_src.act`: latest_call is blank for 36% (never measured), dan_call blank for 49%. `size_check` and `tags` are 100% empty. Names are not unique (1922 names / 1940 acts), so join on artist_id, never name.
3. Dropping management links with status former / not managed / unclear is usually right; `act_links` includes them.
4. Acts can have several management companies (one row each), so joining act_links straight to act multiplies rows. Aggregate first.
5. About 200 Fit/Maybe acts have no current management link, but some still have a manager in `ops.artist_contact_current`.
6. Empty tables: `ops.company_hubspot`, `gtm.conversation_event`, `gtm.act_check` (team checks are in `gtm.role_check`). There are no company websites or company LinkedIn URLs, and no ROSTR slugs (only source_type = 'rostr').
7. Markets mix two vocabularies: ISO home country on acts (GB, US) and `ops.market` ids on companies (uk, us-ny, us-other, eu, unknown).
8. The routes seed was copied into `gtm.way_in`, so `ways_in` and `ops.route_current` overlap.
9. Pending rows: people, contacts and links are pending until reviewed. The `*_current` views show approved rows only; pending rows sit in the base `ops.*` tables and `ops.review_queue`.
10. `crud.*` is a frozen archive. Use `ops.*` for current company and route state.
