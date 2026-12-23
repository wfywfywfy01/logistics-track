from collections import Counter
from email import message_from_string

import pytest

import node_notifications as nodes
import sendmail
from storage import TaskConflict
from test_reliability import load_pipeline

ORDER = "XSD-TH123-1"
A, B = "123456789012", "123456789013"


def scan(hour, location="Hub", action="Arrived"):
    return {"occurred_at_utc": f"2026-12-15T{hour:02d}:00:00Z", "location": location, "status": action}


@pytest.fixture
def app(monkeypatch, tmp_path):
    p = load_pipeline(monkeypatch, tmp_path)
    monkeypatch.setenv("CHANNEL_ID", "verified")
    p.STORE.upsert_shipment(ORDER, {"orderNo": ORDER, "intl": A, "status": "运输中",
        "salesperson": "Other", "sales_recipient_ids": [444], "history": [],
        "packages": [{"tracking": number, "status": "运输中", "carrier": "FEDEX", "binding_version": 1,
                      "official_tracking": {"events": [scan(1)]}} for number in (A, B)]})
    p.calls, p.lookups, p.mails = [], [], []
    p.group_name = nodes.GROUP_NAME
    p.sales = [{"订单号": "XSD-TH123", "销售user_id": "11、22、11"}]
    p.directory = [{"tenant_id": nodes.TENANT, "user_id": i, "is_active": True,
                    "is_external": False, "primary_email": f"test{i}@vertu.cn"} for i in (11, 22)]

    def read(args):
        p.lookups.append(args)
        if args[1] == "+bot-channels":
            return {"ok": True, "channels": [{"channel_id": "verified", "channel_name": p.group_name,
                    "app_id": "bot", "bot_active": True, "bot_name": "物流小助手"}]}
        if args[1] == "+orders":
            return {"rows": p.sales}
        if args[1] == "+users":
            return {"ok": True, "users": p.directory}
        pytest.fail("unexpected query")

    def smtp(to, subject, body, *, before_send, message_id):
        before_send()
        p.mails.append((to, subject, body, message_id))

    monkeypatch.setattr(p, "cli_json", read)
    monkeypatch.setattr(p, "cli", lambda args: p.calls.append(args) or '{"ok":true}')
    monkeypatch.setattr(sendmail, "deliver", smtp)
    return p


def apply(p, events, tracking=A, stage="运输中", tick=1, **extra):
    snapshot = dict(source="fedex.com", events=events, **extra)
    return p.package_update(ORDER, tracking, stage, observed_at=f"2026-12-16T{tick:02d}:00:00Z",
                            binding_version=1, official_tracking=snapshot)


def drain(p):
    return p.notify("wrong", "bot")


def retry(p, kind):
    with p.STORE.connect() as db:
        db.execute("UPDATE tasks SET next_attempt_at='2000' WHERE kind=? AND status='retry'", (kind,))


def test_each_parcel_each_scan_exactly_once_even_after_restart(app, monkeypatch, tmp_path):
    p = app
    two, three = scan(2, "Paris"), scan(3, "Berlin")
    assert apply(p, [three, two, scan(1), two], latest_event=three)["new_nodes"] == 2
    assert apply(p, [two, scan(1)], B)["new_nodes"] == 1
    assert drain(p)["notified"] == 15
    groups = [args for args in p.calls if args[1] == "+agent-notify"]
    assert len(groups) == 3
    assert all(args[args.index("--channel-id")+1] == "verified" for args in groups)
    assert len({args[args.index("--event-id")+1] for args in groups}) == 3
    bodies = [args[args.index("--body")+1] for args in groups]
    assert "Paris" in bodies[0] and "Berlin" in bodies[1] and B in bodies[2] and A not in bodies[2]
    assert Counter(args[args.index("--user-id")+1] for args in p.calls if args[1] == "+bot-send-user") == {"11": 3, "22": 3}
    assert Counter(item[0] for item in p.mails) == {"test11@vertu.cn": 3, "test22@vertu.cn": 3}
    assert len({item[3] for item in p.mails}) == 6
    assert [a[3] for a in p.lookups if a[1] == "+orders"] == [ORDER, "XSD-TH123"]
    assert len([a for a in p.lookups if a[1] == "+users"]) == 1
    assert drain(p)["notified"] == 0
    restarted = load_pipeline(monkeypatch, tmp_path)
    assert apply(restarted, [three], tick=2)["new_nodes"] == 0
    same = dict(two, location="  PARIS ", occurred_at_utc="2026-12-15T03:00:00+01:00")
    assert apply(restarted, [same, three], tick=3, estimated_delivery={"from_utc": "changed"})["new_nodes"] == 0
    assert restarted.STORE.pending_task_count() == 0


def test_rollup_does_not_duplicate_and_later_parcel_still_notifies(app):
    app.sales.append({"订单号": ORDER, "销售user_id": 22})
    for i, tn in enumerate((A, B)):
        assert apply(app, [scan(3, action="Delivered")], tn, "签收")["new_nodes"] == 1
        assert drain(app)["notified"] == 3
        assert app.STORE.get_shipment(ORDER)["needs_notify"] is False
    assert app.STORE.get_shipment(ORDER)["status"] == "签收"
    assert all(mail[0] == "test22@vertu.cn" for mail in app.mails)
    assert len(app.calls) == 4 and len(app.mails) == 2


def test_bad_group_or_missing_sales_cannot_guess(app):
    app.group_name = "另一个群"
    app.sales += [{"订单号": ORDER, "销售user_id": n} for n in (11, 22)]
    apply(app, [scan(2)])
    assert drain(app)["failed"] == 2
    assert not app.calls and not app.mails
    app.group_name = nodes.GROUP_NAME
    retry(app, "notify_group")
    assert drain(app)["notified"] == 1
    app.sales = [{"订单号": ORDER, "销售user_id": "11"}]
    retry(app, "notify_sales")
    assert drain(app)["notified"] == 2
    assert [x[1] for x in app.calls] == ["+agent-notify", "+bot-send-user"]


def test_mail_retry_does_not_resend_dm_or_group(app):
    app.directory[0]["primary_email"] = "wrong@example.net"
    apply(app, [scan(2)])
    result = drain(app)
    assert result["notified"] == 4 and result["failed"] == 1
    app.directory[0]["enterprise_email"] = "verified@vertu.cn"
    retry(app, "notify_email")
    assert drain(app)["notified"] == 1
    assert len(app.calls) == 3 and app.mails[-1][0] == "verified@vertu.cn"


def test_unknown_receipt_held_and_inactive_sales_skipped(app, monkeypatch):
    app.directory[0]["is_active"] = False
    def uncertain(*args, **kwargs):
        kwargs["before_send"]()
        raise TimeoutError()
    monkeypatch.setattr(sendmail, "deliver", uncertain)
    apply(app, [scan(2)])
    assert drain(app)["failed"] == 3
    assert len(app.calls) == 2
    task, = app.STORE.list_tasks(("unknown",), kinds=("notify_email",))
    with pytest.raises(TaskConflict):
        app.STORE.act_on_task(task["id"], "retry", "ops", "retry")
    assert drain(app)["notified"] == 0


def test_bootstrap_legacy_and_new_package():
    old = {"status": "运输中"}
    data = {"events": [scan(4), scan(3), scan(1)]}
    assert not nodes.update_nodes(old, data, False, "运输中", "", "time")
    assert not nodes.update_nodes(old, {"events": [scan(2)]}, False, "运输中", "", "time")
    new = {"status": "已出国际单", "bound_at": "2026-12-15T02:00:00Z"}
    assert len(nodes.update_nodes(new, data, True, "运输中", "", "time")) == 2


def test_manual_verified_transition_only_once(app):
    for i in [1, 2]:
        app.package_update(ORDER, B, "异常", "员工核验", f"2026-12-16T0{i}:00:00Z", 1)
    assert drain(app)["notified"] == 5
    assert "员工核验" in app.mails[0][2] and B in app.mails[0][2]


def test_sales_fanout_is_atomic(app):
    apply(app, [scan(2)])
    with app.STORE.connect() as db:
        db.execute("""CREATE TRIGGER fail BEFORE INSERT ON tasks WHEN NEW.kind='notify_email'
                      BEGIN SELECT RAISE(ABORT,'full'); END""")
    assert drain(app)["failed"] == 1
    assert not app.STORE.list_tasks(kinds=("notify_dm", "notify_email"))
    with app.STORE.connect() as db:
        db.execute("DROP TRIGGER fail")
    retry(app, "notify_sales")
    assert drain(app)["notified"] == 4


def test_smtp_configuration_and_receipt_boundary(monkeypatch):
    monkeypatch.delenv("SMTP_PASS", raising=False)
    with pytest.raises(ValueError):
        sendmail.deliver("test@vertu.cn", "主题", "正文")
    monkeypatch.setenv("SMTP_USER", "sender@vertu.cn")
    monkeypatch.setenv("SMTP_PASS", "dummy")
    calls = []
    class SMTP:
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def login(self, *args): calls.append("login")
        def sendmail(self, user, recipients, raw):
            calls.append("sent")
            assert recipients == ["test@vertu.cn"]
            assert message_from_string(raw)["Message-ID"] == "<scan@vertu.cn>"
            return {}
    monkeypatch.setattr(sendmail.smtplib, "SMTP_SSL", lambda *args, **kwargs: SMTP())
    sendmail.deliver("test@vertu.cn", "主题", "正文", before_send=lambda: calls.append("mark"), message_id="scan")
    assert calls == ["login", "mark", "sent"]


def test_preview_without_lookups_or_delivery(app):
    apply(app, [scan(2)])
    preview = app.notify("verified", "bot", dry=True)
    assert {row["kind"] for row in preview["items"]} == {"notify_group", "notify_sales"}
    assert not app.lookups and not app.calls and not app.mails
    assert drain(app)["notified"] == 5
    assert not app.notify("verified", "bot", dry=True)["items"]


def test_ups_distinct_activities_same_milestone():
    base = dict(scan(4), status="On the Way")
    arrived = dict(base, description="Arrived at facility")
    departed = dict(base, description="Departed from facility")
    rows = nodes.scans({"source": "ups.com", "latest_event": departed,
                        "events": [departed, arrived, arrived]})
    assert len(rows) == 2


def test_new_label_once_then_silent_repeated_binding(app, monkeypatch):
    monkeypatch.setattr(app, "match_sales", lambda *args, **kwargs: {})
    app.STORE.upsert_shipment(ORDER, {"status": "已预报", "history": [], "orderNo": ORDER})
    for _ in range(2):
        app.ingest_pair(ORDER, A)
    assert drain(app)["notified"] == 5
    assert drain(app)["notified"] == 0
    assert not app.STORE.get_shipment(ORDER)["needs_notify"]
def test_recovery_skips_historical_scans_only():
    parcel = {"notify_from": "2026-12-15T06:00:00Z"}
    def apply(*hours):
        return nodes.update_nodes(parcel, {"events": [scan(h) for h in hours]}, True, "运输中", "", "now")
    assert apply(2, 1) == []
    assert len(apply(7, 3, 2)) == 1


def test_add_package_silent_recovery(app):
    assert app.add_package(ORDER, "123456789014", silent=True)["added"]
    assert app.STORE.get_shipment(ORDER)["packages"][-1]["notify_from"]
    assert not app.STORE.list_tasks(("pending",), kinds=nodes.KINDS)
