"""One bounded browser worker per process. SQLite coordinates independent carriers."""
import argparse
import os
import signal
import time
import traceback
from collections import Counter

from carriers import track
from storage import Storage, TaskConflict
from tracking_browser import pool
from tracking_jobs import claim, finish, plan


def step(store, worker, tracker=track):
    tickets = claim(store, worker, batch=True)
    if not tickets:
        return None
    start = time.monotonic()
    first = tickets[0]
    try:
        if tracker is track and first["carrier"] == "FEDEX" and (len(tickets) > 1 or not first['failures']):
            from fedex_track import track_batch
            results = track_batch([t["tracking"] for t in tickets])
        else:
            results = {t["tracking"]: tracker(t["tracking"], t["carrier"]) for t in tickets}
    except Exception as exc:
        results = {t["tracking"]: {"tracking": t["tracking"], "ok": False,
                                  "error": type(exc).__name__} for t in tickets}
    response = None
    for ticket in tickets:
        result = results.get(ticket["tracking"])
        if not isinstance(result, dict) or result.get("tracking") != ticket["tracking"]:
            result = {"tracking": ticket["tracking"], "ok": False, "error": "no official data"}
        try:
            response = _commit(store, ticket, result, start)
        except TaskConflict:
            if len(tickets) == 1:
                raise
            plan(store)
    return response


def _commit(store, ticket, result, start):
    response = finish(store, ticket, result, elapsed=int((time.monotonic() - start) * 1000))
    print("job=%d carrier=%s state=%s result=%s" % (
        ticket["id"], ticket["carrier"], response["state"], response.get("error") or "ok"), flush=True)
    return response


def serve(store, slot):
    pool.limit = max(1, min(int(os.getenv("TRACK_BROWSER_RECYCLE", "20")), 100))
    worker = f"server:{slot}:{os.getpid()}"
    next_scan = 0
    idle = 0
    errors = 0
    try:
        while True:
            try:
                if time.monotonic() >= next_scan:
                    n = plan(store, full=not next_scan and slot == 1)
                    next_scan = time.monotonic() + (1 if n == 500 else 15)
                # A hung browser driver must not hold a worker past its 300 s lease.
                if hasattr(signal, "alarm"):
                    signal.alarm(270)
                try:
                    result = step(store, worker)
                finally:
                    if hasattr(signal, "alarm"):
                        signal.alarm(0)
                idle = 0 if result else idle + 1
                if idle >= 6 and pool.browser:
                    pool.close()
                errors = 0
                time.sleep(2 if result else 5)
            except TaskConflict:
                plan(store)
                time.sleep(1)
            except Exception:
                traceback.print_exc()
                errors += 1
                if errors >= 5:
                    raise
                time.sleep(5)
    finally:
        pool.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--slot", type=int, choices=(1, 2))
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--changes", action="store_true", help="only reconcile changed orders")
    args = parser.parse_args()
    store = Storage()
    store.migrate_legacy_json()
    if args.slot:
        return serve(store, args.slot)
    n = plan(store, full=not args.changes)
    while n == 500:
        n = plan(store)
    if args.plan:
        return
    summary = Counter()
    while outcome := step(store, "once:%s" % os.getpid()):
        summary["completed"] += 1
        summary["successful" if outcome["ok"] else "failed"] += 1
        summary["office"] += int(outcome["state"] == "office")
    print("DONE", dict(summary))


if __name__ == "__main__":
    main()
