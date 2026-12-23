"""Per-binding scheduler. No browser or network I/O inside a write transaction."""
from datetime import datetime, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
import runpy

from carriers import detect_carrier
from official_tracking import result_hash, result_matches_package
from storage import TaskConflict, iso, utcnow

TERMINAL = {"签收", "退回"}
STAGES = ("已预报", "已出国际单", "运输中", "清关中", "海关扣关", "异常", "签收", "退回")
SOURCES = {"UPS": "ups.com", "DHL": "dhl.com", "FEDEX": "fedex.com"}
REASONS = {"review": "员工端未取得轨迹，需人工核对", "verification": "需人工验证", "denied": "官网拒绝访问", "limited": "官网限流",
           "missing": "尚未查到运单", "format": "轨迹格式待核实", "timeout": "查询超时",
           "unavailable": "未取得有效轨迹", "lease": "执行中断", "carrier": "承运商待确认"}


@lru_cache(maxsize=4)
def pipeline(store):
    return runpy.run_path(str(Path(__file__).with_name("tracking-pipeline.py")),
                          init_globals={"QUEUE_STORE": store})


def next_due(stage, observed, description=""):
    if stage in TERMINAL:
        return None
    hours = 8 if stage == "运输中" else 4
    if "out for delivery" in description.lower() or "派送中" in description:
        hours = 2
    return iso(datetime.fromisoformat(observed.replace("Z", "+00:00")) + timedelta(hours=hours))


def classify(result):
    error = str(result.get("error", "")).lower()
    if result.get("verification") or any(word in error for word in ("captcha", "verify you", "人机验证")):
        return "verification"
    if result.get("limited") or "429" in error:
        return "limited"
    if result.get("request_rejected") or "403" in error or "access denied" in error:
        return "denied"
    if result.get("not_found"):
        return "missing"
    if "parse" in error or "unknown" in error or "matching tracking" in error:
        return "format"
    return "timeout" if "timeout" in error or "timed out" in error else "unavailable"


def bindings(ledger, api):
    for p in api["_packages"](ledger):
        if not p.get("tracking") or p.get("active") is False:
            continue
        carrier = detect_carrier(p["tracking"], p.get("carrier") or ledger.get("carrier")) or "UNKNOWN"
        yield (p["tracking"], int(p.get("binding_version") or 0), carrier), p


def key(row):
    return row["tracking"], row["version"], row["carrier"]


def plan(store, *, full=False, now=None, limit=500):
    """Reconcile changed bindings and import trusted successes from the legacy office tool."""
    api = pipeline(store)
    stamp = iso(now or utcnow())
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if full:
            db.execute("INSERT OR IGNORE INTO tracking_dirty SELECT order_no FROM shipments")
            db.execute("DELETE FROM tracking_attempts WHERE observed<?", (iso((now or utcnow()) - timedelta(days=90)),))
        dirty = db.execute("SELECT order_no FROM tracking_dirty ORDER BY rowid LIMIT ?", (limit,)).fetchall()
        for (order,) in dirty:
            db.execute("DELETE FROM tracking_dirty WHERE order_no=?", (order,))
            raw = db.execute("SELECT payload FROM shipments WHERE order_no=?", (order,)).fetchone()
            if not raw:
                continue
            ledger = json.loads(raw[0])
            live = dict(bindings(ledger, api))
            old = {key(j): j for j in db.execute("SELECT * FROM tracking_jobs WHERE order_no=?", (order,))}
            for k in old.keys() - live.keys():
                db.execute("""UPDATE tracking_jobs SET state='obsolete',due=NULL,owner=NULL,lease=NULL
                              WHERE id=?""", (old[k]["id"],))
            for k, p in live.items():
                tracking, version, carrier = k
                status = p.get("status") or ledger.get("status")
                job = old.get(k)
                observed = snapshot_time(p, api)
                if status in TERMINAL:
                    state, due, reason = "closed", None, None
                elif carrier == "UNKNOWN":
                    state, due, reason = "office", None, "carrier"
                else:
                    state, due, reason = "waiting", next_due(status, observed) if observed else stamp, None
                if not job:
                    db.execute("""INSERT INTO tracking_jobs
                        (order_no,tracking,version,carrier,state,due,error,succeeded,attempted,channel)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (order, *k, state, due, reason, observed, observed, "ledger" if observed else None))
                elif observed and observed > (job["attempted"] or ""):
                    db.execute("""UPDATE tracking_jobs SET state=?,due=?,error=?,succeeded=?,attempted=?,
                        channel='ledger',result=NULL,owner=NULL,lease=NULL,failures=0,generation=generation+1
                        WHERE id=?""", (state, due, reason, observed, observed, job["id"]))
                elif observed and observed > (job["succeeded"] or "") and state != "closed":
                    # A delayed legacy-office success can predate the latest failure.
                    # Advance only the success watermark, keeping the newer retry/claim.
                    db.execute("UPDATE tracking_jobs SET succeeded=?,channel='ledger' WHERE id=?",
                               (observed, job["id"]))
                elif job["state"] == "obsolete" or (job["state"] == "closed") != (state == "closed"):
                    db.execute("""UPDATE tracking_jobs SET state=?,due=?,error=?,owner=NULL,lease=NULL,
                        generation=generation+1 WHERE id=?""", (state, due, reason, job["id"]))
    return len(dirty)


def current_package(db, row, api):
    record = db.execute("SELECT payload FROM shipments WHERE order_no=?", (row["order_no"],)).fetchone()
    if record:
        p = dict(bindings(json.loads(record[0]), api)).get(key(row))
        if p and p.get("status") not in TERMINAL:
            return p
    raise TaskConflict("运单已变更或已结束，请刷新")


def snapshot_time(package, api):
    observed = (package.get("official_tracking") or {}).get("observed_at")
    try:
        return api["_strict_observed_at"](observed) if observed else None
    except ValueError:
        return None


def claim(store, worker, *, now=None, office_id=None, generation=None, automatic=False, batch=False):
    now = now or utcnow()
    stamp = iso(now)
    api = pipeline(store)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE tracking_jobs SET state='office',
                      error=CASE WHEN owner='office-agent' THEN 'review' ELSE error END,
                      owner=NULL,lease=NULL,generation=generation+1
                      WHERE state='claimed' AND lease<=?""", (stamp,))
        for row in db.execute("SELECT * FROM tracking_jobs WHERE state='running' AND lease<=?", (stamp,)).fetchall():
            fail(db, row, "lease", now, None)
        if office_id is not None or automatic:
            if automatic:
                row = db.execute("""SELECT * FROM tracking_jobs WHERE state='office'
                    AND error IN ('timeout','unavailable','lease') AND carrier!='UNKNOWN'
                    AND NOT EXISTS (SELECT 1 FROM tracking_gates WHERE carrier=tracking_jobs.carrier AND until_at>?)
                    AND NOT EXISTS (SELECT 1 FROM tracking_jobs r WHERE r.state='claimed'
                        AND r.owner='office-agent' AND r.carrier=tracking_jobs.carrier)
                    ORDER BY attempted,id LIMIT 1""", (stamp,)).fetchone()
            else:
                row = db.execute("""SELECT * FROM tracking_jobs WHERE id=? AND generation=? AND
                    (state='office' OR (state='waiting' AND due<=? AND EXISTS
                       (SELECT 1 FROM tracking_gates WHERE carrier=tracking_jobs.carrier
                        AND reason IN ('verification','denied') AND until_at>?)))""",
                    (office_id, generation, stamp, stamp)).fetchone()
                if not row:
                    raise TaskConflict("该票已经被领取或更新")
            target, seconds = "claimed", 900
        else:
            row = db.execute("""SELECT j.* FROM tracking_jobs j
                WHERE state='waiting' AND due<=?
                  AND NOT EXISTS (SELECT 1 FROM tracking_gates g WHERE g.carrier=j.carrier AND g.until_at>?)
                  AND NOT EXISTS (SELECT 1 FROM tracking_jobs r WHERE r.state='running' AND r.carrier=j.carrier)
                  AND (SELECT count(DISTINCT carrier) FROM tracking_jobs WHERE state='running') < 2
                ORDER BY due,id LIMIT 1""", (stamp, stamp)).fetchone()
            target, seconds = "running", 300
        if not row:
            return None
        rows = [row]
        if batch and target == "running" and row["carrier"] == "FEDEX":
            rows.extend(db.execute("""SELECT * FROM tracking_jobs WHERE state='waiting'
                AND carrier='FEDEX' AND due<=? AND id!=? ORDER BY due,id LIMIT 19""",
                (stamp, row["id"])).fetchall())
        tickets = []
        for row in rows:
            package = current_package(db, row, api)
            previous = snapshot_time(package, api)
            if previous and previous > (row["succeeded"] or ""):
                raise TaskConflict("已有较新官网查询记录")
            tickets.append(dict(db.execute("""UPDATE tracking_jobs SET state=?,owner=?,lease=?,generation=generation+1
                WHERE id=? RETURNING *""", (target, worker, iso(now + timedelta(seconds=seconds)), row["id"])).fetchone()))
        return tickets if batch else tickets[0]


def record(db, row, now, outcome, elapsed):
    channel = "server" if row["state"] == "running" else "office"
    db.execute("""INSERT INTO tracking_attempts(job,observed,carrier,channel,outcome,elapsed_ms,operator)
                  VALUES(?,?,?,?,?,?,?)""",
               (row["id"], iso(now), row["carrier"], channel, outcome, elapsed, row["owner"]))


def fail(db, row, reason, now, elapsed, retry_after=0):
    count = row["failures"] + 1
    office = row["state"] == "claimed"
    channel = "office" if office else "server"
    if office and reason not in ("denied", "verification", "limited"):
        reason = "review"
    if office or reason in ("verification", "denied", "format") or count >= 4:
        state, due = "office", None
    else:
        minutes = {"limited": 60, "missing": 240}.get(reason, (5, 20, 60)[count - 1])
        state = "waiting"
        due = iso(now + timedelta(seconds=max(minutes*60, retry_after)))
    if reason in ("verification", "denied", "limited"):
        until = iso(now + timedelta(seconds=max(3600, retry_after)))
        db.execute("""INSERT INTO tracking_gates VALUES(?,?,?) ON CONFLICT(carrier) DO UPDATE
                      SET until_at=max(until_at,excluded.until_at),reason=excluded.reason""",
                   (row["carrier"], until, reason))
    result = {"tracking": row["tracking"], "ok": False, "error": reason,
              "observed_at": iso(now), "binding_version": row["version"],
              "carrier": row["carrier"], "fails": count}
    db.execute("""UPDATE tracking_jobs SET failures=?,state=?,due=?,attempted=?,error=?,result=?,
                  owner=NULL,lease=NULL,generation=generation+1 WHERE id=?""",
               (count, state, due, iso(now), reason, json.dumps(result), row["id"]))
    record(db, row, now, reason, elapsed)
    return {"ok": False, "state": state, "error": reason, "channel": channel}


def finish(store, ticket, result, *, now=None, elapsed=None, manual=False):
    """Commit the validated observation, notification outbox and job in the same transaction."""
    now = now or utcnow()
    stamp = iso(now)
    api = pipeline(store)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT * FROM tracking_jobs WHERE id=? AND generation=? AND owner=?
            AND state IN ('running','claimed') AND lease>?""",
            (ticket["id"], ticket["generation"], ticket["owner"], stamp)).fetchone()
        if not row:
            raise TaskConflict("任务已过期或已处理")
        p = current_package(db, row, api)
        previous = snapshot_time(p, api)
        if previous and previous > (row["succeeded"] or ""):
            raise TaskConflict("已有新的官网快照，请刷新")
        if result.get("tracking") != row["tracking"]:
            raise TaskConflict("运单号不匹配")
        if result.get("ok") is not True:
            delay = result.get("retry_after", 0)
            if not isinstance(delay, int) or delay > 31536000:
                return fail(db, row, "denied", now, elapsed)
            return fail(db, row, classify(result), now, elapsed, delay)
        stage = result.get("stage")
        if stage not in STAGES:
            return fail(db, row, "format", now, elapsed)
        source = result.get("source")
        if manual:
            if row["state"] != "claimed" or row["owner"] == "office-agent" or source != "employee" or "events" in result:
                raise ValueError("人工核对来源错误")
        elif source != SOURCES.get(row["carrier"]) and not (
                source == "dom" and row["carrier"] == "FEDEX" and "events" not in result):
            return fail(db, row, "format", now, elapsed)
        payload = dict(result, observed_at=stamp, order=row["order_no"],
                       binding_version=row["version"], carrier=row["carrier"], fails=0)
        official = digest = None
        if "events" in payload:
            digest = result_hash(payload)
            try:
                official = api["validated_snapshot"](payload, stamp, row["version"], digest)
            except (TypeError, ValueError):
                return fail(db, row, "format", now, elapsed)
        detail = str(payload.get("detail") or payload.get("status_en") or "")[:200]
        audit = None
        if row["state"] == "claimed":
            audit = {"operator": row["owner"], "entity_type": "package", "entity_id": row["tracking"],
                     "action": "office_check", "reason": detail}
        outcome = api["package_update"](row["order_no"], row["tracking"], stage, detail,
            stamp, row["version"], official, digest, transaction=db, audit=audit)
        if outcome.get("reason") or outcome.get("error"):
            raise TaskConflict("回填已过期或运单冲突")
        state = "closed" if stage in TERMINAL else "waiting"
        channel = "manual" if manual else ("office" if audit else "server")
        if source == "dom":
            channel = "dom"
        db.execute("""UPDATE tracking_jobs SET state=?,due=?,failures=0,owner=NULL,lease=NULL,error=NULL,
             attempted=?,succeeded=?,channel=?,result=?,generation=generation+1 WHERE id=?""",
             (state, next_due(stage, stamp, str(payload.get("status_en") or "")), stamp, stamp, channel,
              json.dumps(payload, ensure_ascii=False), row["id"]))
        record(db, row, now, "ok", elapsed)
        return {"ok": True, "state": state, "stage": stage}


def latest_results(store):
    """Present per-job attempts to existing reporting code without rewriting the legacy document."""
    from track_retry import _rollup
    data = store.get_document("ups_results", {})
    if os.environ.get("TRACK_QUEUE_ENABLED") == "0":
        return data
    grouped = {}
    with store.connect() as db:
        for row in db.execute("""SELECT order_no,tracking,version,carrier,result,state,succeeded FROM tracking_jobs
                                 WHERE state!='obsolete' ORDER BY id"""):
            order, tracking = row["order_no"], row["tracking"]
            previous = data.get(order) or {}
            cached = (previous.get("package_results") or {}).get(tracking)
            if not cached and previous.get("tracking") == tracking:
                cached = previous
            recent = json.loads(row["result"]) if row["result"] else {}
            if cached and not result_matches_package(cached, {"tracking": tracking, "binding_version": row["version"]}):
                cached = None
            if cached and (cached.get("observed_at") or "") > (recent.get("observed_at") or ""):
                recent = cached
            if not recent:
                recent = {"tracking": tracking, "carrier": row["carrier"], "binding_version": row["version"],
                          "ok": bool(row["succeeded"]), "observed_at": row["succeeded"],
                          "scheduler_state": row["state"]}
            grouped.setdefault(order, {})[tracking] = recent
    for order, parts in grouped.items():
        rows = list(parts.values())
        complete = all(r.get("ok") for r in rows)
        data[order] = {**rows[0], "package_results": parts, "ok": complete,
                       "partial": not complete and any(r.get("ok") for r in rows),
                       "stage": _rollup(rows), "fails": max(int(r.get("fails") or 0) for r in rows)}
    return data


def desk_action(store, job_id, action, operator, data):
    generation = int(str(data.get("generation", "")))
    if action == "claim":
        ticket = claim(store, operator, office_id=job_id, generation=generation)
        return {"state": ticket["state"]}
    if action == "confirm":
        stage, detail = data.get("stage"), str(data.get("reason") or "").strip()
        if stage not in STAGES or len(detail) < 2 or len(detail) > 200:
            raise ValueError("请填写官网状态和核对依据（2 至 200 字）")
        ticket = {"id": job_id, "generation": generation, "owner": operator}
        return finish(store, ticket, {"tracking": data.get("tracking"), "source": "employee",
                      "stage": stage, "ok": True, "detail": detail}, manual=True)
    api = pipeline(store)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM tracking_jobs WHERE id=? AND generation=?",
                         (job_id, generation)).fetchone()
        if not row:
            raise TaskConflict("该任务已更新")
        current_package(db, row, api)
        if action == "release" and row["state"] == "claimed" and row["owner"] == operator:
            state, due = "office", None
        elif action == "retry" and row["state"] in ("waiting", "office") and row["carrier"] in SOURCES:
            state, due = "waiting", iso()
        else:
            raise TaskConflict("当前无法执行此操作")
        db.execute("""UPDATE tracking_jobs SET state=?,due=?,owner=NULL,lease=NULL,generation=generation+1
                      WHERE id=?""", (state, due, job_id))
        db.execute("""INSERT INTO audit_log(order_no,entity_type,entity_id,action,operator,reason,created_at)
                      VALUES(?,'package',?,?,?,?,?)""",
                   (row["order_no"], row["tracking"], action, operator, data["reason"], iso()))
        return {"state": state}


def monitor(store, search="", page=1):
    with store.connect() as db:
        stamp = iso()
        rows = db.execute("""SELECT j.id,j.order_no,j.tracking,j.carrier,j.generation,j.state,j.due,
            j.error,j.failures,j.attempted,j.succeeded,j.lease,j.owner,g.until_at,
            (j.state='waiting' AND j.due<=? AND g.reason IN ('verification','denied')) AS can_assist
            FROM tracking_jobs j
            LEFT JOIN tracking_gates g ON g.carrier=j.carrier AND g.until_at>?
            WHERE j.state NOT IN ('closed','obsolete')
              AND (instr(upper(j.order_no),upper(?)) OR instr(upper(j.tracking),upper(?)))
            ORDER BY CASE j.state WHEN 'claimed' THEN 0 WHEN 'office' THEN 1 WHEN 'running' THEN 2 ELSE 3 END,
                     j.due,j.id LIMIT 51 OFFSET ?""", (stamp, stamp, search, search, (page-1)*50)).fetchall()
        attempts = db.execute("""SELECT carrier,count(*) AS total,sum(outcome='ok') AS ok,
            sum(outcome='verification') AS challenges FROM tracking_attempts
            WHERE observed>=? GROUP BY carrier""", (iso(utcnow()-timedelta(hours=24)),))
        stats = {s["carrier"]: dict(s) for s in attempts}
        for item in db.execute("""SELECT carrier,sum(state IN ('office','claimed')) AS office,
               sum(state='waiting' AND due<=?) AS pending FROM tracking_jobs
               WHERE state NOT IN ('obsolete','closed') GROUP BY carrier""", (stamp,)):
            stats.setdefault(item["carrier"], {}).update(dict(item))
        return rows, stats
