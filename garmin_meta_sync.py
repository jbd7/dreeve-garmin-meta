#!/usr/bin/env python3
# dreeve-garmin-meta: copies Garmin Connect titles/descriptions onto
# file-imported dreeve activities, using only the two public APIs (Garmin Personal
# API, read-only; dreeve /api/v1). It never touches dreeve's or the connector's code,
# DB or files, so it survives image updates of both.
"""Sync Garmin Connect activity name/description into dreeve.

Usage:
  garmin_meta_sync.py            run forever, one cycle every META_INTERVAL seconds
  garmin_meta_sync.py --once     run one cycle and exit
  garmin_meta_sync.py --dry-run  log what would change, write nothing (combine with --once)
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException

GARMIN_BASE = "https://personal.connectapi.garmin.com"
GARMIN_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
GARMIN_LIST_PATH = "/activitylist-service/activities/search/activities"
GARMIN_ACTIVITY_URL = "https://connect.garmin.com/app/activity/{id}"
GARMIN_DETAIL_PATH = "/activity-service/activity/{id}"
# Names the connector gives its files: <id>.fit, <id>_<n>.fit (archive with several
# FIT files), or <id>.tcx/.gpx (fallback formats). Anything else is left alone.
CONNECTOR_FILE_RE = re.compile(r"^(\d+)(?:_\d+)?\.(fit|tcx|gpx)$", re.IGNORECASE)
# Only file imports are touched; Strava-imported activities keep Strava's data.
FILE_SOURCES = {"fitFile", "tcxFile", "gpxFile"}
USER_AGENT = "dreeve-garmin-meta/1.0"
# Failed cycles in a row before /fail is pinged. Garmin's API has short outages
# (HTTP 504) that clear by themselves, and /fail makes the monitor alert at once.
HEARTBEAT_FAIL_AFTER = 3
# Seconds before the extra tries after an outage, counted from the previous try. They fill the
# gap until the next regular cycle; growing gaps keep the load on a struggling API low.
RETRY_DELAYS = (300, 600, 1200)


class Unavailable(RuntimeError):
    """Garmin or dreeve answered 5xx or couldn't be reached, e.g. dreeve still starting after an
    update. Worth trying again before the next regular cycle."""


def api_error(message, status):
    return Unavailable(message) if status >= 500 else RuntimeError(message)


def env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def log(msg):
    # Local time with its UTC offset (e.g. 2026-01-02T10:00:00+01:00), so log lines
    # line up with the host and the other containers. The container gets the host's zone through
    # the read-only /etc/localtime mount in the compose snippet; without it this is UTC (+00:00).
    print(f"{dt.datetime.now().astimezone().isoformat(timespec='seconds')} {msg}", flush=True)


class Config:
    def __init__(self, argv):
        # META_ prefix so nothing collides with the connector's LOOKBACK_DAYS /
        # POLL_INTERVAL when both read the same .env file.
        self.garmin_key = os.environ.get("GARMIN_API_KEY", "").strip().strip("\"'")
        self.dreeve_key = os.environ.get("DREEVE_API_KEY", "").strip().strip("\"'")
        self.dreeve_url = os.environ.get("META_DREEVE_URL", "http://app:8080").rstrip("/")
        self.lookback_days = int(os.environ.get("META_LOOKBACK_DAYS", "30"))
        self.interval = int(os.environ.get("META_INTERVAL", "3600"))
        self.sync_name = env_bool("META_SYNC_NAME", True)
        self.sync_description = env_bool("META_SYNC_DESCRIPTION", True)
        self.append_link = env_bool("META_APPEND_LINK", True)
        self.state_file = os.environ.get("META_STATE_FILE", "/state/state.json")
        # Optional uptime-monitor heartbeat (e.g. BetterStack/BetterUptime, Healthchecks.io),
        # pinged after every successful cycle so the monitor tracks "the sync works" rather than
        # "an activity was imported recently". HTTPS only: the URL contains a secret token.
        self.heartbeat_url = os.environ.get("META_HEARTBEAT_URL", "").strip().strip("\"'")
        if self.heartbeat_url and not self.heartbeat_url.startswith("https://"):
            sys.exit("META_HEARTBEAT_URL must start with https://")
        # GPS gate (off by default): the connector delivers into <watch>/incoming,
        # which dreeve doesn't scan (its watch listing isn't recursive). Files whose Garmin
        # activity has GPS move up to <watch> and get imported; the others are parked in
        # <watch>/no-gps. Moving a parked file up to <watch> imports it after all.
        self.gate = env_bool("META_GATE", False)
        self.gate_interval = int(os.environ.get("META_GATE_INTERVAL", "60"))
        self.watch_dir = os.environ.get("META_WATCH_DIR", "/watch").rstrip("/")
        self.incoming_dir = os.path.join(self.watch_dir, "incoming")
        self.no_gps_dir = os.path.join(self.watch_dir, "no-gps")
        # Rename to garmin_YYMMDD_<original name> (activity's local start date) when moving.
        self.gate_rename = env_bool("META_GATE_RENAME", True)
        self.dry_run = env_bool("META_DRY_RUN", False) or "--dry-run" in argv
        self.once = "--once" in argv
        missing = [n for n, v in (("GARMIN_API_KEY", self.garmin_key), ("DREEVE_API_KEY", self.dreeve_key)) if not v]
        if missing:
            sys.exit(f"missing required env: {', '.join(missing)}")


def http(method, url, headers=None, body=None, timeout=30):
    """Small JSON HTTP helper. Returns (status, parsed-json-or-text)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    # Garmin's token endpoint answers text/plain and returns 406 to "Accept: application/json".
    req.add_header("Accept", "application/json, text/plain, */*")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # Unredirected: urllib would otherwise copy the ApiKey/Bearer header to a
    # redirect target, possibly another host or plain http.
    for k, v in (headers or {}).items():
        req.add_unredirected_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read().decode(errors="replace")
    except (OSError, HTTPException) as e:  # refused, timed out, no DNS, connection cut
        host = urllib.parse.urlsplit(url).netloc
        raise Unavailable(f"{host} unreachable: {type(e).__name__}: {getattr(e, 'reason', e)}") from e
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


class Garmin:
    def __init__(self, api_key):
        self.api_key = api_key
        self.jwt = None
        self.jwt_at = 0.0

    def _token(self):
        # Personal API JWTs live 24 h; renew after 23 h or on a 401.
        if self.jwt and time.time() - self.jwt_at < 23 * 3600:
            return self.jwt
        status, body = http("POST", GARMIN_BASE + GARMIN_TOKEN_PATH, {"Authorization": f"ApiKey {self.api_key}"})
        if status != 200 or not isinstance(body, str) or not body.strip():
            # The key itself expires (30/90/180 d or 1 y): this is the error you'll see then.
            # Hint only when Garmin rejects the key; a 5xx is an outage on Garmin's side.
            hint = "; is GARMIN_API_KEY expired or revoked?" if status in (401, 403) else ""
            raise api_error(f"Garmin token request failed (HTTP {status}){hint}", status)
        self.jwt, self.jwt_at = body.strip().strip('"'), time.time()
        return self.jwt

    def list_activities(self, start_date, end_date):
        out, start, limit = [], 0, 100
        while True:
            q = urllib.parse.urlencode({"startDate": start_date, "endDate": end_date, "start": start, "limit": limit})
            url = f"{GARMIN_BASE}{GARMIN_LIST_PATH}?{q}"
            status, body = http("GET", url, {"Authorization": f"Bearer {self._token()}"})
            if status == 401:
                self.jwt = None
                status, body = http("GET", url, {"Authorization": f"Bearer {self._token()}"})
            if status != 200 or not isinstance(body, list):
                raise api_error(f"Garmin activity list failed (HTTP {status})", status)
            out.extend(body)
            if len(body) < limit:
                return out
            start += limit

    def get_activity(self, activity_id):
        """One activity's details, or None if Garmin doesn't know it (deleted)."""
        url = GARMIN_BASE + GARMIN_DETAIL_PATH.format(id=urllib.parse.quote(str(activity_id), safe=""))
        status, body = http("GET", url, {"Authorization": f"Bearer {self._token()}"})
        if status == 401:
            self.jwt = None
            status, body = http("GET", url, {"Authorization": f"Bearer {self._token()}"})
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise api_error(f"Garmin activity {activity_id} failed (HTTP {status})", status)
        return body


class Dreeve:
    def __init__(self, base_url, api_key):
        self.base = base_url
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def list_activities(self, from_date):
        out, page = [], 1
        while True:
            q = urllib.parse.urlencode({"filters[from]": from_date, "pagination[page]": page, "pagination[size]": 100})
            status, body = http("GET", f"{self.base}/api/v1/activities?{q}", self.headers)
            if status != 200 or not isinstance(body, dict):
                raise api_error(f"dreeve activity list failed (HTTP {status})", status)
            out.extend(body.get("activities", []))
            if page >= int(body.get("pagination", {}).get("totalPages", 1)):
                return out
            page += 1

    def patch(self, activity_id, fields):
        safe_id = urllib.parse.quote(str(activity_id), safe="")  # no "/" or ".." path tricks
        status, body = http("PATCH", f"{self.base}/api/v1/activities/{safe_id}", self.headers, fields)
        if status != 200:
            msg = body.get("message") if isinstance(body, dict) else str(body)[:200]
            raise api_error(f"dreeve PATCH {activity_id} failed (HTTP {status}): {msg}", status)


def wanted_description(garmin_activity, append_link):
    desc = (garmin_activity.get("description") or "").strip()
    if append_link:
        link = "Garmin Connect: " + GARMIN_ACTIVITY_URL.format(id=garmin_activity["activityId"])
        desc = f"{desc}\n\n{link}" if desc else link
    return desc


def decide(field, want, current, synced_before, last_pushed):
    """Return True if `field` should be written to dreeve.

    Policy: Garmin changes win, dreeve edits are kept.
      - already equal              -> nothing to do
      - never synced this activity -> write (first sync)
      - Garmin value changed since our last write -> write (edit made in Garmin)
      - otherwise the difference comes from an edit made in dreeve -> keep it
    """
    if want == (current or ""):
        return False
    if not synced_before:
        return True
    return want != last_pushed.get(field)


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"version": 1, "activities": {}}


def save_state(path, state):
    # Atomic replace so a crash never leaves a half-written state file.
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def heartbeat_target(url, ok):
    """Success pings the URL itself; failure pings <url>/fail, which BetterStack
    and Healthchecks.io both treat as an immediate "down" instead of waiting for the period."""
    return url if ok else url.rstrip("/") + "/fail"


def ping_heartbeat(cfg, ok):
    if not cfg.heartbeat_url or cfg.dry_run:
        return
    try:
        req = urllib.request.Request(heartbeat_target(cfg.heartbeat_url, ok), headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as e:  # a monitor outage must never break the sync itself
        # Never log the URL: its token lets anyone ping (or fail) the monitor.
        log(f"heartbeat ping failed: {type(e).__name__}: {getattr(e, 'code', '') or getattr(e, 'reason', '')}")


def report_health(cfg, ok):
    """Ping success at once, /fail only from the HEARTBEAT_FAIL_AFTER-th failure in a row.

    Earlier failures send nothing, so the monitor's own grace period covers them. With --once
    there is no later cycle to count, so a failure is reported immediately.
    """
    cfg.failures = 0 if ok else cfg.failures + 1
    if ok or cfg.once or cfg.failures >= HEARTBEAT_FAIL_AFTER:
        ping_heartbeat(cfg, ok)


def gate_decision(name, detail, rename):
    """Pure part of the gate: returns (has_gps, new_name) for a Garmin activity detail.

    Has GPS = Garmin recorded a start position. Indoor types (indoor_cycling, indoor_cardio,
    strength_training, ...) have none, outdoor types recorded with GPS have one.
    """
    summary = detail.get("summaryDTO") or {}
    has_gps = summary.get("startLatitude") is not None and summary.get("startLongitude") is not None
    new_name = name
    if rename and not name.lower().startswith("garmin_"):
        day = (summary.get("startTimeLocal") or "")[:10]  # e.g. 2026-01-02T10:00:00.0
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError(f"no usable start date for {name}")
        new_name = f"garmin_{day[2:4]}{day[5:7]}{day[8:10]}_{name}"
    return has_gps, new_name


def run_gate(cfg, garmin):
    """Move every finished connector file out of incoming/: to the watch folder (GPS) or no-gps/.

    Never overwrites, never deletes: on a name clash, an unknown name or a Garmin error the file
    stays in incoming/ and is retried next time. Returns False if anything went wrong.
    """
    if not os.path.isdir(cfg.incoming_dir):
        raise RuntimeError(f"{cfg.incoming_dir} does not exist (see README, GPS gate)")
    ok = True
    for name in sorted(os.listdir(cfg.incoming_dir)):
        src = os.path.join(cfg.incoming_dir, name)
        # Dotfiles are the connector's in-progress ".<name>.part" downloads.
        if name.startswith(".") or not os.path.isfile(src):
            continue
        m = CONNECTOR_FILE_RE.match(name)
        if not m:
            if name not in cfg.warned:
                log(f"gate: leaving {name} in incoming/ (not a connector file name)")
                cfg.warned.add(name)
            continue
        try:
            detail = garmin.get_activity(m.group(1))
            if detail is None:
                if name not in cfg.warned:
                    log(f"gate: Garmin doesn't know activity {m.group(1)}; leaving {name} in incoming/")
                    cfg.warned.add(name)
                continue
            has_gps, new_name = gate_decision(name, detail, cfg.gate_rename)
        except Exception as e:
            log(f"gate: {name}: {e}; will retry")
            ok = False
            continue
        dest_dir = cfg.watch_dir if has_gps else cfg.no_gps_dir
        dest = os.path.join(dest_dir, new_name)
        where = "watch/" if has_gps else "watch/no-gps/"
        if os.path.lexists(dest):
            log(f"gate: {where}{new_name} already exists; leaving {name} in incoming/")
            ok = False
            continue
        if cfg.dry_run:
            log(f"gate: [dry-run] would move {name} -> {where}{new_name}")
            continue
        # Same filesystem (all under the watch mount), so rename is atomic: dreeve never
        # sees a half-written file.
        os.rename(src, dest)
        log(f"gate: {name} -> {where}{new_name} ({'GPS' if has_gps else 'no GPS'})")
    return ok


def run_cycle(cfg, garmin, dreeve):
    today = dt.date.today()
    since = today - dt.timedelta(days=cfg.lookback_days)
    garmin_acts = garmin.list_activities(since.isoformat(), (today + dt.timedelta(days=1)).isoformat())
    dreeve_acts = [a for a in dreeve.list_activities(since.isoformat()) if a.get("importSource") in FILE_SOURCES]

    # Match on local start time to the second: dreeve's startDateLocal comes from
    # the same FIT file Garmin computed startTimeLocal from. The dreeve API doesn't expose the
    # stored file name (<garminId>.fit), so this is the only link available through the API.
    by_start = {}
    for a in dreeve_acts:
        by_start.setdefault(a["startDateLocal"].replace("T", " ")[:19], []).append(a)

    state = load_state(cfg.state_file)
    seen = state.setdefault("activities", {})
    changed = matched = 0
    for g in garmin_acts:
        key = (g.get("startTimeLocal") or "")[:19]
        candidates = by_start.get(key, [])
        if len(candidates) != 1:
            if len(candidates) > 1:
                log(f"skip garmin {g['activityId']}: {len(candidates)} dreeve activities start at {key}")
            continue
        d, gid = candidates[0], str(g["activityId"])
        matched += 1
        prev = seen.get(gid)
        last = (prev or {}).get("pushed", {})
        fields = {}
        want_name = (g.get("activityName") or "").strip()
        if cfg.sync_name and want_name and decide("name", want_name, d.get("name"), prev is not None, last):
            fields["name"] = want_name
        want_desc = wanted_description(g, cfg.append_link)
        if cfg.sync_description and decide("description", want_desc, d.get("description"), prev is not None, last):
            fields["description"] = want_desc

        if fields:
            log(f"{'[dry-run] would update' if cfg.dry_run else 'update'} {d['id']} (garmin {gid}): {json.dumps(fields, ensure_ascii=False)}")
            if cfg.dry_run:
                continue
            dreeve.patch(d["id"], fields)
            changed += 1
        if cfg.dry_run:
            continue
        # Remember what Garmin says now, so a later dreeve-side edit isn't overwritten.
        seen[gid] = {
            "dreeveId": d["id"],
            "pushed": {"name": want_name, "description": want_desc},
            "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }

    if not cfg.dry_run:
        state["lastSuccessfulSync"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        save_state(cfg.state_file, state)
        # Heartbeat for the container healthcheck.
        with open(os.path.join(os.path.dirname(cfg.state_file), "heartbeat"), "w") as f:
            f.write(state["lastSuccessfulSync"])
    log(f"cycle done: garmin={len(garmin_acts)} dreeve_files={len(dreeve_acts)} matched={matched} updated={changed}")


def main():
    cfg = Config(sys.argv[1:])
    garmin, dreeve = Garmin(cfg.garmin_key), Dreeve(cfg.dreeve_url, cfg.dreeve_key)
    cfg.warned = set()  # gate: names already logged as "left in incoming/", to avoid log spam
    cfg.failures = 0  # failed cycles in a row, see report_health
    log(f"start: lookback={cfg.lookback_days}d interval={cfg.interval}s name={cfg.sync_name} "
        f"description={cfg.sync_description} link={cfg.append_link} dry_run={cfg.dry_run} "
        f"heartbeat={'on' if cfg.heartbeat_url else 'off'} "
        f"gate={'on, every %ss, rename=%s' % (cfg.gate_interval, cfg.gate_rename) if cfg.gate else 'off'}")
    if cfg.gate and not cfg.dry_run:
        os.makedirs(cfg.no_gps_dir, exist_ok=True)
    # One loop, two cadences: the gate runs every META_GATE_INTERVAL (a new file must
    # reach the watch folder quickly), the metadata sync every META_INTERVAL. A gate failure since
    # the last metadata cycle makes that cycle count as failed for the heartbeat.
    # After an outage, extra tries run before the next regular cycle. Only regular cycles count as
    # failures for the heartbeat, so the monitor still alerts after HEARTBEAT_FAIL_AFTER intervals.
    next_sync, gate_ok = 0.0, True
    next_retry, retries = None, 0
    while True:
        gate_now = True
        if cfg.gate:
            try:
                gate_now = run_gate(cfg, garmin)
            except Exception as e:
                log(f"gate failed: {e}")
                gate_now = False
            gate_ok = gate_now and gate_ok
        now = time.time()
        regular = cfg.once or now >= next_sync
        if regular or (next_retry is not None and now >= next_retry):
            if regular:
                retries = 0
            next_retry = None
            outage = False
            try:
                run_cycle(cfg, garmin, dreeve)
                if regular:
                    report_health(cfg, gate_ok)
                elif gate_now:
                    # The outage is over, and a gate error it caused is too: the gate just passed.
                    gate_ok = True
                    report_health(cfg, True)
                failed = not gate_ok
            except Exception as e:  # keep the loop alive; errors are visible in `docker logs`
                log(f"cycle failed: {e}")
                outage = isinstance(e, Unavailable)
                if regular:
                    report_health(cfg, False)
                failed = True
            if cfg.once:
                sys.exit(1 if failed else 0)
            if regular:
                gate_ok = True
                next_sync = time.time() + cfg.interval
            if outage and retries < len(RETRY_DELAYS):
                retry_at = time.time() + RETRY_DELAYS[retries]
                if retry_at < next_sync:
                    log(f"trying again in {RETRY_DELAYS[retries]}s")
                    next_retry, retries = retry_at, retries + 1
        wake = next_sync if next_retry is None else next_retry
        time.sleep(cfg.gate_interval if cfg.gate else max(1.0, wake - time.time()))


if __name__ == "__main__":
    main()
