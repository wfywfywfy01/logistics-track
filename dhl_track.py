#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DHL 官网抓取通道 (patchright headed + utapi 拦截)。
与 UPS 同一技术栈: 有头 Chromium + --disable-http2(容器) + 海外代理。
用法: from dhl_track import track_dhl; track_dhl("9941305430")
"""
import json, os, sys, time
from datetime import datetime, timezone
from official_tracking import delivery_confirmed, latest_event as select_latest_event


def _location(value):
    address = (value or {}).get("address") or {}
    return " ".join(str(address.get(key) or "").strip() for key in
                    ("addressLocality", "countryCode") if address.get(key))


def _utc_timestamp(value):
    raw = str(value or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return "N/A"
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return "N/A"

def classify_status(code, description):
    code = (code or "").lower()
    low = (description or "").lower()
    if code == "delivered": return "签收"
    if any(k in low for k in ("returned", "return to", "returning")) or "return" in code: return "退回"
    if any(k in low for k in ("exception", "on hold", "held")) or "exception" in code: return "异常"
    if delivery_confirmed(low): return "签收"
    if "clearance" in low or "custom" in low: return "清关中"
    if "transit" in code or any(k in low for k in ("processed", "departed", "arrived")): return "运输中"
    if "picked" in code or "pickup" in low or "received" in low: return "已出国际单"
    return None


def _event(item):
    return {
        "source_time_text": item.get("timestamp") or "",
        "occurred_at_utc": _utc_timestamp(item.get("timestamp")),
        "location": _location(item.get("location")),
        "status": item.get("description") or "",
        "description": item.get("remark") or item.get("nextSteps") or "",
        "code": item.get("status") or item.get("statusCode") or "",
        "exception_code": "",
    }


def parse_tracking_response(tn, shipment):
    if not isinstance(shipment, dict):
        return None
    st = shipment.get("status") or {}
    code = (st.get("statusCode") or "").lower()
    desc = st.get("description") or ""
    stage = classify_status(code, desc)
    if not stage:
        return {"tracking": tn, "ok": False, "error": "unknown DHL status",
                "status_en": desc}
    events = [_event(item) for item in (shipment.get("events") or [])]
    current_event = _event(st)
    latest_event = select_latest_event([current_event] + events)
    frame = shipment.get("estimatedDeliveryTimeFrame") or {}
    eta = None
    if frame.get("estimatedFrom") or frame.get("estimatedThrough"):
        eta = {"local_from_text": frame.get("estimatedFrom") or "",
               "local_through_text": frame.get("estimatedThrough") or "",
               "from_utc": _utc_timestamp(frame.get("estimatedFrom")),
               "through_utc": _utc_timestamp(frame.get("estimatedThrough"))}
    elif shipment.get("estimatedTimeOfDelivery"):
        eta = {"local_from_text": shipment.get("estimatedTimeOfDelivery"),
               "local_through_text": "",
               "from_utc": _utc_timestamp(shipment.get("estimatedTimeOfDelivery")),
               "through_utc": "N/A"}
    detail = " ".join(x for x in (
        st.get("timestamp") or "", _location(st.get("location")), desc) if x).strip()
    return {"tracking": tn, "ok": True, "stage": stage, "status_en": desc,
            "detail": detail, "source": "dhl.com", "estimated_delivery": eta,
            "latest_event": latest_event, "progress_steps": [],
            "progress_steps_availability": "N/A", "events": events}

def track_dhl(tn, timeout_nav=60000, wait_ms=25000, proxy=None):
    if proxy is None:
        proxy = os.environ.get("UPS_PROXY") or None
    from tracking_browser import browser_session, close_context, page_block
    with browser_session("DHL") as b:
        kw = {"locale": "en-US", "viewport": {"width": 1366, "height": 768}}
        if proxy:
            kw["proxy"] = {"server": proxy}
        ctx = b.new_context(**kw)
        pg = ctx.new_page()
        got = {}
        responses, parse_errors = [], []

        def on_resp(r):
            if "utapi" in r.url and ("trackingNumber=" + tn) in r.url:
                responses.append(r)

        pg.on("response", on_resp)
        processed = 0

        def drain_responses():
            nonlocal processed
            while processed < len(responses) and "data" not in got:
                response = responses[processed]
                processed += 1
                try:
                    data = response.json()
                    for shipment in (data.get("shipments") or []):
                        if shipment.get("id") == tn:
                            got["data"] = shipment
                            break
                except Exception as error:
                    parse_errors.append(type(error).__name__)
        try:
            navigation = pg.goto("https://www.dhl.com/us-en/home/tracking.html",
                    timeout=timeout_nav, wait_until="domcontentloaded")
            pg.wait_for_timeout(3500)
            for sel in ["#onetrust-accept-btn-handler",
                        "button:has-text('Accept All')",
                        "button:has-text('Strictly Necessary Only')"]:
                el = pg.query_selector(sel)
                if el and el.is_visible():
                    try:
                        el.click()
                        pg.wait_for_timeout(1200)
                        break
                    except Exception:
                        pass
            el = pg.query_selector("input[name=tracking-id]")
            if el and el.is_visible():
                el.fill(tn)
                el.press("Enter")
            deadline = time.time() + wait_ms / 1000
            while time.time() < deadline and "data" not in got:
                drain_responses()
                pg.wait_for_timeout(1000)
            drain_responses()
            if "data" not in got:
                blocked = page_block(tn, pg, [navigation, *responses])
                if blocked:
                    return blocked
                # 重试一次: 重新填单号提交
                try:
                    el = pg.query_selector("input[name=tracking-id]")
                    if el and el.is_visible():
                        el.fill(tn)
                        el.press("Enter")
                    deadline = time.time() + wait_ms / 1000
                    while time.time() < deadline and "data" not in got:
                        drain_responses()
                        pg.wait_for_timeout(1000)
                    drain_responses()
                except Exception:
                    pass
                if "data" not in got:
                    blocked = page_block(tn, pg, responses)
                    if blocked:
                        return blocked
        finally:
            close_context(ctx)
    s = got.get("data")
    if not s:
        if parse_errors:
            return {"tracking": tn, "ok": False,
                    "error": "DHL response parse failed: " + parse_errors[-1]}
        return {"tracking": tn, "ok": False, "error": "no utapi data"}
    return parse_tracking_response(tn, s)


if __name__ == "__main__":
    print(json.dumps(track_dhl(sys.argv[1]), ensure_ascii=False))
