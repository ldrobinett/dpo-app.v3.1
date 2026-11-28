from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import html
import re
import sqlite3

import pytest
from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from extensions import db
from models import ManagedStore, User, Role, Capability, RepairOrder
from blueprints.routesheet import routesheet_bp
from blueprints.management_intelligence import management_intelligence_bp
from services.throughput_daily import compare_daily, daily_records, record_snapshot, latest_comparable
from mi_v5.vertical_slice.engine import evaluate_case
from test_vertical_slice import build_evidence


def financial(day, **changes):
    row = dict(store_id=1, business_date=f"2026-11-{day:02}", as_of=f"2026-11-{day:02}T18:00:00-08:00",
               scope_key="Service all pay types", posted_basis="daily", open_gross_basis="estimated_margin",
               posted_gross="18000.00", posted_ros="60", open_ros="120", open_gross="150000.00",
               posted_source=f"SOR-{day}", wip_source=f"Full WIP-{day}", valuation_reference="Pay-type margins")
    row.update(changes)
    return row


def test_daily_and_wip_changes_keep_distinct_populations_and_negative_gross():
    result = compare_daily(financial(26), financial(27, posted_gross="20000", posted_ros="70", open_ros="130", open_gross="160000"), 1)
    assert [row["change"] for row in result["metrics"]] == [Decimal(2000), Decimal(10), Decimal(10), Decimal(10000)]
    assert result["estimated"] is True
    result = compare_daily(financial(26, posted_gross="0"), financial(27, posted_gross="-100"), 1)
    assert result["metrics"][0]["percent"] is None
    assert result["metrics"][0]["change"] == -100


@pytest.mark.parametrize("change", [
    dict(store_id=2), dict(posted_basis="mtd"), dict(scope_key="CP only"),
    dict(open_gross_basis="actual_cost"), dict(posted_ros="1.5"), dict(open_ros="-1"),
    dict(posted_gross=None), dict(open_gross="NaN"), dict(posted_source=""),
    dict(as_of="2026-11-27T18:00:00"), dict(business_date="2026-11-28"),
])
def test_mismatched_or_missing_evidence_does_not_become_a_valid_comparison(change):
    with pytest.raises(ValueError): compare_daily(financial(26), financial(27, **change), 1)


def test_mtd_is_labeled_and_cannot_cross_month_end():
    result = compare_daily(financial(26, posted_basis="mtd"), financial(27, posted_basis="mtd", posted_gross="22000"), 1)
    assert result["posted_basis"] == "mtd"
    with pytest.raises(ValueError, match="month boundary"):
        compare_daily(financial(30, posted_basis="mtd"), financial(27, business_date="2026-12-01", as_of="2026-12-01T18:00:00-08:00", posted_basis="mtd"), 1)


def test_local_snapshot_revisions_are_retained_idempotent_and_store_scoped(tmp_path):
    with daily_records(tmp_path / "pilot.sqlite") as c:
        first = record_snapshot(c, financial(26), 1, "manager")
        assert record_snapshot(c, financial(26), 1, "manager") == first
        record_snapshot(c, financial(27), 1, "manager")
        record_snapshot(c, financial(27, posted_gross="21000"), 1, "manager")
        before, after = latest_comparable(c, 1)
        assert after["posted_gross"] == "21000"
        assert before["business_date"] == "2026-11-26"
        assert c.execute("SELECT COUNT(*) FROM daily_review_snapshots").fetchone()[0] == 3
        assert latest_comparable(c, 2) == (None, None)


def token(response, name):
    tags = re.findall(r"<input\b[^>]*>", response.get_data(as_text=True))
    tag = next(t for t in tags if f'name="{name}"' in t)
    return html.unescape(re.search(r'value="([^"]*)"', tag)[1])


def test_manager_daily_review_decision_result_and_stale_evidence(tmp_path):
    database = tmp_path / "app.sqlite"
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI=f"sqlite:///{database.as_posix()}")
    app.jinja_loader = ChoiceLoader([DictLoader({"base.html": "{% block content %}{% endblock %}"}), app.jinja_loader])
    db.init_app(app); login = LoginManager(app)
    @login.user_loader
    def load(uid): return db.session.get(User, int(uid))
    @app.before_request
    def fresh_user(): g.pop("_login_user", None)
    app.register_blueprint(routesheet_bp); app.register_blueprint(management_intelligence_bp)
    case = build_evidence(production_dates=(date(2026, 4, 1),))
    with app.app_context(), patch("blueprints.management_intelligence.evaluate_pilot", return_value=(case, evaluate_case(case).to_dict())):
        db.create_all()
        store = ManagedStore(name="Local", url="test", admin_username="test"); db.session.add(store); db.session.flush()
        caps = [Capability(key=k) for k in ["routesheet.view", "manage.view"]]
        role = Role(name="Manager", store_id=store.id, capabilities=caps)
        user = User(username="manager", password="unused", store_id=store.id, roles=[role])
        db.session.add_all([user, RepairOrder(store_id=store.id, ro_number="123", customer_name="Hidden", status="HOLD")]); db.session.commit()
        app.config["MI_LOCAL_PILOT"] = dict(store_id=store.id, store_name="Local", dataset_id="test", period_start=date(2026, 4, 1), period_end=date(2026, 4, 5))
        client = app.test_client()
        with client.session_transaction() as s: s["_user_id"] = str(user.id); s["_fresh"] = True
        entry = client.get("/throughput")
        source_data = {"daily-"+key: value for key, value in financial(23, posted_gross="0", posted_ros="0", open_ros="0", open_gross="0").items()
                       if key != "store_id"}
        source_data["daily-as_of"] = "2026-11-23T18:00"
        source_data.update(operation="daily", **{"daily-csrf_token": token(entry, "daily-csrf_token")})
        assert client.post("/throughput", data=source_data).status_code == 302
        with daily_records(database) as c:
            _, zero = latest_comparable(c, 1)
            assert zero["posted_gross"] == "0" and zero["open_ros"] == "0"
        with daily_records(database) as c:
            record_snapshot(c, financial(24), 1, "manager"); record_snapshot(c, financial(25, posted_gross="20000"), 1, "manager")
        page = client.get("/throughput")
        assert page.status_code == 200 and b"$20,000.00" in page.data
        assert client.post("/throughput", data={"operation": "daily_follow"}).status_code == 400
        csrf = token(page, "csrf_token")
        fingerprint = token(page, "fingerprint")
        draft = client.post("/throughput", data=dict(operation="daily_follow", csrf_token=csrf, fingerprint=fingerprint))
        assert draft.status_code == 302
        decision = client.get(draft.location)
        assert decision.status_code == 200 and b"Daily throughput" in decision.data
        saved = client.post(draft.location, data=dict(csrf_token=token(decision,"csrf_token"), snapshot=token(decision,"snapshot"), disposition="accept", rationale="Review the reported gross and backlog", owner="Service Manager", due_date="2026-11-30", action="Confirm the next closure handoff", expected_result="Verify closure and compare the next daily figures"))
        assert saved.status_code == 302
        follow = client.get(saved.location)
        updated = client.post(saved.location, data=dict(csrf_token=token(follow,"csrf_token"), completed="done", outcome="partial", observed="One hold resolved; remaining work confirmed", evidence_reference="RO 123 and daily source", observed_on="2026-11-26"))
        assert updated.status_code == 302
        recap = client.get("/management-intelligence/recap")
        assert b"One hold resolved" in recap.data and b"Verify closure" in recap.data
        with daily_records(database) as c: record_snapshot(c, financial(25, posted_gross="21000"), 1, "manager")
        assert client.get(draft.location).status_code == 409
