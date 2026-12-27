"""Store-scoped, CSRF-protected setup CSV review endpoints."""
import csv
import hashlib
import io
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from flask import abort, current_app, flash, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import ManagedStore, ScheduleEntry
from services.setup_csv import (DPO_FIELDS, SCHEDULE_FIELDS, apply_schedule_plan,
                                dpo_plan, read_csv, schedule_plan)
from services.store_setup import active_roster, month_bounds, operating_today, parse_month, step_url, requested_setup_month
from utils.permissions import require_capability


def _store():
    if current_user.is_operator:
        abort(403)
    store = db.session.get(ManagedStore, current_user.store_id)
    if not store or not store.is_active:
        abort(403)
    return store


def _period():
    try:
        return requested_setup_month()
    except ValueError as exc:
        abort(400, str(exc))


def _folder():
    folder = Path(current_app.instance_path) / "setup-csv-previews"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _path(identifier):
    return _folder() / f"{identifier}.json"


def _save_review(kind, review):
    identifier = uuid4().hex
    path = _path(identifier)
    # Immutable per-review file, not a session-cookie payload.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump(review, stream, allow_nan=False)
    previous = session.get(f"setup_{kind}_preview")
    session[f"setup_{kind}_preview"] = identifier
    if previous:
        _path(previous).unlink(missing_ok=True)
    return identifier


def _csv_response(header, rows, filename):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(header)
    writer.writerows(rows)
    response = make_response(stream.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _template(kind, store, month):
    members = active_roster(store.id)
    if kind == "dpo":
        return _csv_response(DPO_FIELDS, [
            (m.tech_number, m.calculated_dpo if m.dpo_calculation_mode == "calculated" else
             m.daily_production_objective, "") for m in members], "dpo-template.csv")
    start, end = month_bounds(month)
    start = max(start, operating_today())
    rows = []
    for m in members:
        work = ScheduleEntry.query.filter_by(team_member_id=m.id, schedule_type="WORK").filter(
            ScheduleEntry.date.between(start, end)).order_by(ScheduleEntry.date).all()
        if not work:
            rows.append((m.tech_number, "", "", "", "", ""))
        else:
            for s in work:
                rows.append((m.tech_number, s.date.isoformat(), *(
                    v.strftime("%H:%M") if v else "" for v in
                    (s.start_time, s.end_time, s.lunch_start, s.lunch_end))))
    return _csv_response(SCHEDULE_FIELDS, rows, "schedule-template.csv")


def _make_plan(kind, store_id, rows, month, effective, lock=False):
    if kind == "dpo":
        return dpo_plan(store_id, rows, date.fromisoformat(effective), month)
    return schedule_plan(store_id, rows, month, lock=lock)


def _import_page(kind):
    store = _store()
    month = _period()
    month_key = month.strftime("%Y-%m")
    form = FlaskForm()
    endpoint = "onboarding.bulk_" + kind
    if request.method == "GET" and request.args.get("download") == "template":
        return _template(kind, store, month)
    review = None
    identifier = None
    default_effective = max(month, operating_today()).isoformat()
    if request.method == "POST":
        if not form.validate_on_submit():
            abort(400, "Reload before submitting the setup file.")
        if request.form.get("action") == "apply":
            identifier = session.get(f"setup_{kind}_preview")
            if not identifier or identifier != request.form.get("preview_id"):
                abort(409, "Preview the CSV again.")
            try:
                review = json.loads(_path(identifier).read_text(encoding="utf-8"))
            except FileNotFoundError:
                abort(409, "Preview no longer exists. Upload again.")
            if (review["store_id"] != store.id or review["user_id"] != current_user.get_id()
                    or review["month"] != month_key or review["kind"] != kind):
                abort(403)
            if request.form.get("confirm") != "yes":
                abort(400, "Explicit review confirmation is required.")
            try:
                plan = _make_plan(kind, store.id, review["rows"], month, review["effective"], lock=True)
                if plan != review["plan"]:
                    raise ValueError("Source data changed since preview. Upload the CSV again.")
                if kind == "schedule":
                    apply_schedule_plan(plan, db)
                    db.session.commit()
                else:
                    # This is a reviewed proposal for the existing authority gate,
                    # not an authorized record and not a legacy planning mutation.
                    draft = dict(review, status="reviewed_proposal_not_authorized",
                                 reviewed_at=datetime.now(timezone.utc).isoformat(),
                                 effective_from=review["effective"], effective_to=None,
                                 approvals=[dict(legacy_team_member_id=row["member_id"],
                                     approved_value=row["proposed_dpo"], reason=row["reason"])
                                     for row in plan])
                    output = make_response(json.dumps(draft, indent=2))
                    output.headers["Content-Type"] = "application/json"
                    output.headers["Content-Disposition"] = 'attachment; filename="dpo-reviewed-proposal.json"'
                    _path(identifier).unlink(missing_ok=True)
                    session.pop(f"setup_{kind}_preview", None)
                    return output
            except (ValueError, SQLAlchemyError) as exc:
                db.session.rollback()
                if isinstance(exc, SQLAlchemyError):
                    current_app.logger.exception("Schedule import failed")
                    flash("No rows saved. Preview and retry.", "danger")
                else:
                    flash(str(exc), "danger")
                return redirect(url_for(endpoint, month=month_key))
            _path(identifier).unlink(missing_ok=True)
            session.pop(f"setup_{kind}_preview", None)
            counts = {action: sum(row["action"] == action for row in plan)
                      for action in ("Add", "Update", "Unchanged", "Protected")}
            flash(f"Schedule review saved: {counts['Add']} added, {counts['Update']} updated, "
                  f"{counts['Unchanged']} unchanged, {counts['Protected']} protected.", "success")
            if request.form.get("continue") == "yes":
                return redirect(step_url("forecast", month_key))
            return redirect(url_for("onboarding.store_setup", month=month_key, _anchor="schedule"))
        else:
            previous = session.pop(f"setup_{kind}_preview", None)
            if previous:
                _path(previous).unlink(missing_ok=True)
            try:
                file = request.files.get("csv_file")
                if not file or not file.filename.lower().endswith(".csv"):
                    raise ValueError("Choose a CSV file.")
                raw = file.stream.read(2_000_001)
                rows = read_csv(raw, DPO_FIELDS if kind == "dpo" else SCHEDULE_FIELDS)
                effective = request.form.get("effective_from", "") if kind == "dpo" else None
                plan = _make_plan(kind, store.id, rows, month, effective)
                review = dict(store_id=store.id, user_id=current_user.get_id(), kind=kind,
                              month=month_key, effective=effective, rows=rows, plan=plan,
                              sha256=hashlib.sha256(raw).hexdigest())
                identifier = _save_review(kind, review)
            except (ValueError, csv.Error) as exc:
                review = None
                flash(str(exc), "danger")
    return render_template("setup_csv.html", title="Bulk DPO Review" if kind == "dpo" else "Bulk Schedule Import",
                           kind=kind, store=store, month=month, month_key=month_key, form=form,
                           review=review, identifier=identifier, default_effective=default_effective,
                           endpoint=endpoint)


def register_setup_imports(blueprint):
    @blueprint.route("/manage/store-setup/dpo", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("teams.manage")
    def bulk_dpo():
        return _import_page("dpo")

    @blueprint.route("/manage/store-setup/schedule", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    @require_capability("schedule.manage")
    def bulk_schedule():
        return _import_page("schedule")
