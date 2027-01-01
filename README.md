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
| `META_HEARTBEAT_URL` | — (off) | uptime-monitor heartbeat URL, `https://` only (see below) |
| `META_GATE` | `false` | GPS gate: only activities with GPS reach dreeve (see below) |
| `META_GATE_INTERVAL` | `60` | seconds between two looks at `watch/incoming` |
| `META_GATE_RENAME` | `true` | rename gated files to `garmin_YYMMDD_<original name>` |
| `META_WATCH_DIR` | `/watch` | dreeve's watch folder as seen from the container |

### Heartbeat (uptime monitoring)

dreeve itself only notifies when an import happens, and in files mode only when at least one
file was imported. A heartbeat tied to those notifications goes quiet on every rest day. Set
`META_HEARTBEAT_URL` to a BetterStack (BetterUptime) or Healthchecks.io heartbeat URL instead:

- after every successful cycle the sidecar sends `GET <url>`, which proves that the dreeve API
  and the Garmin API both answered;
- after 3 failed cycles in a row it sends `GET <url>/fail`, so the monitor alerts right away; the
  first two send nothing, because short Garmin outages clear by themselves (`--once` reports a
  failure immediately);
- when Garmin or dreeve answers HTTP 5xx or can't be reached (e.g. dreeve still starting after an
  update), the sidecar tries again 5, 15 and 35 minutes later (only
  tries that fall before the next regular cycle). A successful retry sends the normal ping; a failed
  one doesn't count towards the 3;
- set the monitor's period plus grace to more than 3 × `META_INTERVAL` (e.g. 1 h interval → 4 h),
  otherwise the missing pings trigger the alert first;
- the URL is never logged (its token lets anyone ping the monitor); a failed ping is logged and
  never stops the sync. Nothing is sent in dry-run mode.

Put it in dreeve's `.env` (`META_HEARTBEAT_URL=https://…`); the snippet passes it through.

### GPS gate (optional)

Keeps Garmin activities without GPS (strength, indoor cycling, indoor cardio, ...) out of dreeve,
without deleting anything:

```
watch/
├── incoming/   <- the connector delivers here; dreeve ignores subfolders
├── no-gps/     <- the sidecar parks activities without GPS here; dreeve ignores it too
└── *.fit       <- the sidecar moves activities with GPS here; dreeve imports them (every 5 min)
```

Every `META_GATE_INTERVAL` seconds the sidecar looks at `incoming/`. For each connector file
(`<id>.fit`, `<id>_<n>.fit`, `<id>.tcx`, `<id>.gpx`) it asks Garmin about activity `<id>`:
with a start position → moved to `watch/`, without → moved to `watch/no-gps/`. With
`META_GATE_RENAME=true` it is renamed `garmin_YYMMDD_<original name>` on the way (local start date).
It never overwrites or deletes: on a name clash, an unknown file name or a Garmin error the file
stays in `incoming/` and is retried. To import a parked activity anyway, move it from
`no-gps/` to `watch/`.

This relies on dreeve listing only the top level of its watch folder (true in files mode today).
Setup, in your dreeve folder:

```sh
mkdir -p watch/incoming watch/no-gps && chown 65534:65534 watch watch/incoming watch/no-gps
```

then in `docker-compose.yml`: connector volume `./watch/incoming:/watch` (instead of `./watch:/watch`),
garmin-meta volume `./watch:/watch` and `META_GATE: "true"`, and `docker compose up -d`.

### Log times

Log lines use local time with the UTC offset. The snippet mounts the host's `/etc/localtime`
read-only so that is the host's zone; without that mount the container logs in UTC (`+00:00`).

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
