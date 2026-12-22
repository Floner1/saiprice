# SaiPrice

A pricing-transparency pipeline for the Ho Chi Minh City residential property market. It scrapes public listings, stores them in Postgres, tracks price changes over time, estimates a typical asking price for apartments and villas with a random forest model trained on other listings' asking prices, and serves the results through a Django REST API and a server-rendered dashboard.

Live site: https://saiprice.onrender.com (free hosting, so the site sleeps when idle and the first visit after a quiet spell can take up to a minute to load)

It only ever sees what's publicly listed. This isn't a lead-generation tool and doesn't surface off-market inventory.

See [ARCHITECTURE.md](ARCHITECTURE.md) for how the pipeline, model and web app fit together.

## What the site shows

- `/` landing page with a short walkthrough
- `/listings/` filterable listings, with a detail page for each
- `/districts/` median apartment asking price per m² by district, and a weekly trend of new alonhadat apartments
- `/offices/` asking office rents by grade and district, from maisonoffice.vn
- `/health/` scraper and scoring run history, staff only
- `/terms/` and `/privacy/`
- `/api/listings/` the public REST API

## Status

In development. Build started July 2026.

| Stage | Status |
|---|---|
| Scraper (alonhadat.com.vn, primary) | Runs on a local schedule. Searches apartments for sale five days a week, villas on Saturday and project land on Wednesday. Crawls are often partial, see Limits. |
| Scraper (homedy.com, secondary) | Runs on the same schedule, first 10 search pages of apartments for sale. Feeds the district medians on `/districts/`. Hidden from the listing pages and the API. Never delists. |
| Scraper (batdongsan.com.vn) | Manual fallback only, Cloudflare blocks automation |
| Scraper (maisonoffice.vn, offices) | `scrape_offices`. Runs on the same schedule, Mondays only. Feeds `/offices/`. |
| Database (Postgres) | Live: `Listing`, `Agent`, `PriceHistory`, `ScrapeRun`, `ScoringRun`, `DistrictSnapshot`, `OfficeBuilding`, `OfficeRentHistory` |
| Django backend + API | `GET /api/listings/` and `GET /api/listings/<id>/` live, alonhadat listings only |
| Frontend dashboard | Listing list with filters (district, property type, flags, price, price changed, search), detail page, `/districts/`, `/offices/` live, `/health/` for staff only (Tailwind, paginated) |
| ML price model | Trained (random forest, log-price target). `predicted_price` set on active alonhadat apartments and villas for sale by `score_listings` |
| Deployment (Render) | Live |
| Research writeup | Not started |

## Limits

- Every price is an asking price from a public listing, not a sale price. The schema has no sale price.
- The estimate is a typical asking price for a listing's size and district, built from other listings' asking prices. It is not a valuation. It has no signal for condition, alley access, legal status, floor or view.
- The live model was fit on 19/12/2026 on 2,103 listings and tested on 526. On that one test split, half of the estimates were within 20.4% of the asking price and half were further off. That is below the 22.0% average from 20 repeated splits.
- On 20 repeated random splits of 2,629 cleaned listings, the model's median error averaged 22.0%, against 23.8% for a flat district median price per m2 times area. The model beat the flat figure in 18 of 20 splits. These figures were measured on 19/12/2026 with the same training setup as the live model. They measure distance from other listings' asking prices, not property value.
- Only apartments and villas get an estimate. Houses and land get none, because the model has no input for either and would price them as apartments. Villa estimates rest on few listings: the live model's training split held 52 villas.
- On 19/12/2026 the rule for choosing between the two candidate models changed from lowest RMSE in VND to lowest median error on the held-out split. A retrain that day picked linear regression on RMSE, because a few very large listings dominate that figure. The random forest had the lower median error on that split and on 20 of 20 repeated splits. The new rule came after that run, and the model file from that run was never shipped.
- alonhadat answers HTTP 429 after about 40 search pages in a run, and the apartment search uses all of them. The house search has never returned a listing, and the schedule no longer searches houses.
- Villas are searched once a week, on Saturday, so new weeks of the villa trend on `/districts/` show as crawl gaps. Until that schedule, the villa search had last returned a listing on 10/11/2026.
- Project land is searched once a week, on Wednesday. The search holds about 900 listings on 45 pages, so a run should miss roughly the last 100.
- alonhadat crawls are often partial. A search page that fails three tries (a timeout, a connection or SSL error, a 5xx or a 429) ends that search for the run.
- The delist sweep skips any run where a search page failed. So `is_active` can be stale, and some listings shown as active may have been taken down.
- homedy.com is scraped for apartments for sale only, first 10 search pages. Those rows feed the `/districts/` medians. They never appear on the listing pages or the API, and they never delist.
- `/listings/` leaves land out by default. Ticking Land in the type filter shows it. The landing page counts include land.
- "New listings this week" on the landing page counts listings first seen in the last 7 days and at least one day after the first listing of their property type, which keeps a type's first crawl out of the count. It goes by when SaiPrice first saw a listing, not when it was posted. An older listing that earlier crawls missed counts as new when it turns up, and so does the backlog when a type comes back after a break.
- Listings are matched on source and id only, so the same flat posted twice appears as separate rows. The `/districts/` medians count rows with the same price, area and district once.
- homedy posted dates are approximate. They come from text like "2 ngày trước" (2 days ago), so a "2 tuần trước" listing is dated 14 days back.
- The weekly trend on `/districts/` counts each alonhadat apartment once, in the week it was first seen, at its first price per m². About 70 new apartments a week came in across the city (measured 21/12/2026), so most districts rarely reach the 10 listings a point needs. Only districts with 4 such weeks get a line. A week with fewer than 4 good crawl days is hidden, and the week after it includes listings first seen in the gap. The All districts line pools every district, so a week heavy in cheap outer districts reads lower with no price moving.
- `/districts/` medians cover apartments for sale seen in the last 30 days. Apartments under 10 triệu per m² are left out as likely rents or mistyped prices. A day the crawl is blocked still gets a snapshot, built from rows seen in the previous 30 days, so it repeats earlier figures. The first snapshot is dated 14/11/2026.

## How it works

- `scrape_listings` crawls one source per run and upserts each listing on `(source_site, source_id)`. A price change writes a `PriceHistory` row.
- `score_listings` predicts an asking price for alonhadat apartments and villas for sale, and runs five anomaly rules on active alonhadat listings of every type. `snapshot_districts` stores the day's district medians.
- [ARCHITECTURE.md](ARCHITECTURE.md) covers the crawl, upsert, delisting, scoring and model in detail.

## Anomaly rules

`score_listings` runs five rules on active listings. A flag means "worth a second look", not "wrong".

- `price_gap`: the asking price is among the 5% furthest below the estimate in that scoring run.
- `price_premium`: the asking price is among the 5% furthest above the estimate.
- `low_photos`: fewer than 3 photos.
- `stale_listing`: more than 30 days since the listing was posted or refreshed.
- `implausible_data`: area over 500 m² or more than 10 bedrooms, usually a whole building or a typo. Land skips the area check, because a plot over 500 m² is ordinary.

## API

`GET /api/listings/`: active alonhadat listings, paginated at 20 per page. homedy and batdongsan rows are not served.

Anonymous requests are limited to 60 per hour. Past that the API returns HTTP 429. The output has no `agent` field.

Filters: `district`, `property_type`, `listing_intent`, `min_price`, `max_price`, `min_area`, `max_area`, `is_anomaly`, `district_id`. alonhadat gives no district id, so `district_id` matches nothing today. Use `district`.

Orderable by any stored field, `?ordering=price` or `?ordering=-price`. For the computed days on market, use `?sort_by=days_on_market` (or `-days_on_market`). `price_display` is not orderable, so order by `price`.

`GET /api/listings/<id>/`: single listing detail, active alonhadat listings only.

Anomaly fields, populated by `score_listings`:

- `is_anomaly` (boolean): true when any anomaly rule flagged the listing. Filterable: `GET /api/listings/?is_anomaly=true`.
- `anomaly_reason` (dict or null): one key per rule that ran in the last scoring pass, each mapping to `{"triggered": bool, "value": ...}`. Five rules run: `price_gap` (the listing sits in the top 5% of `(predicted_price - price) / price` for that run, recomputed each run rather than a fixed cutoff), `price_premium` (the bottom 5% of that ratio, asking well above the estimate), `low_photos` (fewer than 3 photos), `stale_listing` (more than 30 days since posted) and `implausible_data` (area over 500 m², except for land, or more than 10 bedrooms, with `value` listing the fields that tripped, such as `["area_sqm"]`). A rule that couldn't run on a listing is absent from the dict, not written as `triggered: false`. `price_gap` needs both prices set and at least 20 comparable listings in the run. `low_photos` needs a parsed gallery. `stale_listing` needs a computable days on market. `implausible_data` needs an area or a bedroom count. Null on listings not yet scored. Read-only, not filterable.

A flagged listing:

```json
{
  "id": 8,
  "is_anomaly": true,
  "anomaly_reason": {
    "price_gap": {"triggered": false, "value": -0.1375},
    "price_premium": {"triggered": false, "value": 0.1594},
    "low_photos": {"triggered": true, "value": 0},
    "stale_listing": {"triggered": false, "value": 9},
    "implausible_data": {"triggered": false, "value": []}
  }
}
```

## Access

There are no user accounts, so the Django admin is the only login. The pages and the API are open to anyone.

The admin path comes from the `ADMIN_URL` environment variable and defaults to `admin/`. Give it a trailing slash and no leading slash, like `your-admin-path/`. Render sets it, which moves the live admin off the default path.

Public pages show no agent name and no phone number. SaiPrice does not store agent names or phone numbers.

## Tech stack

- Python: `requests` + `beautifulsoup4` for scraping, `scikit-learn` (random forest, trained offline and committed as `model.pkl`) for the price model
- PostgreSQL
- Django 5.2 + Django REST Framework + `django-filter`
- Django templates + Tailwind CSS 4 via `django-tailwind-cli` (standalone binary, no Node.js/npm) for the dashboard. Charts are inline SVG drawn by the templates, with no chart library
- Render for deployment

## Setup

Requires Python 3.13 and PostgreSQL.

```bash
git clone https://github.com/Floner1/saiprice.git
cd saiprice
python -m venv venv
venv\Scripts\activate      # Windows
# source venv/bin/activate  # macOS/Linux
pip install -r requirements.txt
```

Create the database:

```bash
psql -U postgres -c "CREATE DATABASE saiprice;"
```

Copy `.env.example` to `.env` (gitignored) in the project root and fill it in:

```
SECRET_KEY=...
DEBUG=True
DB_NAME=...
DB_USER=...
DB_PASSWORD=...
DB_HOST=...
DB_PORT=...
```

`SECRET_KEY` has no default, so Django won't start without it. `.env.example` has a one-liner to generate one. A local `.env` needs `DEBUG=True`: `DEBUG` defaults to `False`, and with `ALLOWED_HOSTS` empty `runserver` refuses to start. The deploy-hardening variables in `.env.example` default to off, which is right for local development. Leave `ADMIN_URL` unset, because a test checks its default.

Then, in this order:

```bash
python manage.py migrate
python manage.py tailwind build
python manage.py collectstatic --noinput
python manage.py test listings
python manage.py runserver
```

`tailwind build` compiles `assets/css/tailwind.css`, which is gitignored and not shipped in the repo. Skip it and the dashboard loads unstyled. Rebuild after changing `tailwind_src/source.css`, or run `python manage.py tailwind watch` alongside `runserver` for live rebuilds during template work.

`collectstatic` must run before the tests. The test runner turns `DEBUG` off, and the manifest static storage then fails any page that loads a stylesheet or image if no manifest exists. Django creates a throwaway test database, so the `DB_USER` in `.env` needs permission to create one.

The database starts empty. Scraping is not part of setup: ask the owner before running any live crawl (`scrape_listings`, `scrape_offices`).

## Commands

| Command | What it does |
|---|---|
| `scrape_listings --source alonhadat` or `--source homedy` | Crawl one source's search pages and upsert each listing. `--types` limits the crawl to one or more of `apartment`, `house`, `villa` and `land`, and the delist sweep then covers only those. `--pages N` caps pages per search root and skips the delist sweep. `--max-ldp-visits N` (default 40) caps detail-page visits. `--no-ldp-enrich` turns them off. homedy never visits detail pages. |
| `score_listings` | Predict apartment and villa prices, and run the anomaly rules on active alonhadat listings |
| `snapshot_districts` | Store today's median asking price per m² by district, one set of rows per source |
| `train_model` | Fit linear regression and random forest, print held-out metrics, pickle the winner to `listings/ml/model.pkl` |
| `build_dataset` | Print the cleaned training set's row counts per drop rule. Read-only. |
| `report_stats` | Write market statistics for the research writeup to a timestamped file |
| `scrape_offices` | Crawl maisonoffice.vn buildings into the office tables. `--districts`, `--per-district`, `--dry-run`. |
| `ingest_saved_listings <folder>` | Load hand-saved batdongsan pages. Never delists. |

### Scheduled script

`run_scraper.ps1` waits up to about 5 minutes for alonhadat.com.vn to resolve, then runs these in order and appends all output to `scraper_run_reports/<timestamp>_crawl.txt`:

1. `scrape_listings --source alonhadat --types land` on Wednesday, `--types villa` on Saturday and `--types apartment` on the other days. Land and villas get their own days because alonhadat answers HTTP 429 after about 40 search pages.
2. `score_listings`
3. `scrape_listings --source homedy --pages 10`
4. `snapshot_districts`
5. `scrape_offices`, Mondays only. A missed Monday skips that week.

Windows Task Scheduler runs it on a local schedule. The schedule lives in Task Scheduler, not in the repo. The script changes to its own folder on line 1, so it must stay in the project root, and it expects `venv\` and `scraper_run_reports\` to exist there.

## Contributing and contact

Contributions come by fork and pull request. [CONTRIBUTING.md](CONTRIBUTING.md) has the rules, including the ones on live scraping and on `model.pkl`. Support: saipricesupport@gmail.com, the address shown in the site footer.

## License

The code is under the [MIT License](LICENSE).

The license does not cover the SaiPrice name and logo, or the saved third-party pages in `testdata/`. The Inter font keeps its own license, in [assets/fonts/OFL.txt](assets/fonts/OFL.txt).
