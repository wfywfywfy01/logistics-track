from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.error import HTTPError
from types import SimpleNamespace

import pytest

from storage import Storage, TaskConflict, utcnow
from tracking_jobs import claim, desk_action, finish, latest_results, monitor, plan
from tracking_worker import step
from tracking_browser import page_block
from test_admin_server import request, request_text, run_server
from office_tracking import exchange
from tools.office_worker import run

N = "1234567890"


def seed(store, num=N, carrier="DHL", status="运输中", version=2, order="ORDER"):
    store.upsert_shipment(order, {"orderNo": order, "status": status, "intl": num, "carrier": carrier,
        "packages": [{"tracking": num, "status": status, "binding_version": version, "carrier": carrier}]})


def success(num=N, stage="运输中"):
    return {"ok": True, "source": "dhl.com", "tracking": num, "stage": stage, "detail": "Arrived",
            "events": [{"description": "Arrived"}], "progress_steps": []}


@pytest.fixture
def store(tmp_path):
    db = Storage(tmp_path)
    seed(db)
    plan(db)
    return db


def test_atomic_roundtrip_and_terminal(tmp_path, store):
    first = claim(store, "A")
    assert finish(store, first, success())["ok"]
    assert store.get_shipment("ORDER")["packages"][0]["official_tracking"]["events"][0]["description"] == "Arrived"
    assert store.get_document("ups_results") is None
    assert latest_results(store)["ORDER"]["ok"]
    plan(store, full=True)
    assert claim(store, "B") is None
    future = utcnow() + timedelta(hours=9)
    next_job = claim(store, "B", now=future)
    assert finish(store, next_job, success(stage="签收"), now=future)["state"] == "closed"
    assert store.get_shipment("ORDER")["status"] == "签收"
    assert store.pending_task_count("notify_group") == 1
    with pytest.raises(TaskConflict):
        finish(store, next_job, success(stage="签收"), now=future)
    plan(store, full=True)
    assert claim(store, "B", now=future+timedelta(days=2)) is None


def test_mixed_order_skip_signed_inactive_and_keep_held(store):
    data = store.get_shipment("ORDER")
    data["status"] = "部分签收"
    data["packages"][0]["status"] = "签收"
    data["packages"] += [{"tracking": "1123456789", "active": False, "carrier": "DHL"},
                        {"tracking": "1234123412", "status": "海关扣关", "carrier": "DHL"}]
    store.upsert_shipment("ORDER", data)
    seed(store, "2333333333", status="海关扣关", order="OTHER")
    plan(store)
    rows, _ = monitor(store)
    assert {j["tracking"] for j in rows} == {"1234123412", "2333333333"}
    assert claim(store, "one")
    assert not claim(store, "two")


def test_pause_is_per_carrier_and_verification_is_manual_only(store):
    seed(store, "2234567890", order="TWO")
    seed(store, "111122223333", "FEDEX", order="THREE")
    plan(store)
    j = claim(store, "A")
    fail = finish(store, j, {"tracking": N, "ok": False, "error": "CAPTCHA"})
    assert fail["state"] == "office"
    assert exchange(store, {"action": "claim"})["job"] is None
    assert claim(store, "A")["carrier"] == "FEDEX"
    assert claim(store, "B") is None
    rows, stats = monitor(store)
    assert stats["DHL"]["challenges"] == 1
    params = {"generation": rows[0]["generation"]}
    assert desk_action(store, j["id"], "claim", "op", params)["state"] == "claimed"
    with pytest.raises(TaskConflict):
        desk_action(store, j["id"], "claim", "other", params)
    row = monitor(store)[0][0]
    params = dict(generation=row["generation"], tracking=N, reason="Hong Kong signed", stage="签收")
    with pytest.raises(TaskConflict):
        desk_action(store, j["id"], "confirm", "other", params)
    assert desk_action(store, j["id"], "confirm", "op", params)["state"] == "closed"
    assert store.get_shipment("ORDER")["status"] == "签收"
    assert store.list_audit("ORDER")[0]["operator"] == "op"


def test_lease_recovery_and_concurrent_claim(store):
    with ThreadPoolExecutor(2) as executor:
        jobs = list(executor.map(lambda x: claim(store, x), ["A", "B"]))
    assert sum(bool(r) for r in jobs) == 1
    job = next(r for r in jobs if r)
    later = utcnow() + timedelta(minutes=6)
    assert not claim(store, "replacement", now=later)
    with pytest.raises(TaskConflict):
        finish(store, job, success(), now=later)
    assert claim(store, "replacement", now=later+timedelta(minutes=6))["failures"] == 1


def test_change_binding_invalidates_inflight(store):
    job = claim(store, "original")
    seed(store, version=3)
    with pytest.raises(TaskConflict):
        finish(store, job, success())
    plan(store)
    assert claim(store, "replacement")["version"] == 3
    assert not store.get_shipment("ORDER")["packages"][0].get("official_tracking")


def test_fail_preserves_last_good_and_office_agent_returns_once(store):
    now = utcnow()
    finish(store, claim(store, "A"), success())
    now += timedelta(hours=9)
    for minutes in [5, 20, 60, 0]:
        j = claim(store, "A", now=now)
        outcome = finish(store, j, {"ok": False, "tracking": N, "error": "timeout"}, now=now)
        now += timedelta(minutes=minutes)
    assert outcome["state"] == "office"
    assert store.get_shipment("ORDER")["packages"][0]["official_tracking"]["events"]
    assert not latest_results(store)["ORDER"]["ok"]
    ticket = claim(store, "office-agent", automatic=True, now=now)
    assert ticket
    assert not claim(store, "office-agent", automatic=True, now=now)
    assert finish(store, ticket, success(), now=now)["ok"]
    with pytest.raises(TaskConflict):
        finish(store, ticket, success(), now=now)


def test_office_transport_limits_scope_and_version(store):
    with store.connect() as db:
        db.execute("UPDATE tracking_jobs SET state='office',error='timeout',failures=4")
    calls = []
    def send(data):
        calls.append(data)
        response = exchange(store, data)
        if response.get("job"):
            assert set(response["job"]) == {"id", "tracking", "generation", "carrier", "lease"}
        return response
    run(2, send=send, tracker=lambda n, c: success(n, "签收"))
    assert store.get_shipment("ORDER")["status"] == "签收"
    assert len(calls) == 3
    with pytest.raises(TaskConflict):
        exchange(store, calls[1])


def test_does_not_requeue_employee_failure_for_auto_agent(store):
    with store.connect() as db:
        db.execute("UPDATE tracking_jobs SET state='office',error='unavailable',failures=4")
    run(1, send=lambda data: exchange(store, data), tracker=lambda n, c: {"ok": False})
    assert not exchange(store, {"action": "claim"})["job"]
    assert monitor(store)[0][0]["error"] == "review"


def test_exception_and_http_limit(store):
    def timeout(*args):
        raise TimeoutError()
    assert step(store, "A", timeout)["error"] == "timeout"
    assert not claim(store, "A")
    assert page_block(N, None, [SimpleNamespace(status=429, headers={"retry-after": "7200"})])["retry_after"] == 7200


def test_operator_permissions_and_claim_ui(tmp_path):
    db, server, base = run_server(tmp_path)
    try:
        seed(db)
        plan(db)
        j = claim(db, "worker")
        finish(db, j, {"ok": False, "tracking": N, "verification": True})
        row = monitor(db)[0][0]
        db.put_admin_user("readonly", "reader-secret", "viewer", True)
        _, html = request_text(base + "/tracking", "secret-token")
        assert "待员工补查" in html and "领取补查" in html and "www.dhl.com" in html
        url = base + "/api/tracking/%s/claim" % j["id"]
        data = {"reason": "review", "generation": row["generation"]}
        with pytest.raises(HTTPError) as err:
            request(url, "reader-secret", "POST", data, server.csrf_token, "readonly")
        assert err.value.code == 403
        with pytest.raises(HTTPError) as err:
            request(url, "secret-token", "POST", data)
        assert err.value.code == 403
        assert request(url, "secret-token", "POST", data, server.csrf_token)[1]["state"] == "claimed"
        with pytest.raises(HTTPError) as err:
            request(base + "/api/office-tracking", method="POST", payload={"action": "claim"})
        assert err.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_bound_shipment_updates_during_office_lease_cannot_write_old_results(store):
    ticket = claim(store, "server")
    finish(store, ticket, {"tracking": N, "ok": False, "request_rejected": True})
    row = monitor(store)[0][0]
    claim(store, "staff", office_id=row["id"], generation=row["generation"])
    row = monitor(store)[0][0]
    seed(store, "100011112222", "FEDEX", version=3)
    with pytest.raises(TaskConflict):
        desk_action(store, row["id"], "confirm", "staff", {
            "stage": "签收", "tracking": N, "reason": "office HK", "generation": row["generation"]})
    assert store.get_shipment("ORDER")["status"] == "运输中"


def test_queue_mode_does_not_repeat_batch_after_ingest(tmp_path, monkeypatch):
    from test_reliability import load_auto_track
    auto = load_auto_track(monkeypatch, tmp_path)
    monkeypatch.setenv("TRACK_QUEUE_ENABLED", "1")
    calls = []
    monkeypatch.setattr(auto, "run", lambda args, _label: calls.append(args) or True)
    assert auto.execute(SimpleNamespace(queued_only=False, skip_track=False, mode="incremental",
                                        channel_id="channel", bot_app_id="bot")) == 0
    assert ["tracking_worker.py", "--plan", "--changes"] in calls
    assert not any(args[0] in ("wire_results.py", "track_all_ups.py") for args in calls)


def test_partial_failure_counts_without_aborting_other_tickets(store):
    seed(store, "112233445566", "FEDEX", order="OTHER")
    plan(store)
    for _ in range(2):
        step(store, "worker", lambda number, _: {"tracking": number, "ok": False, "error": "timeout"})
    counters = monitor(store)[1]
    assert sum(c["total"] for c in counters.values()) == 2
    assert sum(c["ok"] for c in counters.values()) == 0


def test_authorized_office_transport_no_full_order_access(tmp_path, monkeypatch):
    import json
    from urllib.request import Request, urlopen
    monkeypatch.setenv("TRACK_OFFICE_TOKEN", "A" * 40)
    db, server, base = run_server(tmp_path)
    try:
        seed(db)
        plan(db)
        with db.connect() as con:
            con.execute("UPDATE tracking_jobs SET state='office',error='timeout',failures=4")
        auth = {"Authorization": "Bearer " + "A" * 40, "Content-Type": "application/json"}
        def send(data):
            req = Request(base + "/api/office-tracking", data=json.dumps(data).encode(), headers=auth)
            with urlopen(req) as response:
                return json.loads(response.read())
        j = send({"action": "claim"})["job"]
        assert set(j) == {"tracking", "carrier", "id", "generation", "lease"}
        with pytest.raises(HTTPError) as err:
            urlopen(Request(base + "/api/shipments", headers=auth))
        assert err.value.code == 401
        with pytest.raises(HTTPError) as err:
            send({"action": "return", **j, "result": success("X")})
        assert err.value.code == 400
        assert send({"action": "return", **j, "result": success()})["ok"]
    finally:
        server.shutdown()
        server.server_close()


def test_malformed_carrier_response_preserves_old_state(store):
    job = claim(store, "A")
    row = success(stage="签收")
    row["events"] = [{"description": ["unexpected"]}]
    assert finish(store, job, row)["error"] == "format"
    assert store.get_shipment("ORDER")["status"] == "运输中"
    assert store.pending_task_count("notify_group") == 0


def test_429_blocks_same_carrier_until_requested_time(store):
    seed(store, "8888888888", order="SIBLING")
    plan(store)
    now = utcnow()
    j = claim(store, "worker", now=now)
    finish(store, j, {"tracking": N, "ok": False, "limited": True, "retry_after": 7200}, now=now)
    assert not claim(store, "worker", now=now+timedelta(minutes=90))
    assert claim(store, "worker", now=now+timedelta(minutes=121))


def test_commit_failure_rolls_back_shipment_and_notification(store, monkeypatch):
    import sqlite3
    j = claim(store, "worker")
    def fail(*args):
        raise sqlite3.OperationalError("no disk space")
    monkeypatch.setattr(store, "_insert_task", fail)
    with pytest.raises(sqlite3.OperationalError):
        finish(store, j, success(stage="签收"))
    assert store.get_shipment("ORDER")["status"] == "运输中"
    assert monitor(store)[0][0]["state"] == "running"
    assert store.pending_task_count("notify_group") == 0


def test_old_ups_office_tool_success_reconciles_even_after_challenge(tmp_path):
    db = Storage(tmp_path)
    tracking = "1Z1234567890123456"
    seed(db, tracking, "UPS")
    plan(db)
    j = claim(db, "server")
    finish(db, j, {"tracking": tracking, "ok": False, "verification": True})
    shipment = db.get_shipment("ORDER")
    shipment["packages"][0]["official_tracking"] = {"observed_at": utcnow().isoformat()}
    db.upsert_shipment("ORDER", shipment)
    plan(db)
    row = monitor(db)[0][0]
    assert row["state"] == "waiting" and row["succeeded"] and not row["error"]


def test_employee_browser_can_confirm_and_see_refresh(tmp_path):
    import os
    if os.environ.get("LOGISTICS_BROWSER_TESTS") != "1":
        pytest.skip("set LOGISTICS_BROWSER_TESTS=1 for office UI checks")
    playwright = pytest.importorskip("playwright.sync_api")
    db, server, base = run_server(tmp_path)
    try:
        seed(db)
        plan(db)
        finish(db, claim(db, "server"), {"tracking": N, "ok": False, "verification": True})
        with playwright.sync_playwright() as driver:
            browser = driver.chromium.launch(headless=True)
            page = browser.new_page(http_credentials={"username": "admin", "password": "secret-token"})
            page.set_default_timeout(5000)
            page.on("dialog", lambda d: d.accept())
            page.goto(base + "/login")
            page.locator("[name=username]").fill("admin")
            page.locator("[name=password]").fill("secret-token")
            page.locator("form button").click()
            page.get_by_role("link", name="查件监控").click()
            page.get_by_role("button", name="领取补查").click()
            page.get_by_text("回填官网核对结果", exact=True).click()
            page.locator("[name=stage]").select_option(label="签收")
            page.locator("form[action$='/confirm'] [name=reason]").fill("Signed in Hong Kong")
            page.get_by_role("button", name="确认回填").click()
            page.get_by_text("没有匹配的待查包裹", exact=True).wait_for()
            assert db.get_shipment("ORDER")["status"] == "签收"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()


def test_fedex_batch_isolated_results(tmp_path, monkeypatch):
    import fedex_track
    db = Storage(tmp_path)
    a, b = "123456789012", "123456789013"
    for num in (a, b):
        seed(db, num, "FEDEX", order=num)
    plan(db)
    def batch(numbers):
        assert set(numbers) == {a, b}
        assert not claim(db, "other")
        return {a: dict(success(a, "签收"), source="fedex.com")}
    monkeypatch.setattr(fedex_track, "track_batch", batch)
    step(db, "worker")
    assert db.get_shipment(a)["status"] == "签收"
    assert db.get_shipment(b)["status"] == "运输中"
    with db.connect() as con:
        assert con.execute("select error from tracking_jobs where tracking=?", (b,)).fetchone()[0] == "unavailable"
