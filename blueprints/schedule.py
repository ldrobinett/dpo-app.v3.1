from flask import Blueprint, render_template, url_for, flash, redirect, request, abort, current_app
from flask_login import login_required, current_user
from extensions import db
from models import ScheduleEntry, Team, TeamMember, TeamSchedule, Holiday
from forms import (
    ScheduleEntryForm, TeamScheduleForm, RecurringScheduleForm,
    ScheduleEntryFilterForm
)
from datetime import date, time, timedelta, datetime
from dateutil.relativedelta import relativedelta
from collections import defaultdict
from pytz import timezone
from sqlalchemy.orm import joinedload
from sqlalchemy.exc import SQLAlchemyError
from utils.permissions import require_capability
from utils.schedule_generation import plan_recurring_schedule
import calendar # Needed for dynamic calendar logic

# Create the Blueprint
schedule_bp = Blueprint('schedule', __name__)

# --- HOLIDAY HELPER FUNCTIONS ---

def get_holiday_dates(year, start_month, end_month):
    """
    Retrieves and calculates all fixed and dynamic holiday dates within a year/month range.
    """
    holiday_dates = set()

    # Static Holidays
    static_holidays = {
        (1, 1): "New Years Day",
        (7, 4): "Fourth of July",
        (12, 25): "Christmas"
    }

    # Iterate through all months in the required range
    for month in range(start_month, end_month + 1):

        # 1. Static Holidays
        static_day_tuple = (month, 1) # Simplified check for 1st of month (New Years)
        if static_day_tuple in static_holidays and month == 1:
            try:
                holiday_dates.add(date(year, month, 1))
            except ValueError:
                pass

        static_day_tuple = (month, 4) # Simplified check for 4th of month (July 4th)
        if static_day_tuple in static_holidays and month == 7:
            try:
                holiday_dates.add(date(year, month, 4))
            except ValueError:
                pass

        static_day_tuple = (month, 25) # Simplified check for 25th of month (Christmas)
        if static_day_tuple in static_holidays and month == 12:
            try:
                holiday_dates.add(date(year, month, 25))
            except ValueError:
                pass


        # 2. Thanksgiving (Fourth Thursday of November)
        if month == 11:
            # We are looking for the 4th Thursday. Thursday is calendar.THURSDAY (3)
            c = calendar.Calendar(calendar.MONDAY) # Start week on Monday (0)

            # Use the CORRECT method: monthdayscalendar()
            occurrence_count = 0

            for week in c.monthdayscalendar(year, 11): # <-- FIX: Changed to monthdayscalendar()
                # The index for Thursday is 3 (Mon=0, Tue=1, Wed=2, Thu=3)
                day_of_week_index = 3
                day = week[day_of_week_index]

                # If day is > 0, it's a date in November
                if day > 0:
                    occurrence_count += 1
                    if occurrence_count == 4:
                        holiday_dates.add(date(year, 11, day))
                        break
        # Memorial Day (Last Monday in May)
        if month == 5:
            c = calendar.Calendar(calendar.MONDAY)

            last_monday = None

            for week in c.monthdayscalendar(year, 5):
                day = week[0]  # Monday index = 0
                if day != 0:
                    last_monday = day

            if last_monday:
                holiday_dates.add(date(year, 5, last_monday))

        # Labor Day (First Monday in September)
        if month == 9:
            c = calendar.Calendar(calendar.MONDAY)

            for week in c.monthdayscalendar(year, 9):
                day = week[0]  # Monday index = 0
                if day != 0:
                    holiday_dates.add(date(year, 9, day))
                    break
                
    return holiday_dates

def count_workdays(start_date, end_date, holidays):
    """
    Counts workdays (Mon–Sat) excluding Sundays and holidays
    """
    day_count = 0
    current = start_date

    while current <= end_date:
        is_sunday = current.weekday() == 6
        is_holiday = current in holidays

        if not is_sunday and not is_holiday:
            day_count += 1

        current += timedelta(days=1)

    return day_count

def get_team_member_choices(store_id):
    """Helper to fetch member objects for QuerySelectField choices."""
    return (
        TeamMember.query.join(Team)
        .filter(
            Team.store_id == store_id,
            TeamMember.retired_at.is_(None),
        )
        .order_by(TeamMember.name)
        .all()
    )

# --- ROUTES ---

@schedule_bp.route("/schedules", methods=['GET'])
@login_required
def schedules():
    filter_form = ScheduleEntryFilterForm(request.args)

    today = date.today()
    target_year = today.year
    target_month = today.month

    if filter_form.month_filter.data:
        try:
            year_str, month_str = filter_form.month_filter.data.split('-')
            target_year = int(year_str)
            target_month = int(month_str)
        except ValueError:
            pass

    filter_form.month_filter.data = f"{target_year:04d}-{target_month:02d}"

    start_date = date(target_year, target_month, 1)
    end_date = start_date + relativedelta(months=1) - timedelta(days=1)

    query = ScheduleEntry.query.options(
        joinedload(ScheduleEntry.team_member).joinedload(TeamMember.team)
    )

    query = query.filter(
        ScheduleEntry.date >= start_date,
        ScheduleEntry.date <= end_date
    )

    if filter_form.team.data and filter_form.team.data.id:
        team_id_to_filter = filter_form.team.data.id
        query = query.join(TeamMember).filter(TeamMember.team_id == team_id_to_filter)

    if filter_form.team_member.data and filter_form.team_member.data.id:
        member_id = filter_form.team_member.data.id
        query = query.filter(ScheduleEntry.team_member_id == member_id)

    all_entries = query.join(TeamMember).join(Team).order_by(
        Team.name,
        ScheduleEntry.date,
        TeamMember.name
    ).all()

    team_schedule = defaultdict(lambda: defaultdict(list))

    for entry in all_entries:
        if entry.team_member and entry.team_member.team:
            team_name = entry.team_member.team.name
            date_str = entry.date.strftime('%Y-%m-%d')
            team_schedule[team_name][date_str].append(entry)

    return render_template('schedules.html',
                             title=f'Team Schedules for {start_date.strftime("%B %Y")}',
                             team_schedule=team_schedule,
                             filter_form=filter_form)

@schedule_bp.route("/schedule_calendar")
@login_required
def schedule_calendar():
    store_id = current_user.store_id
    selected_team_id = request.args.get("team_id", type=int)
    teams = Team.query.filter_by(store_id=store_id).order_by(Team.name).all()
    if selected_team_id is not None and selected_team_id not in {team.id for team in teams}:
        abort(404)

    today = datetime.now(timezone("America/Los_Angeles")).date()
    try:
        anchor = date.fromisoformat(request.args.get("date", ""))
        if not 2 <= anchor.year <= 9998:
            raise ValueError
    except ValueError:
        anchor = today
    view = "month" if request.args.get("view") == "month" else "week"
    if view == "month":
        start = anchor.replace(day=1)
        following = start + relativedelta(months=1)
        previous = start - relativedelta(months=1)
    else:
        start = anchor - timedelta(days=anchor.weekday())
        following = start + timedelta(days=7)
        previous = start - timedelta(days=7)
    end = following - timedelta(days=1)

    query = (
        ScheduleEntry.query.join(TeamMember).join(Team)
        .options(joinedload(ScheduleEntry.team_member).joinedload(TeamMember.team))
        .filter(Team.store_id == store_id, ScheduleEntry.date.between(start, end))
    )
    if selected_team_id is not None:
        query = query.filter(Team.id == selected_team_id)
    entries = query.order_by(TeamMember.name, ScheduleEntry.start_time, ScheduleEntry.id).all()
    by_day = defaultdict(list)
    for entry in entries:
        retired_at = entry.team_member.retired_at
        if retired_at is None or entry.date < retired_at.date():
            by_day[entry.date].append(entry)

    days = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        working = defaultdict(list)
        away = defaultdict(list)
        other = []
        for entry in by_day[day]:
            if entry.schedule_type == "WORK":
                working[entry.team_member].append(entry)
            elif entry.schedule_type in {"PTO", "TRAINING", "HOLIDAY", "OFF"}:
                away[entry.team_member].append(entry)
            else:
                other.append(entry)

        working_teams = {member.team_id for member in working}
        recorded_teams = {member.team_id for member in away}
        teams_to_check = [
            team.name for team in teams if team.id in recorded_teams - working_teams
        ]
        days.append(dict(date=day, working=working, away=away, other=other,
                         teams_to_check=teams_to_check))

    return render_template(
        "schedule_calendar.html", title="Schedule", days=days, all_teams=teams,
        selected_team_id=selected_team_id, today=today, start=start, end=end,
        previous=previous, following=following, anchor=anchor, view=view,
    )


# NOTE: The combined route logic is not being used in your current setup, but good practice is to define it.
@schedule_bp.route("/schedule/entry/new_combined", methods=['GET', 'POST'], defaults={'entry_id': None})
@schedule_bp.route("/schedule/entry/edit_combined/<int:entry_id>", methods=['GET', 'POST'])
@login_required
def create_edit_schedule_entry_combined(entry_id):
    store_id = current_user.store_id

    if entry_id:
        entry = ScheduleEntry.query.get_or_404(entry_id)
        form = ScheduleEntryForm(obj=entry)
        form.date.data = entry.date
    else:
        entry = ScheduleEntry()
        form = ScheduleEntryForm()

    # Populate choices for QuerySelectField
    form.team_member.choices = get_team_member_choices(store_id)

    if form.validate_on_submit():
        # QuerySelectField returns the model object, so we access its id
        entry.team_member_id = form.team_member.data.id if form.team_member.data else None
        entry.date = form.date.data
        entry.start_time = form.start_time.data
        entry.end_time = form.end_time.data
        entry.lunch_start = form.lunch_start.data
        entry.lunch_end = form.lunch_end.data
        entry.notes = form.notes.data

        # --- NEW LOGIC: Save the Schedule Type ---
        entry.schedule_type = form.schedule_type.data
        # ----------------------------------------

        db.session.add(entry)
        db.session.commit()
        flash('Schedule entry saved successfully.', 'success')
        return redirect(url_for('schedule.schedule_calendar'))

    return render_template('create_edit_schedule_entry.html', form=form, title='Schedule Entry', is_edit=entry_id is not None)


@schedule_bp.route("/schedule/new", methods=['GET', 'POST'])
@login_required
def new_schedule_entry():
    store_id = current_user.store_id
    form = ScheduleEntryForm()
    # Populate choices for QuerySelectField manually
    form.team_member.choices = get_team_member_choices(store_id)

    if form.validate_on_submit():
        entry = ScheduleEntry()
        # QuerySelectField returns model object, manually set ID
        entry.team_member_id = form.team_member.data.id if form.team_member.data else None

        # Populate matching fields
        entry.date = form.date.data
        entry.start_time = form.start_time.data
        entry.end_time = form.end_time.data
        entry.lunch_start = form.lunch_start.data
        entry.lunch_end = form.lunch_end.data
        entry.notes = form.notes.data

        # --- NEW LOGIC: Save the Schedule Type ---
        entry.schedule_type = form.schedule_type.data
        # ----------------------------------------

        db.session.add(entry)
        db.session.commit()
        flash('Schedule entry created successfully!', 'success')
        return redirect(url_for('schedule.schedules'))

    return render_template('create_edit_schedule_entry.html', title='New Schedule Entry', form=form)

@schedule_bp.route("/copy_month_schedule", methods=["POST"])
@login_required
def copy_month_schedule():

    source_year = int(request.form.get("source_year"))
    source_month = int(request.form.get("source_month"))
    target_year = int(request.form.get("target_year"))
    target_month = int(request.form.get("target_month"))

    clear_existing = request.form.get("clear_existing") == "on"

    # -------------------------------------
    # SOURCE RANGE
    # -------------------------------------
    source_start = date(source_year, source_month, 1)
    source_end = date(
        source_year,
        source_month,
        calendar.monthrange(source_year, source_month)[1]
    )

    source_entries = (
        ScheduleEntry.query
        .join(TeamMember)
        .join(Team)
        .filter(
            Team.store_id == current_user.store_id,
            ScheduleEntry.date >= source_start,
            ScheduleEntry.date <= source_end
        )
        .all()
    )

    if not source_entries:
        flash("No schedules found in source month.", "warning")
        return redirect(url_for("schedule.schedule_calendar"))

    # -------------------------------------
    # BUILD WEEKDAY PATTERN (SKIP OFF)
    # -------------------------------------
    pattern = {}

    for entry in source_entries:

        if entry.schedule_type == "OFF":
            continue  # ✅ Skip days off automatically

        key = (entry.team_member_id, entry.date.weekday())

        # Only need one pattern per weekday
        if key not in pattern:
            pattern[key] = {
                "start_time": entry.start_time,
                "end_time": entry.end_time,
                "lunch_start": entry.lunch_start,
                "lunch_end": entry.lunch_end,
                "schedule_type": entry.schedule_type,
                "notes": entry.notes
            }

    # -------------------------------------
    # TARGET RANGE
    # -------------------------------------
    target_start = date(target_year, target_month, 1)
    target_end = date(
        target_year,
        target_month,
        calendar.monthrange(target_year, target_month)[1]
    )

    # -------------------------------------
    # CLEAR EXISTING IF REQUESTED
    # -------------------------------------
    if clear_existing:
        ScheduleEntry.query.join(TeamMember).join(Team).filter(
            Team.store_id == current_user.store_id,
            ScheduleEntry.date >= target_start,
            ScheduleEntry.date <= target_end
        ).delete(synchronize_session=False)

    # -------------------------------------
    # BUILD TARGET MONTH
    # -------------------------------------
    created = 0
    total_days = calendar.monthrange(target_year, target_month)[1]

    for day in range(1, total_days + 1):

        current_date = date(target_year, target_month, day)
        weekday = current_date.weekday()

        for (team_member_id, pattern_weekday), values in pattern.items():

            if weekday != pattern_weekday:
                continue

            # Skip if not clearing and already exists
            if not clear_existing:
                existing = ScheduleEntry.query.filter_by(
                    team_member_id=team_member_id,
                    date=current_date
                ).first()

                if existing:
                    continue

            new_entry = ScheduleEntry(
                team_member_id=team_member_id,
                date=current_date,
                start_time=values["start_time"],
                end_time=values["end_time"],
                lunch_start=values["lunch_start"],
                lunch_end=values["lunch_end"],
                schedule_type=values["schedule_type"],
                notes=values["notes"]
            )

            db.session.add(new_entry)
            created += 1

    db.session.commit()

    flash(f"Schedule copied successfully. {created} entries created.", "success")

    return redirect(url_for("schedule.schedule_calendar"))

@schedule_bp.route("/schedule/<int:entry_id>/edit", methods=['GET', 'POST'])
@login_required
def edit_schedule_entry(entry_id):
    store_id = current_user.store_id
    entry = ScheduleEntry.query.get_or_404(entry_id)
    form = ScheduleEntryForm(obj=entry)
    # Populate choices for QuerySelectField manually
    form.team_member.choices = get_team_member_choices(store_id)

    if form.validate_on_submit():
        # QuerySelectField returns model object, manually set ID
        entry.team_member_id = form.team_member.data.id if form.team_member.data else None

        # Populate matching fields
        entry.date = form.date.data
        entry.start_time = form.start_time.data
        entry.end_time = form.end_time.data
        entry.lunch_start = form.lunch_start.data
        entry.lunch_end = form.lunch_end.data
        entry.notes = form.notes.data

        # --- NEW LOGIC: Save the Schedule Type ---
        entry.schedule_type = form.schedule_type.data
        # ----------------------------------------

        db.session.commit()
        flash('Schedule entry updated successfully!', 'success')
        return redirect(url_for('schedule.schedules'))

    return render_template('create_edit_schedule_entry.html', title='Edit Schedule Entry', form=form)

@schedule_bp.route("/schedule/<int:entry_id>/delete", methods=['POST'])
@login_required
def delete_schedule_entry(entry_id):
    entry = ScheduleEntry.query.get_or_404(entry_id)
    db.session.delete(entry)
    db.session.commit()
    flash('Schedule entry deleted successfully!', 'success')
    return redirect(url_for('schedule.schedules'))

@schedule_bp.route("/team_schedules")
@login_required
def team_schedules():
    all_team_schedules = TeamSchedule.query.options(
        joinedload(TeamSchedule.team)
    ).order_by(TeamSchedule.team_id, TeamSchedule.day_of_week).all()
    return render_template('team_schedules.html',
                             title='Team Schedules',
                             team_schedules=all_team_schedules)

@schedule_bp.route("/team_schedule/new", methods=['GET', 'POST'])
@login_required
def new_team_schedule():
    form = TeamScheduleForm()
    if form.validate_on_submit():
        schedule = TeamSchedule()
        form.populate_obj(schedule)
        schedule.team = form.team.data
        db.session.add(schedule)
        db.session.commit()
        flash('Team schedule created successfully!', 'success')
        return redirect(url_for('schedule.team_schedules'))
    return render_template('create_edit_team_schedule.html', title='New Team Schedule', form=form)

@schedule_bp.route("/team_schedule/<int:schedule_id>/edit", methods=['GET', 'POST'])
@login_required
def edit_team_schedule(schedule_id):
    schedule = TeamSchedule.query.get_or_404(schedule_id)
    form = TeamScheduleForm(obj=schedule)
    if form.validate_on_submit():
        form.populate_obj(schedule)
        schedule.team = form.team.data
        db.session.commit()
        flash('Team schedule updated successfully!', 'success')
        return redirect(url_for('schedule.team_schedules'))
    return render_template('create_edit_team_schedule.html', title='Edit Team Schedule', form=form)

@schedule_bp.route("/team_schedule/<int:schedule_id>/delete", methods=['POST'])
@login_required
def delete_team_schedule(schedule_id):
    schedule = TeamSchedule.query.get_or_404(schedule_id)
    db.session.delete(schedule)
    db.session.commit()
    flash('Team schedule deleted successfully!', 'success')
    return redirect(url_for('schedule.team_schedules'))

@schedule_bp.route("/generate_schedule", methods=['GET', 'POST'])
@login_required
@require_capability("schedule.manage")
def generate_schedule():
    store_id = getattr(current_user, "store_id", None)
    if store_id is None:
        abort(403)
    form = RecurringScheduleForm()
    # QuerySelectField uses .query, not .choices, for selection and validation.
    form.team.query = Team.query.filter_by(store_id=store_id).order_by(Team.name)
    member_query = TeamMember.query.join(Team).filter(
        Team.store_id == store_id,
        TeamMember.retired_at.is_(None),
    )
    form.team_member.query = member_query.order_by(TeamMember.name)
    created_schedules = None
    from services.store_setup import month_bounds, operating_today, parse_month, valid_shift
    from services.setup_review import last_receipt
    guided = request.args.get("setup_step") == "schedule"
    month_key = None
    prefill_message = None
    if guided:
        try:
            selected_month = parse_month(request.args.get("month"))
        except ValueError:
            abort(400)
        month_key = selected_month.strftime("%Y-%m")
        first, last = month_bounds(selected_month)

    if request.method == "GET" and request.args.get("load_pattern") == "1":
        member = member_query.filter(TeamMember.id == request.args.get("member", type=int)).first()
        if not member:
            abort(404)
        if guided:
            range_start, range_end = max(first, operating_today()), last
        else:
            try:
                range_start = date.fromisoformat(request.args["start"]) if request.args.get("start") else operating_today()
                range_end = date.fromisoformat(request.args["end"]) if request.args.get("end") else month_bounds(range_start)[1]
            except ValueError:
                abort(400)
        if range_start > range_end:
            abort(400, "Choose a current or future schedule range.")
        form.team_member.data = member
        form.start_date.data, form.end_date.data = range_start, range_end
        form.operation.data = "replace"
        saved = ScheduleEntry.query.filter_by(team_member_id=member.id).filter(
            ScheduleEntry.date.between(range_start, range_end)).order_by(ScheduleEntry.date).all()
        work = [entry for entry in saved if entry.schedule_type == "WORK"]
        fields = ("start_time", "end_time", "lunch_start", "lunch_end")
        signatures = {tuple(getattr(entry, key) for key in fields) for entry in work}
        import_pattern = None
        receipt = last_receipt(store_id, range_start.strftime("%Y-%m"))
        if receipt and range_start.year == range_end.year and range_start.month == range_end.month:
            source = next((row for row in receipt["plan"]
                if row["kind"] == "TECH" and row["number"] == str(member.tech_number or "").strip()
                and row["name"] == member.name and row["team"] == member.team.name), None)
            if source and source["pattern"]:
                import_pattern = source["pattern"]
        # Prefer the imported pattern if it still matches every editable date.
        # Protected exceptions may hide a recurring weekday entirely.
        if import_pattern and len({entry.date for entry in saved}) != len(saved):
            import_pattern = None
        if import_pattern:
            by_date = {entry.date: entry for entry in saved}
            holidays = get_holiday_dates(range_start.year, range_start.month, range_start.month)
            day = range_start
            while day <= range_end:
                entry = by_date.get(day)
                selected = day.weekday() in import_pattern["days"]
                if not entry or entry.schedule_type == "WORK":
                    if bool(entry) != (selected and day not in holidays) or (entry and any(
                        (getattr(entry, key).isoformat() if getattr(entry, key) else None) != import_pattern["times"][key]
                        for key in fields)):
                        import_pattern = None
                        break
                day += timedelta(days=1)
        if import_pattern:
            form.days_of_week.data = import_pattern["days"]
            for key in fields:
                value = import_pattern["times"][key]
                getattr(form, key).data = time.fromisoformat(value) if value else None
            prefill_message = "Imported working days and shift times loaded. Change only what you need."
        elif work and len(signatures) == 1 and all(valid_shift(entry) for entry in work) and len({entry.date for entry in saved}) == len(saved):
            form.days_of_week.data = sorted({entry.date.weekday() for entry in work})
            for key, value in zip(fields, next(iter(signatures))):
                getattr(form, key).data = value
            prefill_message = "Saved working days and shift times loaded. Check the pattern before saving."
        else:
            prefill_message = "No single saved shift pattern could be loaded. Review individual dates in the calendar, or enter an intentional replacement pattern."
        created_schedules = saved


    if form.validate_on_submit():
        start_date = form.start_date.data
        end_date = form.end_date.data
        target_query = member_query
        if form.team_member.data:
            target_query = target_query.filter(TeamMember.id == form.team_member.data.id)
            if form.team.data:
                target_query = target_query.filter(TeamMember.team_id == form.team.data.id)
            target_name = form.team_member.data.name
        else:
            target_query = target_query.filter(TeamMember.team_id == form.team.data.id)
            target_name = form.team.data.name

        try:
            if guided and (start_date < max(first, operating_today()) or end_date > last or not form.team_member.data):
                raise ValueError("Adjust one technician for today or later within the selected setup month.")
            # PostgreSQL locks include dates without existing entries by locking
            # their technicians first. Keep acquisition order stable across teams.
            members = target_query.order_by(TeamMember.id).with_for_update(of=TeamMember).all()
            member_ids = [member.id for member in members]
            if not member_ids:
                raise ValueError('No active technicians are available in the selected target.')
            holidays = set()
            for year in range(start_date.year, end_date.year + 1):
                first_month = start_date.month if year == start_date.year else 1
                last_month = end_date.month if year == end_date.year else 12
                holidays.update(get_holiday_dates(year, first_month, last_month))

            existing = ScheduleEntry.query.filter(
                ScheduleEntry.team_member_id.in_(member_ids),
                ScheduleEntry.date >= start_date,
                ScheduleEntry.date <= end_date,
            ).order_by(ScheduleEntry.id).all()
            plan = plan_recurring_schedule(
                member_ids, existing, start_date, end_date, form.days_of_week.data,
                holidays,
                {key: getattr(form, key).data for key in (
                    'start_time', 'end_time', 'lunch_start', 'lunch_end', 'notes',
                )},
                replace=form.operation.data == 'replace',
            )
            for entry in plan.deletes:
                db.session.delete(entry)
            for entry, values in plan.updates:
                if guided and not form.notes.data and entry.notes and values["schedule_type"] == "WORK":
                    values["notes"] = entry.notes
                for key, value in values.items():
                    setattr(entry, key, value)
            db.session.add_all([ScheduleEntry(**values) for values in plan.creates])
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('Recurring schedule save failed')
            flash('Schedules could not be saved. No changes were applied. Please try again.', 'danger')
        else:
            flash(
                f'Schedules saved for {target_name}: {len(plan.creates)} added, '
                f'{len(plan.updates)} updated, {len(plan.deletes)} removed, '
                f'{plan.unchanged} unchanged, {plan.protected} protected exceptions.',
                'success',
            )
            # Return to the guided review rather than requiring another setup entry.
            if guided:
                return redirect(url_for("onboarding.review_schedule", month=month_key))
            # POST/Redirect/GET prevents browser refresh from reapplying a save.
            return redirect(url_for(
                'schedule.generate_schedule', start=start_date.isoformat(),
                end=end_date.isoformat(),
                member=form.team_member.data.id if form.team_member.data else None,
                team=form.team.data.id if form.team.data else None,
            ))

    if request.method == 'GET' and request.args.get('start') and request.args.get('end'):
        # Read-only result view after redirect; never trust query-string target IDs.
        try:
            result_start = date.fromisoformat(request.args['start'])
            result_end = date.fromisoformat(request.args['end'])
            result_members = member_query
            member_id = request.args.get('member', type=int)
            team_id = request.args.get('team', type=int)
            if result_end < result_start or not (member_id or team_id):
                raise ValueError('Invalid result range or target.')
            if member_id:
                result_members = result_members.filter(TeamMember.id == member_id)
            if team_id:
                result_members = result_members.filter(TeamMember.team_id == team_id)
            result_ids = [member.id for member in result_members.all()]
            created_schedules = ScheduleEntry.query.filter(
                ScheduleEntry.team_member_id.in_(result_ids),
                ScheduleEntry.date >= result_start,
                ScheduleEntry.date <= result_end,
            ).options(joinedload(ScheduleEntry.team_member)).order_by(
                ScheduleEntry.date, ScheduleEntry.team_member_id,
            ).all()
        except ValueError:
            flash('The saved schedule view has an invalid date range or target.', 'warning')

    return render_template('generate_schedules.html', title='Create/Modify Team Schedules',
                           form=form, created_schedules=created_schedules, guided=guided, month_key=month_key,
                           prefill_message=prefill_message)
