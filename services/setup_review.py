"""Local operational setup receipts; not canonical approval or learning records."""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from flask import current_app
from extensions import db


def database_scope():
    """Separate walkthrough/fresh databases even when Flask shares instance_path."""
    url = db.engine.url
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        identity = "sqlite:" + str(Path(url.database).resolve())
    else:
        identity = url.render_as_string(hide_password=True)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def _receipt_dir(store_id, month_key):
    return Path(current_app.instance_path) / "setup-roster-receipts" / database_scope() / str(store_id) / month_key


def last_receipt(store_id, month_key):
    folder = _receipt_dir(store_id, month_key)
    if not folder.exists():
        return None
    for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if receipt["store_id"] == store_id and receipt["month"] == month_key:
                return receipt
        except (OSError, ValueError, KeyError):
            current_app.logger.warning("Unreadable initial roster receipt")
    return None


def _atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(value, stream, allow_nan=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_receipt(review, identifier, counts):
    folder = _receipt_dir(review["store_id"], review["month"])
    _atomic_json(folder / (identifier + ".json"), dict(review, counts=counts,
        applied_at=datetime.now(timezone.utc).isoformat()))


def _review_path(store_id, month_key, kind):
    if kind not in ("people", "dpo", "schedule"):
        raise ValueError("Invalid setup review step.")
    return Path(current_app.instance_path) / "setup-review-state" / database_scope() / str(store_id) / month_key / (kind + ".json")


def evidence_fingerprint(receipt, kind, members, advisors, shifts):
    """Bind the review to the latest source receipt and exact current values."""
    def fields(row, names):
        return [getattr(row, name) for name in names]
    common = ("id", "name", "team_id", "tech_number", "tech_level", "retired_at")
    if kind == "people":
        data = [sorted((fields(m, common) + [m.team.name] for m in members), key=lambda r: r[0]),
                sorted((fields(a, ("id", "name", "team_id", "asm_number")) + [a.team.name] for a in advisors), key=lambda r: r[0])]
    elif kind == "dpo":
        data = sorted((fields(m, common + ("daily_production_objective", "dpo_calculation_mode",
            "hist_frh_total", "hist_days_in_period", "hist_training_days", "hist_vacation_days",
            "expected_lift_percent")) for m in members), key=lambda r: r[0])
    else:
        data = [sorted((fields(m, common) for m in members), key=lambda r: r[0]),
                sorted((fields(s, ("id", "team_member_id", "date", "schedule_type", "start_time",
                    "end_time", "lunch_start", "lunch_end", "notes")) for s in shifts), key=lambda r: r[0])]
    encoded = json.dumps([receipt["sha256"], receipt["applied_at"], kind, data], default=str,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def is_reviewed(store_id, month_key, kind, fingerprint):
    try:
        record = json.loads(_review_path(store_id, month_key, kind).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (record.get("store_id") == store_id and record.get("month") == month_key and
            record.get("kind") == kind and record.get("fingerprint") == fingerprint)


def record_review(store_id, month_key, kind, fingerprint, user_id):
    _atomic_json(_review_path(store_id, month_key, kind), dict(store_id=store_id, month=month_key,
        kind=kind, fingerprint=fingerprint, user_id=user_id, reviewed_at=datetime.now(timezone.utc).isoformat()))
