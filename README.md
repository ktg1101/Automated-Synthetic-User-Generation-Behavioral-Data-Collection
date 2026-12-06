# n8n User Lab

A containerized lab that generates synthetic users, registers them on a local **WordPress** site with a headless browser, tracks their behavior in **PostHog**, and merges everything into a CSV report, orchestrated by **n8n**.

![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![n8n](https://img.shields.io/badge/Orchestrator-n8n-EA4B71)
![WordPress](https://img.shields.io/badge/CMS-WordPress%206-21759B?logo=wordpress&logoColor=white)
![Playwright](https://img.shields.io/badge/Browser-Playwright-2EAD33?logo=playwright&logoColor=white)
![PostHog](https://img.shields.io/badge/Analytics-PostHog-F54E00)

## Overview

One click in n8n runs this pipeline:

1. **Generate**: Faker service creates realistic `vi_VN` user profiles.
2. **Register & Browse**: Playwright signs each user up on WordPress and browses pages (desktop or mobile, optional UTM).
3. **Track**: `posthog-js` sends pageviews; Playwright also calls `identify()` and fires `lab_user_registered`.
4. **Collect**: n8n reads users from WordPress (token-protected REST route) and persons from the PostHog API.
5. **Report**: data is merged by email into `./output/users_YYYYMMDD_HHMMSS.csv` (UTF-8 BOM).

Without PostHog keys the workflow still runs; `posthog_*` columns stay blank.

## Architecture

```mermaid
flowchart LR
    n8n[n8n :5678] -- GET /users --> FK[faker-service :8001]
    n8n -- POST /run --> PW[playwright-service :8002]
    PW -- register + browse --> WP[(WordPress :8080 + MariaDB)]
    PW -- identify / capture --> PH[(PostHog)]
    WP -- posthog-js --> PH
    n8n -- X-Lab-Token --> WP
    n8n -- API key --> PH
    n8n --> CSV[/output/*.csv/]
```

| Service | Image | Role | Port |
|---|---|---|---|
| `postgres` | postgres:16-alpine | n8n database | - |
| `db` / `wordpress` | mariadb:11 / wordpress:6-php8.3-apache | Site under test | 8080 |
| `wp-init` | wordpress:cli-php8.3 | One-shot: install WP, enable registration | - |
| `faker-service` | Python 3.12 + FastAPI + Faker | User generator | 8001 |
| `playwright-service` | Playwright 1.49 + FastAPI | Browser runner | 8002 |
| `n8n-import` / `n8n` | n8nio/n8n | Import workflow, then orchestrate | 5678 |

```text
.
├── docker-compose.yml
├── .env.example
├── faker-service/        # GET /users, /health
├── playwright-service/   # POST /run, /health
├── n8n/workflows/        # user_collector.json (auto-imported)
├── wordpress/            # init.sh, mu-plugins/ (REST route + PostHog snippet)
└── output/               # CSV reports
```

## Getting Started

**Prerequisites:** Docker 24+ with Compose v2, 4 GB+ free RAM, free ports 5678 / 8080 / 8001 / 8002. A PostHog account is optional.

```bash
# 1. Download
git clone https://github.com/<your-username>/n8n-user-lab.git
cd n8n-user-lab

# 2. Configure
cp .env.example .env     # change passwords, set WP_LAB_TOKEN (e.g. openssl rand -hex 32), add PostHog keys

# 3. Launch
docker compose up -d --build
```

The stack is ready when `wp-init` and `n8n-import` show `Exited (0)` and `n8n` is `Up`.

| Component | URL |
|---|---|
| WordPress | http://localhost:8080 (admin: `/wp-admin`, credentials from `.env`) |
| n8n | http://localhost:5678 (create owner account on first visit) |
| API docs | http://localhost:8001/docs, http://localhost:8002/docs |

## Usage

1. Open n8n and select the workflow **"User Lab - Faker + Playwright + WordPress + PostHog -> CSV"**.
2. Click **Execute workflow**.
3. Get the report from `./output/users_YYYYMMDD_HHMMSS.csv`.

Linux: run `chmod 777 output` if n8n cannot write the file.

**Tuning:** change `n` (1-100) and `locale` in the *Faker* node. The Playwright `/run` body accepts `concurrency` (1-10), `browse_paths`, and per user `device` (`desktop`/`mobile`), `page_views` (1-20), `utm_source`, `utm_campaign`, `persona`, `plan`.

```bash
curl "http://localhost:8001/users?n=3"      # generate users
curl http://localhost:8002/health           # includes posthog_configured
docker compose down                          # stop (keep data)
docker compose down -v                       # stop and wipe all data
```

## Configuration (`.env`)

| Variable | Description |
|---|---|
| `PG_DB`, `PG_USER`, `PG_PASSWORD` | n8n PostgreSQL |
| `WP_DB_*`, `WP_DB_ROOT_PASSWORD` | WordPress / MariaDB |
| `WP_ADMIN_USER`, `WP_ADMIN_PASSWORD`, `WP_ADMIN_EMAIL` | WordPress admin |
| `WP_LAB_TOKEN` | Secret for the `/lab/v1/users` REST route |
| `POSTHOG_PROJECT_API_KEY`, `POSTHOG_INGEST_HOST` | Write events (`phc_...`) |
| `POSTHOG_API_HOST`, `POSTHOG_PROJECT_ID`, `POSTHOG_PERSONAL_API_KEY` | Read persons (`phx_...`) |

EU PostHog: use `https://eu.i.posthog.com` and `https://eu.posthog.com`.

## Output

CSV columns, joined on lower-cased email:

| Group | Columns |
|---|---|
| Faker | `username`, `email`, `first_name`, `last_name`, `phone`, `city`, `job`, `birthdate` |
| Playwright | `register_status`, `register_error`, `pageviews_sent`, `posthog_event_sent` |
| WordPress | `wp_user_id`, `wp_registered`, `wp_role` |
| PostHog | `posthog_person_id`, `posthog_created_at`, `posthog_distinct_ids` |
| n8n | `collected_at` |

## Troubleshooting

| Symptom | Fix |
|---|---|
| Cannot write CSV | `chmod 777 output` |
| Port in use | Change the host side of `ports:` |
| Changed passwords but errors persist | `docker compose down -v`, then start again |
| `register_status = failed` | Read `register_error`; check `wp-init` logs |
| `tracking_ok = false` | Verify PostHog key and ingest host |
| Chromium crashes | Lower `concurrency` |

## Security

Local lab only. Before exposing anything: change the default admin password, use a strong `WP_LAB_TOKEN`, pin image tags (currently `n8n:latest`), enable HTTPS with `N8N_SECURE_COOKIE=true`, do not publish ports 8001/8002 (no authentication), never commit `.env`, and use a dedicated PostHog project with test data only.

## Known Limitations

- The CSV columns `pageviews_sent` and `posthog_event_sent` are empty: the merge node reads `pageviews_sent` / `posthog_sent`, but the runner returns `pages_visited` / `tracking_ok`.
- Max 100 users per run; fixed 5 s wait for PostHog ingestion; no retries; only the first 100 PostHog persons are read.

## Roadmap

**Short term**
- Fix the CSV field mapping and add tests for the merge logic.
- Pin Docker image versions; add health checks to the Faker and Playwright services.
- Poll PostHog instead of a fixed wait; paginate and filter persons by `source: playwright-lab`.

**Mid term**
- Richer user journeys (search, comment, login, WooCommerce checkout) driven by `persona` and `plan`.
- Retry handling, scheduled runs, and extra sinks (Google Sheets, database, S3).
- Count reconciliation across Faker, WordPress and PostHog; authentication on helper services.
- Self-hosted PostHog profile; GitHub Actions CI with an end-to-end smoke test.

**Long term**
- Queue-backed, horizontally scalable Playwright workers.
- Prometheus/Grafana observability; Kubernetes/Helm deployment.
- Configurable target URL and multiple analytics backends (GA4, Mixpanel, Segment).
- Automatic cleanup of test users and PostHog persons after each run.

## Contributing & License

Fork, create a branch, test with `docker compose up -d --build`, and open a pull request using Conventional Commits. No license file yet; add one (e.g. MIT) before distributing.