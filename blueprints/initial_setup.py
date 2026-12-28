"""One-file initialization and read-only review screens for Store Setup."""
import csv
import hashlib
import json
from collections import Counter, defaultdict

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import ASM, ScheduleEntry, Team, TeamMember
from services.initial_roster import (FIELDS, WEEKDAYS, apply_roster_plan, planning_value,
                                     read_roster_csv, roster_plan, review_dpo_values, initial_from_source)
from services.store_setup import active_roster, governed_coverage, month_bounds, operating_today, setup_steps, valid_shift, step_url
from utils.permissions import require_capability
from services.setup_review import last_receipt, write_receipt, record_review, database_scope


def _template_rows(store, month):
    """Prefill saved identities and planning inputs; never invent a work pattern."""
    start, end = month_bounds(month)
    members = TeamMember.query.join(Team).filter(Team.store_id == store.id).order_by(TeamMember.name).all()
    advisors = ASM.query.filter_by(store_id=store.id).order_by(ASM.name).all()
    receipt = last_receipt(store.id, month.strftime("%Y-%m"))
    source = {r["number"]: r for r in receipt["plan"] if r["kind"] == "TECH"} if receipt else {}
    rows = []
    for m in advisors:
        if m.team.store_id == store.id:
            rows.append(("ASM", m.name, m.asm_number, m.team.name, "", "", "", "", "", "", "", "", "", ""))
    for m in members:
        dates = ScheduleEntry.query.filter_by(team_member_id=m.id, schedule_type="WORK").filter(
            ScheduleEntry.date.between(start, end)).all()
        signatures = {(s.start_time, s.end_time, s.lunch_start, s.lunch_end) for s in dates}
        # Only infer a pattern if all observed monthly shifts agree on times.
        if dates and len(signatures) == 1 and all(valid_shift(s) for s in dates):
            days = ";".join(WEEKDAYS[d] for d in sorted({s.date.weekday() for s in dates}))
            times = [v.strftime("%H:%M") if v else "" for v in next(iter(signatures))]
        else:
            days, times = "", [""] * 4
        if m.retired_at:
            days, times = "", [""] * 4
        hours = m.hist_frh_total if m.hist_days_in_period == 50 and not (m.hist_training_days or 0) else ""
        days_off = m.hist_vacation_days if hours != "" and hours is not None else ""
        if days_off is None:
            hours = days_off = ""
        rows.append(("Tech", m.name, m.tech_number, m.team.name, m.tech_level or "", hours,
                     days_off, days, *times, m.retired_at.date().isoformat() if m.retired_at else "",
                     (initial_from_source(source[str(m.tech_number or "").strip()]) if str(m.tech_number or "").strip() in source else planning_value(m)) if not m.retired_at else ""))
    return rows


def register_initial_setup(blueprint):
    # Shared preview storage helpers. Import at registration time, after these
    # functions have been defined in setup_imports.
    from blueprints.setup_imports import _csv_response, _path, _period, _save_review, _store

    @blueprint.route("/manage/store-setup/initial-roster", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("teams.manage")
    @require_capability("schedule.manage")
    def bulk_roster_setup():
        store = _store()
        month = _period()
        month_key = month.strftime("%Y-%m")
        form = FlaskForm()
        endpoint = "onboarding.bulk_roster_setup"
        if request.method == "GET" and request.args.get("download") == "template":
            return _csv_response(FIELDS, _template_rows(store, month), "initial-store-roster.csv")
        review, identifier = None, None
        if request.method == "POST":
            if not form.validate_on_submit():
                abort(400, "Reload before submitting the roster.")
            if request.form.get("action") == "apply":
                identifier = session.get("setup_initial_preview")
                if not identifier or identifier != request.form.get("preview_id"):
                    abort(409, "Preview the roster before applying it.")
                try:
                    review = json.loads(_path(identifier).read_text(encoding="utf-8"))
                except FileNotFoundError:
                    abort(409, "Preview no longer exists. Upload again.")
                if (review["store_id"] != store.id or review["user_id"] != current_user.get_id()
                        or review["kind"] != "initial" or review["month"] != month_key
                        or review.get("database_scope") != database_scope()):
                    abort(403)
                if request.form.get("confirm") != "yes":
                    abort(400, "Explicit review confirmation is required.")
                try:
                    plan = roster_plan(store.id, review["rows"], month, lock=True)
                    if plan != review["plan"]:
                        raise ValueError("Roster, DPO inputs or schedule changed since preview. Upload again.")
                    counts = apply_roster_plan(store.id, plan, review["sha256"])
                    db.session.commit()
                except (ValueError, SQLAlchemyError) as exc:
                    db.session.rollback()
                    if isinstance(exc, SQLAlchemyError):
                        current_app.logger.exception("Initial roster save failed")
                        flash("No changes were saved. Preview the roster and retry.", "danger")
                    else:
                        flash(str(exc), "danger")
                    return redirect(url_for(endpoint, month=month_key))
                # Local source receipt is supplementary, not a canonical DPO record.
                try:
                    write_receipt(review, identifier, counts)
                except OSError:
                    current_app.logger.exception("Initial roster saved but source receipt could not be written")
                    flash("Roster data was saved, but its local source receipt could not be written.", "warning")
                _path(identifier).unlink(missing_ok=True)
                session.pop("setup_initial_preview", None)
                flash(f"Initial roster applied for {month:%B %Y}: {counts['dpo_covered']} of {counts['technicians']} "
                      f"CSV technicians have a saved planning DPO; {counts['schedule_covered']} have "
                      f"{counts['work_entries']} verified work shifts in the selected month. "
                      f"{counts['people']} people added, {counts['teams_changed']} team assignments updated; "
                      f"{counts['shifts']} schedule entries added, {counts['updated_shifts']} updated, "
                      f"{counts['removed_shifts']} removed, {counts['protected']} exceptions protected.", "success")
                if counts["dpo_covered"] != counts["technicians"] or counts["schedule_covered"] != counts["technicians"]:
                    flash("Some CSV technicians do not have a positive DPO or work schedule. Review the missing inputs before forecasting.", "warning")
                omitted = len(active_roster(store.id)) - counts["technicians"]
                if omitted > 0:
                    flash(f"{omitted} existing active technicians were not in the CSV. Review their employment status or include them in the roster; no one was automatically retired.", "warning")
                return redirect(url_for("onboarding.review_people", month=month_key))
            previous = session.pop("setup_initial_preview", None)
            if previous:
                _path(previous).unlink(missing_ok=True)
            try:
                file = request.files.get("csv_file")
                if not file or not file.filename.lower().endswith(".csv"):
                    raise ValueError("Choose the initial roster CSV file.")
                raw = file.stream.read(2_000_001)
                rows = read_roster_csv(raw)
                plan = roster_plan(store.id, rows, month)
                review = dict(kind="initial", store_id=store.id, user_id=current_user.get_id(),
                              month=month_key, rows=rows, plan=plan, sha256=hashlib.sha256(raw).hexdigest(),
                              database_scope=database_scope())
                identifier = _save_review("initial", review)
            except (ValueError, csv.Error) as exc:
                review, identifier = None, None
                flash(str(exc), "danger")
        return render_template("initial_roster.html", title="Initial Store Setup", store=store,
                               month=month, month_key=month_key, form=form, review=review, identifier=identifier,
                               receipt=last_receipt(store.id, month_key), weekdays=WEEKDAYS)

    def review_page(kind):
        store = _store()
        month = _period()
        month_key = month.strftime("%Y-%m")
        start, end = month_bounds(month)
        locking_dpo = request.method == "POST" and kind == "dpo"
        if locking_dpo:
            if db.engine.dialect.name == "sqlite":
                db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            from models import ManagedStore
            ManagedStore.query.filter_by(id=store.id).with_for_update().one()
        members = active_roster(store.id, lock=locking_dpo)
        advisors = ASM.query.filter_by(store_id=store.id).order_by(ASM.name).all()
        receipt = last_receipt(store.id, month_key)
        source = {(r["kind"], r["number"]): r for r in receipt["plan"]} if receipt else {}
        shifts = ScheduleEntry.query.join(TeamMember).join(Team).filter(
            Team.store_id == store.id, ScheduleEntry.date.between(start, end)).order_by(ScheduleEntry.date).all()
        by_member = defaultdict(list)
        for shift in shifts:
            by_member[shift.team_member_id].append(shift)
        rows = []
        for m in members:
            person_source = source.get(("TECH", str(m.tech_number or "").strip()))
            records = by_member[m.id]
            work = [row for row in records if row.schedule_type == "WORK"]
            exceptions = Counter(row.schedule_type for row in records if row.schedule_type != "WORK")
            patterns = sorted({f"{s.start_time:%H:%M}–{s.end_time:%H:%M}" if s.start_time and s.end_time else "Missing times" for s in work})
            duplicate = len({s.date for s in records}) != len(records)
            dpo_values = review_dpo_values(m, person_source)
            planned = dpo_values["saved"]
            shift_by_date = {s.date.isoformat(): s for s in records}
            differences = set()
            if person_source and person_source["pattern"]:
                pattern = person_source["pattern"]
                # Compare actual saved dates against the CSV, including additional
                # weekday work added during a one-off correction.
                for proposed in person_source["shifts"]:
                    saved = shift_by_date.get(proposed["date"])
                    if proposed["action"] == "Remove":
                        if saved and saved.schedule_type == "WORK":
                            differences.add(proposed["date"])
                    elif proposed["action"] == "Protected":
                        continue
                    elif not saved:
                        differences.add(proposed["date"])
                    elif saved.schedule_type == "WORK" and (proposed["kind"] != "WORK" or any(
                            (getattr(saved, key).isoformat() if getattr(saved, key) else None) != value
                            for key, value in proposed["times"].items())):
                        differences.add(proposed["date"])
                if person_source["shifts"]:
                    first_source = min(proposed["date"] for proposed in person_source["shifts"])
                    for saved in work:
                        if saved.date.isoformat() >= first_source and saved.date.weekday() not in pattern["days"]:
                            differences.add(saved.date.isoformat())
            identity_diff = bool(person_source and (
                person_source["name"].casefold() != m.name.casefold() or person_source["team"] != m.team.name))
            level_diff = bool(person_source and person_source["level"] != (m.tech_level or "").strip())
            rows.append(dict(member=m, source=person_source, dpo=planned, dpo_values=dpo_values, source_diff=len(differences),
                identity_diff=identity_diff, level_diff=level_diff,
                dpo_valid=planned is not None and planned > 0,
                work=len(work), exceptions=dict(exceptions), patterns=patterns,
                working_days="; ".join(WEEKDAYS[d] for d in sorted({s.date.weekday() for s in work})),
                schedule_valid=bool(records and all(valid_shift(s) for s in records) and not duplicate)))
        steps = {step["key"]: step for step in setup_steps(store, month)}
        step = steps[kind]
        form = FlaskForm()
        following = {"people": "dpo", "dpo": "schedule", "schedule": "forecast"}[kind]
        if request.method == "POST":
            if not form.validate_on_submit() or request.form.get("confirm") != "yes":
                abort(400, "Explicit validation and a valid form are required.")
            if not receipt or not step["input_valid"] or not step["fingerprint"]:
                abort(409, "Saved inputs are not ready to validate.")
            if request.form.get("fingerprint") != step["fingerprint"]:
                abort(409, "Inputs changed since review. Reload and check them again.")
            try:
                if kind == "dpo":
                    # The leader confirms the rule's recommendation. Save only
                    # positive operational planning values, never canonical DPO.
                    for row in rows:
                        candidate = row["dpo_values"]["recommended"]
                        if candidate is None or candidate <= 0:
                            abort(409, "A technician is missing a positive planning DPO.")
                        if row["dpo_values"]["saved"] != candidate:
                            row["member"].daily_production_objective = candidate
                            row["member"].dpo_calculation_mode = "manual"
                    db.session.flush()
                    step = next(s for s in setup_steps(store, month) if s["key"] == kind)
                    db.session.commit()
                record_review(store.id, month_key, kind, step["fingerprint"], current_user.get_id())
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception("Planning DPO validation failed")
                flash("Planning DPOs could not be saved. Please try again.", "danger")
                return redirect(url_for(request.endpoint, month=month_key))
            except OSError:
                current_app.logger.exception("Setup validation receipt could not be saved")
                flash("Validation was not recorded. Please try again.", "danger")
                return redirect(url_for(request.endpoint, month=month_key))
            flash(f"{step['title']} validated.", "success")
            return redirect(step_url(following, month_key))
        return render_template("setup_validation.html", title=steps[kind]["title"], kind=kind, store=store,
            month=month, month_key=month_key, step=step, receipt=receipt, rows=rows, advisors=advisors,
            form=form, following=step_url(following, month_key), weekdays=WEEKDAYS,
            current_month_key=operating_today().strftime("%Y-%m"),
            teams=Team.query.filter_by(store_id=store.id).order_by(Team.name).all(),
            verified=governed_coverage(store.id, members, start, end) if kind == "dpo" else None)

    @blueprint.route("/manage/store-setup/review-people", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("teams.manage")
    def review_people():
        return review_page("people")

    @blueprint.route("/manage/store-setup/review-dpo", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("teams.manage")
    def review_dpo():
        return review_page("dpo")

    @blueprint.route("/manage/store-setup/review-schedules", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("schedule.manage")
    def review_schedule():
        return review_page("schedule")
