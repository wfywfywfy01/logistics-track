#!/usr/bin/env python
"""FedEx official-site tracker using headed Chromium and response capture."""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit
from official_tracking import delivery_confirmed, latest_event as select_latest_event


def classify_status(code, description):
    code = (code or "").upper()
    text = (description or "").lower()
    # Known carrier codes outrank explanatory text (e.g. a delayed delivery plan).
    codes = {"DL": "签收", "RS": "退回", "CD": "清关中", "CC": "清关中",
             **dict.fromkeys(("DE", "SE", "CA", "DY", "EX"), "异常"),
             **dict.fromkeys(("IT", "OD", "AR", "DP", "AF"), "运输中"),
             **dict.fromkeys(("OC", "PU", "PX", "AP"), "已出国际单")}
    if code in codes:
        return codes[code]
    if any(x in text for x in ("return to shipper", "returned")):
        return "退回"
    if any(x in text for x in ("clearance", "customs")):
        return "清关中"
    if any(x in text for x in ("exception", "delay", "on hold")):
        return "异常"
    if any(x in text for x in ("on the way", "transit", "out for delivery", "departed", "arrived")):
        return "运输中"
    if any(x in text for x in ("label created", "picked up", "shipment information sent")):
        return "已出国际单"
    if delivery_confirmed(text):
        return "签收"
    return None


def _location(value):
    if not isinstance(value, dict):
        return ""
    address = value.get("address") or value
    return " ".join(str(address.get(k) or "").strip() for k in
                    ("city", "stateOrProvinceCode", "countryCode") if address.get(k))


def _utc_timestamp(value):
    raw = str(value or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return "N/A"
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return "N/A"


def _web_event(item):
    date, time = item.get("date") or "", item.get("time") or ""
    offset = item.get("gmtOffset") or ""
    stamp = f"{date}T{time}{offset}" if date and time else date or time
    return {"source_time_text": stamp, "occurred_at_utc": _utc_timestamp(stamp),
            "location": item.get("scanLocation") or "", "status": item.get("status") or "",
            "description": item.get("scanDetails") or "", "code": item.get("statusCD") or "",
            "exception_code": item.get("statusExceptionCode") or ""}


def _event(item, fallback_location=None):
    return {
        "source_time_text": item.get("date") or item.get("dateAndTime") or "",
        "occurred_at_utc": _utc_timestamp(item.get("date") or item.get("dateAndTime")),
        "location": _location(item.get("scanLocation") or fallback_location),
        "status": item.get("eventDescription") or item.get("derivedStatus") or "",
        "description": item.get("exceptionDescription") or "",
        "code": item.get("eventType") or item.get("derivedStatusCode") or "",
        "exception_code": item.get("exceptionCode") or "",
    }


def _estimated_delivery(match):
    if match.get("estDeliveryDt"):
        return {"local_date_text": match["estDeliveryDt"], "local_time_text": match.get("estDeliveryTm") or "",
                "from_utc": "N/A", "through_utc": "N/A"}
    window = match.get("estimatedDeliveryTimeWindow") or {}
    values = window.get("window") or window
    begins = values.get("begins") or values.get("begin") or ""
    ends = values.get("ends") or values.get("end") or ""
    if begins or ends:
        return {"local_from_text": begins, "local_through_text": ends,
                "from_utc": _utc_timestamp(begins), "through_utc": _utc_timestamp(ends)}
    for item in match.get("dateAndTimes") or []:
        if str(item.get("type") or "").upper() in {"ESTIMATED_DELIVERY", "ESTIMATED_DELIVERY_DATE"}:
            value = item.get("dateTime") or ""
            return {"local_from_text": value, "local_through_text": "",
                    "from_utc": _utc_timestamp(value), "through_utc": "N/A"}
    return None


def parse_tracking_response(tracking, payload):
    output = (payload or {}).get("output") or payload or {}
    groups = output.get("completeTrackResults") or output.get("CompleteTrackResults") or []
    results = []
    for group in groups:
        results.extend(group.get("trackResults") or group.get("TrackResults") or [])
    match = next((row for row in results if str(
        (row.get("trackingNumberInfo") or {}).get("trackingNumber") or
        row.get("trackingNumber") or "") == str(tracking)), None)
    web = not match
    if web:
        packages = [p for p in output.get("packages") or [] if isinstance(p, dict)
                    and str(p.get("trackingNbr") or "") == str(tracking)]
        if len(packages) != 1:
            return None
        match = packages[0]
        if match.get("notFound") is True:
            return {"tracking": tracking, "ok": False, "not_found": True,
                    "error": "FedEx tracking number not found"}
        if match.get("invalid") or match.get("successful") is False:
            return None
        latest = {"code": match.get("keyStatusCD"), "description": match.get("keyStatus")}
    else:
        latest = match.get("latestStatusDetail") or {}
    description = latest.get("statusByLocale") or latest.get("description") or ""
    stage = classify_status(latest.get("code"), description)
    if web and description.strip().lower() in {"delivery exception", "shipment exception"}:
        stage = "异常"
    if not stage:
        return {"tracking": tracking, "ok": False, "error": "unknown FedEx status",
                "status_en": description}
    scans = match.get("scanEvents") or []
    events = ([_web_event(item) for item in match.get("scanEventList") or []] if web else
              [_event(item, latest.get("scanLocation")) for item in scans])
    latest_event = select_latest_event(events, {
        "source_time_text": "", "occurred_at_utc": "N/A",
        "location": _location(latest.get("scanLocation")),
        "status": description, "description": "", "code": latest.get("code") or "",
        "exception_code": ""})
    detail = " ".join(x for x in (
        latest_event.get("source_time_text"), latest_event.get("location"),
        latest_event.get("status") or description,
    ) if x).strip()
    return {"tracking": tracking, "ok": True, "stage": stage,
            "status_en": description, "detail": detail, "source": "fedex.com",
            "estimated_delivery": _estimated_delivery(match),
            "latest_event": latest_event, "progress_steps": [],
            "progress_steps_availability": "N/A", "events": events}


DOM_STAGES = (
    ("OUT FOR DELIVERY", "运输中"),
    ("ON THE WAY", "运输中"),
    ("IN TRANSIT", "运输中"),
    ("DELIVERED", "签收"),
    ("DELIVERY EXCEPTION", "异常"),
    ("SHIPMENT EXCEPTION", "异常"),
    ("CLEARANCE IN PROGRESS", "清关中"),
    ("AVAILABLE FOR CLEARANCE", "清关中"),
    ("CLEARANCE DELAY", "清关中"),
    ("LABEL CREATED", "已出国际单"),
    ("SHIPMENT INFORMATION SENT TO FEDEX", "已出国际单"),
    ("PICKED UP", "已出国际单"),
    ("RETURNED TO SHIPPER", "退回"),
    ("RETURNING TO SHIPPER", "退回"),
)


def dom_status_hint(body):
    """Match complete status lines, not FAQ text or negative delivery sentences."""
    if not body:
        return None
    stages = dict(DOM_STAGES)
    for line in str(body).splitlines():
        phrase = " ".join(line.upper().split())
        if phrase in {"SHIPMENT HISTORY", "TRAVEL HISTORY", "TRACKING HISTORY"}:
            return None
        if phrase in stages:
            return stages[phrase], phrase
    return None


def parse_dom_status(tracking, body):
    """Fall back to the rendered FedEx page when the API payload is blocked."""
    if not body or not str(body).strip():
        return None
    number = re.sub(r"[\s-]", "", str(tracking or ""))
    if not number or not re.search(
            r"(?<!\d)" + r"[\s-]*".join(map(re.escape, number)) + r"(?!\d)", str(body)):
        return None
    hint = dom_status_hint(body)
    if not hint:
        return None
    stage, phrase = hint
    lines = [line.strip() for line in str(body).splitlines() if line.strip()]
    detail = ""
    for index, line in enumerate(lines):
        if " ".join(line.upper().split()) == phrase:
            detail = " | ".join(lines[index + 1:index + 5])[:200]
            break
    return {"tracking": tracking, "ok": True, "stage": stage,
            "status_en": phrase, "detail": detail or phrase, "source": "dom"}


def page_failure(tracking, statuses, body):
    text = (body or "").lower().replace("’", "'")
    if "can't find that tracking number" in text or "tracking number cannot be found" in text:
        return {"tracking": tracking, "ok": False,
                "error": "FedEx tracking number not found", "not_found": True}
    dom = parse_dom_status(tracking, body)
    if dom:
        return dom
    if 403 in statuses:
        return {"tracking": tracking, "ok": False,
                "error": "FedEx official site access denied (HTTP 403)"}
    return {"tracking": tracking, "ok": False,
            "error": "no official FedEx tracking data"}


def _track_once(tracking, timeout_nav, wait_ms, proxy):
    from tracking_browser import browser_session, close_context, page_block
    with browser_session("FEDEX") as browser:
        options = {"locale": "en-US", "viewport": {"width": 1366, "height": 768}}
        if proxy:
            options["proxy"] = {"server": proxy}
        context = browser.new_context(**options)
        page = context.new_page()
        responses, statuses, raw_responses, parse_errors = [], [], [], []

        def receive(response):
            parsed_url = urlsplit(response.url)
            if parsed_url.netloc != "api.fedex.com" or parsed_url.path != "/track/v2/shipments":
                return
            statuses.append(response.status)
            raw_responses.append(response)

        page.on("response", receive)
        body, processed = "", 0

        def drain_responses():
            nonlocal processed
            while processed < len(raw_responses) and not responses:
                response = raw_responses[processed]
                processed += 1
                try:
                    parsed = parse_tracking_response(tracking, response.json())
                    if parsed:
                        responses.append(parsed)
                except Exception as error:
                    parse_errors.append(type(error).__name__)

        try:
            navigation = page.goto("https://www.fedex.com/wtrk/track/?trknbr=" + quote(str(tracking)),
                      timeout=timeout_nav, wait_until="domcontentloaded")
            deadline = time.time() + wait_ms / 1000
            while time.time() < deadline and not responses:
                drain_responses()
                if responses:
                    break
                page.wait_for_timeout(500)
            # Even a not-found page can precede a matching API response.
            drain_responses()
            if not responses:
                try:
                    body = page.locator("body").inner_text() or ""
                except Exception:
                    body = ""
                blocked = page_block(tracking, page, [navigation, *raw_responses])
                if blocked and (blocked.get("limited") or blocked.get("verification") or
                                not parse_dom_status(tracking, body)):
                    return blocked
                if urlsplit(getattr(page, "url", "")).path.rstrip("/").endswith("/system-error"):
                    return {"tracking": tracking, "ok": False, "error": "FedEx system error"}
        finally:
            close_context(context)
    if responses:
        return responses[0]
    fallback = page_failure(tracking, statuses, body)
    if fallback.get("ok") or fallback.get("not_found") or 403 in statuses:
        return fallback
    if parse_errors:
        return {"tracking": tracking, "ok": False,
                "error": "FedEx response parse failed: " + parse_errors[-1]}
    return fallback


def track_batch(numbers):
    """Submit due parcels through the official tracking form and match exact numbers."""
    from tracking_browser import browser_session, close_context, page_block
    numbers = list(dict.fromkeys(numbers))
    if not 1 <= len(numbers) <= 20 or not all(re.fullmatch(r"[0-9]{10,22}", n) for n in numbers):
        raise ValueError("Invalid FedEx batch")
    with browser_session("FEDEX") as browser:
        options = {"locale": "en-US"}
        if os.getenv("FEDEX_PROXY"):
            options["proxy"] = {"server": os.environ["FEDEX_PROXY"]}
        ctx = browser.new_context(**options)
        try:
            page = ctx.new_page()
            hits = []
            def receive(response):
                url = urlsplit(response.url)
                if url.netloc == "api.fedex.com" and url.path == "/track/v2/shipments":
                    hits.append(response)
            ctx.on("response", receive)
            nav = page.goto("https://www.fedex.com/en-us/tracking.html",
                            wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3500)
            blocked = page_block(numbers[0], page, [nav])
            if blocked:
                return {n: dict(blocked, tracking=n) for n in numbers}
            if page.locator("dialog.fxg-geo-locator[open], dialog[open] .fxg-geo-locator__country-list").count():
                page.keyboard.press("Escape")
            page.wait_for_timeout(1500)
            reject = page.get_by_role("button", name=re.compile("reject optional cookies|reject all", re.I))
            if reject.count():
                reject.first.click(timeout=5000)
            fields = page.locator("input[id^=tracking_number_]:visible")
            for i, number in enumerate(numbers):
                field = fields.nth(i)
                field.click(timeout=4500)
                field.press_sequentially(number, delay=20)
                if field.input_value().replace(" ", "") != number:
                    raise ValueError("FedEx form did not retain the tracking number")
            page.locator("button:visible").filter(has_text=re.compile(r"^\s*track\s*$", re.I)).first.click(timeout=10000)
            results = {}
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and len(results) < len(numbers):
                page.wait_for_timeout(500)
                while hits:
                    response = hits.pop(0)
                    if response.status in (403, 429):
                        blocked = page_block(numbers[0], ctx.pages[-1], [response])
                        return {n: dict(blocked, tracking=n) for n in numbers}
                    if response.status != 200:
                        continue
                    try:
                        data = response.json()
                    except ValueError:
                        continue
                    for n in numbers:
                        try:
                            result = parse_tracking_response(n, data)
                        except (AttributeError, TypeError, ValueError):
                            continue
                        if result:
                            results[n] = result
            if len(results) < len(numbers):
                blocked = page_block(numbers[0], ctx.pages[-1], [])
                if blocked:
                    for n in numbers:
                        results.setdefault(n, dict(blocked, tracking=n))
            return results
        finally:
            close_context(ctx)


def track_fedex(tracking, timeout_nav=60000, wait_ms=25000, proxy=None, attempts=2):
    proxy = proxy if proxy is not None else (os.environ.get("FEDEX_PROXY") or os.environ.get("UPS_PROXY") or None)
    errors = []
    for attempt in range(attempts):
        try:
            result = _track_once(tracking, timeout_nav, wait_ms, proxy)
            if (result.get("ok") or result.get("not_found") or result.get("verification") or
                    result.get("limited") or result.get("request_rejected")):
                return result
            errors.append(result.get("error") or "no official tracking data")
        except Exception as error:
            errors.append(type(error).__name__ + ": " + str(error)[:100])
        if attempt + 1 < attempts:
            time.sleep(attempt + 1)
    return {"tracking": tracking, "ok": False, "error": "; ".join(errors)[-300:]}


if __name__ == "__main__":
    print(json.dumps(track_fedex(sys.argv[1]), ensure_ascii=False))
