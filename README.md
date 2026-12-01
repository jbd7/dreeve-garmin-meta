# dreeve-garmin-meta

Sidecar container for [dreeve](https://github.com/dreeveapp/dreeve) in files mode (with
[dreeve-garmin-connector](https://github.com/dreeveapp/dreeve-garmin-connector)): copies each
activity's **Garmin Connect title and description** onto the matching dreeve activity, appends
a **Garmin Connect link**, and keeps them in sync when you edit them in Garmin Connect later.

It doesn't change any code it doesn't own: it uses only dreeve's public API and Garmin's
official read-only Personal API. No patched images, no DB access, nothing in the `watch/`
folder, so dreeve and connector updates don't affect it.

## How it works

Each cycle (default hourly):

1. Lists Garmin Connect activities of the last `META_LOOKBACK_DAYS` (Personal API, 1 call).
2. Lists dreeve activities of the same period (`GET /api/v1/activities`), keeping only file imports
   (`fitFile`/`tcxFile`/`gpxFile`). Strava-imported activities are never touched.
3. Matches them on local start time (to the second; both come from the same FIT file).
4. Writes the differences with `PATCH /api/v1/activities/{id}`, following this rule:
   **edits made in Garmin win, edits made in dreeve are kept.**
   - first time an activity is seen → Garmin's title/description are written;
   - later, a field is only rewritten if its Garmin value changed since the last write;
   - if you change the title in dreeve's admin and leave Garmin alone, your dreeve edit stays.

State (what was last written per Garmin activity) lives in `/state/state.json`.

## Requirements

- dreeve with `IMPORT_MODE=files` (the PATCH endpoint refuses otherwise).
- `DREEVE_API_KEY`: dreeve admin → Settings → Security.
- `GARMIN_API_KEY`: Garmin Connect Personal API key (`GCDC_…`). It expires (30/90/180 days or
  1 year); when it does, the log says `Garmin token request failed` and the healthcheck turns unhealthy.

## Settings (env, all optional except the keys)

Set them in the `environment:` block of the compose service (see `docker-compose.snippet.yml`).
The snippet passes only the two keys from dreeve's `.env`, not the whole file.

| Variable | Default | Meaning |
|---|---|---|
| `GARMIN_API_KEY` | — | Garmin Personal API key |
| `DREEVE_API_KEY` | — | dreeve API key |
| `META_DREEVE_URL` | `http://app:8080` | dreeve base URL as seen from the container |
| `META_LOOKBACK_DAYS` | `30` | how far back edits are synced |
| `META_INTERVAL` | `3600` | seconds between cycles |
| `META_SYNC_NAME` | `true` | sync the title |
| `META_SYNC_DESCRIPTION` | `true` | sync the description |
| `META_APPEND_LINK` | `true` | append `Garmin Connect: https://connect.garmin.com/app/activity/<id>` |
| `META_DRY_RUN` | `false` | log only, write nothing |

## Install

```sh
git clone <this repo> dreeve-garmin-meta   # next to your dreeve folder
cd <your dreeve folder>               # the one with docker-compose.yml and .env
mkdir -p garmin-meta/state && chown 65534:65534 garmin-meta/state && chmod 700 garmin-meta/state
# paste docker-compose.snippet.yml under `services:` in docker-compose.yml
docker compose build garmin-meta
docker compose run --rm garmin-meta --once --dry-run   # see what it would change
docker compose up -d garmin-meta
docker logs -f dreeve-garmin-meta
```

The service uses `pull_policy: build`, so your usual `docker compose pull && docker compose down && docker compose up -d`
upgrade keeps working: `pull` skips it and `up` rebuilds it from your clone.

Update: `git -C ../dreeve-garmin-meta pull && docker compose build garmin-meta && docker compose up -d garmin-meta`.

## Limits

- Title and description only (the Personal API has no photos, and dreeve's PATCH accepts
  `name`, `description`, `sportType`, `gearId`).
- The link is plain text in the description: dreeve doesn't make description URLs clickable.
- Two dreeve file activities starting at the same second are skipped (logged).

## Tests

```sh
python3 -m unittest discover -s tests
```
