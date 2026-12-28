"""Review historical month-end evidence without replaying a snapshot into live operations."""
import csv
import hashlib
import json
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import DailyMetrics, ManagedStore, WorkLog
from services import store_setup
from services.month_closeout import KINDS, closeout_period, last_closeout, write_closeout, metrics_snapshot, metrics_match
from services.setup_review import database_scope, _atomic_json
from services.route_download import read_download, plan_fingerprint
from services.tech_hours_download import read_tech_hours, compare_tech_hours, comparison_fingerprint, hour_totals
from utils.permissions import can, require_capability

METRIC_FIELDS = (("labor_gross", "Labor Gross"), ("parts_gross", "Parts Gross"),
                 ("sublet_gross", "Sublet Gross"), ("cp_ros_mtd", "Customer Pay Repair Orders"))


def preview_path(identifier):
    return Path(current_app.instance_path) / "closeout-previews" / database_scope() / (identifier + ".json")


def parse_metrics():
    values = {}
    for key, label in METRIC_FIELDS:
        try:
            value = Decimal(request.form.get(key, ""))
            if not value.is_finite() or abs(value) >= Decimal("1e12"):
                raise ValueError
            if key == "cp_ros_mtd":
                if value < 0 or value != value.to_integral_value():
                    raise ValueError
                values[key] = int(value)
            else:
                if value != value.quantize(Decimal(".01")):
                    raise ValueError
                values[key] = str(value.quantize(Decimal(".01")))
        except (InvalidOperation, ValueError):
            raise ValueError(f"Enter a valid final {label} amount.") from None
    values["total_gross"] = str(sum(Decimal(values[k]) for k, _ in METRIC_FIELDS[:3]))
    return values


def inspect_source(store_id, kind, data, start, end):
    if kind == "route":
        invalid = [number for number, row in data.items() if row.get("skip")]
        counts = Counter(row["status"] for row in data.values() if not row.get("skip"))
        return dict(summary=f"{len(data):,} repair orders archived", counts=counts,
                    blocked=bool(invalid), invalid=invalid, warnings=sum(bool(r["issues"]) for r in data.values()))
    if kind == "hours":
        if not all(start <= date.fromisoformat(row["date"]) <= end for row in data):
            raise ValueError("The technician hours file contains booked dates outside the closeout period.")
        results, missing = compare_tech_hours(store_id, data, period=(start, end))
        counts = Counter(row["kind"] for row in results)
        return dict(summary=f"{len(data):,} bookings · {hour_totals(data)['sold']:,.2f} sold hours",
                    counts=counts, results=results, missing=missing,
                    blocked=any(row["kind"] not in ("missing", "match") for row in results),
                    fingerprint=comparison_fingerprint(results, missing))
    existing = metrics_snapshot(store_id, end)
    return dict(summary=f"Total gross ${Decimal(data['total_gross']):,.2f} · {data['cp_ros_mtd']:,} CP ROs",
                blocked=len(existing) > 1, existing=existing, fingerprint=plan_fingerprint(existing))


def register_month_closeout(bp):
    @bp.route("/manage/store-setup/closeout/<kind>", methods=["GET", "POST"])
    @login_required
    @require_capability("onboarding.manage")
    def month_closeout(kind):
        if kind not in KINDS:
            abort(404)
        title, capability = KINDS[kind]
        if current_user.is_operator or not can(capability):
            abort(403)
        store = db.session.get(ManagedStore, current_user.store_id)
        if store is None:
            abort(403)
        try:
            month = store_setup.requested_setup_month()
        except ValueError as exc:
            abort(400, str(exc))
        month_key = month.strftime("%Y-%m")
        start, end = closeout_period(month)
        today = store_setup.operating_today()
        form = FlaskForm()
        if today < end:
            if request.method == "POST":
                abort(409, "The reporting period has not ended.")
            return redirect(url_for("onboarding.store_setup", month=month_key, _anchor=kind))
        review = None
        details = None
        key = "month_closeout_preview"
        if request.method == "POST":
            if not form.validate_on_submit():
                abort(400)
            action = request.form.get("action")
            try:
                if action == "apply":
                    identifier = session.get(key)
                    if not identifier or identifier != request.form.get("preview_id") or request.form.get("confirm") != "yes":
                        abort(400)
                    path = preview_path(identifier)
                    try:
                        review = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        abort(409, "Preview the source again.")
                    if (review["store_id"], review["user_id"], review["kind"], review["period_end"]) != (
                            store.id, current_user.get_id(), kind, end.isoformat()):
                        abort(403)
                    # Serialize closeout applications on the store where supported.
                    db.session.query(ManagedStore).filter_by(id=store.id).with_for_update().one()
                    details = inspect_source(store.id, kind, review["data"], start, end)
                    if details["blocked"] or details.get("fingerprint") != review.get("fingerprint"):
                        db.session.rollback()
                        abort(409, "The source or Work Log changed. Preview it again.")
                    added = 0
                    if kind == "hours":
                        missing = details["missing"]
                        db.session.add_all([WorkLog(team_member_id=row["member_id"], date=date.fromisoformat(row["date"]),
                            ro_number=row["ro"], line_item=row["line"], actual_time=float(row["actual"]),
                            flat_rate_hours=float(row["sold"]),
                            notes=f"CDK RTH {review['sha256'][:16]} · CSV record {row['record']} · Seq {row['sequence'] or '—'}")
                            for row in missing])
                        db.session.flush()
                        final = inspect_source(store.id, kind, review["data"], start, end)
                        if any(row["kind"] != "match" for row in final["results"]):
                            db.session.rollback()
                            abort(409, "The Work Log could not be fully reconciled.")
                        added = len(missing)
                        db.session.commit()
                    if kind == "metrics":
                        rows = DailyMetrics.query.filter_by(store_id=store.id, date=end).all()
                        metric = rows[0] if rows else DailyMetrics(store_id=store.id, date=end)
                        if not rows:
                            db.session.add(metric)
                        for field, value in review["data"].items():
                            setattr(metric, field, int(value) if field == "cp_ros_mtd" else float(value))
                        db.session.flush()
                        if not metrics_match(review["data"], metrics_snapshot(store.id, end)):
                            db.session.rollback()
                            abort(409, "The final metrics could not be verified.")
                        db.session.commit()
                    write_closeout(review, today, details["summary"], worklog_rows_added=added,
                                   previous_metrics=details.get("existing"))
                    path.unlink(missing_ok=True)
                    session.pop(key, None)
                    flash(f"{start:%B} {title} closeout recorded.", "success")
                    return redirect(url_for("onboarding.store_setup", month=month_key, _anchor=kind))
                if action != "preview":
                    abort(400)
                if kind == "metrics":
                    data = parse_metrics()
                    name = request.form.get("source_reference", "").strip()
                    if not name or len(name) > 160:
                        raise ValueError("Enter the source report reference.")
                    raw = json.dumps([name, data], sort_keys=True).encode()
                else:
                    file = request.files.get("source_file")
                    if not file or not file.filename.lower().endswith(".csv"):
                        raise ValueError("Choose the final CDK CSV export.")
                    raw = file.stream.read(5_000_001)
                    if len(raw) > 5_000_000:
                        raise ValueError("Choose a CSV under 5 MB.")
                    name = Path(file.filename.replace(chr(92), "/")).name
                    data = read_download(raw, hide_customer=True) if kind == "route" else read_tech_hours(raw)
                details = inspect_source(store.id, kind, data, start, end)
                identifier = uuid4().hex
                review = dict(id=identifier, store_id=store.id, user_id=current_user.get_id(), kind=kind,
                    period_start=start.isoformat(), period_end=end.isoformat(), name=name,
                    sha256=hashlib.sha256(raw).hexdigest(), data=data, fingerprint=details.get("fingerprint"))
                _atomic_json(preview_path(identifier), review)
                prior = session.get(key)
                session[key] = identifier
                if prior:
                    preview_path(prior).unlink(missing_ok=True)
            except (ValueError, csv.Error) as exc:
                flash(str(exc), "warning")
                review = details = None
            except (SQLAlchemyError, OSError):
                db.session.rollback()
                current_app.logger.exception("Month-end closeout failed")
                flash("Closeout receipt was not saved. Preview again; any data already saved will be shown in the new review.", "warning")
                review = details = None
        return render_template("month_closeout.html", title=title, store=store, month=month,
            month_key=month_key, start=start, end=end, kind=kind, form=form, review=review,
            details=details, fields=METRIC_FIELDS, receipt=last_closeout(store.id, month, kind))
