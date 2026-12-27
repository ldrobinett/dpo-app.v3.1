"""Durable operational calculation evidence, not canonical MI approval.

All saves append a numbered revision in the caller's transaction. Legacy
forecast totals are preserved as such before the first revised calculation.
"""
from datetime import datetime, timezone, date
from decimal import Decimal, InvalidOperation
import hashlib
import json

from sqlalchemy import inspect
from extensions import db
from models import FinancialPeriodEvidence
from services.forecast_inputs import FIELDS

MEASURES = (
    ("effective_labor_rate", "Effective Labor Rate", "$ / FRH"),
    ("parts_to_labor_ratio", "Parts-to-Labor Ratio", "ratio"),
    ("labor_margin", "Labor Gross Margin", "%"),
    ("parts_margin", "Parts Gross Margin", "%"),
    ("other_ro_gross", "Other RO Gross", "$"),
    ("unapplied_time_cost", "Unapplied Time Cost", "$"),
    ("wholesale_gross", "Wholesale Gross", "$"),
    ("parts_retail_gross", "Parts Retail Gross", "$"),
    ("parts_inventory_adjust", "Parts Inventory Adjustment", "$"),
    ("parts_allowance", "Parts Allowance", "$"),
    ("purchase_discounts", "Purchase Discounts", "$"),
)
RESULT_FIELDS = ("labor_gross", "parts_gross", "other_gross", "total_gross", "expected_frh")
ACTUAL_BASIS_FIELDS = (
    ("sold_frh", "Final Sold FRH", "hrs"),
    ("labor_sales", "Base Labor Sales", "$"),
    ("base_labor_gross", "Base Labor Gross", "$"),
    ("parts_sales", "Base Parts Sales", "$"),
    ("base_parts_gross", "Base Parts Gross", "$"),
)
ADJUSTMENTS = tuple(m for m in MEASURES if m[0] in FIELDS[4:])


def evidence_ready():
    return inspect(db.session.connection()).has_table(FinancialPeriodEvidence.__tablename__)


def decimal(value):
    if value is None:
        return None
    try:
        value = Decimal(str(value))
        return value if value.is_finite() else None
    except (ValueError, InvalidOperation):
        return None


def serialized(value):
    value = decimal(value)
    return format(value, "f") if value is not None else None


def digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def revisions(store_id, period, kind):
    if not evidence_ready():
        return []
    return FinancialPeriodEvidence.query.filter_by(store_id=store_id, year=period.year, month=period.month,
        kind=kind).order_by(FinancialPeriodEvidence.revision).all()


def verified_payload(row):
    return row.payload if row is not None and isinstance(row.payload, dict) and digest(row.payload) == row.payload_sha256 else None


def append_revision(store_id, period, kind, payload, actor_id, previous):
    row = FinancialPeriodEvidence(store_id=store_id, year=period.year, month=period.month,
        kind=kind, revision=(previous[-1].revision + 1 if previous else 1),
        captured_at=datetime.now(timezone.utc).replace(tzinfo=None), actor_id=actor_id,
        payload=payload, payload_sha256=digest(payload))
    db.session.add(row)
    db.session.flush()
    return row


def forecast_results(values):
    return {key: serialized(values.get(key)) for key in RESULT_FIELDS}


def preserve_forecast(store_id, period, existing, inputs, version, work_rows, daily, base, final, actor_id, planning_context=None):
    """Capture exact source rows and calculation intermediate values used by the save."""
    previous = revisions(store_id, period, "forecast")
    if not previous and existing is not None:
        legacy = dict(version=1, kind="legacy_result", original_saved_on=existing.date_updated.isoformat()
                      if existing.date_updated else None, work_days=existing.work_days, results=forecast_results(
                          {key: getattr(existing, key) for key in RESULT_FIELDS}))
        previous.append(append_revision(store_id, period, "forecast", legacy, None, previous))
    raw = {key: serialized(getattr(inputs, key, None)) for key in FIELDS}
    applied = {key: value if value is not None else "0" for key, value in raw.items()}
    applied["unapplied_time_cost"] = serialized(abs(Decimal(applied["unapplied_time_cost"])))
    payload = dict(version=1, kind="saved_calculation", formula="prodtracker-operating-forecast-v1",
                   shared_input_version=version, planning_context=planning_context, inputs=raw, applied_inputs=applied, work_rows=work_rows,
                   daily=[dict(date=day.isoformat(), **forecast_results(data)) for day, data in sorted(daily.items())],
                   base_results=forecast_results(base), results=forecast_results(final))
    return append_revision(store_id, period, "forecast", payload, actor_id, previous)


def forecast_work_row(schedule, member, frh):
    return dict(schedule_id=schedule.id, technician_id=member.id, technician=member.name,
        technician_number=member.tech_number, team_id=member.team_id, date=schedule.date.isoformat(),
        schedule_type=schedule.schedule_type,
        start_time=schedule.start_time.isoformat() if schedule.start_time else None,
        end_time=schedule.end_time.isoformat() if schedule.end_time else None,
        lunch_start=schedule.lunch_start.isoformat() if schedule.lunch_start else None,
        lunch_end=schedule.lunch_end.isoformat() if schedule.lunch_end else None,
        planning_dpo=serialized(member.daily_production_objective),
        dpo_mode=member.dpo_calculation_mode or "manual", dpo=serialized(frh),
        historical_frh=serialized(member.hist_frh_total), historical_days=serialized(member.hist_days_in_period),
        historical_training_days=serialized(member.hist_training_days), historical_vacation_days=serialized(member.hist_vacation_days),
        expected_lift_percent=serialized(member.expected_lift_percent))


def next_month(period):
    return date(period.year + (period.month == 12), period.month % 12 + 1, 1)


def receipt_reference(receipt):
    return dict(source_sha256=receipt["sha256"], source_reference=receipt.get("name"),
                receipt_id=receipt.get("id"), confirmed_by=receipt.get("user_id"),
                received_on=receipt.get("received_on"), received_at=receipt.get("received_at"),
                period_end=receipt.get("period_end"))


def final_sources(store_id, period, today):
    from services.store_setup import month_bounds
    from services.month_closeout import last_closeout, metrics_match, metrics_snapshot
    from services.tech_hours_download import compare_tech_hours, hour_totals
    start, end = month_bounds(period)
    if today < end:
        return None, None
    metrics = last_closeout(store_id, next_month(period), "metrics")
    if not metrics or not metrics.get("leader_confirmed") or not metrics.get("data") or not metrics_match(metrics["data"], metrics_snapshot(store_id, end)):
        metrics = None
    hours = last_closeout(store_id, next_month(period), "hours")
    verified_hours = None
    if hours and hours.get("leader_confirmed") and hours.get("data"):
        results, missing = compare_tech_hours(store_id, hours["data"], period=(start, end))
        if not missing and results and all(r["kind"] == "match" for r in results):
            verified_hours = {**receipt_reference(hours),
                              "sold_frh": serialized(hour_totals(hours["data"])["sold"])}
    final = None
    if metrics:
        final = dict(data=metrics["data"], **receipt_reference(metrics))
    return final, verified_hours


def parse_actual_fields(form, verified_hours):
    """Do not coerce omitted values to zero; signed monetary adjustments are valid."""
    values = {}
    for key, label, unit in ACTUAL_BASIS_FIELDS + ADJUSTMENTS:
        value = form.get(key, "").strip()
        if key == "sold_frh" and verified_hours:
            values[key] = verified_hours["sold_frh"]
            continue
        if not value:
            values[key] = None
            continue
        number = decimal(value)
        precision = Decimal(".01")
        if number is None or abs(number) >= Decimal("1e12") or number != number.quantize(precision):
            raise ValueError(f"Enter a valid final {label} value to two decimal places or leave it blank.")
        if key in ("sold_frh", "labor_sales", "parts_sales") and number < 0:
            raise ValueError(f"{label} cannot be negative.")
        values[key] = serialized(number)
    return values


def calculate_actual(values, gross_source, hours_source, reference):
    raw = {key: decimal(value) for key, value in values.items()}
    def ratio(numerator, denominator, multiplier=Decimal(1)):
        n, d = raw[numerator], raw[denominator]
        return serialized(n / d * multiplier) if n is not None and d is not None and d > 0 else None
    measures = {
        "effective_labor_rate": ratio("labor_sales", "sold_frh"),
        "parts_to_labor_ratio": ratio("parts_sales", "labor_sales"),
        "labor_margin": ratio("base_labor_gross", "labor_sales", Decimal(100)),
        "parts_margin": ratio("base_parts_gross", "parts_sales", Decimal(100)),
        **{key: values[key] for key, _, _ in ADJUSTMENTS},
    }
    def total(keys):
        entries = [raw[key] for key in keys]
        return sum(entries, Decimal(0)) if all(v is not None for v in entries) else None
    service = total(("base_labor_gross", "other_ro_gross"))
    cost = raw["unapplied_time_cost"]
    service = service - abs(cost) if service is not None and cost is not None else None
    parts = total(("base_parts_gross", "wholesale_gross", "parts_retail_gross", "parts_inventory_adjust", "parts_allowance", "purchase_discounts"))
    gross = service + parts if service is not None and parts is not None else None
    source = gross_source["data"]
    reported_service = decimal(source["labor_gross"]) + decimal(source["sublet_gross"])
    reported_parts = decimal(source["parts_gross"])
    def difference(a,b):
        return serialized(a - b) if a is not None else None
    result = dict(service_gross=serialized(service), parts_gross=serialized(parts), total_gross=serialized(gross),
                  service_difference=difference(service, reported_service),
                  parts_difference=difference(parts, reported_parts),
                  gross_difference=difference(gross, decimal(source["total_gross"])))
    reconciled = all(result[k] is not None and Decimal(result[k]) == 0 for k in ("service_difference", "parts_difference", "gross_difference"))
    coverage = sum(value is not None for value in measures.values())
    return dict(version=1, kind="actual_inputs", basis=values, measures=measures, results=result,
        financial_source=reference, confirmed_gross_source=gross_source, confirmed_hours_source=hours_source,
        coverage=coverage, reconciled=reconciled)


def actual_status(payload, gross_source, hours_source):
    if not payload:
        return "not_recorded"
    if payload.get("confirmed_gross_source") != gross_source or payload.get("confirmed_hours_source") != hours_source:
        return "source_changed"
    if payload.get("coverage") != len(MEASURES) or not payload.get("reconciled") or hours_source is None:
        return "needs_review"
    return "reconciled"


def compare_measures(plan, actual, status):
    """Provide evidence comparisons only; do not infer causation or replace assumptions."""
    raw = plan.get("inputs", {}) if plan else {}
    used = plan.get("applied_inputs", {}) if plan else {}
    final = actual.get("measures", {}) if actual else {}
    rows = []
    for key, label, unit in MEASURES:
        planned = decimal(used.get(key))
        actual_value = decimal(final.get(key))
        if key == "unapplied_time_cost" and actual_value is not None:
            actual_value = abs(actual_value)
        variance = actual_value - planned if status == "reconciled" and planned is not None and actual_value is not None else None
        rows.append(dict(key=key, label=label, unit=unit, input=decimal(raw.get(key)), applied=planned,
                         actual=actual_value, variance=variance))
    return rows


def comparison_view(store_id, period, today, selected_revision=None):
    """Selected historical calculation and latest final evidence, never recomputed from today's inputs."""
    ready = evidence_ready()
    plans = revisions(store_id, period, "forecast")
    actuals = revisions(store_id, period, "actual")
    choices = []
    first_full = None
    for row in plans:
        payload = verified_payload(row)
        kind = payload.get("kind") if payload else "invalid"
        if first_full is None and kind == "saved_calculation":
            first_full = row
        label = ("Original Forecast" if row.revision == 1 and kind == "saved_calculation"
                 else "Legacy Saved Result" if kind == "legacy_result"
                 else "Unverified Record" if kind == "invalid"
                 else "First Captured Forecast" if row is first_full
                 else "Revised Forecast")
        choices.append(dict(revision=row.revision, label=label, captured_at=row.captured_at,
                            actor_id=row.actor_id))
    if selected_revision is not None:
        selected = next((row for row in plans if row.revision == selected_revision), None)
        if selected is None:
            raise ValueError("That forecast revision is not available for this store and month.")
    else:
        selected = first_full or (plans[0] if plans else None)
    plan = verified_payload(selected)
    actual = verified_payload(actuals[-1]) if actuals else None
    gross, hours = final_sources(store_id, period, today)
    status = actual_status(actual, gross, hours) if not actuals or actual else "integrity_review"
    rows = compare_measures(plan, actual, status)
    plan_results = {key: decimal(value) for key, value in (plan or {}).get("results", {}).items()}
    plan_base = {key: decimal(value) for key, value in (plan or {}).get("base_results", {}).items()}
    planned_frh = plan_results.get("expected_frh")
    selected_total = plan_results.get("total_gross")
    actual_total = decimal(gross["data"]["total_gross"]) if gross else None
    selected_variance = actual_total - selected_total if actual_total is not None and selected_total is not None else None
    final_frh = decimal(actual["basis"].get("sold_frh")) if actual else None
    rows.insert(0, dict(key="sold_frh", label="Sold FRH", unit="hrs", input=planned_frh,
                        applied=planned_frh, actual=final_frh,
                        variance=(final_frh - planned_frh if status == "reconciled"
                                  and final_frh is not None and planned_frh is not None else None)))
    return dict(ready=ready, choices=choices, selected=selected.revision if selected else None,
                plan=plan, plan_results=plan_results, plan_base=plan_base,
                selected_variance=selected_variance, actual_total=actual_total,
                selected_label=next((c["label"] for c in choices if c["revision"] == selected.revision), None)
                    if selected else None,
                plan_invalid=selected is not None and plan is None,
                actual=actual, actual_revision=actuals[-1].revision if actuals else None,
                actual_recorded_at=actuals[-1].captured_at if actuals else None,
                actual_status=status, gross_source=gross, hours_source=hours, rows=rows,
                coverage=actual["coverage"] if actual else 0, measure_count=len(MEASURES))
