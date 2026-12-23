"""Small, restricted claim/return contract for a provisioned office computer."""
import hmac
import os

from storage import TaskConflict
from tracking_jobs import SOURCES, STAGES, claim, finish


def authorized(header):
    secret = os.getenv("TRACK_OFFICE_TOKEN", "")
    return (len(secret) >= 32 and secret.isascii() and header.isascii()
            and hmac.compare_digest(header, "Bearer " + secret))


def exchange(store, data):
    if data.get("action") == "claim":
        job = claim(store, "office-agent", automatic=True)
        fields = ("id", "generation", "tracking", "carrier", "lease")
        return {"job": {field: job[field] for field in fields} if job else None}
    if data.get("action") != "return":
        raise ValueError("unexpected action")
    ticket = {"id": int(data["id"]), "owner": "office-agent", "generation": int(data["generation"])}
    with store.connect() as db:
        row = db.execute("SELECT * FROM tracking_jobs WHERE id=? AND state='claimed' AND owner=?",
                         (ticket["id"], ticket["owner"])).fetchone()
    if not row or row["generation"] != ticket["generation"]:
        raise TaskConflict("task already returned or expired")
    raw = data["result"]
    if not isinstance(raw, dict) or raw.get("tracking") != row["tracking"]:
        raise ValueError("unexpected tracking number")
    if raw.get("ok") is True:
        if raw.get("source") != SOURCES[row["carrier"]] or raw.get("stage") not in STAGES:
            raise ValueError("unexpected carrier or stage")
        if not isinstance(raw.get("events"), list):
            raise ValueError("carrier payload required")
        result = {k: raw[k] for k in ("tracking", "source", "stage", "ok", "events", "status_en",
            "detail", "progress", "progress_type", "estimated_delivery", "latest_event",
            "progress_steps", "progress_steps_availability") if k in raw}
    else:
        result = {"tracking": row["tracking"], "ok": False,
                  "verification": raw.get("verification") is True,
                  "request_rejected": raw.get("request_rejected") is True,
                  "limited": raw.get("limited") is True, "error": "office review required"}
    return finish(store, ticket, result)
