"""Is the live scheduler ticking? Asks the API (as an admin) for the latest scheduler runs.

What it shows:
- every job with its latest run (status, trigger: cron = the 10-minute external call, admin = pressed by hand)
- the cron-triggered runs of the last N hours, newest first, and the gaps between them
  (with a call every 10 minutes the gaps should be about 10 minutes; nothing in an hour = not ticking)

Run it from the repo folder (it reads SMOKE_ADMIN_EMAIL / SMOKE_ADMIN_PASSWORD from your
environment or .env, and asks if they're missing; nothing secret is printed):

    python scripts/scheduler_status.py --base-url https://paysplit-api-m3xg.onrender.com
"""

import argparse
import getpass
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke_test import make_console_safe, read_dotenv  # noqa: E402

TICK_JOB = "missed_splits"  # runs on every tick, so its runs are a heartbeat


def setting(name: str, dotenv: dict[str, str], secret: bool = False) -> str:
    value = os.environ.get(name) or dotenv.get(name)
    if value:
        return value
    return getpass.getpass(f"{name}: ") if secret else input(f"{name}: ")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="https://paysplit-api-m3xg.onrender.com")
    parser.add_argument("--hours", type=float, default=2.0, help="how far back to look (default 2)")
    args = parser.parse_args()
    make_console_safe()

    dotenv = read_dotenv()
    email = setting("SMOKE_ADMIN_EMAIL", dotenv)
    password = setting("SMOKE_ADMIN_PASSWORD", dotenv, secret=True)

    with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=90) as http:
        login = http.post("/v1/admin/auth/login", json={"email": email, "password": password})
        if login.status_code != 200:
            print(f"Admin sign-in failed: HTTP {login.status_code}")
            return 1
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        jobs = http.get("/v1/admin/scheduler/jobs", headers=headers).json()
        print(f"Tick endpoint configured on the server: {jobs['tick_endpoint_configured']}")
        print(f"Timezone {jobs['timezone']}, daily jobs at {jobs['daily_hour']}:00\n")
        print(f"{'job':<24} {'latest run (UTC)':<22} {'trigger':<8} status")
        for job in jobs["jobs"]:
            run = job["last_run"]
            if run is None:
                print(f"{job['name']:<24} {'never':<22}")
                continue
            started = parse_time(run["started_at"]).strftime("%Y-%m-%d %H:%M:%S")
            print(f"{job['name']:<24} {started:<22} {run['trigger']:<8} {run['status']}")

        runs = http.get("/v1/admin/scheduler/runs", headers=headers, params={"job": TICK_JOB, "limit": 50}).json()[
            "data"
        ]

    since = datetime.now(UTC) - timedelta(hours=args.hours)
    cron_runs = [r for r in runs if r["trigger"] == "cron" and parse_time(r["started_at"]) >= since]
    print(f"\nCron ticks in the last {args.hours:g} h (heartbeat job '{TICK_JOB}'), newest first:")
    previous: datetime | None = None
    for run in cron_runs:
        started = parse_time(run["started_at"])
        gap = f"  (+{(previous - started).total_seconds() / 60:.0f} min)" if previous else ""
        print(f"  {started:%Y-%m-%d %H:%M:%S} UTC  {run['status']}{gap}")
        previous = started
    if not cron_runs:
        print("  none: the external scheduler is NOT calling the tick endpoint (check its history page)")
        return 1
    newest_age = (datetime.now(UTC) - parse_time(cron_runs[0]["started_at"])).total_seconds() / 60
    print(f"\n{len(cron_runs)} cron tick(s); the newest was {newest_age:.0f} min ago.")
    return 0 if newest_age <= 25 else 1


if __name__ == "__main__":
    sys.exit(main())
