"""Read-only setup readiness for a store and operating month.

This is operational evidence readiness, not approval of True Potential, DPO
authority, or a management decision. No new status tables are required.
"""
import calendar
import math
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import inspect

from extensions import db
from models import (ASM, FinancialForecast, FinancialInputs, ScheduleEntry,
                    StoreForecastInputs, Team, TeamMember, User)
from services.forecast_inputs import FIELDS
from services.setup_review import last_receipt, evidence_fingerprint, is_reviewed
from services.month_closeout import closeout_status, closeout_period, KINDS

STEPS = (
    ("store", "Initial Store Setup", "onboarding.bulk_roster_setup", "onboarding.manage"),
    ("people", "Technicians and Teams", "onboarding.review_people", "teams.manage"),
    ("dpo", "Daily Production Objectives", "onboarding.review_dpo", "teams.manage"),
    ("schedule", "Technician Work Schedules", "onboarding.review_schedule", "schedule.manage"),
    ("forecast", "Monthly Forecast", "finance.dashboard", "finance.view"),
    ("route", "Route Sheet", "onboarding.month_closeout", "routesheet.edit"),
    ("hours", "Technician Hours", "onboarding.month_closeout", "worklog.manage"),
    ("metrics", "Month-End Metrics", "onboarding.month_closeout", "manage.view"),
    ("review", "Launch Review", "onboarding.store_setup", "onboarding.manage"),
)
STEP_ENDPOINTS = {
    "store": {"onboarding.bulk_roster_setup", "onboarding.team_upload", "onboarding.review_setup", "users.list_users", "users.create_user", "users.edit_user"},
    "people": {"onboarding.review_people", "teams.teams", "teams.team_members", "teams.view_asms",
               "teams.new_team", "teams.edit_team", "teams.new_team_member", "teams.edit_team_member",
               "teams.create_asm", "teams.edit_asm"},
    "dpo": {"onboarding.review_dpo", "onboarding.bulk_dpo"},
    "schedule": {"onboarding.review_schedule", "onboarding.bulk_schedule", "schedule.generate_schedule", "schedule.team_schedules",
                 "schedule.schedules", "schedule.schedule_calendar", "schedule.new_schedule_entry",
                 "schedule.edit_schedule_entry", "schedule.create_edit_schedule_entry_combined",
                 "schedule.new_team_schedule", "schedule.edit_team_schedule"},
    "forecast": {"finance.dashboard", "finance.monthly_forecast"},
    "route": {"routesheet.cdk_audit_upload", "routesheet.view_sheet"},
    "hours": {"reconciliation.reconcile_logs", "worklog.work_logs", "worklog.new_work_log", "worklog.edit_work_log"},
    "metrics": {"main.input_metrics", "finance.final_operating_inputs"},
}


def operating_today():
    return datetime.now(ZoneInfo("America/Los_Angeles")).date()


def month_bounds(month):
    return month.replace(day=1), month.replace(day=calendar.monthrange(month.year, month.month)[1])


def parse_month(value):
    if not value:
        return operating_today().replace(day=1)
    try:
        if len(value) != 7:
            raise ValueError
        month = date.fromisoformat(value + "-01")
        if not 1900 <= month.year <= 2100:
            raise ValueError
        return month
    except (ValueError, TypeError):
        raise ValueError("Choose a valid operating month.") from None



def default_setup_month():
    return (operating_today().replace(day=28) + timedelta(days=4)).replace(day=1)


def requested_setup_month():
    """Remember the selected month for this signed-in user and store."""
    from flask import request, session
    from flask_login import current_user
    raw = request.args.get("month")
    if raw is None:
        saved = session.get("store_setup_period")
        if (isinstance(saved, list) and len(saved) == 3 and
                saved[:2] == [current_user.get_id(), current_user.store_id]):
            raw = saved[2]
    month = parse_month(raw) if raw is not None else default_setup_month()
    session["store_setup_period"] = [current_user.get_id(), current_user.store_id, month.strftime("%Y-%m")]
    return month


def active_roster(store_id, *, lock=False):
    query = TeamMember.query.join(Team).filter(
        Team.store_id == store_id, TeamMember.retired_at.is_(None)
    ).order_by(TeamMember.id)
    return (query.with_for_update(of=TeamMember) if lock else query).all()


def finite(value):
    return value is not None and math.isfinite(value)


def roster_numbers_valid(rows, attribute):
    numbers = [str(getattr(row, attribute) or "").strip() for row in rows]
    return bool(numbers) and all(numbers) and len(set(numbers)) == len(numbers)


def valid_shift(row):
    if row.schedule_type in {"PTO", "TRAINING", "HOLIDAY", "VACATION", "SICK", "OFF"}:
        return True
    if row.schedule_type != "WORK" or not row.start_time or not row.end_time or row.start_time >= row.end_time:
        return False
    if row.lunch_start is None and row.lunch_end is None:
        return True
    return bool(row.lunch_start and row.lunch_end and
                row.start_time <= row.lunch_start < row.lunch_end <= row.end_time)


def governed_coverage(store_id, members, start, end):
    """Only count verified, exact-scope, nonoverlapping effective-date coverage."""
    from mi_v5.models.managed_store import ManagedStore as CanonicalStore
    from mi_v5.models.department import Department
    from mi_v5.models.technician_dpo import TechnicianDPORecord

    tables = set(inspect(db.engine).get_table_names())
    if not {"managed_stores", "departments", "technician_dpo_records"} <= tables:
        return 0
    scopes = CanonicalStore.query.filter_by(external_reference=f"legacy_managed_store:{store_id}").all()
    if len(scopes) != 1:
        return 0
    scope = scopes[0]
    if scope.status != "active" or scope.retired_at is not None:
        return 0
    departments = Department.query.filter_by(enterprise_id=scope.enterprise_id,
        managed_store_id=scope.id, department_type="service", status="active", retired_at=None).all()
    if len(departments) != 1:
        return 0
    department = departments[0]
    rows = TechnicianDPORecord.query.filter_by(enterprise_id=scope.enterprise_id,
        managed_store_id=scope.id, department_id=department.id).filter(
        TechnicianDPORecord.legacy_team_member_id.in_([m.id for m in members]),
        TechnicianDPORecord.effective_from <= end,
        db.or_(TechnicianDPORecord.effective_to.is_(None), TechnicianDPORecord.effective_to >= start)
    ).all()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.legacy_team_member_id].append(row)
    count = 0
    for member in members:
        day = start
        while day <= end:
            applicable = [r for r in grouped[member.id] if r.effective_from <= day and
                          (r.effective_to is None or r.effective_to >= day)]
            if len(applicable) != 1:
                break
            r = applicable[0]
            if (r.authority_status != "verified" or not r.authorized_by_id
                    or not (r.authorization_reason or "").strip()
                    or not finite(r.dpo_value) or r.dpo_value <= 0):
                break
            day += timedelta(days=1)
        if day > end:
            count += 1
    return count


def setup_steps(store, month):
    start, end = month_bounds(month)
    today = operating_today()
    members = active_roster(store.id)
    member_ids = [m.id for m in members]
    advisors = ASM.query.filter_by(store_id=store.id).all()
    team_count = Team.query.filter_by(store_id=store.id).count()
    owner_count = User.query.filter_by(store_id=store.id).count()
    info = FinancialInputs.query.join(User).filter(User.store_id == store.id).all()
    info_ok = any(f.bays_with_lifts is not None and f.bays_with_lifts >= 0 and
                  f.bays_without_lifts is not None and f.bays_without_lifts >= 0 and
                  f.bays_with_lifts + f.bays_without_lifts > 0 for f in info)
    roster_identity_ok = bool(team_count and roster_numbers_valid(members, "tech_number") and
                              roster_numbers_valid(advisors, "asm_number"))
    levels = sum(bool((m.tech_level or "").strip()) for m in members)
    roster_ok = bool(roster_identity_ok and levels == len(members))
    authorized = governed_coverage(store.id, members, start, end)
    receipt = last_receipt(store.id, month.strftime("%Y-%m"))
    planned = sum(finite(value) and value > 0 for member in members for value in
                  [member.calculated_dpo if member.dpo_calculation_mode == "calculated"
                   else member.daily_production_objective])
    planning_ok = bool(members and planned == len(members))
    planning_matches = planning_ok
    if receipt:
        from services.initial_roster import review_dpo_values
        source = {r["number"]: r for r in receipt["plan"] if r["kind"] == "TECH"}
        targets = [review_dpo_values(member, source.get(str(member.tech_number or "").strip())) for member in members]
        planning_ok = bool(members and all(t["recommended"] is not None and t["recommended"] > 0 for t in targets))
        planning_matches = planning_ok and all(t["saved"] == t["recommended"] for t in targets)
    shifts = ScheduleEntry.query.join(TeamMember).join(Team).filter(
        Team.store_id == store.id, ScheduleEntry.date.between(start, end)).all()
    active_shifts = [s for s in shifts if s.team_member_id in member_ids]
    covered = {s.team_member_id for s in active_shifts if valid_shift(s)}
    duplicates = Counter((s.team_member_id, s.date) for s in active_shifts)
    work_shifts = sum(s.schedule_type == "WORK" for s in active_shifts)
    schedule_ok = bool(members and work_shifts and len(covered) == len(members) and
                       all(valid_shift(s) for s in active_shifts) and
                       all(n == 1 for n in duplicates.values()))
    shared = db.session.get(StoreForecastInputs, store.id)
    forecast = FinancialForecast.query.filter_by(store_id=store.id, year=start.year, month=start.month).first()
    forecast_ok = bool(shared and all(finite(shared.values.get(k)) for k in FIELDS[:4]) and
                       forecast and finite(forecast.expected_frh) and forecast.expected_frh > 0 and
                       all(finite(getattr(forecast, k)) for k in ("labor_gross", "parts_gross", "other_gross", "total_gross")))
    # For the current editable month, re-check that the saved planning FRH
    # still agrees with the existing forecast calculation, without changing it.
    if forecast_ok and start >= today.replace(day=1):
        source_values = [(s.team_member.calculated_dpo if
                          s.team_member.dpo_calculation_mode == "calculated" else
                          s.team_member.daily_production_objective)
                         for s in shifts if s.schedule_type == "WORK"]
        forecast_ok = all(finite(v) for v in source_values) and math.isclose(
            forecast.expected_frh, sum(source_values), abs_tol=.01)
    checks = [
        (bool(store.name.strip() and store.is_active and owner_count and info_ok and roster_identity_ok), bool(owner_count or members),
         ("Store access and bay counts on file. " if info_ok else "Confirm store access and bay counts. ") +
         ("Roster identities are populated. Review imported DPO and schedules below." if roster_identity_ok else "Load the initial roster CSV.")),
        (roster_ok, bool(team_count or members or advisors), f"{team_count} teams · {len(members)} active technicians · {len(advisors)} advisors. "
         f"{levels} of {len(members)} technician levels recorded. Unique DMS numbers and technician levels required."),
        (planning_ok, bool(members), f"{planned} of {len(members)} technicians have positive saved planning DPOs. "
         f"V5 authority separately: {authorized} of {len(members)} verified for this month."),
        (schedule_ok, bool(shifts), f"{work_shifts} active technician work shifts · {len(covered)} of {len(members)} technicians have valid entries. Confirm the pattern and exceptions."),
        (forecast_ok and schedule_ok, bool(shared or forecast), "Saved planning forecast and shared inputs on file." if forecast_ok else "Save or refresh the monthly forecast after schedules are loaded."),
    ]
    inputs = dict(people=roster_ok, dpo=planning_ok, schedule=schedule_ok)
    fingerprints = {}
    if receipt:
        for index, kind in enumerate(("people", "dpo", "schedule"), 1):
            fingerprint = evidence_fingerprint(receipt, kind, members, advisors, active_shifts)
            fingerprints[kind] = fingerprint
            ready, partial, detail = checks[index]
            confirmed = ready and (kind != "dpo" or planning_matches) and is_reviewed(store.id, month.strftime("%Y-%m"), kind, fingerprint)
            if ready and not confirmed:
                detail += " Ready for manager validation."
            checks[index] = (confirmed, partial or ready, detail)
    # Forecast only becomes complete when both inputs are validated.
    if not checks[2][0] or not checks[3][0]:
        checks[4] = (False, checks[4][1], "Validate Step 3 DPO and Step 4 schedules before saving the forecast.")
    complete = all(check[0] for check in checks)
    closeout = {kind: closeout_status(store.id, month, kind, today) for kind in KINDS}
    for kind in KINDS:
        status, detail = closeout[kind]
        if kind == "metrics" and status == "complete":
            from services.financial_period_evidence import evidence_ready, revisions, verified_payload, final_sources, actual_status
            if evidence_ready():
                prior, _ = closeout_period(month)
                records = revisions(store.id, prior, "actual")
                payload = verified_payload(records[-1]) if records else None
                gross_source, hours_source = final_sources(store.id, prior, today)
                state = actual_status(payload, gross_source, hours_source)
                if state == "reconciled":
                    detail += " Final operating inputs reconciled (11 of 11 measures)."
                else:
                    detail += " Final operating inputs still need review."
            else:
                detail += " Install the financial evidence upgrade to record final operating inputs."
        checks.append((status == "complete", status == "review", detail))
    checks.append((complete, any(check[0] for check in checks[:5]),
                   "Operating plan ready. Complete the prior-month closeout when due; MI authority and True Potential remain separate." if complete else "Complete the operating plan before launch. Prior-month closeout is tracked separately."))
    return [dict(key=step[0], title=step[1], endpoint=step[2], capability=step[3],
                 status=closeout[step[0]][0] if step[0] in closeout else
                        "complete" if check[0] else "review" if check[1] else "pending", detail=check[2],
                 input_valid=inputs.get(step[0], check[0]), fingerprint=fingerprints.get(step[0]))
            for step, check in zip(STEPS, checks)]


def step_url(key, month_key):
    """Resolve an actual next page when permitted, otherwise show its checklist row."""
    from flask import url_for
    from utils.permissions import can
    step = next(step for step in STEPS if step[0] == key)
    month = parse_month(month_key)
    month_key = month.strftime("%Y-%m")
    fallback = url_for("onboarding.store_setup", month=month_key, _anchor=key)
    if not can(step[3]) or key == "review":
        return fallback
    if key == "store" and not (can("teams.manage") and can("schedule.manage")):
        return fallback
    if key == "forecast" and month < operating_today().replace(day=1):
        return fallback
    if key in KINDS:
        if operating_today() < closeout_period(month)[1]:
            return fallback
        return url_for(step[2], kind=key, month=month_key)
    return url_for(step[2], setup=1, month=month_key)
