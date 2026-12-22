"""Slot clock: starts Pipeline runs on time, because GitHub's own cron is often hours late or skipped.

Runs inside the "Slot clock" workflow. It reads publishing.slots, amplify.linkedin_slots and publishing.write_times
(local time, publishing.timezone) from config/settings.yaml, sleeps until each one and starts the
Pipeline workflow (action publish-slot or write) with `gh workflow run`. After about 5h40m it
starts a fresh copy of itself and exits, so the clock keeps going without relying on cron
(an hourly cron in slot-clock.yml only restarts it if the chain ever breaks).

Safe to start twice: publish-slot only publishes when a slot is due and not yet used
(catch-up rule in process.publish_slot), and a duplicate write just tops the ready queue up.

GitHub keeps only ONE pending run per concurrency group ("pipeline"): starting a run while
another is already waiting cancels the waiting one. On 13 Dec 2026 the 18:07 write was lost
that way (the handover clock started a write + publish-slot seconds after the old clock's
write, while a publish-slot run was still going). So before each start the clock waits until
no Pipeline run is waiting; a publish-slot that would still have to replace a waiting run is
skipped (the next run catches the slot up), a write is started anyway.
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUN_SECONDS = int(os.environ.get("CLOCK_RUN_SECONDS", 5 * 3600 + 40 * 60))
WRITE_GRACE_MIN = 50   # on start, run a write if one was due within this many minutes (gap between clocks)
PENDING_WAIT_SEC = int(os.environ.get("CLOCK_PENDING_WAIT_SEC", 25 * 60))   # max wait for a waiting Pipeline run to start
WAITING_STATES = {"queued", "pending", "waiting", "requested"}


def load():
    cfg = yaml.safe_load((ROOT / "config/settings.yaml").read_text())
    pub = cfg["publishing"]
    tz = ZoneInfo(pub.get("timezone", "Europe/Berlin"))
    # LinkedIn times also need a run (its social step posts one LinkedIn item per due slot)
    li = [str(t) for t in ((cfg.get("amplify") or {}).get("linkedin_slots") or [])]
    li += [str(t) for t in ((cfg.get("amplify") or {}).get("x_slots") or [])]
    slots = sorted(set(pub.get("slots") or []) | set(li))
    return tz, slots, sorted(pub.get("write_times") or [])


def events(tz, slots, writes, start, end):
    """(time, action) pairs between start and end, over today and tomorrow (local)."""
    out = []
    day0 = start.astimezone(tz).date()
    for d in (day0, day0 + dt.timedelta(days=1)):
        for action, times in (("write", writes), ("publish-slot", slots)):
            for hhmm in times:
                h, m = map(int, hhmm.split(":"))
                t = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
                if start < t <= end:
                    out.append((t, action))
    # write first when both fall on the same minute
    return sorted(out, key=lambda e: (e[0], e[1] != "write"))


def daily_events(tz, start, end):
    """The author-tags email (author_tags.email_time), which GitHub's cron did not start on 22 Dec 2026."""
    at = (yaml.safe_load((ROOT / "config/settings.yaml").read_text()).get("author_tags") or {})
    if not at.get("enabled") or not at.get("email_time"):
        return []
    return [(t, "author-tags") for t, _ in events(tz, [str(at["email_time"])], [], start, end)]


def recent_write_due(tz, writes, now) -> bool:
    for hhmm in writes:
        h, m = map(int, hhmm.split(":"))
        local = now.astimezone(tz)
        t = local.replace(hour=h, minute=m, second=0, microsecond=0)
        if dt.timedelta(0) <= local - t <= dt.timedelta(minutes=WRITE_GRACE_MIN):
            return True
    return False


def waiting_runs(workflow: str = "pipeline.yml") -> int:
    """Number of runs of `workflow` that have not started yet (-1 if the list could not be read)."""
    r = subprocess.run(["gh", "run", "list", "--workflow", workflow, "--limit", "20",
                        "--json", "status", "--jq", ".[].status"], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"run list failed: {r.stderr.strip()}", flush=True)
        return -1
    return sum(1 for st in r.stdout.split() if st.strip() in WAITING_STATES)


def wait_for_free_slot(action: str | None, max_wait: int = PENDING_WAIT_SEC, poll: int = 30,
                       count=waiting_runs, sleep=time.sleep) -> bool:
    """Wait until no Pipeline run is waiting, so a new start does not cancel it.
    True = go ahead and start; False = skip this publish-slot (a waiting run would be replaced)."""
    waited = 0
    while True:
        n = count()
        if n <= 0:          # none waiting, or the list could not be read (start as before)
            return True
        if waited >= max_wait:
            if action == "write":
                print(f"{n} Pipeline run(s) still waiting after {waited}s; starting write anyway", flush=True)
                return True
            print(f"{n} Pipeline run(s) still waiting after {waited}s; skipping {action} (next run catches up)", flush=True)
            return False
        sleep(poll)
        waited += poll


def dispatch(workflow: str, action: str | None = None):
    if workflow == "pipeline.yml" and not wait_for_free_slot(action):
        return
    cmd = ["gh", "workflow", "run", workflow, "--ref", "main"]
    if action:
        cmd += ["-f", f"action={action}"]
    for attempt in range(3):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            print(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%SZ} started {workflow} {action or ''}", flush=True)
            time.sleep(15)   # let the new run show up in `gh run list` before the next start
            return
        print(f"dispatch failed ({attempt + 1}): {r.stderr.strip()}", flush=True)
        time.sleep(20)


def main():
    tz, slots, writes = load()
    start = dt.datetime.now(dt.timezone.utc)
    end = start + dt.timedelta(seconds=RUN_SECONDS)
    print(f"Clock {start:%Y-%m-%d %H:%M}Z → {end:%H:%M}Z; slots {slots}; writes {writes}", flush=True)

    # cover anything missed while no clock was running
    if recent_write_due(tz, writes, start):
        dispatch("pipeline.yml", "write")
    dispatch("pipeline.yml", "publish-slot")    # no-op unless a slot is due and unused

    plan = sorted(events(tz, slots, writes, start, end) + daily_events(tz, start, end), key=lambda e: e[0])
    for t, action in plan:
        print(f"  planned {t:%H:%M %Z} {action}", flush=True)
    for t, action in plan:
        wait = (t - dt.datetime.now(dt.timezone.utc)).total_seconds()
        if wait > 0:
            time.sleep(wait)
        if action == "author-tags":
            dispatch("author-tags.yml", "daily")
        else:
            dispatch("pipeline.yml", action)

    wait = (end - dt.datetime.now(dt.timezone.utc)).total_seconds()
    if wait > 0:
        time.sleep(wait)
    dispatch("slot-clock.yml")     # hand over to a fresh clock


if __name__ == "__main__":
    sys.exit(main())
