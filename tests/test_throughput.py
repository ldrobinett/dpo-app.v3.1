from copy import deepcopy
from datetime import datetime
from pathlib import Path
import pytest
from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from extensions import db
from models import ManagedStore, User, Role, Capability, RepairOrder
from blueprints.routesheet import routesheet_bp
from services.throughput import compare_snapshots, queue_review, stage_for_status


def snapshot(day, rows, **kwargs):
    return dict(store_id=1, population="full_wip", complete=True, scope_key="all-pay-types",
                as_of=f"2026-11-{day:02}T16:00:00-08:00", source_reference=f"export-{day}",
                rows=[dict(ro=ro, status=status) for ro, status in rows], **kwargs)


def test_bridge_separates_disappearance_reopening_and_explicit_closure():
    before = snapshot(26, [("A", "WORKING"), ("B", "HOLD"), ("C", "READY TO POST"), ("D", "CLOSED")])
    after = snapshot(27, [("A", "READY TO POST"), ("C", "CLOSED"), ("D", "WORKING"), ("E", "OPENED")])
    result = compare_snapshots(before, after, 1)
    assert result["beginning_open"] == result["ending_open"] == 3
    assert result["missing"] == ["B"]
    assert result["explicit_closures"] == ["C"]
    assert result["newly_observed"] == ["E"]
    assert result["reopened"] == ["D"]
    assert result["carryover"] == ["A"]


@pytest.mark.parametrize("change", [
    {"store_id": 2}, {"population": "completed_only"}, {"complete": False},
    {"scope_key": "cp-only"}, {"source_reference": ""},
    {"as_of": "2026-11-27T16:00:00"}, {"as_of": "2026-11-26T16:00:00-08:00"},
    {"rows": [dict(ro="A", status="WORKING"), dict(ro="A", status="HOLD")]},
])
def test_comparison_rejects_unmatched_or_ambiguous_sources(change):
    before = snapshot(26, [("A", "WORKING")]); after = snapshot(27, [("A", "HOLD")])
    after.update(change)
    with pytest.raises(ValueError):
        compare_snapshots(before, after, 1)


def test_empty_complete_snapshot_is_not_a_closure_event():
    result = compare_snapshots(snapshot(26, [("A", "WORKING")]), snapshot(27, []), 1)
    assert result["ending_open"] == 0
    assert result["explicit_closures"] == []
    assert result["missing"] == ["A"]


def test_queue_preserves_unknowns_and_does_not_use_app_creation_as_ro_age():
    rows = [dict(id=i, ro=str(i), status=status, promise=None, tech_id=None, asm_id=None)
            for i, status in enumerate(["WORKING", "READY TO POST", "PRE-INVOICED", "CLOSED", "MYSTERY"], 1)]
    result = queue_review(rows, datetime(2026, 11, 28, 10))
    assert result["counts"]["closure"] == 2
    assert result["counts"]["closed"] == 1
    assert result["counts"]["unknown"] == 1
    assert result["open_count"] == result["missing_promises"] == 4
    changed = deepcopy(rows); changed[0]["status"] = "HOLD"
    assert queue_review(changed, datetime(2026, 11, 28, 10))["fingerprint"] != result["fingerprint"]
    assert stage_for_status("AUTH. HOLD") == "waiting"


def test_authenticated_throughput_is_store_scoped_and_reports_missing_history():
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://", WTF_CSRF_ENABLED=False)
    app.jinja_loader = ChoiceLoader([DictLoader({"base.html": "{% block content %}{% endblock %}"}), app.jinja_loader])
    db.init_app(app); login = LoginManager(app)
    @login.user_loader
    def load(uid): return db.session.get(User, int(uid))
    @app.before_request
    def fresh_user(): g.pop("_login_user", None)
    app.register_blueprint(routesheet_bp)
    with app.app_context():
        db.create_all()
        local = ManagedStore(name="Local", url="test", admin_username="test")
        other = ManagedStore(name="Other", url="test", admin_username="test")
        db.session.add_all([local, other]); db.session.flush()
        cap = Capability(key="routesheet.view")
        role = Role(name="Advisor", store_id=local.id, capabilities=[cap])
        user = User(username="test", password="unused", store_id=local.id, roles=[role])
        db.session.add_all([user, RepairOrder(store_id=local.id, ro_number="LOCAL", customer_name="Hidden", status="READY TO POST"),
                            RepairOrder(store_id=other.id, ro_number="FOREIGN", customer_name="Hidden", status="HOLD")])
        db.session.commit()
        client = app.test_client()
        assert client.get("/throughput").status_code == 401
        with client.session_transaction() as session: session["_user_id"] = str(user.id); session["_fresh"] = True
        response = client.get("/throughput")
        assert response.status_code == 200
        assert b"LOCAL" in response.data and b"FOREIGN" not in response.data and b"Hidden" not in response.data
        assert b"Movement unavailable" in response.data
        assert b"Draft follow-up" not in response.data
        assert client.post("/throughput", data={"ro_id": 1}).status_code in (403, 404)
        user.roles = []; db.session.commit()
        assert client.get("/throughput").status_code == 403
