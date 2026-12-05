#!/usr/bin/env python3
"""
Auto-sync Garmin .FIT files from Garmin Connect Personal API into this repo.

Usage:
    python3 garmin/sync_fit_files.py

Environment variables:
    GARMIN_API_KEY   Your Garmin Connect Personal API key (starts with GCDC_)
    GARMIN_DATA_DIR  Directory to save .FIT files into (default: garmin/)
    STATE_FILE       Path to JSON state file tracking last sync (default: garmin/.sync_state.json)
    DRY_RUN          Set to "1" to list new activities without downloading (default: 0)
    LOOKBACK_DAYS    First-run lookback window in days (default: 30)

The script:
  1. Exchanges GARMIN_API_KEY for a 24h OAuth2 bearer token
  2. Searches for activities newer than the last sync
  3. Downloads each activity's .FIT file via the download-service
  4. Saves files as garmin/YYYY-MM-DD-HH-MM-SS.fit
  5. Updates the state file so re-runs only pull new activities

Network calls use `curl` (subprocess) to avoid Python/OpenSSL TLS issues
on older system Pythons. Requires: Python 3.8+ + curl.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from datetime import date, datetime, timezone, timedelta

BASE_URL = os.environ.get("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
DATA_DIR = os.environ.get("GARMIN_DATA_DIR", "garmin")
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(DATA_DIR, ".sync_state.json"))
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
AUTO_LOAD = os.environ.get("AUTO_LOAD", "0") == "1"
LOOKBACK_DAYS = int(os.environ.get("GARMIN_SYNC_LOOKBACK_DAYS", "30"))

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
SEARCH_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH_TEMPLATE = "/download-service/files/activity/{activity_id}"


class SyncError(Exception):
    pass


def log(msg: str) -> None:
    print(f"[sync-fit] {msg}", flush=True)


def curl(args: list, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run curl with common flags; return the CompletedProcess."""
    full = ["curl", "-s", "--http1.1", "--connect-timeout", "15", "--max-time", str(timeout)] + args
    return subprocess.run(full, capture_output=True, text=True, timeout=timeout + 10)


def get_bearer_token(api_key: str) -> str:
    """Exchange a Garmin Personal API key for a 24h bearer token via curl."""
    url = f"{BASE_URL}{TOKEN_PATH}"
    result = curl([
        "-X", "POST",
        "-H", f"Authorization: ApiKey {api_key}",
        "-H", "Content-Length: 0",
        url,
    ], timeout=30)

    if result.returncode != 0:
        raise SyncError(f"Token exchange curl failed: {result.stderr.strip()}")
    if result.stdout.startswith("{") or not result.stdout.strip():
        raise SyncError(f"Token exchange returned unexpected response: {result.stdout[:200]}")

    token = result.stdout.strip()
    log("Obtained bearer token from Garmin Personal API")
    return token


def api_get(bearer_token: str, path: str, params: dict | None = None):
    """GET a JSON endpoint on the Personal API via curl."""
    url = f"{BASE_URL}{path}"
    if params:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        url += "?" + qs

    result = curl([
        "-H", f"Authorization: Bearer {bearer_token}",
        "-H", "Accept: application/json",
        "-H", "User-Agent: garmin-fit-sync/1.0",
        url,
    ], timeout=60)

    if result.returncode != 0:
        raise SyncError(f"GET {path} curl failed: {result.stderr.strip()}")

    # Detect non-JSON error responses
    body = result.stdout.strip()
    if not body:
        return None
    if body.startswith("<") or body.startswith("{") and '"error"' in body[:100]:
        try:
            err = json.loads(body)
            if isinstance(err, dict) and "error" in err:
                raise SyncError(f"GET {path} failed: {err}")
        except (json.JSONDecodeError, ValueError):
            raise SyncError(f"GET {path} returned non-JSON: {body[:200]}")

    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def download_fit(bearer_token: str, activity_id: int | str, out_path: str) -> None:
    """Download the activity ZIP via curl, extract the .FIT file, save to out_path."""
    path = DOWNLOAD_PATH_TEMPLATE.format(activity_id=activity_id)
    url = f"{BASE_URL}{path}"
    zip_path = out_path + ".zip"

    result = curl([
        "-H", f"Authorization: Bearer {bearer_token}",
        "-H", "Accept: application/octet-stream, */*",
        "-H", "User-Agent: garmin-fit-sync/1.0",
        "--output", zip_path,
        url,
    ], timeout=120)

    if result.returncode != 0:
        raise SyncError(f"Download activity {activity_id} curl failed: {result.stderr.strip()}")

    # Garmin's download-service returns a ZIP containing the .FIT file.
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            if not fit_names:
                raise SyncError(f"No .FIT file found in ZIP for activity {activity_id}")
            # Prefer the first .fit file
            fit_name = fit_names[0]
            with zf.open(fit_name) as src, open(out_path, "wb") as dst:
                dst.write(src.read())
    except zipfile.BadZipFile:
        # Not a ZIP — maybe it's a raw .FIT file already
        with open(zip_path, "rb") as f:
            head = f.read(4)
        if head == b".FIT":
            os.replace(zip_path, out_path)
        else:
            raise SyncError(f"Download for activity {activity_id} is neither ZIP nor FIT (head: {head!r})")
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)


def run_bulk_load(data_dir: str, index_name: str = "fit-data") -> int:
    """
    After a successful sync, index the downloaded .FIT files into Elasticsearch.

    Runs scripts/es_bulk_loader.py against the same data dir. Elasticsearch being
    unavailable does not fail the sync — the .FIT files are already on disk and can
    be loaded later with the same command.
    """
    script = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "es_bulk_loader.py")
    )
    if not os.path.isfile(script):
        log(f"Bulk loader not found at {script}; skipping auto-load")
        return 0

    cmd = [sys.executable, script, "--data-dir", data_dir, "--index", index_name]
    log(f"Auto-loading new .FIT files into Elasticsearch: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)

    for stream, label in ((result.stdout, "stdout"), (result.stderr, "stderr")):
        for line in stream.splitlines():
            if line.strip():
                log(f"[bulk-loader] {line}")

    if result.returncode != 0:
        log("Bulk loader finished with errors; sync still complete (files on disk).")
    else:
        log("Bulk load complete.")
    return result.returncode


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log(f"Warning: could not read state file ({e}); starting fresh")
        return {}


def save_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def activity_filename(activity: dict) -> str:
    """
    Build a filename like garmin/2025-05-24-07-41-07.fit from an activity.

    Uses startTimeLocal if available, falling back to startTimeGMT.
    """
    start_local = activity.get("startTimeLocal") or activity.get("startTimeGMT")
    if not start_local:
        aid = activity.get("activityId", "unknown")
        return os.path.join(DATA_DIR, f"{aid}_ACTIVITY.fit")

    try:
        dt = datetime.strptime(start_local, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        dt = datetime.fromisoformat(start_local.replace(" ", "T"))

    stamp = dt.strftime("%Y-%m-%d-%H-%M-%S")
    aid = activity.get("activityId", "")
    name = activity.get("activityName", "").replace(" ", "_")[:30]
    if name:
        return os.path.join(DATA_DIR, f"{stamp}_{aid}_{name}.fit")
    return os.path.join(DATA_DIR, f"{stamp}.fit")


def fetch_new_activities(bearer_token: str, since_date: str, limit_per_page: int = 45):
    """Generator yielding activities newer than since_date."""
    start = 0
    while True:
        params = {"start": start, "limit": limit_per_page, "startDate": since_date, "endDate": date.today().isoformat()}
        data = api_get(bearer_token, SEARCH_PATH, params=params)
        if not isinstance(data, list):
            log(f"Unexpected search response type: {type(data).__name__}; stopping pagination")
            break

        if not data:
            break

        for activity in data:
            yield activity

        if len(data) < limit_per_page:
            break
        start += limit_per_page


def main() -> int:
    api_key = os.environ.get("GARMIN_API_KEY")
    if not api_key:
        print("ERROR: GARMIN_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    os.makedirs(DATA_DIR, exist_ok=True)
    state = load_state()
    last_sync = state.get("last_sync_date")
    last_activity_id = state.get("last_activity_id")

    if last_sync:
        since_date = last_sync
    else:
        since_date = (date.today() - timedelta(days=LOOKBACK_DAYS)).isoformat()
        log(f"No prior state — defaulting lookback to {LOOKBACK_DAYS} days ({since_date})")

    log(f"Data dir: {DATA_DIR}")
    log(f"State file: {STATE_FILE}")
    log(f"Since date: {since_date}")
    log(f"Last activity ID: {last_activity_id or 'none'}")
    log(f"Dry run: {DRY_RUN}")

    try:
        bearer_token = get_bearer_token(api_key)
    except SyncError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    new_activities = []
    newest_date = last_sync

    log("Searching for new activities...")
    try:
        for activity in fetch_new_activities(bearer_token, since_date):
            new_activities.append(activity)
            start_local = activity.get("startTimeLocal") or activity.get("startTimeGMT")
            if start_local:
                act_date = start_local[:10]
                if newest_date is None or act_date > newest_date:
                    newest_date = act_date
    except SyncError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if not new_activities:
        log("No new activities found. Nothing to sync.")
        if not DRY_RUN:
            save_state({**state, "last_sync_date": date.today().isoformat()})
        return 0

    log(f"Found {len(new_activities)} new activity/activities")

    downloaded = 0
    skipped = 0
    failed = 0
    for activity in new_activities:
        aid = activity.get("activityId")
        name = activity.get("activityName", "Unknown")
        start_local = activity.get("startTimeLocal") or activity.get("startTimeGMT") or ""

        if DRY_RUN:
            log(f"  [dry-run] would download {aid}: {name} ({start_local})")
            continue

        fname = activity_filename(activity)
        if os.path.exists(fname):
            log(f"  skip (exists): {fname}")
            skipped += 1
            continue

        log(f"  downloading {aid}: {name} ({start_local}) -> {fname}")
        try:
            download_fit(bearer_token, aid, fname + ".tmp")
        except SyncError as e:
            print(f"  ERROR downloading {aid}: {e}", file=sys.stderr)
            failed += 1
            continue

        os.replace(fname + ".tmp", fname)
        downloaded += 1

    log(f"Done: {downloaded} downloaded, {skipped} skipped, {failed} failed")
    if not DRY_RUN and AUTO_LOAD and downloaded > 0:
        run_bulk_load(DATA_DIR)
    if not DRY_RUN:
        # Update state
        new_state = {
            **state,
            "last_sync_date": date.today().isoformat(),
            "last_sync_at": datetime.now(timezone.utc).isoformat(),
            "activities_synced_count": state.get("activities_synced_count", 0) + downloaded,
        }
        save_state(new_state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
