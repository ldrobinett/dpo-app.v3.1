"""Strict CSV validation and read-only setup import plans."""
import csv
import io
import math
import re
from collections import defaultdict
from datetime import date, time

from models import ScheduleEntry
from services.store_setup import active_roster, month_bounds, operating_today

DPO_FIELDS = ("tech_number", "proposed_dpo", "reason")
SCHEDULE_FIELDS = ("tech_number", "date", "start_time", "end_time", "lunch_start", "lunch_end")


def read_csv(raw, fields):
    if not raw or len(raw) > 2_000_000:
        raise ValueError("Choose a nonempty CSV under 2 MB.")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    if tuple(reader.fieldnames or ()) != fields:
        raise ValueError("Use the downloaded template without changing the column headers.")
    rows = []
    for row in reader:
        if None in row or any(v is None for v in row.values()):
            raise ValueError(f"Row {reader.line_num}: column count does not match the template.")
        row = {k: v.strip() for k, v in row.items()}
        if any(row.values()):
            rows.append(row)
        if len(rows) > 10000:
            raise ValueError("Split the file into fewer than 10,000 records.")
    if not rows:
        raise ValueError("The CSV has no data rows.")
    return rows


def roster_map(store_id, lock=False):
    members = active_roster(store_id, lock=lock)
    numbers = [str(m.tech_number or "").strip() for m in members]
    if not numbers or not all(numbers) or len(set(numbers)) != len(numbers):
        raise ValueError("Enter unique DMS technician numbers for every active technician first.")
    return dict(zip(numbers, members))


def dpo_plan(store_id, rows, effective_from, month):
    start, end = month_bounds(month)
    if not start <= effective_from <= end or effective_from < operating_today():
        raise ValueError("Choose a prospective effective date within the selected month.")
    members = roster_map(store_id)
    seen = set()
    result = []
    for i, row in enumerate(rows, 2):
        number = row["tech_number"]
        if number not in members or number in seen:
            raise ValueError(f"Row {i}: unknown or repeated active technician number.")
        seen.add(number)
        try:
            value = float(row["proposed_dpo"])
        except ValueError:
            raise ValueError(f"Row {i}: enter a positive DPO.") from None
        reason = row["reason"]
        if not math.isfinite(value) or value <= 0 or not reason or len(reason) > 2000:
            raise ValueError(f"Row {i}: a finite positive DPO and review reason (up to 2000 characters) are required.")
        member = members[number]
        current = member.calculated_dpo if member.dpo_calculation_mode == "calculated" else member.daily_production_objective
        if current is not None and not math.isfinite(current):
            raise ValueError(f"Row {i}: existing DPO is invalid; correct the source first.")
        result.append(dict(tech_number=number, member_id=member.id, name=member.name,
                           current=current, proposed_dpo=value, reason=reason,
                           mode=member.dpo_calculation_mode,
                           history={key: getattr(member, key) for key in (
                               "hist_frh_total", "hist_days_in_period", "hist_training_days",
                               "hist_vacation_days", "expected_lift_percent")}))
    if set(members) != seen:
        raise ValueError("Include exactly one reviewed DPO for every active technician.")
    return result


def clock(value, optional=False):
    if not value and optional:
        return None
    # Excel exports ordinary times such as 7:00 without a leading zero.
    if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}", value):
        raise ValueError("Use 24-hour H:MM or HH:MM time values.")
    return time.fromisoformat(value.zfill(5))


def schedule_plan(store_id, rows, month, *, lock=False):
    from blueprints.schedule import get_holiday_dates

    start, end = month_bounds(month)
    members = roster_map(store_id, lock=lock)
    ids = [m.id for m in members.values()]
    existing = defaultdict(list)
    for entry in ScheduleEntry.query.filter(ScheduleEntry.team_member_id.in_(ids),
                                            ScheduleEntry.date.between(start, end)).order_by(ScheduleEntry.id):
        existing[(entry.team_member_id, entry.date)].append(entry)
    holidays = get_holiday_dates(start.year, start.month, start.month)
    seen = set()
    plan = []
    for i, row in enumerate(rows, 2):
        number = row["tech_number"]
        if number not in members:
            raise ValueError(f"Row {i}: unknown or retired technician number.")
        member = members[number]
        try:
            day = date.fromisoformat(row["date"])
            begin = clock(row["start_time"])
            finish = clock(row["end_time"])
            lunch_start = clock(row["lunch_start"], True)
            lunch_end = clock(row["lunch_end"], True)
        except ValueError as exc:
            raise ValueError(f"Row {i}: invalid date or time; use YYYY-MM-DD and H:MM or HH:MM.") from exc
        if not start <= day <= end or day < operating_today():
            raise ValueError(f"Row {i}: date must be today or later within the selected month.")
        if begin >= finish or bool(lunch_start) != bool(lunch_end) or (
            lunch_start and not begin <= lunch_start < lunch_end <= finish
        ):
            raise ValueError(f"Row {i}: check shift and lunch time order.")
        key = (member.id, day)
        if key in seen:
            raise ValueError(f"Row {i}: duplicate technician/date.")
        seen.add(key)
        prior = existing[key]
        if len(prior) > 1:
            raise ValueError(f"Row {i}: multiple existing entries; resolve them before importing.")
        old = prior[0] if prior else None
        values = dict(start_time=begin, end_time=finish, lunch_start=lunch_start, lunch_end=lunch_end)
        original = {k: getattr(old, k).isoformat() if getattr(old, k) is not None else None
                    for k in values} if old else None
        protected = day in holidays or (old and old.schedule_type != "WORK")
        if protected:
            action = "Protected"
        elif not old:
            action = "Add"
        elif any(getattr(old, k) != v for k, v in values.items()):
            action = "Update"
        else:
            action = "Unchanged"
        plan.append(dict(tech_number=number, member_id=member.id, name=member.name,
            date=day.isoformat(), action=action, previous_id=old.id if old else None,
            previous_type=old.schedule_type if old else None, previous=original,
            times={k: v.isoformat() if v else None for k, v in values.items()}))
    return plan


def apply_schedule_plan(plan, db):
    """The caller revalidates the reviewed plan under roster locks first."""
    for item in plan:
        if item["action"] not in {"Add", "Update"}:
            continue
        values = {k: time.fromisoformat(v) if v else None for k, v in item["times"].items()}
        if item["action"] == "Add":
            db.session.add(ScheduleEntry(team_member_id=item["member_id"],
                date=date.fromisoformat(item["date"]), schedule_type="WORK", **values))
        else:
            entry = db.session.get(ScheduleEntry, item["previous_id"])
            for key, value in values.items():
                setattr(entry, key, value)
