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
        db.session.add_all([TeamMember(id=1, team_id=1, name="One", tech_number="001", tech_level="A", daily_production_objective=8),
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
    assert "3 of 5 Steps Complete" in text
    names = ("Initial Store Setup", "Technicians and Teams", "Daily Production Objectives", "Technician Work Schedules",
             "Monthly Forecast", "Route Sheet", "Technician Hours", "Month-End Metrics", "Launch Review")
    checklist = text[text.index('class="card setup-checklist"'):]
    assert re.findall(r'<h2 class="h6 mb-0">([^<]+)</h2>', checklist) == list(names)
    for path in ("/manage/initial_setup", "/onboarding/team_upload", "/team_members", "/teams", "/asms",
                 "/manage/store-setup/dpo", "/manage/store-setup/schedule", "/manage/store-setup/initial-roster",
                 "/manage/store-setup/review-people", "/manage/store-setup/review-dpo",
                 "/manage/store-setup/review-schedules", "/generate_schedule",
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
        assert steps["schedule"] == "pending"
        assert all(steps[k] in ("pending", "overdue") for k in ("route", "hours", "metrics"))
        assert steps["dpo"] == "complete"  # Planning presence is separate from authority.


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


INITIAL_HEADER = "Type,Name,Number,Team,Level,10_Wk_FRH,10_Wk_Days_Off,Work_Days,Start_Time,End_Time,Lunch_Start,Lunch_End,Retired_On,DPO\n"


def upcoming_month():
    now = operating_today()
    return (now.replace(day=28) + timedelta(days=4)).replace(day=1)


def initial_preview(client, contents, select_month=None):
    m = select_month or upcoming_month()
    return client.post(f"/manage/store-setup/initial-roster?month={month(m)}",
       data=dict(action="preview", csv_file=(io.BytesIO(contents.encode()), "roster.csv")))


def initial_apply(client, response, select_month=None, **extra):
    m = select_month or upcoming_month()
    data = dict(action="apply", preview_id=preview_id(response), confirm="yes")
    data.update(extra)
    return client.post(f"/manage/store-setup/initial-roster?month={month(m)}", data=data)


def test_single_roster_creates_people_planning_dpo_and_monthly_patterns(app):
    from services.store_setup import month_bounds
    c = signed_in(app)
    selected = upcoming_month()
    csv_text = INITIAL_HEADER + (
        "ASM,New Advisor,A02,New Team,,,,Mon;Tue;Wed;Thu;Fri,08:00,17:00,12:00,13:00,,\n"
        "Tech,New Tech,004,New Team,A,450,2,Mon;Tue;Wed;Thu;Fri,08:00,17:00,12:00,13:00,,\n"
        "Tech,Direct Target,005,New Team,B,,,Tue;Wed;Thu;Fri;Sat,09:00,18:00,,,,8.75\n"
        "Tech,Retired Tech,006,New Team,A,,,,,,,,2020-01-01,\n"
    )
    review = initial_preview(c, csv_text, selected)
    assert review.status_code == 200
    assert b"9.4" in review.data and b"8.75" in review.data
    with app.app_context():
        assert TeamMember.query.filter_by(tech_number="004").first() is None
    assert initial_apply(c, review, selected, confirm="").status_code == 400
    saved = initial_apply(c, review, selected)
    assert saved.status_code == 302 and "review-people" in saved.location
    with app.app_context():
        first = TeamMember.query.filter_by(tech_number="004").one()
        second = TeamMember.query.filter_by(tech_number="005").one()
        retired = TeamMember.query.filter_by(tech_number="006").one()
        assert first.daily_production_objective == 9.4 and first.tech_level == "A"
        assert first.hist_frh_total == 450 and first.hist_days_in_period == 50 and first.hist_vacation_days == 2
        assert second.daily_production_objective == 8.75 and second.hist_frh_total is None and second.tech_level == "B"
        assert retired.retired_at and retired.daily_production_objective is None
        assert first.team.store_id == 1 and ASM.query.filter_by(store_id=1, asm_number="A02").count() == 1
        shifts = ScheduleEntry.query.filter_by(team_member_id=first.id).all()
        assert shifts and all(month_bounds(selected)[0] <= s.date <= month_bounds(selected)[1] for s in shifts)
        assert all(s.date.weekday() < 5 for s in shifts)
        assert all(s.start_time == time(8) for s in shifts if s.schedule_type == "WORK")
        assert ScheduleEntry.query.filter_by(team_member_id=retired.id).count() == 0
        assert TechnicianDPORecord.query.count() == 0
    for route in ("review-people", "review-dpo", "review-schedules"):
        page = c.get(f"/manage/store-setup/{route}?month={month(selected)}")
        assert page.status_code == 200 and b"New Tech" in page.data and b"Initial roster reviewed" in page.data
    assert b"not a verified V5 DPO" in c.get(f"/manage/store-setup/review-dpo?month={month(selected)}").data


def test_initial_import_updates_planning_and_preserves_exceptions_and_is_repeatable(app):
    c = signed_in(app)
    selected = upcoming_month()
    holiday_or_workday = selected
    csv_text = INITIAL_HEADER + "Tech,One,001,Team 1,,450,0,Mon;Tue;Wed;Thu;Fri;Sat;Sun,08:00,17:00,12:00,13:00,,\n"
    with app.app_context():
        db.session.add(ScheduleEntry(team_member_id=1, date=holiday_or_workday, schedule_type="PTO"))
        db.session.commit()
    review = initial_preview(c, csv_text, selected)
    assert b"Saved operational planning inputs will be updated" in review.data and b"1 protected" in review.data
    assert initial_apply(c, review, selected).status_code == 302
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 9
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=holiday_or_workday).one().schedule_type == "PTO"
        count = ScheduleEntry.query.count()
        assert count > 1
        assert ScheduleEntry.query.filter_by(team_member_id=2).count() == 0
    review = initial_preview(c, csv_text, selected)
    assert initial_apply(c, review, selected).status_code == 302
    with app.app_context():
        assert ScheduleEntry.query.count() == count
        assert TeamMember.query.filter_by(tech_number="001").count() == 1


def test_initial_legacy_columns_and_missing_inputs_do_not_invent_defaults(app):
    c = signed_in(app)
    text = INITIAL_HEADER.replace(",Retired_On,DPO", "") + "Tech,Incomplete,007,Team 1,B,,,,,,,\n"
    review = initial_preview(c, text)
    assert review.status_code == 200 and b"No positive planning DPO" in review.data and b"No working pattern" in review.data
    assert initial_apply(c, review).status_code == 302
    with app.app_context():
        row = TeamMember.query.filter_by(tech_number="007").one()
        assert row.daily_production_objective is None and row.hist_frh_total is None
        assert not row.schedule_entries


@pytest.mark.parametrize("body", [
    "Tech,New,007,Team 1,A,NaN,0,Mon,08:00,17:00,,,,\n",
    "Tech,New,007,Team 1,A,450,50,Mon,08:00,17:00,,,,\n",
    "Tech,New,007,Team 1,A,450,0,Mon,18:00,17:00,,,,\n",
    "Tech,New,007,Team 1,A,450,0,Monday,08:00,17:00,,,,\n",
    "Tech,New,007,Team 1,A,450,0,Mon,08:00,17:00,,,,\n" * 2,
])
def test_invalid_initial_roster_does_not_preview_or_write(app, body):
    page = initial_preview(signed_in(app), INITIAL_HEADER + body)
    assert page.status_code == 200 and b'name="preview_id"' not in page.data
    with app.app_context():
        assert TeamMember.query.filter_by(tech_number="007").count() == 0


def test_initial_roster_stale_preview_and_session_scope(app):
    c = signed_in(app)
    selected = upcoming_month()
    text = INITIAL_HEADER + "Tech,One,001,Team 1,,450,0,Mon;Tue;Wed;Thu;Fri,08:00,17:00,12:00,13:00,,\n"
    review = initial_preview(c, text, selected)
    foreign = signed_in(app, 2)
    with foreign.session_transaction() as session:
        session["setup_initial_preview"] = preview_id(review)
    assert initial_apply(foreign, review, selected).status_code == 403
    with app.app_context():
        db.session.get(TeamMember, 1).daily_production_objective = 11
        db.session.commit()
    assert initial_apply(c, review, selected).status_code == 302
    with app.app_context():
        assert ScheduleEntry.query.count() == 0
        assert db.session.get(TeamMember, 1).daily_production_objective == 11
    assert signed_in(app, 3).get("/manage/store-setup/initial-roster").status_code == 403


def test_initial_download_is_store_scoped_and_header_compatible(app):
    c = signed_in(app)
    selected = upcoming_month()
    page = c.get(f"/manage/store-setup/initial-roster?month={month(selected)}&download=template")
    assert page.status_code == 200 and b"Tech,One,001" in page.data and b"Foreign" not in page.data
    assert page.data.decode().splitlines()[0] == INITIAL_HEADER.strip()


def test_manager_reviews_required_then_invalidated_after_input_change(app):
    c = signed_in(app)
    selected = upcoming_month()
    contents = INITIAL_HEADER + "Tech,One,001,Team 1,,450,0,Mon;Tue;Wed;Thu;Fri,08:00,17:00,12:00,13:00,,\n"
    review = initial_preview(c, contents, selected)
    assert initial_apply(c, review, selected).status_code == 302
    with app.app_context():
        store = db.session.get(ManagedStore, 1)
        steps = {s["key"]: s for s in setup_steps(store, selected)}
        assert all(steps[k]["input_valid"] and steps[k]["status"] == "review" for k in ("people", "dpo", "schedule"))
    for key, route in (("people", "review-people"), ("dpo", "review-dpo"), ("schedule", "review-schedules")):
        path = f"/manage/store-setup/{route}?month={month(selected)}"
        page = c.get(path)
        fingerprint = re.search(r'name="fingerprint" value="([a-f0-9]+)"', page.get_data(as_text=True))[1]
        assert c.post(path, data=dict(fingerprint=fingerprint)).status_code == 400
        assert c.post(path, data=dict(fingerprint=fingerprint, confirm="yes")).status_code == 302
        with app.app_context():
            store = db.session.get(ManagedStore, 1)
            assert next(s for s in setup_steps(store, selected) if s["key"] == key)["status"] == "complete"
    with app.app_context():
        db.session.get(TeamMember, 1).daily_production_objective = 10
        db.session.commit()
        store = db.session.get(ManagedStore, 1)
        status = {s["key"]: s["status"] for s in setup_steps(store, selected)}
        assert status["dpo"] == "review"
        assert status["people"] == status["schedule"] == "complete"
        assert TechnicianDPORecord.query.count() == 0


def test_initial_preview_rejects_historical_months_and_csrf(app):
    c = signed_in(app)
    past = operating_today().replace(day=1) - timedelta(days=1)
    contents = INITIAL_HEADER + "Tech,One,001,Team 1,,450,0,Mon;Tue;Wed;Thu;Fri,08:00,17:00,12:00,13:00,,\n"
    page = initial_preview(c, contents, past)
    assert b"Historical dates are read-only" in page.data
    assert b'name="preview_id"' not in page.data
    app.config["WTF_CSRF_ENABLED"] = True
    assert initial_preview(c, contents).status_code == 400


def test_one_off_dpo_edit_returns_to_dpo_review(app):
    c = signed_in(app)
    selected = upcoming_month()
    response = c.post(f"/team_member/1/edit?setup_step=dpo&month={month(selected)}", data=dict(
        name="One", tech_number="001", tech_level="A", team="1",
        dpo_calculation_mode="manual", daily_production_objective="9.5",
        hist_frh_total="450", hist_days_in_period="50", hist_training_days="0",
        hist_vacation_days="2", expected_lift_percent="100"))
    assert response.status_code == 302 and "review-dpo" in response.location
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 9.5


def test_excel_unpadded_times_are_accepted_in_both_csv_imports(app):
    from services.setup_csv import clock
    assert clock("7:00") == clock("07:00") == time(7)
    assert clock("9:30") == time(9, 30)
    for value in ("7:0", "7:000", "24:00", "7:60", "7:00 AM", "07:00:00"):
        with pytest.raises(ValueError):
            clock(value)
    c = signed_in(app)
    selected = upcoming_month()
    review = initial_preview(c, INITIAL_HEADER +
        "Tech,New Tech,009,Team 1,A,,,mon;tue;fri;sat,7:00,16:00,12:00,13:00,,9.1\n", selected)
    assert b'name="preview_id"' in review.data
    assert initial_apply(c, review, selected).status_code == 302
    with app.app_context():
        member = TeamMember.query.filter_by(tech_number="009").one()
        work = ScheduleEntry.query.filter_by(team_member_id=member.id, schedule_type="WORK").all()
        assert work and all(row.start_time == time(7) for row in work)
    day = future_day()
    preview = upload(c, "schedule", SCHEDULE + f"001,{day},7:00,16:00,12:00,13:00\n", day)
    assert b'name="preview_id"' in preview.data


def test_initial_roster_updates_matching_existing_tech_level_and_dpo_only_after_review(app):
    c = signed_in(app)
    selected = upcoming_month()
    contents = INITIAL_HEADER + "Tech,One,001,Team 1,Master Tech,,,Mon;Tue;Wed;Thu;Fri,7:00,16:00,12:00,13:00,,9.1\n"
    page = initial_preview(c, contents, selected)
    assert b"Master Tech" in page.data and b"Was A" in page.data
    with app.app_context():
        assert db.session.get(TeamMember, 1).tech_level == "A"
        assert ScheduleEntry.query.count() == 0
    assert initial_apply(c, page, selected).status_code == 302
    with app.app_context():
        person = db.session.get(TeamMember, 1)
        assert person.tech_level == "Master Tech"
        # Reviewed CSV updates current descriptive and planning fields, not the identity.
        assert person.daily_production_objective == 9.1
        assert person.team_id == 1
        assert ScheduleEntry.query.filter_by(team_member_id=1, schedule_type="WORK").count() > 0
    review = c.get(f"/manage/store-setup/review-people?month={month(selected)}")
    assert review.status_code == 200 and b"Master Tech" in review.data


def test_missing_tech_level_blocks_team_validation_without_fabricating_value(app):
    c = signed_in(app)
    selected = upcoming_month()
    contents = INITIAL_HEADER + "Tech,New,009,Team 1,,,,Mon,7:00,16:00,,,,9.1\n"
    page = initial_preview(c, contents, selected)
    assert b"Technician level is missing" in page.data
    assert initial_apply(c, page, selected).status_code == 302
    with app.app_context():
        person = TeamMember.query.filter_by(tech_number="009").one()
        assert person.tech_level is None
        step = next(s for s in setup_steps(db.session.get(ManagedStore, 1), selected) if s["key"] == "people")
        assert not step["input_valid"] and step["status"] == "review"
    review = c.get(f"/manage/store-setup/review-people?month={month(selected)}")
    assert b"Missing Level" in review.data and b"Validate &amp; Continue" not in review.data


def test_initial_csv_replaces_ordinary_work_pattern_and_prefills_schedule_editor(app):
    c = signed_in(app)
    selected = upcoming_month()
    monday = selected + timedelta(days=(0 - selected.weekday()) % 7)
    tuesday = monday + timedelta(days=1)
    wednesday = monday + timedelta(days=2)
    saturday = monday + timedelta(days=5)
    with app.app_context():
        db.session.add_all([
            ScheduleEntry(team_member_id=1, date=monday, schedule_type="WORK", start_time=time(8), end_time=time(17)),
            ScheduleEntry(team_member_id=1, date=tuesday, schedule_type="PTO", notes="Approved absence"),
            ScheduleEntry(team_member_id=1, date=saturday, schedule_type="WORK", start_time=time(8), end_time=time(17)),
            ScheduleEntry(team_member_id=2, date=monday, schedule_type="WORK", start_time=time(8), end_time=time(17)),
        ])
        db.session.commit()
    contents = INITIAL_HEADER + "Tech,One,001,Team 1,A,480,2,Mon;Tue;Wed;Thu;Fri,7:00,16:00,12:00,13:00,,10.5\n"
    preview = initial_preview(c, contents, selected)
    assert b"1 to update" in preview.data and b"1 to remove" in preview.data and b"1 protected" in preview.data
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 8
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=saturday).count() == 1
    assert initial_apply(c, preview, selected).status_code == 302
    with app.app_context():
        person = db.session.get(TeamMember, 1)
        assert (person.daily_production_objective, person.hist_frh_total, person.hist_vacation_days) == (10.5, 480, 2)
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=monday).one().start_time == time(7)
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=tuesday).one().notes == "Approved absence"
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=saturday).count() == 0
        assert ScheduleEntry.query.filter_by(team_member_id=2, date=monday).one().start_time == time(8)
    page = c.get(f"/manage/store-setup/review-schedules?month={month(selected)}")
    assert b"Adjust Schedule" in page.data
    editor = c.get(f"/generate_schedule?setup_step=schedule&month={month(selected)}&member=1&load_pattern=1")
    assert editor.status_code == 200 and b"Imported working days and shift times loaded" in editor.data
    html = editor.get_data(as_text=True)
    for i in range(5):
        assert re.search(fr'<input[^>]*checked[^>]*id="days_of_week-{i}"|<input[^>]*id="days_of_week-{i}"[^>]*checked', html)
    assert re.search(r'<input[^>]*id="start_time"[^>]*value="07:00"', html)
    from services.store_setup import month_bounds
    result = c.post(f"/generate_schedule?setup_step=schedule&month={month(selected)}", data=dict(
        team="__None", team_member="1", start_date=selected.isoformat(), end_date=month_bounds(selected)[1].isoformat(),
        days_of_week=["0", "1", "2", "3", "4"], start_time="08:00", end_time="16:00",
        lunch_start="12:00", lunch_end="13:00", operation="replace", confirm_replace="y"))
    assert result.status_code == 302 and "review-schedules" in result.location
    with app.app_context():
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=wednesday).one().start_time == time(8)
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=tuesday).one().schedule_type == "PTO"
    assert c.get(f"/generate_schedule?setup_step=schedule&month={month(selected)}&member=2&load_pattern=1").status_code == 404


def test_initial_csv_dpo_update_does_not_modify_governed_record(app):
    from mi_v5.models import Enterprise, ManagedStore as CanonicalStore, Department, Employee
    selected = upcoming_month()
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
            department_id=department.id, legacy_team_member_id=1, effective_from=selected,
            dpo_value=8, calculation_mode="manual", authority_status="verified",
            authorized_by_id=employee.id, authorization_reason="Reviewed",
            calculation_inputs_json='{"source": "reviewed"}', source_reference="fixture")
        db.session.add(record); db.session.commit()
    c = signed_in(app)
    text = INITIAL_HEADER + "Tech,One,001,Team 1,A,480,2,Mon;Tue;Wed;Thu;Fri,7:00,16:00,12:00,13:00,,10.5\n"
    page = initial_preview(c, text, selected)
    assert b"V5 governed DPO records remain unchanged" in page.data
    assert initial_apply(c, page, selected).status_code == 302
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 10.5
        saved = TechnicianDPORecord.query.one()
        assert saved.dpo_value == 8 and saved.authority_status == "verified"
        assert saved.calculation_inputs_json == '{"source": "reviewed"}' and saved.source_reference == "fixture"


def test_next_month_initial_dpo_historical_max_and_validated_forecast(app):
    from models import FinancialForecast
    from services.store_setup import month_bounds
    c = signed_in(app)
    selected = upcoming_month()
    source = INITIAL_HEADER + (
        "Tech,One,001,Updated Team,A,600,0,Mon;Tue;Wed;Thu;Fri,7:00,16:00,12:00,13:00,,10\n"
        "Tech,Initial Only,010,Updated Team,B,,,Tue;Wed;Thu;Fri;Sat,8:00,17:00,12:00,13:00,,9.5\n"
        "Tech,Initial Higher,011,Updated Team,B,400,0,Mon;Tue;Wed;Thu;Fri,8:00,17:00,12:00,13:00,,11\n"
    )
    # A saved current-month schedule and forecast must not be overwritten.
    current = operating_today().replace(day=1)
    with app.app_context():
        db.session.add(ScheduleEntry(team_member_id=1, date=current, schedule_type="WORK", start_time=time(6), end_time=time(15)))
        db.session.add(FinancialForecast(store_id=1, year=current.year, month=current.month, expected_frh=99))
        db.session.commit()
    preview = initial_preview(c, source, selected)
    assert b"Initial: 10.0" in preview.data and b"Historical: 12.0" in preview.data
    assert b"Move existing DMS identity" in preview.data
    assert initial_apply(c, preview, selected).status_code == 302
    # Navigation without month in the URL must retain the selected period.
    page = c.get("/manage/store-setup/review-dpo")
    assert selected.strftime("%B %Y").encode() in page.data
    assert b"Initial DPO" in page.data and b"Historical DPO" in page.data and b"Not Supplied" in page.data
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 12
        assert db.session.get(TeamMember, 1).team.name == "Updated Team"
        assert TeamMember.query.filter_by(tech_number="010").one().daily_production_objective == 9.5
        assert TeamMember.query.filter_by(tech_number="010").one().hist_frh_total is None
        assert TeamMember.query.filter_by(tech_number="011").one().daily_production_objective == 11
    finance = f"/dashboard?setup=1&month={month(selected)}"
    values = dict(input_version="0", confirm_shared_inputs="yes", elr="150",
                  parts_to_labor_ratio="1", labor_margin="50", parts_margin="40")
    assert c.get(finance).status_code == 200
    assert c.post(finance, data=values).status_code == 302
    with app.app_context():
        assert FinancialForecast.query.filter_by(year=selected.year, month=selected.month).count() == 0
        # Simulate a missing DPO after import; Step 3 validates and restores it from source.
        db.session.get(TeamMember, 1).daily_production_objective = None
        db.session.commit()
    for route in ("review-people", "review-dpo", "review-schedules"):
        path = f"/manage/store-setup/{route}"
        page = c.get(path)
        fingerprint = re.search(r'name="fingerprint" value="([a-f0-9]+)"', page.get_data(as_text=True))[1]
        assert c.post(path, data=dict(fingerprint=fingerprint, confirm="yes")).status_code == 302
    with app.app_context():
        start, end = month_bounds(selected)
        work = ScheduleEntry.query.join(TeamMember).join(Team).filter(
            Team.store_id == 1, ScheduleEntry.schedule_type == "WORK",
            ScheduleEntry.date.between(start, end)).all()
        expected = sum(s.team_member.daily_production_objective for s in work)
        assert expected > 0 and db.session.get(TeamMember, 1).daily_production_objective == 12
        assert ScheduleEntry.query.filter_by(team_member_id=1, date=current).one().start_time == time(6)
    result = c.get(finance)
    assert f"{expected:,.2f}".encode() in result.data
    assert b"Operating Forecast" in result.data and b"Forecast Preview" in result.data
    assert b"Validate &amp; Save Forecast" in result.data
    assert b'id="mtd-tab"' not in result.data and b'id="kpi-tab"' not in result.data
    saved = c.post(finance, data=dict(values, **{"continue": "yes"}))
    assert saved.status_code == 302 and "month=" + month(selected) in saved.location
    saved_page = c.get(finance)
    assert b"Saved Forecast</span>" in saved_page.data
    assert f"${expected * 135:,.2f}".encode() in saved_page.data
    assert b"MTD Performance" in c.get("/dashboard").data
    with app.app_context():
        assert FinancialForecast.query.filter_by(store_id=1, year=selected.year, month=selected.month).one().expected_frh == expected
        assert FinancialForecast.query.filter_by(store_id=1, year=current.year, month=current.month).one().expected_frh == 99
        assert TechnicianDPORecord.query.count() == 0
        from services.financial_period_evidence import revisions
        calculation = revisions(1, selected, "forecast")[0].payload
        assert calculation["planning_context"]["roster_source"]["sha256"]
        assert calculation["planning_context"]["review_steps"]["dpo"]["fingerprint"]
        assert len(calculation["work_rows"]) == len(work)
        steps = {r["key"]: r for r in setup_steps(db.session.get(ManagedStore, 1), selected)}
        assert steps["forecast"]["status"] == "complete"
        assert steps["review"]["status"] == "complete"
        from services.month_closeout import closeout_period
        expected_status = "scheduled" if operating_today() < closeout_period(selected)[1] else "pending"
        assert all(steps[k]["status"] == expected_status for k in ("route", "hours", "metrics"))


def test_initial_roster_rejects_conflicting_dms_id_instead_of_silent_skip(app):
    c = signed_in(app)
    source = INITIAL_HEADER + "Tech,Other Person,001,Team 1,A,,,Mon;Tue;Wed;Thu;Fri,7:00,16:00,,,,10\n"
    page = initial_preview(c, source)
    assert b"conflicts with saved personnel identity" in page.data and b'name="preview_id"' not in page.data
    with app.app_context():
        assert db.session.get(TeamMember, 1).daily_production_objective == 8
        assert ScheduleEntry.query.count() == 0


def test_setup_receipts_isolated_between_databases_with_same_store_id(app, monkeypatch, tmp_path):
    from services.setup_review import database_scope, last_receipt
    c = signed_in(app)
    selected = upcoming_month()
    source = INITIAL_HEADER + "Tech,One,001,Team 1,A,,,Mon;Tue;Wed;Thu;Fri,7:00,16:00,,,,10\n"
    assert initial_apply(c, initial_preview(c, source, selected), selected).status_code == 302
    with app.app_context():
        first_scope = database_scope()
        assert last_receipt(1, month(selected)) is not None
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'other-test.sqlite'}")
    other = create_app()
    other.instance_path = app.instance_path
    with other.app_context():
        assert database_scope() != first_scope
        assert last_receipt(1, month(selected)) is None


def closeout_upload(client, kind, data):
    return client.post(f"/manage/store-setup/closeout/{kind}?month=2027-01", data={
        "action": "preview", **data})


def closeout_confirm(client, kind, preview):
    return client.post(f"/manage/store-setup/closeout/{kind}?month=2027-01", data={
        "action": "apply", "confirm": "yes", "preview_id": preview_id(preview)})


def closeout_hours_csv(booked="31DEC26", tech="001", sold="8.50", actual="7.00"):
    import csv
    from services.tech_hours_download import CDK_HEADERS
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(CDK_HEADERS)
    row = [""] * len(CDK_HEADERS)
    row[0], row[1], row[4], row[5], row[6], row[12], row[13] = "123", booked, tech, "1", "1", actual, sold
    writer.writerow(row)
    subtotal = [""] * len(CDK_HEADERS)
    subtotal[4], subtotal[12], subtotal[13] = "***", actual, sold
    writer.writerow(subtotal)
    subtotal[4] = ""
    writer.writerow(subtotal)
    return dict(source_file=(io.BytesIO(stream.getvalue().encode()), "hours.csv"))


def test_january_launch_closeout_dates_and_source_scope(app, monkeypatch):
    from services import store_setup
    from services.month_closeout import last_closeout
    c = signed_in(app)
    clock = date(2026, 12, 27)
    monkeypatch.setattr(store_setup, "operating_today", lambda: clock)
    page = c.get("/manage/store-setup").get_data(as_text=True)
    assert "January Operating Plan" in page and "December Performance Closeout" in page
    assert page.count('data-status="scheduled"') == 3
    assert "December 31" in page and "January 1" in page
    assert c.get("/manage/store-setup/closeout/route?month=2027-01").status_code == 302
    assert closeout_upload(c, "hours", closeout_hours_csv()).status_code == 409
    roster = c.get("/manage/store-setup/initial-roster?month=2027-01")
    assert b"One roster CSV" not in roster.data
    assert b"Initial Level" in c.get("/manage/store-setup/review-people?month=2027-01").data
    assert b"Initial Work Schedule" in c.get("/manage/store-setup/review-schedules?month=2027-01").data
    clock = date(2026, 12, 31)
    with app.app_context():
        db.session.add(RepairOrder(store_id=1, ro_number="123", status="WORKING", customer_name="Live customer"))
        db.session.commit()
    route = closeout_upload(c, "route", dict(source_file=(io.BytesIO(
        b"RO,Status Code Desc,Customer,Tech,SA\n123,CLOSED,Private Name,001,A1\n"), "route.csv")))
    assert route.status_code == 200 and b"Private Name" not in route.data
    assert closeout_confirm(c, "route", route).status_code == 302
    with app.app_context():
        receipt = last_closeout(1, date(2027, 1, 1), "route")
        assert receipt["timing"] == "Month-End" and receipt["period_end"] == "2026-12-31"
        assert receipt["data"]["123"]["customer"] is None
        assert receipt["data"]["123"]["status"] == "Closed"
        assert RepairOrder.query.one().status == "WORKING"
        assert last_closeout(2, date(2027, 1, 1), "route") is None
    clock = date(2027, 1, 1)
    wrong = closeout_upload(c, "hours", closeout_hours_csv(booked="01JAN27"))
    assert b"outside the closeout period" in wrong.data and b'name="preview_id"' not in wrong.data
    hours = closeout_upload(c, "hours", closeout_hours_csv())
    assert b"1 Groups to Add" in hours.data
    assert closeout_confirm(c, "hours", hours).status_code == 302
    # An identical full source can be confirmed without duplicating bookings.
    hours = closeout_upload(c, "hours", closeout_hours_csv())
    assert b"1 Matched Groups" in hours.data
    assert closeout_confirm(c, "hours", hours).status_code == 302
    with app.app_context():
        log = WorkLog.query.one()
        assert log.date == date(2026, 12, 31) and log.flat_rate_hours == 8.5
        assert last_closeout(1, date(2027, 1, 1), "hours")["timing"] == "Day-One"
    clock = date(2027, 1, 2)
    metrics = closeout_upload(c, "metrics", dict(labor_gross="125000.25", parts_gross="45000.00",
        sublet_gross="-100.25", cp_ros_mtd="1500", source_reference="December DMS final gross"))
    assert b"169,900.00" in metrics.data
    assert closeout_confirm(c, "metrics", metrics).status_code == 302
    with app.app_context():
        receipt = last_closeout(1, date(2027, 1, 1), "metrics")
        assert receipt["period_end"] == "2026-12-31" and receipt["timing"] == "Late"
        assert receipt["data"]["total_gross"] == "169900.00"
        assert receipt["name"] == "December DMS final gross"
        final_metrics = DailyMetrics.query.one()
        assert final_metrics.date == date(2026, 12, 31) and final_metrics.total_gross == 169900
        assert final_metrics.today_appts is None and final_metrics.appt_7_day is None
        from blueprints.main import get_daily_metrics
        assert get_daily_metrics(1, final_metrics.date)["today_appts"] == 0
        from mi_v5.models import Enterprise, ManagedStore as CanonicalStore, Department
        from mi_v5.vertical_slice import load_store_period
        enterprise = Enterprise(name="Test", enterprise_code="CLOSE", slug="closeout",
                                country_code="US", default_timezone="America/Los_Angeles")
        db.session.add(enterprise)
        db.session.flush()
        canonical = CanonicalStore(enterprise_id=enterprise.id, name="Store 1", store_code="STORE1",
            slug="store-1", timezone="America/Los_Angeles", country_code="US",
            external_reference="legacy_managed_store:1")
        db.session.add(canonical)
        db.session.flush()
        db.session.add(Department(enterprise_id=enterprise.id, managed_store_id=canonical.id,
            name="Service", code="SERVICE", department_type="service"))
        db.session.commit()
        evidence = load_store_period(db.engine.url.database, date(2026, 12, 1), date(2026, 12, 31), 1)
        assert evidence.actual_frh == 8.5 and evidence.actual_mtd_gross == 169900
        assert evidence.actual_mtd_gross_date == date(2026, 12, 31)
        steps = {r["key"]: r["status"] for r in setup_steps(db.session.get(ManagedStore, 1), date(2027, 1, 1))}
        assert all(steps[k] == "complete" for k in ("route", "hours", "metrics"))
        assert last_closeout(1, date(2027, 2, 1), "metrics") is None
        db.session.add(WorkLog(team_member_id=1, date=date(2026, 12, 10), ro_number="321", line_item="1", flat_rate_hours=2))
        db.session.commit()
        steps = {r["key"]: r["status"] for r in setup_steps(db.session.get(ManagedStore, 1), date(2027, 1, 1))}
        assert steps["hours"] == "review"
        final_metrics.total_gross = 1
        db.session.commit()
        steps = {r["key"]: r["status"] for r in setup_steps(db.session.get(ManagedStore, 1), date(2027, 1, 1))}
        assert steps["metrics"] == "review"
    assert b"3 of 3 Sources Confirmed" not in c.get("/manage/store-setup?month=2027-01").data


def test_closeout_conflicts_and_scope(app, monkeypatch):
    from services import store_setup
    monkeypatch.setattr(store_setup, "operating_today", lambda: date(2027, 1, 1))
    c = signed_in(app)
    # Source omission on any day in the full reporting period is a discrepancy.
    with app.app_context():
        db.session.add(WorkLog(team_member_id=1, date=date(2026, 12, 2), ro_number="777", line_item="1",
                               actual_time=1, flat_rate_hours=2))
        db.session.commit()
    page = closeout_upload(c, "hours", closeout_hours_csv())
    assert b"Resolve discrepancies" in page.data and b"Confirm Closeout" not in page.data
    assert b"777" in page.data
    with app.app_context():
        assert WorkLog.query.count() == 1
        db.session.delete(WorkLog.query.one())
        db.session.commit()
    page = closeout_upload(c, "hours", closeout_hours_csv())
    foreign = signed_in(app, 2)
    with foreign.session_transaction() as session:
        session["month_closeout_preview"] = preview_id(page)
    assert closeout_confirm(foreign, "hours", page).status_code == 403
    with app.app_context():
        db.session.add(WorkLog(team_member_id=1, date=date(2026, 12, 31), ro_number="123", line_item="1",
                               actual_time=1, flat_rate_hours=2))
        db.session.commit()
    assert closeout_confirm(c, "hours", page).status_code == 409
    assert signed_in(app, 3).get("/manage/store-setup/closeout/route?month=2027-01").status_code == 403


def test_saved_forecast_history_quarter_and_dashboard_read_only(app, monkeypatch):
    from decimal import Decimal
    from services import store_setup
    from models import FinancialForecast, StoreForecastInputs
    from services.forecast_history import history_view
    monkeypatch.setattr(store_setup, "operating_today", lambda: date(2027, 2, 15))
    c = signed_in(app)
    with app.app_context():
        db.session.add_all([
            FinancialForecast(store_id=1, year=2026, month=12, expected_frh=2000,
                              labor_gross=200000, other_gross=5000, parts_gross=95000, total_gross=300000),
            FinancialForecast(store_id=1, year=2027, month=1, expected_frh=2259.3,
                              labor_gross=235146.67, other_gross=5000, parts_gross=134928.28, total_gross=375074.95),
            FinancialForecast(store_id=1, year=2027, month=3, expected_frh=2200,
                              labor_gross=230000, other_gross=0, parts_gross=120000, total_gross=350000),
            FinancialForecast(store_id=2, year=2027, month=2, expected_frh=999, total_gross=9999999),
            # A raw legacy metrics row is not a confirmed month-end closeout.
            DailyMetrics(store_id=1, date=date(2027, 1, 31), total_gross=400000),
        ])
        db.session.commit()
    # Keep January as the setup period while looking at a different historical forecast.
    c.get("/manage/store-setup?month=2027-01")
    history = c.get("/monthly_forecast?period=2027-01")
    assert history.status_code == 200
    assert b"12-Month Gross Trend" in history.data and b"Feb 2026" in history.data
    assert b"$375,074.95" in history.data and b"$725,074.95" in history.data
    assert b"2 of 3 Months Saved" in history.data
    assert b"$75,074.95" in history.data  # December-to-January saved forecast increase.
    assert b"$9,999,999.00" not in history.data and b"$400,000.00" not in history.data
    with app.app_context():
        v = history_view(1, date(2027, 2, 15), period=date(2027, 3, 1))
        q = v["selected_quarter"]
        assert q["forecast_count"] == 2 and q["actual_count"] == 0
        assert q["forecast_gross"] == Decimal("725074.95")
        assert q["variance"] is None and v["selected"]["month_change"] is None
        assert len(v["chart"]["series"][0]["segments"]) == 1  # Dec -> Jan, never Jan -> Mar.
    saved = c.get("/dashboard?saved_month=2026-12")
    assert saved.status_code == 200
    assert b"$300,000.00" in saved.data and b"$205,000.00" in saved.data
    assert b"Read-only Forecast" in saved.data and b'forecast-assumptions-form' not in saved.data
    assert b'Forecast Period' in saved.data and b'Current Month' in saved.data
    assert c.get("/dashboard?saved_month=2027-02").status_code == 200
    assert b"No operating forecast was saved" in c.get("/dashboard?saved_month=2027-02").data
    assert c.post("/dashboard?saved_month=2026-12", data={"elr": "999", "input_version": "0"}).status_code == 405
    assert c.get("/dashboard?saved_month=invalid").status_code == 400
    assert c.get("/monthly_forecast?quarter=2027-Q5").status_code == 400
    assert c.get("/dashboard?saved_month=live").status_code == 302
    assert c.get("/monthly_forecast?quarter=2027-Q1").status_code == 200
    assert b"Q2 2027 Performance Tracker" in c.get("/monthly_forecast?quarter=2027-Q2").data
    with c.session_transaction() as session:
        assert session["store_setup_period"][2] == "2027-01"
    with app.app_context():
        assert FinancialForecast.query.filter_by(store_id=1, year=2026, month=12).one().total_gross == 300000
        assert StoreForecastInputs.query.count() == 0


def test_quarter_tracker_comparison_uses_only_confirmed_matching_periods(app, monkeypatch):
    from decimal import Decimal
    from services import store_setup
    from services.month_closeout import write_closeout
    from services.forecast_history import history_view
    from models import FinancialForecast
    monkeypatch.setattr(store_setup, "operating_today", lambda: date(2027, 3, 2))
    c = signed_in(app)
    with app.app_context():
        db.session.add_all([
            FinancialForecast(store_id=1, year=2027, month=1, total_gross=100, expected_frh=10),
            FinancialForecast(store_id=1, year=2027, month=2, total_gross=200, expected_frh=20),
            # February actual is genuinely zero, January actual 120; March absent.
            DailyMetrics(store_id=1, date=date(2027, 1, 31), labor_gross=90, parts_gross=30,
                         sublet_gross=0, cp_ros_mtd=4, total_gross=120),
            DailyMetrics(store_id=1, date=date(2027, 2, 28), labor_gross=0, parts_gross=0,
                         sublet_gross=0, cp_ros_mtd=0, total_gross=0),
        ])
        db.session.commit()
        from services.month_closeout import metrics_snapshot
        for cutoff, received, name in [(date(2027, 1, 31), date(2027, 2, 1), "January Final"),
                                       (date(2027, 2, 28), date(2027, 3, 1), "February Final")]:
            values = metrics_snapshot(1, cutoff)[0]
            values.pop("id")
            write_closeout(dict(store_id=1, kind="metrics", user_id="u:1",
                                period_start=cutoff.replace(day=1).isoformat(), period_end=cutoff.isoformat(),
                                data=values, name=name, sha256="test"), received, name)
        q = history_view(1, date(2027, 3, 2), quarter=date(2027, 1, 1))["selected_quarter"]
        assert q["actual_count"] == q["matched_count"] == 2 and q["forecast_count"] == 2
        assert q["actual_gross"] == Decimal("120.00") and q["variance"] == Decimal("-180.00")
        assert q["matched_forecast"] == Decimal("300.00")
        # A subsequent unreviewed change invalidates January actual and comparison.
        row = DailyMetrics.query.filter_by(store_id=1, date=date(2027, 1, 31)).one()
        row.total_gross = 130
        db.session.commit()
        q = history_view(1, date(2027, 3, 2), quarter=date(2027, 1, 1))["selected_quarter"]
        assert q["forecast_gross"] == Decimal("300.00")
        assert q["actual_count"] == q["matched_count"] == 1
        assert q["matched_forecast"] == Decimal("200.00") and q["actual_gross"] == Decimal("0.00")
        assert q["variance"] == Decimal("-200.00")
    page = c.get("/monthly_forecast?period=2027-02")
    assert page.status_code == 200 and b"February Final" in page.data
    assert b"1 of 3 matched months" in page.data and b"-$200.00" in page.data
    assert b"January Final" not in page.data


def test_quarter_change_compares_complete_quarters_across_year_boundary(app):
    from decimal import Decimal
    from services.forecast_history import history_view
    from models import FinancialForecast
    with app.app_context():
        for year, months, gross in ((2026, (10, 11, 12), 100), (2027, (1, 2, 3), 120)):
            for month_number in months:
                db.session.add(FinancialForecast(store_id=1, year=year, month=month_number,
                                                  total_gross=gross))
        db.session.commit()
        result = history_view(1, date(2027, 1, 2), period=date(2027, 3, 1))
        quarter = result["selected_quarter"]
        assert quarter["previous_quarter_label"] == "Q4 2026"
        assert quarter["quarter_change"] == Decimal("60.00")
        assert quarter["quarter_change_pct"] == Decimal("20.00")
        db.session.delete(FinancialForecast.query.filter_by(store_id=1, year=2026, month=10).one())
        db.session.commit()
        quarter = history_view(1, date(2027, 1, 2), period=date(2027, 3, 1))["selected_quarter"]
        assert quarter["quarter_change"] is None


def test_final_operating_inputs_reconciled_and_revision_history(app, monkeypatch):
    from decimal import Decimal
    from services import store_setup
    from services.financial_period_evidence import comparison_view, revisions
    from models import FinancialForecast, StoreForecastInputs
    period = date(2026, 12, 1)
    clock = date(2026, 12, 30)
    monkeypatch.setattr(store_setup, "operating_today", lambda: clock)
    c = signed_in(app)
    path = "/monthly_forecast/actual-inputs?period=2026-12"
    assert c.get(path).status_code == 409
    # Original forecast captured in its actual month using the live calculation.
    import blueprints.finance as finance
    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 30)
    monkeypatch.setattr(finance, "date", FixedDate)
    with app.app_context():
        db.session.add(ScheduleEntry(team_member_id=1, date=date(2026, 12, 31), schedule_type="WORK"))
        db.session.commit()
    values = dict(input_version="0", confirm_shared_inputs="yes", elr="140",
                  parts_to_labor_ratio="1.1", labor_margin="45", parts_margin="35",
                  other_ro_gross="75", unapplied_time_cost="25", wholesale_gross="0",
                  parts_retail_gross="0", parts_inventory_adjust="0", parts_allowance="0", purchase_discounts="0")
    assert c.post("/dashboard", data=values).status_code == 302
    clock = date(2027, 1, 1)
    hours = closeout_upload(c, "hours", closeout_hours_csv(sold="10.00"))
    assert closeout_confirm(c, "hours", hours).status_code == 302
    metrics = closeout_upload(c, "metrics", dict(labor_gross="800", parts_gross="600", sublet_gross="0",
                                               cp_ros_mtd="10", source_reference="December financial statement"))
    assert closeout_confirm(c, "metrics", metrics).status_code == 302
    assert c.get(path).status_code == 200
    assert signed_in(app, 2).get(path).status_code == 409
    assert signed_in(app, 3).get(path).status_code == 403
    assert c.get("/manage/store-setup/closeout/metrics?month=2027-01").status_code == 200
    actual = dict(action="preview", source_reference="December final detail", sold_frh="999",
                  labor_sales="1500", base_labor_gross="750", parts_sales="1500", base_parts_gross="600",
                  other_ro_gross="100", unapplied_time_cost="50", wholesale_gross="0", parts_retail_gross="0",
                  parts_inventory_adjust="0", parts_allowance="0", purchase_discounts="0")
    def token(response):
        assert response.status_code == 200
        return re.search(r'name="review_token" value="([^"]+)"', response.get_data(as_text=True))[1]
    def apply_actual(review):
        return c.post(path, data=dict(action="apply", confirm="yes", review_token=token(review)))
    partial = c.post(path, data=dict(actual, purchase_discounts=""))
    assert b"Needs Review" in partial.data
    assert apply_actual(partial).status_code == 302
    with app.app_context():
        v = comparison_view(1, period, clock)
        assert v["actual_status"] == "needs_review" and v["coverage"] == 10
        assert all(row["variance"] is None for row in v["rows"])
        assert v["actual"]["basis"]["purchase_discounts"] is None
    review = c.post(path, data=actual)
    assert b"Reconciled" in review.data and b"11 of 11 Measures Available" in review.data
    assert apply_actual(review).status_code == 302
    assert apply_actual(review).status_code == 409
    with app.app_context():
        v = comparison_view(1, period, clock)
        assert v["actual_status"] == "reconciled"
        rows = {r["key"]:r for r in v["rows"]}
        assert rows["sold_frh"]["actual"] == 10 and rows["sold_frh"]["variance"] == 2
        assert rows["effective_labor_rate"]["actual"] == 150 and rows["effective_labor_rate"]["variance"] == 10
        assert rows["labor_margin"]["actual"] == 50 and rows["labor_margin"]["variance"] == 5
        assert rows["parts_to_labor_ratio"]["variance"] == Decimal("-0.1")
        assert rows["unapplied_time_cost"]["variance"] == 25
        assert len(revisions(1, period, 'actual')) == 2
        assert len(revisions(1, period, 'forecast')) == 1
        assert db.session.get(StoreForecastInputs, 1).version == 1
        financial_gross = FinancialForecast.query.one().total_gross
        assert financial_gross > 0
    page = c.get("/monthly_forecast?period=2026-12")
    assert page.status_code == 200 and b"11/11 Measures" in page.data and b"December final detail" in page.data
    assert b"Final Source Basis" in page.data and b"Review Final Inputs" in page.data
    assert b"Final operating inputs reconciled (11 of 11 measures)" in c.get("/manage/store-setup?month=2027-01").data
    # Another report can be recorded, but a mismatch cannot be verified.
    different = c.post(path, data=dict(actual, other_ro_gross="101"))
    assert b"Needs Review" in different.data
    assert apply_actual(different).status_code == 302
    review = c.post(path, data=actual)
    with app.app_context():
        WorkLog.query.one().flat_rate_hours = 11
        db.session.commit()
        assert FinancialForecast.query.one().total_gross == financial_gross
        v = comparison_view(1, period, clock)
        assert v["actual_status"] == "source_changed"
        assert all(row["variance"] is None for row in v["rows"])
    assert apply_actual(review).status_code == 409


def test_additive_local_evidence_upgrade_backs_up_existing_data(app):
    import sqlite3
    from pathlib import Path
    from models import FinancialPeriodEvidence, FinancialForecast
    from scripts.upgrade_local_forecast_history import install
    with app.app_context():
        db.session.add(FinancialForecast(store_id=1, year=2027, month=1, total_gross=1234))
        db.session.commit()
        path = Path(db.engine.url.database)
        FinancialPeriodEvidence.__table__.drop(db.engine)
        db.session.remove()
    with pytest.raises(ValueError, match="Expected store not found"):
        install(path, "wrong store")
    assert not list(path.parent.glob("*.bak"))
    install(path, "Store 1")
    backups = list(path.parent.glob("*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT total_gross FROM financial_forecast").fetchone()[0] == 1234
        assert not backup.execute("SELECT name FROM sqlite_master WHERE name='financial_period_evidence'").fetchone()
    with app.app_context():
        assert FinancialPeriodEvidence.query.count() == 0
        assert FinancialForecast.query.one().total_gross == 1234
    install(path, "Store 1")
    assert len(list(path.parent.glob("*.bak"))) == 1
