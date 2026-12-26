"""Real guided setup routes on disposable SQLite; never use a pilot database."""
import io
import json
import re
from datetime import date, datetime, time, timedelta

import pytest

from app import create_app
from extensions import db
from models import (ASM, Capability, DailyMetrics, FinancialInputs, ManagedStore,
                    Role, ScheduleEntry, Team, TeamMember, User, WorkLog, RepairOrder)
from mi_v5.models import TechnicianDPORecord
from services.store_setup import operating_today, setup_steps

CAPS = ("onboarding.manage", "manage.view", "teams.manage", "users.manage",
        "schedule.manage", "schedule.view", "finance.view", "routesheet.view",
        "routesheet.edit", "worklog.manage", "worklog.view")
DPO = "tech_number,proposed_dpo,reason\n001,9.5,Manager reviewed evidence\n"
SCHEDULE = "tech_number,date,start_time,end_time,lunch_start,lunch_end\n"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.sqlite'}")
    app = create_app()
    app.instance_path = str(tmp_path)
    app.config.update(TESTING=True, SECRET_KEY="isolated-only", WTF_CSRF_ENABLED=False)
    with app.app_context():
        db.create_all()
        db.session.add_all([ManagedStore(id=i, name=f"Store {i}", url="test", admin_username="test")
                            for i in (1, 2)])
        db.session.add_all([Team(id=i, name=f"Team {i}", store_id=i) for i in (1, 2)])
        db.session.add_all([TeamMember(id=1, team_id=1, name="One", tech_number="001", daily_production_objective=8),
                            TeamMember(id=2, team_id=2, name="Foreign", tech_number="002"),
                            TeamMember(id=3, team_id=1, name="Retired", tech_number="003", retired_at=datetime(2020, 1, 1))])
        caps = [Capability(key=k) for k in CAPS]
        db.session.add_all([
            User(id=1, username="manager", password="unused", store_id=1,
                 roles=[Role(name="Admin", store_id=1, capabilities=caps)]),
            User(id=2, username="other", password="unused", store_id=2,
                 roles=[Role(name="Manager", store_id=2, capabilities=caps)]),
            User(id=3, username="reader", password="unused", store_id=1),
            ASM(store_id=1, team_id=1, name="Advisor", asm_number="A1"),
            FinancialInputs(user_id=1, bays_with_lifts=5, bays_without_lifts=1)
        ])
        db.session.commit()
    yield app


def signed_in(app, uid=1):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = f"u:{uid}"
        session["_fresh"] = True
    return client


def future_day():
    # Avoid holiday-dependent outcome and cross-month boundary.
    from blueprints.schedule import get_holiday_dates
    day = operating_today()
    while day in get_holiday_dates(day.year, day.month, day.month):
        day += timedelta(days=1)
    return day


def month(day=None):
    return (day or operating_today()).strftime("%Y-%m")


def upload(client, kind, text, day=None, **extra):
    day = day or future_day()
    return client.post(f"/manage/store-setup/{kind}?month={month(day)}",
                       data=dict(csv_file=(io.BytesIO(text.encode()), "input.csv"),
                                 action="preview", **extra))


def preview_id(response):
    return re.search(r'name="preview_id" value="([a-f0-9]+)"', response.get_data(as_text=True))[1]


def apply(client, kind, response, day=None, **changes):
    data = dict(action="apply", preview_id=preview_id(response), confirm="yes")
    data.update(changes)
    return client.post(f"/manage/store-setup/{kind}?month={month(day or future_day())}", data=data)


def test_real_checklist_and_navigation(app):
    c = signed_in(app)
    page = c.get("/manage/store-setup")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "2 of 9 steps complete" in text
    names = ("Store Information", "Team Setup", "Daily Production Objectives", "Technician Schedules",
             "Monthly Forecast", "Route Sheet", "Technician Hours", "MTD Metrics", "Setup Review")
    checklist = text[text.index('class="card setup-checklist"'):]
    assert [checklist.index(name) for name in names] == sorted(checklist.index(name) for name in names)
    for path in ("/manage/initial_setup", "/onboarding/team_upload", "/team_members", "/teams", "/asms",
                 "/manage/store-setup/dpo", "/manage/store-setup/schedule", "/generate_schedule",
                 "/dashboard", "/monthly_forecast", "/cdk_audit_upload", "/manage/reconcile", "/input-metrics"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert b"Back to Store Setup" in r.data, path
    assert c.get("/manage/store-setup?month=invalid").status_code == 400
    assert signed_in(app, 3).get("/manage/store-setup").status_code == 403
    assert signed_in(app, 3).get("/manage/store-setup/schedule").status_code == 403


def test_dpo_csv_proposal_without_authorizing_or_mutating(app):
    c = signed_in(app)
    day = future_day()
    template = c.get(f"/manage/store-setup/dpo?month={month(day)}&download=template")
    assert b"001,8" in template.data
    assert b"002" not in template.data and b"003" not in template.data
    review = upload(c, "dpo", DPO, day, effective_from=day.isoformat())
    assert review.status_code == 200 and b"9.5" in review.data
    assert apply(c, "dpo", review, day, confirm="").status_code == 400
    draft = apply(c, "dpo", review, day)
    assert draft.status_code == 200
    assert json.loads(draft.data)["status"] == "reviewed_proposal_not_authorized"
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 8
        assert TechnicianDPORecord.query.count() == 0
    assert apply(c, "dpo", review, day).status_code == 409


@pytest.mark.parametrize("text", [DPO.replace("001", "002"), DPO.replace("9.5", "NaN"),
                                  DPO + DPO.splitlines()[1], DPO.replace("001", "003")])
def test_bad_dpo_csv_cannot_be_reviewed(app, text):
    day = future_day()
    page = upload(signed_in(app), "dpo", text, day, effective_from=day.isoformat())
    assert b'name="preview_id"' not in page.data


def test_schedule_preview_apply_and_exception_protection(app):
    c = signed_in(app)
    day = future_day()
    with app.app_context():
        db.session.add(ScheduleEntry(team_member_id=1, date=day, schedule_type="PTO"))
        db.session.commit()
    contents = SCHEDULE + f"001,{day},08:00,17:00,12:00,13:00\n"
    review = upload(c, "schedule", contents, day)
    assert b"Protected" in review.data
    assert apply(c, "schedule", review, day).status_code == 302
    with app.app_context():
        row = ScheduleEntry.query.one()
        assert row.schedule_type == "PTO" and row.start_time is None
        db.session.delete(row)
        db.session.commit()
    review = upload(c, "schedule", contents, day)
    assert b">Add</strong>" in review.data
    with app.app_context():
        assert ScheduleEntry.query.count() == 0
    assert apply(c, "schedule", review, day).status_code == 302
    with app.app_context():
        row = ScheduleEntry.query.one()
        assert row.team_member_id == 1 and row.start_time == time(8)
    review = upload(c, "schedule", contents.replace("08:00", "09:00"), day)
    assert b">Update</strong>" in review.data
    assert apply(c, "schedule", review, day).status_code == 302
    with app.app_context():
        assert ScheduleEntry.query.one().start_time == time(9)


def test_stale_schedule_and_store_scope(app):
    c = signed_in(app)
    day = future_day()
    contents = SCHEDULE + f"001,{day},08:00,17:00,,\n"
    other = upload(c, "schedule", contents.replace("001", "002"), day)
    assert b'name="preview_id"' not in other.data
    review = upload(c, "schedule", contents, day)
    # Even a stolen preview ID in another user's session cannot authorize it.
    foreign = signed_in(app, 2)
    with foreign.session_transaction() as session:
        session["setup_schedule_preview"] = preview_id(review)
    assert apply(foreign, "schedule", review, day).status_code == 403
    with app.app_context():
        db.session.add(ScheduleEntry(team_member_id=1, date=day, schedule_type="TRAINING"))
        db.session.commit()
    assert apply(c, "schedule", review, day).status_code == 302
    with app.app_context():
        assert ScheduleEntry.query.one().schedule_type == "TRAINING"


def test_month_specific_readiness_does_not_count_other_store_or_month(app):
    day = operating_today().replace(day=1)
    old = day - timedelta(days=1)
    with app.app_context():
        store = db.session.get(ManagedStore, 1)
        db.session.add_all([
            ScheduleEntry(team_member_id=1, date=old, schedule_type="WORK", start_time=time(8), end_time=time(17)),
            ScheduleEntry(team_member_id=2, date=day, schedule_type="WORK", start_time=time(8), end_time=time(17)),
            WorkLog(team_member_id=2, date=day, flat_rate_hours=10),
            DailyMetrics(store_id=2, date=day, total_gross=1),
            RepairOrder(store_id=2, ro_number="99", customer_name="Hidden", audited=True,
                        audit_source="CDK", audit_timestamp=datetime.combine(day, time(12)))
        ])
        db.session.commit()
        steps = {r["key"]: r["status"] for r in setup_steps(store, day)}
        assert steps["schedule"] == steps["route"] == steps["hours"] == steps["metrics"] == "pending"
        assert steps["dpo"] == "review"


def test_verified_dpo_coverage_is_scope_and_date_specific(app):
    from mi_v5.models import Enterprise, ManagedStore as CanonicalStore, Department, Employee
    from services.store_setup import month_bounds, active_roster, governed_coverage
    current, end = month_bounds(operating_today())
    with app.app_context():
        enterprise = Enterprise(name="Test", enterprise_code="TT", slug="test",
                                country_code="US", default_timezone="America/Los_Angeles")
        db.session.add(enterprise); db.session.flush()
        scope = CanonicalStore(enterprise_id=enterprise.id, name="Store 1", store_code="STORE1",
                               slug="store-1", timezone="America/Los_Angeles", country_code="US",
                               external_reference="legacy_managed_store:1")
        db.session.add(scope); db.session.flush()
        department = Department(enterprise_id=enterprise.id, managed_store_id=scope.id,
                                name="Service", code="SERVICE", department_type="service")
        employee = Employee(enterprise_id=enterprise.id, employee_number="MGR", first_name="Test", last_name="Manager")
        db.session.add_all([department, employee]); db.session.flush()
        record = TechnicianDPORecord(enterprise_id=enterprise.id, managed_store_id=scope.id,
            department_id=department.id, legacy_team_member_id=1, effective_from=current,
            dpo_value=8, calculation_mode="manual", authority_status="provisional",
            authorized_by_id=employee.id, authorization_reason="Reviewed",
            calculation_inputs_json="{}", source_reference="fixture")
        db.session.add(record); db.session.commit()
        assert governed_coverage(1, active_roster(1), current, end) == 0
        record.authority_status = "verified"
        db.session.commit()
        assert governed_coverage(1, active_roster(1), current, end) == 1
        assert governed_coverage(2, active_roster(2), current, end) == 0
        record.effective_from = current + timedelta(days=1)
        db.session.commit()
        assert governed_coverage(1, active_roster(1), current, end) == 0


def test_real_csrf_protects_csv_endpoints(app):
    app.config["WTF_CSRF_ENABLED"] = True
    c = signed_in(app)
    day = future_day()
    assert upload(c, "schedule", SCHEDULE + f"001,{day},08:00,17:00,,\n", day).status_code == 400
    response = c.get(f"/manage/store-setup/schedule?month={month(day)}")
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', response.get_data(as_text=True))[1]
    review = upload(c, "schedule", SCHEDULE + f"001,{day},08:00,17:00,,\n", day, csrf_token=csrf)
    assert review.status_code == 200
    assert apply(c, "schedule", review, day).status_code == 400
    assert apply(c, "schedule", review, day, csrf_token=csrf).status_code == 302
