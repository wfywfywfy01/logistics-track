"""Per-parcel scan identity, transactional notification intents and read-only routing."""
import os
import re
from datetime import datetime, timezone
from functools import lru_cache

from official_tracking import result_hash

GROUP_NAME = "物流追踪群"
TENANT = "00000000-0000-4000-8000-000000000001"
KINDS = ("notify_group", "notify_sales", "notify_dm", "notify_email")


def clean(value):
    text = " ".join(str(value or "").split())
    return "" if text.upper() == "N/A" else text


def instant(event):
    try:
        dt = datetime.fromisoformat(clean(event.get("occurred_at_utc")).replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        pass
    return ""


def scans(snapshot):
    """Carriers supply newest first. Summary and history can describe the same scan."""
    snapshot = snapshot or {}
    rows = {}
    for event in [snapshot.get("latest_event"), *(snapshot.get("events") or [])]:
        if not isinstance(event, dict):
            continue
        when = instant(event)
        time = clean(event.get("source_time_text"))
        location = clean(event.get("location"))
        status = clean(event.get("status"))
        description = clean(event.get("description"))
        # UPS reuses milestone names such as "On the Way" for different activities.
        activity = description if snapshot.get("source") == "ups.com" else ""
        action = activity or status or description or clean(event.get("code"))
        if not action:
            continue
        key = result_hash([v.casefold() for v in (when or time, location, action)])
        parts = [time or when, location, action, description, clean(event.get("additional_description"))]
        text = " ".join(dict.fromkeys(filter(None, parts)))[:450]
        rows.setdefault(key, (when, text))
    return rows


def update_nodes(package, official, changed, stage, detail, observed):
    """Mutate the seen set in the same transaction as the package and outbox."""
    previous = scans(package.get("official_tracking"))
    seen = set(package.get("seen_tracking_nodes") or ()).union(previous)
    current = scans(official)
    updates = []
    if previous and "initial_scan_time" not in package:
        package["initial_scan_time"] = max(when for when, _ in previous.values())
    if current:
        # Bootstrap pre-existing shipments without sending their entire history.
        # A freshly bound tracking number gets its first actual scan.
        if not seen:
            latest = max(current, key=lambda key: current[key][0])
            bound = instant({"occurred_at_utc": package.get("bound_at")})
            if bound:
                updates.extend((key, current[key][1]) for key in sorted(current, key=lambda k: current[k][0])
                               if current[key][0] >= bound)
            if not updates and (changed or (package.get("status") == "已出国际单" and not package.get("last_observation"))):
                updates.append((latest, current[latest][1]))
            package["initial_scan_time"] = min(bound, current[latest][0]) if bound else current[latest][0]
        else:
            floor = package.get("initial_scan_time")
            for key in sorted(reversed(current), key=lambda k: current[k][0]):
                when, text = current[key]
                if key not in seen and not (floor and when and when < floor):
                    updates.append((key, text))
        package["seen_tracking_nodes"] = sorted(seen.union(current))
    # A verified manual/DOM transition, or a status change ahead of the scan list.
    # Repeated observations and changes to ETA or free text alone are silent.
    # Recovered parcels establish a baseline without replaying old scans or DOM status.
    cutoff = instant({"occurred_at_utc": package.get("notify_from")})
    if cutoff:
        first = not package.get("last_observation")
        if updates:
            return [(key, text) for key, text in updates
                    if current[key][0] >= cutoff or (not current[key][0] and not first and seen)]
        if first:
            return []
    if changed and not updates:
        updates.append((result_hash(["transition", stage, observed]), clean(detail)[:200] or stage))
    return updates


def intents(order, shipment, package, stage, updates):
    tasks = []
    tracking = package["tracking"]
    version = package.get("binding_version") or 1
    carrier = clean(package.get("carrier"))
    for scan, text in updates:
        key = "node-" + result_hash([order, tracking, version, scan])
        body = f"【物流小助手】订单 {order}｜{carrier} {tracking}｜{text}｜包裹当前状态 {stage}"
        payload = {"order": order, "sales_order": shipment.get("sales_order"),
                   "tracking": tracking, "binding_version": version, "status": stage,
                   "event_key": key, "node": True, "body": body}
        tasks.extend([
            {"kind": "notify_group", "dedupe_key": f"group:{key}",
             "payload": dict(payload, channel_id=os.getenv("CHANNEL_ID", ""))},
            {"kind": "notify_sales", "dedupe_key": f"sales:{key}", "payload": payload},
        ])
    return tasks


def status_intents(order, shipment, package, event, text):
    tasks = intents(order, shipment, package, package["status"], [(event["at"], text)])
    event["node_outbox"] = tasks[0]["payload"]["event_key"]
    return tasks


class Routes:
    """Only cache for one drain. No sales/IM calls while the ledger is locked."""
    def __init__(self, query):
        self.query = query
        self.sales = lru_cache(maxsize=1024)(self._sales)
        self.directory = lru_cache(maxsize=1)(self._directory)
        self.group = lru_cache(maxsize=2)(self._group)

    def _group(self, channel, bot_app_id):
        if not channel or not bot_app_id:
            return False
        data = self.query(["im", "+bot-channels", "--no-json"]) or {}
        return data.get("ok") is True and any(
            r.get("channel_id") == channel and r.get("channel_name") == GROUP_NAME
            and r.get("app_id") == bot_app_id and r.get("bot_active") is True
            and r.get("bot_name") == "物流小助手" for r in data.get("channels") or [])

    def _sales(self, order, linked):
        candidates = [order]
        if re.fullmatch(r"XSD[A-Za-z0-9-]+-\d+", order):
            candidates.append(order.rsplit("-", 1)[0])
        elif linked and not order.startswith("XSD"):
            candidates.append(linked)
        for number in dict.fromkeys(candidates):
            data = self.query(["sales", "+orders", "--order-no", number, "--period", "last_n_days",
                               "--days", "365", "--limit", "100", "--no-json"]) or {}
            rows = data.get("rows")
            page = data.get("pagination") or {}
            if (data.get("ok") is False or not isinstance(rows, list) or page.get("has_more")
                    or page.get("total_rows", len(rows)) > len(rows)):
                return ()
            exact = [r for r in rows if clean(r.get("订单号")) == number]
            if not exact:
                continue
            if len(exact) != 1:
                return ()
            raw = exact[0].get("销售user_id")
            ids = raw if isinstance(raw, list) else re.split(r"[、,，;；\s]+", clean(raw))
            if not ids or any(not re.fullmatch("[1-9][0-9]*", str(uid)) for uid in ids):
                return ()
            return tuple(dict.fromkeys(map(int, ids)))
        return ()

    def deliveries(self, payload):
        recipients = self.sales(payload["order"], payload.get("sales_order"))
        if not recipients:
            raise ValueError("未查到唯一销售订单或有效的销售用户 ID")
        return [{"kind": kind, "dedupe_key": f"{kind}:{payload['event_key']}:uid:{uid}",
                 "payload": dict(payload, uid=uid)}
                for uid in recipients for kind in ("notify_dm", "notify_email")]

    def _directory(self):
        data = self.query(["im", "+users", "--limit", "500", "--no-json"]) or {}
        directory = {}
        if data.get("ok") is not True:
            return directory
        for row in data.get("users") or []:
            uid = row.get("user_id")
            if row.get("tenant_id") != TENANT or type(uid) is not int:
                continue
            if (uid in directory or row.get("is_active") is not True or row.get("is_external")
                    or any(v in str(row.get("employment_status")) for v in ("离职", "外部人员"))):
                directory[uid] = None
            else:
                directory[uid] = row
        return directory

    def contact(self, uid):
        row = self.directory().get(uid)
        if not row:
            raise ValueError("销售账号未在 VPS 内部在职通讯录中唯一匹配")
        return row

    def email(self, uid):
        row = self.contact(uid)
        for field in ("enterprise_email", "primary_email"):
            address = str(row.get(field) or "").strip()
            if re.fullmatch(r"[A-Za-z0-9._%+-]+@vertu\.cn", address, re.I):
                return address
        raise ValueError("未匹配到销售的企业邮箱")
