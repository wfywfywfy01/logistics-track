"""Operational exception generation and daily reporting."""
import argparse
import json
import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from carriers import detect_carrier
from official_tracking import result_matches_package
from tracking_jobs import latest_results
from storage import Storage


def _datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _active_packages(shipment):
    configured = shipment.get("packages") or []
    if configured:
        return [item for item in configured if item.get("active", True) and item.get("tracking")]
    return ([{"tracking": shipment["intl"], "carrier": shipment.get("carrier"),
              "binding_version": shipment.get("binding_version"),
              "binding_history": shipment.get("binding_history")}]
            if shipment.get("intl") else [])


def _package_result(result, package):
    package_results = result.get("package_results") or {}
    candidate = package_results.get(package.get("tracking"))
    if candidate is None and not package_results:
        candidate = result
    return candidate if result_matches_package(candidate, package) else {}


def _latest_activity(current, package, shipment):
    latest = current.get("latest_event") or {}
    values = [latest.get(key) for key in ("occurred_at_utc", "occurred_at")]
    if latest and not any(_datetime(value) for value in values):
        # Older dated scans cannot establish the age of an undated current node.
        return None
    for event in current.get("events") or []:
        values.extend(event.get(key) for key in ("occurred_at_utc", "occurred_at"))
    parsed = []
    for value in values:
        timestamp = _datetime(value)
        if timestamp:
            parsed.append(timestamp)
    if parsed:
        return max(parsed)
    return _datetime(package.get("status_observed_at") or shipment.get("status_observed_at"))


def refresh_operational_tasks(store, now=None, thresholds=None, freshness_hours=None):
    now = (now or datetime.now(UTC)).astimezone(UTC)
    thresholds = {str(k).upper(): float(v) for k, v in (thresholds or {}).items() if v not in (None, "")}
    freshness_hours = float(freshness_hours) if freshness_hours not in (None, "") else None
    reported = {carrier: thresholds.get(carrier, "N/A") for carrier in ("UPS", "DHL", "FEDEX")}
    shipments = store.get_shipments()
    results = latest_results(store)
    operational_kinds = ("tracking_failure", "tracking_stale", "stalled")
    operational_orders = {str(row["payload"].get("order") or "") for row in
                          store.list_tasks(("pending", "retry", "running", "unknown", "dead"),
                                           limit=100000, kinds=operational_kinds)}

    def clear_operational_tasks(order, reason):
        for kind in operational_kinds:
            store.sync_operational_tasks(kind, order, [], reason)

    created = []
    for order, shipment in shipments.items():
        packages = _active_packages(shipment)
        if not packages:
            clear_operational_tasks(order, "shipment has no active tracking number")
            continue
        result = results.get(order) or {}
        evaluations = []
        for package in packages:
            current = dict(_package_result(result, package))
            if not current:
                current.update({"ok": False, "error": "current package binding result is missing"})
            current.setdefault("tracking", package.get("tracking"))
            current.setdefault("carrier", package.get("carrier"))
            evaluations.append(current)

        failure_tasks = []
        stale_tasks = []
        for current in evaluations:
            tracking = current.get("tracking") or shipment.get("intl")
            carrier = current.get("carrier") or detect_carrier(tracking, shipment.get("carrier"))
            observed_value = current.get("observed_at") or "N/A"
            result_observed = _datetime(observed_value)
            if current.get("scheduler_state") in ("closed", "waiting", "running") and not result_observed:
                continue
            if not current.get("ok") or result_observed is None:
                reason = ("official tracking failed" if not current.get("ok") else
                          "official tracking observation time unavailable")
                error = current.get("error") or ("observed_at is missing or invalid"
                                                if result_observed is None else "N/A")
                failure_tasks.append((f"tracking-failure:{order}:{tracking or 'N/A'}", {
                    "order": order, "tracking": tracking or "N/A", "carrier": carrier or "N/A",
                    "reason": reason, "observed_at": observed_value, "error": error}))
                created.append((order, "tracking_failure"))
                continue
            package_terminal = current.get("stage") in ("签收", "退回")
            if (not package_terminal and freshness_hours is not None and
                    (now - result_observed).total_seconds() >= freshness_hours * 3600):
                stale_tasks.append((f"tracking-stale:{order}:{tracking or 'N/A'}", {
                    "order": order, "tracking": tracking or "N/A", "carrier": carrier or "N/A",
                    "reason": "official tracking data is stale", "observed_at": observed_value,
                    "threshold_hours": freshness_hours}))
                created.append((order, "tracking_stale"))

        store.sync_operational_tasks(
            "tracking_failure", order, failure_tasks, "official tracking recovered")
        store.sync_operational_tasks(
            "tracking_stale", order, stale_tasks,
            "tracking data is current or shipment is terminal")
        package_by_tracking = {item.get("tracking"): item for item in packages}
        stalled_tasks = []
        for current in evaluations:
            result_observed = _datetime(current.get("observed_at"))
            if current.get("scheduler_state") in ("closed", "waiting", "running") and not result_observed:
                continue
            if not current.get("ok") or result_observed is None:
                continue
            if (freshness_hours is not None and
                    (now - result_observed).total_seconds() >= freshness_hours * 3600):
                continue
            tracking = current.get("tracking") or shipment.get("intl")
            package = package_by_tracking.get(tracking) or shipment
            carrier = current.get("carrier") or package.get("carrier") or detect_carrier(
                tracking, shipment.get("carrier"))
            threshold = thresholds.get(carrier)
            terminal = (current.get("stage") or package.get("status") or shipment.get("status")) in (
                "签收", "退回")
            activity = _latest_activity(current, package, shipment)
            if threshold is None or activity is None or terminal:
                continue
            if (now - activity).total_seconds() >= threshold * 3600:
                key = f"stalled:{order}:{tracking or 'N/A'}:{activity.isoformat()}"
                stalled_tasks.append((key, {
                    "order": order, "carrier": carrier or "N/A", "tracking": tracking or "N/A",
                    "reason": "logistics status has not moved", "last_status_at": activity.isoformat(),
                    "threshold_hours": threshold}))
                created.append((order, "stalled"))
        store.sync_operational_tasks(
            "stalled", order, stalled_tasks, "logistics status moved within threshold")
    for order in operational_orders - set(shipments):
        if order:
            clear_operational_tasks(order, "shipment no longer exists")
    return {"created": created, "thresholds": reported,
            "freshness_threshold_hours": freshness_hours if freshness_hours is not None else "N/A"}


def build_daily_report(store, now=None, freshness_hours=None):
    now = now or datetime.now(UTC)
    freshness_hours = float(freshness_hours) if freshness_hours not in (None, "") else "N/A"
    local_day = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
    shipments = store.get_shipments()
    results = latest_results(store)
    delivered = []
    for order, shipment in shipments.items():
        if any(event.get("to") == "签收" and _datetime(event.get("at")) and
               _datetime(event.get("at")).astimezone(ZoneInfo("Asia/Shanghai")).date() == local_day
               for event in shipment.get("history") or []):
            delivered.append(order)
    missing = [order for order, shipment in shipments.items() if not _active_packages(shipment)]
    unresolved = store.list_tasks(("pending", "retry", "dead", "unknown"))
    unresolved_count = store.task_count(("pending", "retry", "dead", "unknown"))
    freshness = {}
    for order, shipment in shipments.items():
        packages = _active_packages(shipment)
        result = results.get(order) or {}
        for package in packages:
            tracking = package.get("tracking")
            row = _package_result(result, package)
            carrier = (package.get("carrier") or row.get("carrier") or
                       detect_carrier(tracking) or "N/A")
            bucket = freshness.setdefault(
                carrier, {"total": 0, "ok": 0, "with_events": 0,
                          "with_estimated_delivery": 0, "missing_result": 0,
                          "missing_observed_at": 0, "stale": 0 if freshness_hours != "N/A" else "N/A",
                          "latest_observed_at": "N/A"})
            bucket["total"] += 1
            bucket["ok"] += int(bool(row.get("ok")))
            bucket["missing_result"] += int(not bool(row))
            bucket["with_events"] += int(bool(row.get("events")))
            bucket["with_estimated_delivery"] += int(bool(row.get("estimated_delivery")))
            observed = row.get("observed_at")
            observed_time = _datetime(observed)
            bucket["missing_observed_at"] += int(observed_time is None)
            if freshness_hours != "N/A" and observed_time is not None:
                bucket["stale"] += int((now - observed_time).total_seconds() >= freshness_hours * 3600)
            if observed_time and (bucket["latest_observed_at"] == "N/A" or
                                  observed_time > _datetime(bucket["latest_observed_at"])):
                bucket["latest_observed_at"] = observed
    return {"date": str(local_day), "denominator": len(shipments),
            "missing_label": {"count": len(missing), "orders": missing},
            "unresolved": {"count": unresolved_count,
                           "task_ids": [row["id"] for row in unresolved]},
            "delivered_today": {"count": len(delivered), "orders": delivered},
            "carrier_freshness": freshness,
            "tracking_data_max_age_hours": freshness_hours,
            "source": "shipments.db + ups_results document"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("refresh", "report"))
    args = parser.parse_args()
    store = Storage()
    if args.command == "refresh":
        configured = {carrier: os.environ.get("STALL_HOURS_" + carrier)
                      for carrier in ("UPS", "DHL", "FEDEX")}
        payload = refresh_operational_tasks(
            store, thresholds=configured,
            freshness_hours=os.environ.get("TRACKING_DATA_MAX_AGE_HOURS"))
    else:
        payload = build_daily_report(
            store, freshness_hours=os.environ.get("TRACKING_DATA_MAX_AGE_HOURS"))
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
