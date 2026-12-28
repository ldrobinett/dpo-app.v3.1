"""Reviewed final operating inputs for a completed store month."""
from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from itsdangerous import URLSafeTimedSerializer, BadData
from sqlalchemy.exc import IntegrityError
from extensions import db
from models import ManagedStore
from services.financial_period_evidence import (
    ACTUAL_BASIS_FIELDS, ADJUSTMENTS, MEASURES, evidence_ready, revisions, verified_payload,
    final_sources, parse_actual_fields, calculate_actual, actual_status, append_revision, digest, decimal, next_month,
)
from utils.permissions import has_capability, require_capability


def register_final_operating_inputs(bp):
    @bp.route("/monthly_forecast/actual-inputs", methods=["GET", "POST"])
    @login_required
    @require_capability("finance.view")
    def final_operating_inputs():
        from services.store_setup import operating_today, parse_month
        if current_user.is_operator or not (has_capability("onboarding.manage") and has_capability("manage.view")):
            abort(403)
        try:
            if not request.args.get("period"):
                raise ValueError("Choose a completed reporting month.")
            period = parse_month(request.args["period"])
        except ValueError as exc:
            abort(400, str(exc))
        store = db.session.get(ManagedStore, current_user.store_id)
        if not store or not store.is_active:
            abort(403)
        if not evidence_ready():
            abort(409, "Install the financial evidence migration before recording final inputs.")
        today = operating_today()
        gross, hours = final_sources(store.id, period, today)
        if gross is None:
            abort(409, "Confirm the final month-end metrics for this period before recording actual inputs.")
        previous = revisions(store.id, period, "actual")
        latest = verified_payload(previous[-1]) if previous else None
        basis = dict(latest["basis"]) if latest else {}
        if hours:
            basis["sold_frh"] = hours["sold_frh"]
        reference = latest["financial_source"] if latest else ""
        form = FlaskForm()
        review = None
        token = None
        serializer = URLSafeTimedSerializer(current_app.secret_key, salt="final-operating-inputs-v1")
        scope = [store.id, current_user.get_id(), period.isoformat(), previous[-1].id if previous else 0]
        error = None
        if request.method == "POST":
            if not form.validate_on_submit():
                abort(400, "Invalid form submission.")
            action = request.form.get("action")
            if action == "preview":
                basis = {key: request.form.get(key, "") for key, _, _ in ACTUAL_BASIS_FIELDS + ADJUSTMENTS}
                reference = request.form.get("source_reference", "").strip()
                try:
                    if not reference or len(reference) > 160:
                        raise ValueError("Enter the source report reference (up to 160 characters).")
                    basis = parse_actual_fields(request.form, hours)
                    review = calculate_actual(basis, gross, hours, reference)
                    token = serializer.dumps(dict(scope=scope, payload=review))
                except ValueError as exc:
                    error = str(exc)
            elif action == "apply":
                if request.form.get("confirm") != "yes":
                    abort(400, "Leader review and confirmation are required.")
                try:
                    signed = serializer.loads(request.form.get("review_token", ""), max_age=1800)
                except BadData:
                    abort(409, "The review expired or is invalid. Review the source again.")
                if signed.get("scope") != scope:
                    abort(409, "A newer record exists or the review belongs to another store or month.")
                # Serialize period saves for this store. The unique revision constraint
                # also detects concurrent SQLite writes without silently replacing data.
                ManagedStore.query.filter_by(id=store.id).with_for_update().one()
                previous = revisions(store.id, period, "actual")
                if (previous[-1].id if previous else 0) != scope[-1]:
                    abort(409, "Final inputs changed. Review the source again.")
                payload = signed["payload"]
                gross_now, hours_now = final_sources(store.id, period, today)
                if not gross_now:
                    abort(409, "The confirmed closeout changed. Reconfirm it first.")
                current = calculate_actual(payload["basis"], gross_now, hours_now, payload["financial_source"])
                if digest(current) != digest(payload):
                    abort(409, "The confirmed closeout or technician hours changed. Review again.")
                try:
                    append_revision(store.id, period, "actual", current, current_user.id, previous)
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    abort(409, "A newer record exists. Review the source again.")
                status = actual_status(current, gross_now, hours_now)
                flash("Final operating inputs saved and reconciled." if status == "reconciled" else
                      "Final operating inputs saved. Evidence remains incomplete or needs reconciliation.", "success")
                return redirect(url_for("finance.monthly_forecast", period=period.strftime("%Y-%m"),
                                        _anchor="financial-input-evidence"))
            else:
                abort(400, "Choose Review Source or Confirm Final Inputs.")
        return render_template("final_operating_inputs.html", title="Final Operating Inputs", store=store,
                               period=period, fields=ACTUAL_BASIS_FIELDS, adjustments=ADJUSTMENTS,
                               measures=MEASURES, basis=basis, reference=reference, gross=gross,
                               hours=hours, form=form, review=review, token=token, error=error,
                               status=actual_status(review, gross, hours), latest=latest,
                               next_month=next_month(period),
                               review_values={k: decimal(v) for k, v in review["measures"].items()} if review else {})
