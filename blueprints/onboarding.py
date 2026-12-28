import csv
from wtforms.validators import Optional
import io
import time
from datetime import datetime, date, timedelta
import calendar
from flask import Blueprint, abort, render_template, url_for, flash, redirect, request, make_response
from flask_login import login_required, current_user
from extensions import db, bcrypt
from models import OnboardingTicket, User, FinancialInputs, StoreForecastInputs, Team, TeamMember, ASM, ScheduleEntry, Role, Capability, ManagedStore
from forms import OnboardingForm, StoreSettingsForm, BulkTeamUploadForm
from utils.permissions import require_capability

from services.store_setup import setup_steps, parse_month, operating_today, step_url, requested_setup_month
from blueprints.setup_imports import register_setup_imports
from blueprints.initial_setup import register_initial_setup
from blueprints.month_closeout import register_month_closeout
from services.month_closeout import closeout_period

onboarding_bp = Blueprint('onboarding', __name__)
register_setup_imports(onboarding_bp)
register_initial_setup(onboarding_bp)
register_month_closeout(onboarding_bp)


@onboarding_bp.get("/manage/store-setup")
@login_required
@require_capability("onboarding.manage")
def store_setup():
    if current_user.is_operator:
        abort(403)
    store = db.session.get(ManagedStore, current_user.store_id)
    if store is None:
        abort(403)
    try:
        month = requested_setup_month()
    except ValueError as exc:
        abort(400, str(exc))
    steps = setup_steps(store, month)
    closeout_start, closeout_end = closeout_period(month)
    return render_template("store_setup.html", title="Store Setup", store=store,
                           steps=steps, month=month, month_key=month.strftime("%Y-%m"),
                           current_month=month >= operating_today().replace(day=1),
                           future_month=month > operating_today().replace(day=1),
                           next_month=(operating_today().replace(day=28) + timedelta(days=4)).replace(day=1).strftime("%Y-%m"),
                           current_month_key=operating_today().strftime("%Y-%m"),
                           closeout_start=closeout_start, closeout_end=closeout_end,
                           closeout_open=operating_today() >= closeout_end,
                           plan_completed=sum(step["status"] == "complete" for step in steps[:5]),
                           closeout_completed=sum(step["status"] == "complete" for step in steps[5:8]))

# ==========================================
# 1. ADMIN & SETUP ROUTES
# ==========================================

@onboarding_bp.route("/admin/generate_invite", methods=['GET', 'POST'])
# @login_required (Add this later to protect it)
def generate_invite():
    email = request.args.get('email')
    if not email:
        return "Please provide an email param", 400

    ticket = OnboardingTicket(email=email)
    db.session.add(ticket)
    db.session.commit()

    link = url_for('onboarding.setup_store', token=ticket.token, _external=True)
    return f"Send this link to the manager: <br> <a href='{link}'>{link}</a>"

#helper route attach capabilities to role
def attach_caps(role, keys):
    for key in keys:
        cap = Capability.query.filter_by(key=key).first()
        if cap:
            role.capabilities.append(cap)
        else:
            # Optional: surface missing capability keys during setup
            flash(f"Missing capability in DB: {key}", "warning")

@onboarding_bp.route("/setup/<token>", methods=['GET', 'POST'])
def setup_store(token):
    ticket = OnboardingTicket.query.filter_by(token=token).first_or_404()

    if ticket.is_used:
        flash('This setup link has already been used.', 'warning')
        return redirect(url_for('auth.login'))

    form = OnboardingForm()

    if form.validate_on_submit():
        # 1. Create User
        hashed_password = bcrypt.generate_password_hash(form.password.data).decode('utf-8')
        new_store_id = int(time.time())

        user = User(
            username=form.username.data,
            password=hashed_password,
            store_id=new_store_id
        )
        db.session.add(user)
        db.session.flush()

        # 2. Create Main Team
        main_team = Team(name=form.store_name.data, store_id=new_store_id)
        db.session.add(main_team)

        #2A. Create default roles for this store
        admin_role = Role(name="Admin", store_id=new_store_id)
        manager_role = Role(name="Manager", store_id=new_store_id)
        advisor_role = Role(name="Advisor", store_id=new_store_id)
        tech_role = Role(name="Technician", store_id=new_store_id)

        db.session.add_all([admin_role, manager_role, advisor_role, tech_role])
        db.session.flush()

        # 2B. Attach capabilities to roles (must already exist in capability table)
        attach_caps(admin_role, [
            "manage.view",
            "users.manage",
            "teams.manage",
            "schedule.manage",
            "finance.view",
            "routesheet.view",
            "routesheet.edit",
            "worklog.manage",
            "onboarding.manage",  # ← keep this here
        ])


        attach_caps(manager_role, [
            "finance.view",
            "routesheet.view",
            "routesheet.edit",
            "teams.manage",
            "worklog.manage",
            "schedule.manage",
        ])

        attach_caps(advisor_role, [
            "routesheet.view",
            "routesheet.edit",
        ])

        attach_caps(tech_role, [
            "routesheet.view",
        ])

        # 2C. Make the onboarding manager an Admin
        user.roles.append(admin_role)

        # 3. Create Financial Inputs
        fin_inputs = FinancialInputs(
            user_id=user.id,
            effective_labor_rate=form.elr.data,
            parts_to_labor_ratio=form.parts_to_labor.data,
            labor_margin=form.labor_margin.data,
            parts_margin=form.parts_margin.data,
            cp_effective_labor_rate=form.cp_elr.data,
            cp_parts_to_labor_ratio=form.cp_parts_to_labor.data,
            cp_labor_margin=form.cp_labor_margin.data,
            cp_parts_margin=form.cp_parts_margin.data,
            bays_with_lifts=form.bays_with_lifts.data,
            bays_without_lifts=form.bays_without_lifts.data,
            other_ro_gross=form.other_ro_gross.data,
            unapplied_time_cost=form.unapplied_time_cost.data,
            parts_retail_gross=form.parts_retail_gross.data,
            wholesale_gross=form.wholesale_gross.data,
            parts_inventory_adjust=form.parts_inventory_adjust.data,
            parts_allowance=form.parts_allowance.data,
            purchase_discounts=form.purchase_discounts.data,
            parts_fill_rate=form.parts_fill_rate.data,
            parts_turn_rate=form.parts_turn_rate.data
        )
        db.session.add(fin_inputs)

        # 4. Close Ticket
        ticket.is_used = True
        db.session.commit()

        flash('Store setup complete! Please log in.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('onboarding_worksheet.html', form=form, title='Dealership Setup Worksheet')

@onboarding_bp.route("/manage/initial_setup", methods=['GET', 'POST'])
@login_required
@require_capability("onboarding.manage")
def review_setup():
    form = StoreSettingsForm()
    store = ManagedStore.query.filter_by(
        id=current_user.store_id
    ).first()
    if store is None:
        abort(403)

    fin_inputs = FinancialInputs.query.filter_by(
        user_id=current_user.id
    ).first()

    shared_inputs = db.session.get(StoreForecastInputs, current_user.store_id)
    forecast_fields = {
        'elr': 'effective_labor_rate', 'parts_to_labor': 'parts_to_labor_ratio',
        'labor_margin': 'labor_margin', 'parts_margin': 'parts_margin',
        **{name: name for name in ('other_ro_gross', 'unapplied_time_cost',
           'parts_retail_gross', 'wholesale_gross', 'parts_inventory_adjust',
           'parts_allowance', 'purchase_discounts')},
    }
    if shared_inputs:
        for field in forecast_fields:
            form[field].render_kw = {'readonly': True}
            form[field].validators = [Optional()]

    # =========================
    # GET – Pre-fill Form
    # =========================
    if request.method == 'GET':

        if store:
            form.store_name.data = store.name

        if fin_inputs:
            form.elr.data = fin_inputs.effective_labor_rate
            form.parts_to_labor.data = fin_inputs.parts_to_labor_ratio
            form.labor_margin.data = fin_inputs.labor_margin
            form.parts_margin.data = fin_inputs.parts_margin
            form.cp_elr.data = fin_inputs.cp_effective_labor_rate
            form.cp_parts_to_labor.data = fin_inputs.cp_parts_to_labor_ratio
            form.cp_labor_margin.data = fin_inputs.cp_labor_margin
            form.cp_parts_margin.data = fin_inputs.cp_parts_margin
            form.bays_with_lifts.data = fin_inputs.bays_with_lifts
            form.bays_without_lifts.data = fin_inputs.bays_without_lifts
            form.other_ro_gross.data = fin_inputs.other_ro_gross
            form.unapplied_time_cost.data = fin_inputs.unapplied_time_cost
            form.parts_retail_gross.data = fin_inputs.parts_retail_gross
            form.wholesale_gross.data = fin_inputs.wholesale_gross
            form.parts_inventory_adjust.data = fin_inputs.parts_inventory_adjust
            form.parts_allowance.data = fin_inputs.parts_allowance
            form.purchase_discounts.data = fin_inputs.purchase_discounts
            form.parts_fill_rate.data = fin_inputs.parts_fill_rate
            form.parts_turn_rate.data = fin_inputs.parts_turn_rate

    if request.method == 'GET' and shared_inputs:
        for field, attribute in forecast_fields.items():
            form[field].data = shared_inputs.values.get(attribute)

    # =========================
    # POST – Save Changes
    # =========================
    if form.validate_on_submit():

        new_name = form.store_name.data.strip()

        # Update store name (Dealer Name)
        if store and store.name != new_name:
            store.name = new_name

        # Ensure financial inputs exist
        if not fin_inputs:
            fin_inputs = FinancialInputs(user_id=current_user.id)
            db.session.add(fin_inputs)

        if not shared_inputs:
            for field, attribute in forecast_fields.items():
                setattr(fin_inputs, attribute, form[field].data)
        fin_inputs.cp_effective_labor_rate = form.cp_elr.data
        fin_inputs.cp_parts_to_labor_ratio = form.cp_parts_to_labor.data
        fin_inputs.cp_labor_margin = form.cp_labor_margin.data
        fin_inputs.cp_parts_margin = form.cp_parts_margin.data
        fin_inputs.bays_with_lifts = form.bays_with_lifts.data
        fin_inputs.bays_without_lifts = form.bays_without_lifts.data
        fin_inputs.parts_fill_rate = form.parts_fill_rate.data
        fin_inputs.parts_turn_rate = form.parts_turn_rate.data

        db.session.commit()

        flash('Store settings updated successfully.', 'success')
        if request.args.get("setup") == "1" and request.form.get("continue") == "yes":
            return redirect(step_url("store", request.args.get("month")))
        return redirect(url_for('onboarding.review_setup', setup=request.args.get("setup"), month=request.args.get("month")))

    return render_template(
        'store_settings.html',
        form=form,
        title='Initial Setup Review',
        shared_forecast_inputs=bool(shared_inputs)
    )


# ==========================================
# 2. BULK TEAM UPLOAD ROUTES
# ==========================================

@onboarding_bp.route("/onboarding/download_sample", methods=['GET'])
@login_required
def download_sample_csv():
    """Generates a sample CSV file for the user to fill out."""
    header = [
        'Type', 'Name', 'Number', 'Team', 'Level',
        '10_Wk_FRH', '10_Wk_Days_Off',
        'Work_Days', 'Start_Time', 'End_Time', 'Lunch_Start', 'Lunch_End', 'Retired_On'
    ]

    rows = [
        ['ASM', 'John Advisor', '101', 'Blue Team', '', '', '', 'Mon;Tue;Wed;Thu;Fri', '07:00', '16:00', '12:00', '13:00'],
        ['Tech', 'Mike Mechanic', '1101', 'Blue Team', 'A', '450.0', '2', 'Tue;Wed;Thu;Fri;Sat', '08:00', '17:00', '12:00', '13:00'],
        ['Tech', 'Sarah Service', '1102', 'Red Team', 'B', '380.5', '0', '', '', '', '', '']
    ]

    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(header)
    cw.writerows(rows)

    output = make_response(si.getvalue())
    output.headers["Content-Disposition"] = "attachment; filename=team_upload_template.csv"
    output.headers["Content-type"] = "text/csv"
    return output

@onboarding_bp.route("/onboarding/team_upload", methods=['GET', 'POST'])
@login_required
@require_capability("onboarding.manage")
def team_upload():
    if request.args.get("setup") == "1":
        return redirect(url_for("onboarding.bulk_roster_setup", month=request.args.get("month")))
    form = BulkTeamUploadForm()

    if form.validate_on_submit():
        f = form.csv_file.data
        if form.roster_only.data:
            try:
                imported = import_roster(current_user.store_id, f.stream.read(2_000_001))
            except (ValueError, UnicodeError, csv.Error) as error:
                db.session.rollback()
                form.csv_file.errors.append(str(error))
            else:
                db.session.commit()
                flash(f"Added {imported} roster entries. Existing entries were skipped.", "success")
                return redirect(url_for(".store_setup"))
            return render_template('onboarding_team_upload.html', form=form, title='Bulk Team Upload')
        if not form.default_start_time.data or not form.default_end_time.data:
            form.default_start_time.errors.append("Enter default start and end times to generate schedules.")
            return render_template('onboarding_team_upload.html', form=form, title='Bulk Team Upload')
        stream = io.TextIOWrapper(f.stream, encoding="UTF-8", newline=None)
        csv_input = csv.reader(stream)

        # Skip header
        next(csv_input, None)

        count_created = 0
        errors = []

        today = date.today()
        start_date = date(today.year, today.month, 1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_date = date(today.year, today.month, last_day)

        def parse_time(t_str):
            try:
                if t_str and ':' in t_str:
                    return datetime.strptime(t_str.strip(), '%H:%M').time()
            except ValueError:
                pass
            return None

        def parse_days(d_str):
            if not d_str: return None
            d_str = d_str.lower()
            target_ints = []
            days_map = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}
            for day_name, day_int in days_map.items():
                if day_name in d_str:
                    target_ints.append(day_int)
            return target_ints

        for row_index, row in enumerate(csv_input, start=2):
            if not row:
                continue

            try:
                row_type = row[0].strip().upper()
                name = row[1].strip()
                number = row[2].strip()
                team_name = row[3].strip()
            except IndexError:
                errors.append(f"Row {row_index}: missing required columns.")
                continue

            if not row_type or not name or not team_name:
                errors.append(f"Row {row_index}: missing type, name, or team.")
                continue

            team = Team.query.filter_by(name=team_name, store_id=current_user.store_id).first()
            if not team:
                team = Team(name=team_name, store_id=current_user.store_id)
                db.session.add(team)
                db.session.flush()

            person = None

            if 'ASM' in row_type:
                existing = ASM.query.filter_by(asm_number=number, store_id=current_user.store_id).first()
                if not existing:
                    person = ASM(
                        name=name,
                        asm_number=number,
                        team_id=team.id,
                        store_id=current_user.store_id
                    )
                    db.session.add(person)

            elif 'TECH' in row_type:
                level = row[4].strip() if len(row) > 4 else ''
                try:
                    raw_frh = float(row[5]) if len(row) > 5 and row[5] else 0.0
                    days_off = int(row[6]) if len(row) > 6 and row[6] else 0
                except ValueError:
                    errors.append(f"Row {row_index}: invalid FRH or days off value.")
                    continue

                total_work_days = 50 - days_off
                calc_dpo = 0.0
                if total_work_days > 0:
                    calc_dpo = raw_frh / total_work_days

                existing = TeamMember.query.filter_by(tech_number=number, team_id=team.id).first()
                if not existing:
                    person = TeamMember(
                        name=name,
                        tech_number=number,
                        team_id=team.id,
                        tech_level=level,
                        dpo_calculation_mode='manual',
                        daily_production_objective=round(calc_dpo, 1),
                        hist_frh_total=raw_frh,
                        hist_days_in_period=50,
                        hist_vacation_days=days_off
                    )
                    db.session.add(person)

            db.session.flush()

            if person and hasattr(person, 'id'):
                csv_days = parse_days(row[7]) if len(row) > 7 else None
                work_days = csv_days if csv_days else [0, 1, 2, 3, 4]

                s_time = parse_time(row[8]) if len(row) > 8 else form.default_start_time.data
                e_time = parse_time(row[9]) if len(row) > 9 else form.default_end_time.data
                l_start = parse_time(row[10]) if len(row) > 10 else form.default_lunch_start.data
                l_end = parse_time(row[11]) if len(row) > 11 else form.default_lunch_end.data

                if isinstance(person, TeamMember):
                    current_day = start_date
                    while current_day <= end_date:
                        if current_day.weekday() in work_days:
                            exists = ScheduleEntry.query.filter_by(team_member_id=person.id, date=current_day).first()
                            if not exists:
                                entry = ScheduleEntry(
                                    team_member_id=person.id,
                                    date=current_day,
                                    start_time=s_time,
                                    end_time=e_time,
                                    lunch_start=l_start,
                                    lunch_end=l_end,
                                    schedule_type='WORK'
                                )
                                db.session.add(entry)
                        current_day += timedelta(days=1)

            count_created += 1

        db.session.commit()
        if errors:
            for message in errors:
                flash(message, 'warning')
        flash(f'Successfully imported {count_created} rows and generated schedules!', 'success')
        return redirect(url_for('teams.teams'))

    return render_template('onboarding_team_upload.html', form=form, title='Bulk Team Upload')


def import_roster(store_id, raw):
    if len(raw) > 2_000_000:
        raise ValueError("Choose a roster CSV under 2 MB.")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if not {"Type", "Name", "Number", "Team"}.issubset(reader.fieldnames or ()):
        raise ValueError("Use the roster template with Type, Name, Number, and Team.")
    entries = {}
    for row in reader:
        if not any(value for value in row.values()):
            continue
        kind, name, number, team = [(row.get(key) or "").strip() for key in ("Type", "Name", "Number", "Team")]
        if kind.upper() not in {"TECH", "ASM"} or not name or not number or not team:
            raise ValueError(f"Row {reader.line_num} needs Tech or ASM, a name, DMS number, and team.")
        if len(name) > 100 or len(team) > 100 or len(number) > 20:
            raise ValueError(f"Check the name, team, or DMS number length at row {reader.line_num}.")
        retired_on = (row.get("Retired_On") or "").strip()
        try:
            retired = datetime.combine(date.fromisoformat(retired_on), datetime.min.time()) if retired_on else None
        except ValueError:
            raise ValueError(f"Row {reader.line_num} needs a retirement date in YYYY-MM-DD format.") from None
        key = kind.upper(), number
        if key in entries or (retired and key[0] != "TECH"):
            raise ValueError(f"Check duplicate numbers and technician retirement dates at row {reader.line_num}.")
        entries[key] = name, team, retired
    if not entries:
        raise ValueError("The roster CSV has no personnel rows.")
    teams = {team.name: team for team in Team.query.filter_by(store_id=store_id)}
    existing = {("TECH", member.tech_number) for member in TeamMember.query.join(Team).filter(Team.store_id == store_id)}
    existing.update(("ASM", member.asm_number) for member in ASM.query.filter_by(store_id=store_id))
    imported = 0
    for (kind, number), (name, team_name, retired) in entries.items():
        if (kind, number) in existing:
            continue
        if team_name not in teams:
            teams[team_name] = Team(name=team_name, store_id=store_id)
            db.session.add(teams[team_name])
        team = teams[team_name]
        if kind == "TECH":
            db.session.add(TeamMember(
                name=name, tech_number=number, team=team, retired_at=retired,
                daily_production_objective=db.null(), hist_frh_total=db.null(), hist_days_in_period=db.null(),
            ))
        else:
            db.session.add(ASM(name=name, asm_number=number, team=team, store_id=store_id))
        imported += 1
    return imported
