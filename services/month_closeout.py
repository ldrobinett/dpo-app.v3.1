"""Period-specific, reviewed local source evidence; not canonical MI approval."""
import json
from datetime import timedelta, datetime, timezone
from pathlib import Path
from decimal import Decimal, InvalidOperation
from models import DailyMetrics
from uuid import uuid4

from flask import current_app
from services.setup_review import database_scope, _atomic_json

KINDS = {
    "route": ("Route Sheet", "routesheet.edit"),
    "hours": ("Technician Hours", "worklog.manage"),
    "metrics": ("Month-End Metrics", "manage.view"),
}


def closeout_period(planning_month):
    end = planning_month.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


def _folder(store_id, month, kind):
    if kind not in KINDS:
        raise ValueError("Invalid closeout source.")
    return (Path(current_app.instance_path) / "month-closeout" / database_scope()
            / str(store_id) / month.strftime("%Y-%m") / kind)


def last_closeout(store_id, month, kind):
    start, end = closeout_period(month)
    folder = _folder(store_id, start, kind)
    for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if (record["store_id"] == store_id and record["kind"] == kind
                    and record["period_start"] == start.isoformat()
                    and record["period_end"] == end.isoformat()):
                return record
        except (OSError, ValueError, KeyError):
            current_app.logger.warning("Unreadable month-end closeout receipt")
    return None


def write_closeout(review, received_on, summary, **extra):
    from datetime import date
    start = date.fromisoformat(review["period_start"])
    end = date.fromisoformat(review["period_end"])
    timing = "Late" if received_on > end + timedelta(days=1) else "Month-End" if received_on == end else "Day-One"
    record = dict(review, summary=summary, received_on=received_on.isoformat(),
                  received_at=datetime.now(timezone.utc).isoformat(), timing=timing,
                  leader_confirmed=True, **extra)
    _atomic_json(_folder(review["store_id"], start, review["kind"]) / (uuid4().hex + ".json"), record)
    return record


def metrics_snapshot(store_id, end):
    """Return the stored historical totals, not the unrelated appointment inputs."""
    rows = DailyMetrics.query.filter_by(store_id=store_id, date=end).all()
    fields = ("labor_gross", "parts_gross", "sublet_gross", "cp_ros_mtd", "total_gross")
    def saved_amount(value):
        if value is None:
            return None
        try:
            return str(Decimal(str(value)).quantize(Decimal(".01")))
        except InvalidOperation:
            return str(value)
    return [{"id": row.id, **{key: saved_amount(getattr(row, key)) if key != "cp_ros_mtd"
                               else getattr(row, key) for key in fields}} for row in rows]


def metrics_match(record, existing):
    if len(existing) != 1:
        return False
    return all(existing[0].get(key) == value for key, value in record.items())


def closeout_status(store_id, month, kind, today):
    from services.tech_hours_download import compare_tech_hours
    start, end = closeout_period(month)
    record = last_closeout(store_id, month, kind)
    if record:
        # A later Work Log adjustment must be reconciled against the source again.
        if kind == "hours":
            results, _ = compare_tech_hours(store_id, record["data"], period=(start, end))
            if any(row["kind"] != "match" for row in results):
                return "review", "Work Log has changed since the closeout. Reconcile the full month again."
        if kind == "metrics" and not metrics_match(record["data"], metrics_snapshot(store_id, end)):
            return "review", "Month-end metrics changed since confirmation. Review the final source again."
        return "complete", f"{record['summary']} · Received {record['received_on']} ({record['timing']})."
    if today < end:
        return "scheduled", f"Available {end:%b %d} at close of business or {month:%b} {month.day} before operations."
    if today > month:
        return "overdue", f"Closeout was due {month:%b} {month.day}. Submit the final {start:%B} source."
    return "pending", f"Submit the final {start:%B} source through {end:%b %d}."
