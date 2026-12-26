"""One reviewed source CSV for initial people, planning DPO and work patterns.

Reviewed CSV levels, planning inputs and prospective ordinary work shifts
are applied together. Existing identities, past shifts and exceptions are protected.
This initializes legacy planning inputs, never canonical DPO authorization.
"""
import csv
import io
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import inspect

from extensions import db
from models import ASM, ManagedStore, ScheduleEntry, Team, TeamMember
from services.store_setup import month_bounds, operating_today
from services.setup_csv import clock

REQUIRED = ("Type", "Name", "Number", "Team", "Level", "10_Wk_FRH", "10_Wk_Days_Off",
            "Work_Days", "Start_Time", "End_Time", "Lunch_Start", "Lunch_End")
FIELDS = (*REQUIRED, "Retired_On", "DPO")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TIME_FIELDS = ("start_time", "end_time", "lunch_start", "lunch_end")


def read_roster_csv(raw):
    if not raw or len(raw) > 2_000_000:
        raise ValueError("Choose a nonempty roster CSV under 2 MB.")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    if len(set(headers)) != len(headers) or not set(REQUIRED) <= set(headers) <= set(FIELDS):
        raise ValueError("Use the initial roster template. Retired_On and DPO are optional columns.")
    rows = []
    for record in reader:
        if None in record or any(record.get(key) is None for key in REQUIRED):
            raise ValueError(f"Row {reader.line_num}: column count does not match the template.")
        row = {key: (record.get(key) or "").strip() for key in FIELDS}
        if any(row.values()):
            rows.append(row)
        if len(rows) > 2000:
            raise ValueError("Initial setup supports up to 2,000 personnel rows per file.")
    if not rows:
        raise ValueError("No personnel rows found.")
    return rows


def _number(raw, label, *, positive=False):
    try:
        number = float(raw)
    except ValueError:
        raise ValueError(f"{label} must be numeric.") from None
    if not math.isfinite(number) or number < 0 or (positive and number <= 0):
        raise ValueError(f"{label} must be a finite {'positive' if positive else 'nonnegative'} number.")
    return number


def _planning(row):
    frh, days_off = row["10_Wk_FRH"], row["10_Wk_Days_Off"]
    if bool(frh) != bool(days_off):
        raise ValueError("Enter both ten-week FRH and days off, or leave both blank.")
    hours = _number(frh, "Ten-week FRH") if frh else None
    if days_off:
        try:
            days = int(days_off)
        except ValueError:
            raise ValueError("Ten-week days off must be a whole number.") from None
        if not 0 <= days < 50:
            raise ValueError("Ten-week days off must be between 0 and 49.")
    else:
        days = None
    # Keep the existing onboarding calculation and rounding unchanged.
    calculated = round(hours / (50 - days), 1) if hours is not None else None
    explicit = _number(row["DPO"], "Planning DPO", positive=True) if row["DPO"] else None
    return dict(value=explicit if explicit is not None else calculated,
                hours=hours, days_off=days, calculated=calculated,
                source="CSV DPO" if explicit is not None else "10-week FRH / productive days" if calculated is not None else "Missing")


def _pattern(row):
    parts = (row["Work_Days"], row["Start_Time"], row["End_Time"], row["Lunch_Start"], row["Lunch_End"])
    if not any(parts):
        return None
    if not all(parts[:3]) or bool(parts[3]) != bool(parts[4]):
        raise ValueError("Enter work days and both shift times; enter both lunch times or neither.")
    days = [piece.strip().title() for piece in row["Work_Days"].split(";")]
    if not all(day in WEEKDAYS for day in days) or len(set(days)) != len(days):
        raise ValueError("Use unique Mon;Tue;Wed;Thu;Fri;Sat;Sun day abbreviations.")
    try:
        begin, finish, lunch_start, lunch_end = [clock(v, optional=True) for v in parts[1:]]
    except ValueError:
        raise ValueError("Use 24-hour H:MM or HH:MM shift and lunch times.") from None
    if begin >= finish or (lunch_start and not begin <= lunch_start < lunch_end <= finish):
        raise ValueError("Check shift and lunch time order.")
    return {"days": sorted(WEEKDAYS.index(d) for d in days),
            "times": {name: value.isoformat() if value else None for name, value in
                      zip(TIME_FIELDS, (begin, finish, lunch_start, lunch_end))}}


def _snapshot(entry):
    return dict(id=entry.id, date=entry.date.isoformat(), kind=entry.schedule_type,
                times={key: getattr(entry, key).isoformat() if getattr(entry, key) is not None else None
                       for key in TIME_FIELDS}, notes=entry.notes)


def planning_value(member):
    value = member.calculated_dpo if member.dpo_calculation_mode == "calculated" else member.daily_production_objective
    return value if value is not None and math.isfinite(value) else None


def roster_plan(store_id, rows, month, *, lock=False):
    """Build a deterministic preview from exact store DMS identities."""
    from blueprints.schedule import get_holiday_dates
    start, end = month_bounds(month)
    today = operating_today()
    if end < today:
        raise ValueError("Initial imports are for the current or a future month. Historical dates are read-only.")
    if lock:
        # Serialize initial imports for a store (including missing/new roster IDs).
        if db.engine.dialect.name == "sqlite":
            db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        ManagedStore.query.filter_by(id=store_id).with_for_update().one()
    tech_query = TeamMember.query.join(Team).filter(Team.store_id == store_id).order_by(TeamMember.id)
    techs = tech_query.with_for_update(of=TeamMember).all() if lock else tech_query.all()
    advisors = ASM.query.filter_by(store_id=store_id).order_by(ASM.id).all()
    people = defaultdict(list)
    for kind, group, attr in (("TECH", techs, "tech_number"), ("ASM", advisors, "asm_number")):
        for person in group:
            people[(kind, str(getattr(person, attr) or "").strip())].append(person)
    existing = defaultdict(list)
    for entry in ScheduleEntry.query.filter(ScheduleEntry.team_member_id.in_([t.id for t in techs]),
            ScheduleEntry.date.between(start, end)).order_by(ScheduleEntry.id):
        existing[entry.team_member_id].append(_snapshot(entry))
    governed_ids = set()
    if inspect(db.session.connection()).has_table("technician_dpo_records"):
        from mi_v5.models import TechnicianDPORecord
        # Canonical records are immutable; current legacy planning is separate.
        governed_ids = {r[0] for r in db.session.query(TechnicianDPORecord.legacy_team_member_id)
            .filter(TechnicianDPORecord.legacy_team_member_id.in_([t.id for t in techs])).all()}
    holiday_dates = get_holiday_dates(month.year, month.month, month.month)
    seen, result = set(), []
    for index, row in enumerate(rows, 2):
        try:
            kind = row["Type"].upper()
            number, name, team = row["Number"], row["Name"], row["Team"]
            if kind not in {"TECH", "ASM"} or not number or not name or not team:
                raise ValueError("Type must be Tech or ASM; enter name, DMS number and team.")
            if len(number) > 20 or len(name) > 100 or len(team) > 100 or len(row["Level"]) > 50:
                raise ValueError("Check the length of the DMS number, name, team or level.")
            key = (kind, number)
            if key in seen:
                raise ValueError("Duplicate DMS number in this personnel type.")
            seen.add(key)
            matches = people[key]
            if len(matches) > 1:
                raise ValueError("Duplicate existing DMS identity; correct the roster before importing.")
            old = matches[0] if matches else None
            retired = date.fromisoformat(row["Retired_On"]) if row["Retired_On"] else None
            if retired and kind != "TECH":
                raise ValueError("Retired_On is supported for technicians only.")
            if retired and retired > today:
                raise ValueError("Future retirement dates require an individual personnel change.")
            if kind == "ASM":
                # Advisor schedule columns exist in legacy files, but no advisor
                # ScheduleEntry model exists. Never create technician shifts for ASMs.
                dpo, pattern = None, None
            else:
                dpo, pattern = _planning(row), _pattern(row)
            identity_matches = old is None or (old.name == name and old.team.name == team and
                (kind != "TECH" or (old.retired_at.date() if old.retired_at else None) == retired))
            retired_existing = kind == "TECH" and old and old.retired_at is not None
            can_initialize = kind == "TECH" and not retired and not retired_existing and identity_matches
            warnings = []
            identity_status = "Add" if not old else "Existing" if identity_matches else "Retained — review identity"
            if not identity_matches:
                warnings.append("Existing person differs from the CSV. Existing identity was retained; review individually.")
            old_level = (old.tech_level or "").strip() if old and kind == "TECH" else ""
            set_level = bool(can_initialize and row["Level"] and old_level != row["Level"])
            if kind == "TECH":
                if not row["Level"] and not retired and not retired_existing:
                    warnings.append("Technician level is missing from the CSV. " +
                        ("The saved level will be retained." if old_level else "Enter the level during Team Setup Review."))
                if old and set_level and old_level:
                    warnings.append(f"Update the current technician level from {old_level} to {row['Level']} after explicit review.")
            if kind == "ASM" and any(row[k] for k in ("10_Wk_FRH", "10_Wk_Days_Off", "DPO")):
                warnings.append("Advisor DPO fields are not technician planning inputs.")
            if kind == "ASM" and any(row[k] for k in ("Work_Days", "Start_Time", "End_Time", "Lunch_Start", "Lunch_End")):
                warnings.append("Advisor working pattern is not stored as technician shifts.")
            old_dpo = planning_value(old) if old and kind == "TECH" else None
            history = ({key: getattr(old, key) for key in
                ("dpo_calculation_mode", "daily_production_objective", "hist_frh_total",
                 "hist_days_in_period", "hist_vacation_days", "hist_training_days", "expected_lift_percent")}
                       if old and kind == "TECH" else None)
            if history and any(isinstance(v, float) and not math.isfinite(v) for v in history.values()):
                raise ValueError("Existing planning inputs are invalid; correct them individually first.")
            # Blank historical inputs do not erase existing evidence. Explicit
            # positive DPO wins; otherwise materialize the CSV's calculated value.
            target_inputs = {}
            dpo_action = "Missing" if kind == "TECH" else None
            if can_initialize:
                if dpo["value"] is not None:
                    target_inputs.update(daily_production_objective=dpo["value"], dpo_calculation_mode="manual")
                    if dpo["hours"] is not None:
                        target_inputs.update(hist_frh_total=dpo["hours"], hist_days_in_period=50,
                            hist_vacation_days=dpo["days_off"], hist_training_days=0, expected_lift_percent=100)
                    dpo_action = ("Initialize" if old is None or old_dpo is None else
                        "Update" if any(history[k] != v for k, v in target_inputs.items()) else "Existing")
                    if dpo_action == "Update":
                        warnings.append("Saved operational planning inputs will be updated from the CSV.")
                    if old and old.id in governed_ids:
                        warnings.append("V5 governed DPO records remain unchanged; this updates operational planning only.")
                if dpo["value"] is None or dpo["value"] <= 0:
                    warnings.append("No positive planning DPO in the CSV. Review the technician's input.")
                if not pattern:
                    warnings.append("No working pattern supplied. Review schedules individually.")
            old_shifts = existing[old.id] if old and kind == "TECH" else []
            by_date = defaultdict(list)
            for snapshot in old_shifts:
                by_date[snapshot["date"]].append(snapshot)
            shifts = []
            if can_initialize and pattern:
                day = max(start, today)
                while day <= end:
                    prior = by_date[day.isoformat()]
                    if len(prior) > 1:
                        raise ValueError(f"Duplicate existing shifts on {day}; correct the schedule first.")
                    saved = prior[0] if prior else None
                    selected = day.weekday() in pattern["days"]
                    kind_day = "HOLIDAY" if day in holiday_dates else "WORK"
                    times = {key: None for key in TIME_FIELDS} if kind_day == "HOLIDAY" else pattern["times"]
                    if saved and saved["kind"] != "WORK":
                        action = "Protected"
                    elif not selected:
                        if not saved:
                            day += timedelta(days=1)
                            continue
                        action = "Remove"
                        kind_day, times = "OFF", {key: None for key in TIME_FIELDS}
                    elif not saved:
                        action = "Add"
                    elif kind_day == saved["kind"] and times == saved["times"]:
                        action = "Existing"
                    else:
                        action = "Update"
                    shifts.append(dict(date=day.isoformat(), kind=kind_day, times=times, action=action,
                                       previous_id=saved["id"] if saved else None))
                    day += timedelta(days=1)
                if any(s["action"] in {"Update", "Remove"} for s in shifts):
                    warnings.append("Ordinary work shifts will be adjusted to match the CSV work pattern.")
            result.append(dict(kind=kind, number=number, name=name, team=team, level=row["Level"],
                retired=row["Retired_On"] or None, member_id=old.id if old else None,
                existing_identity=dict(name=old.name, team=old.team.name,
                    level=old.tech_level if kind == "TECH" else None,
                    retired=old.retired_at.isoformat() if kind == "TECH" and old.retired_at else None) if old else None,
                identity_status=identity_status, previous_level=old_level, set_level=set_level,
                dpo=dpo, previous_dpo=old_dpo, previous_inputs=history,
                governed=bool(old and kind == "TECH" and old.id in governed_ids), dpo_action=dpo_action,
                target_inputs=target_inputs,
                pattern=pattern, shifts=shifts, previous_shifts=old_shifts, warnings=warnings))
        except ValueError as exc:
            raise ValueError(f"CSV row {index}: {exc}") from None
    return result


def apply_roster_plan(store_id, plan, sha256):
    """Apply the reviewed roster, planning DPO and work pattern in one transaction."""
    teams = {team.name: team for team in Team.query.filter_by(store_id=store_id)}
    counts = dict(people=0, levels=0, dpos=0, shifts=0, updated_shifts=0, removed_shifts=0, protected=0, review=0)
    for row in plan:
        kind = row["kind"]
        if row["member_id"] is None:
            if row["team"] not in teams:
                teams[row["team"]] = Team(name=row["team"], store_id=store_id)
                db.session.add(teams[row["team"]])
            team = teams[row["team"]]
            if kind == "ASM":
                db.session.add(ASM(name=row["name"], asm_number=row["number"], team=team, store_id=store_id))
                counts["people"] += 1
                continue
            member = TeamMember(name=row["name"], tech_number=row["number"], tech_level=row["level"] or None,
                team=team, retired_at=datetime.combine(date.fromisoformat(row["retired"]), time.min) if row["retired"] else None,
                daily_production_objective=db.null(), hist_frh_total=db.null(), hist_days_in_period=db.null(),
                hist_vacation_days=db.null(), hist_training_days=db.null(), expected_lift_percent=db.null())
            db.session.add(member)
            counts["people"] += 1
        elif kind == "ASM":
            counts["review"] += bool(row["warnings"])
            continue
        else:
            member = db.session.get(TeamMember, row["member_id"])
        if row["set_level"]:
            member.tech_level = row["level"]
            counts["levels"] += 1
        if row["dpo_action"] in {"Initialize", "Update"}:
            for key, value in row["target_inputs"].items():
                setattr(member, key, value)
            counts["dpos"] += 1
        for shift in row["shifts"]:
            action = shift["action"]
            if action == "Protected":
                counts["protected"] += 1
                continue
            if action == "Remove":
                db.session.delete(db.session.get(ScheduleEntry, shift["previous_id"]))
                counts["removed_shifts"] += 1
                continue
            if action not in {"Add", "Update"}:
                continue
            values = {k: time.fromisoformat(v) if v else None for k, v in shift["times"].items()}
            tag = f"Initial roster CSV {sha256[:16]}"
            if action == "Add":
                db.session.add(ScheduleEntry(team_member=member, date=date.fromisoformat(shift["date"]),
                    schedule_type=shift["kind"], notes=tag, **values))
                counts["shifts"] += 1
            else:
                entry = db.session.get(ScheduleEntry, shift["previous_id"])
                entry.schedule_type = shift["kind"]
                for key, value in values.items():
                    setattr(entry, key, value)
                entry.notes = "\n".join(filter(None, (entry.notes, tag)))
                counts["updated_shifts"] += 1
        counts["review"] += bool(row["warnings"])
    return counts
