"""Optional employee-side fallback, only for exhausted transient errors. No Docker access."""
import argparse
import json
import os
import sys
import time
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from carriers import track
from tracking_browser import pool


def exchange(payload):
    url = urlsplit(os.environ["TRACK_OFFICE_URL"])
    token = os.environ["TRACK_OFFICE_TOKEN"]
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment or len(token) < 32:
        raise ValueError("Configure an HTTPS console URL and an office-only token")
    conn = HTTPSConnection(url.hostname, url.port, timeout=30)
    try:
        conn.request("POST", url.path.rstrip("/") + "/api/office-tracking",
                     json.dumps(payload, ensure_ascii=False).encode(),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Office service rejected request ({response.status})")
        return json.loads(response.read())
    finally:
        conn.close()


def run(limit, send=exchange, tracker=track):
    for _ in range(limit):
        job = send({"action": "claim"})["job"]
        if not job:
            break
        try:
            row = tracker(job["tracking"], job["carrier"])
        except Exception:
            row = {}
        if (not isinstance(row, dict) or not row.get("ok") or row.get("source") == "dom"
                or len(json.dumps(row, ensure_ascii=False).encode()) > 63000):
            flags = {k: row.get(k) is True for k in ("verification", "request_rejected", "limited")} if isinstance(row, dict) else {}
            row = {"ok": False, "tracking": job["tracking"], **flags}
        result = send({"action": "return", "id": job["id"], "generation": job["generation"], "result": row})
        print(f"job={job['id']} carrier={job['carrier']} state={result['state']}", flush=True)
        if not result["ok"]:
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    pool.office = True
    while True:
        try:
            run(max(1, min(50, args.limit)))
        except (OSError, RuntimeError) as error:
            if not args.watch:
                raise
            print("Office worker disconnected:", type(error).__name__, flush=True)
        if not args.watch:
            break
        time.sleep(120)
