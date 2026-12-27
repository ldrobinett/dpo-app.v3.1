import logging
import os

from flask import Flask, redirect, request, url_for, session
from flask_login import current_user
from flask_migrate import Migrate
from utils.permissions import can
from extensions import db, login_manager, bcrypt
from models import User, OperatorUser
from config import PRODTRACKER_VERSION
import pytz
pacific = pytz.timezone("US/Pacific")

def create_app():
    app = Flask(__name__, instance_relative_config=True)
    app.jinja_env.globals["can"] = can
    # -------------------------------------------------
    # Core config
    # -------------------------------------------------
    app.config["SECRET_KEY"] = os.environ.get(
        "SECRET_KEY", "dev-insecure-key-change-me"
    )

    # Ensure instance folder exists (CRITICAL on Windows)
    os.makedirs(app.instance_path, exist_ok=True)

    # -------------------------------------------------
    # Database config
    # -------------------------------------------------
    database_url = os.environ.get("DATABASE_URL")

    if database_url:
        app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    else:
        db_path = os.path.join(app.instance_path, "site.db")
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"

    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    # -------------------------------------------------
    # Cookie / session hardening
    # -------------------------------------------------
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (
        os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
    )
    # -------------------------------------------------
    # Time zone
    # -------------------------------------------------
    @app.template_filter("pst")
    def convert_to_pacific(dt):
        if not dt:
            return None

        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)

        return dt.astimezone(pacific)



    # -------------------------------------------------
    # Extensions
    # -------------------------------------------------
    db.init_app(app)
    bcrypt.init_app(app)
    login_manager.init_app(app)
    import models
    import mi_v5.models.enterprise
    migrate = Migrate(app, db)

    #--------------------------------------------------
    #Prodtracker Version
    #--------------------------------------------------
    @app.context_processor
    def inject_app_info():
        return dict(prodtracker_version=PRODTRACKER_VERSION)

    @app.context_processor
    def inject_setup_navigation():
        from services.store_setup import STEPS, STEP_ENDPOINTS, parse_month, step_url, requested_setup_month, default_setup_month
        if not current_user.is_authenticated or current_user.is_operator or not can("onboarding.manage"):
            return {}
        step_id = next((key for key, endpoints in STEP_ENDPOINTS.items()
                        if request.endpoint in endpoints), None)
        if request.endpoint == "onboarding.month_closeout":
            step_id = request.view_args.get("kind")
        if request.endpoint == "teams.edit_team_member" and request.args.get("setup_step") == "dpo":
            step_id = "dpo"
        if request.endpoint == "onboarding.store_setup" or step_id:
            month_arg = request.args.get("month")
            if month_arg or request.endpoint == "onboarding.store_setup":
                try:
                    month = requested_setup_month()
                except ValueError:
                    month = parse_month(None)
                session["store_setup_period"] = [current_user.get_id(), current_user.store_id, month.strftime("%Y-%m")]
        if not step_id:
            return {}
        stored = session.get("store_setup_period")
        month_key = stored[2] if stored and len(stored) == 3 and stored[:2] == [current_user.get_id(), current_user.store_id] else default_setup_month().strftime("%Y-%m")
        if step_id == "forecast" and request.args.get("setup") != "1":
            return dict(setup_navigation=dict(month=month_key, section_title="Financial Management"))
        if step_id in ("route", "hours", "metrics") and request.endpoint != "onboarding.month_closeout":
            return dict(setup_navigation=dict(month=month_key, daily_operations=True))
        index = next(i for i, step in enumerate(STEPS) if step[0] == step_id)
        return dict(setup_navigation=dict(
            month=month_key, number=index + 1, total=len(STEPS),
            title=STEPS[index][1], previous=step_url(STEPS[index-1][0], month_key) if index > 0 else None,
            following=step_url(STEPS[index+1][0], month_key) if index + 1 < len(STEPS) else None))

    # -------------------------------------------------
    # Flask-Login config
    # -------------------------------------------------
    login_manager.login_view = "auth.login"

    @login_manager.user_loader
    def load_user(user_id):
        if not user_id:
            return None

        try:
            # New format: "op:1" or "u:1"
            if isinstance(user_id, str) and ":" in user_id:
                prefix, raw_id = user_id.split(":", 1)
                pk = int(raw_id)

                if prefix == "op":
                    return db.session.get(OperatorUser, pk)
                if prefix == "u":
                    return db.session.get(User, pk)

                return None

            # Backward compatibility
            return db.session.get(User, int(user_id))

        except Exception:
            logging.getLogger(__name__).warning(
                "Invalid user_id for load_user: %s", user_id
            )
            return None

    # -------------------------------------------------
    # IMPORTANT: Correct unauthorized redirect handling
    # -------------------------------------------------
    @login_manager.unauthorized_handler
    def unauthorized():
        path = request.path or ""

        if path.startswith("/operator"):
            return redirect(url_for("operator.login", next=path))

        return redirect(url_for("auth.login", next=path))

    # -------------------------------------------------
    # Blueprints
    # -------------------------------------------------
    from blueprints.main import main_bp
    from blueprints.auth import auth_bp
    from blueprints.teams import teams_bp
    from blueprints.schedule import schedule_bp
    from blueprints.team_performance import team_performance_bp
    from blueprints.management_intelligence import management_intelligence_bp
    from blueprints.finance import finance_bp
    from blueprints.worklog import worklog_bp
    from blueprints.labor_matrix import labor_matrix_bp
    from blueprints.routesheet import routesheet_bp
    from blueprints.calculators import calculators_bp
    from blueprints.onboarding import onboarding_bp
    from blueprints.reconciliation import reconciliation_bp
    from blueprints.operator import operator_bp
    from blueprints.users import users_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(teams_bp)
    app.register_blueprint(schedule_bp)
    app.register_blueprint(team_performance_bp)
    app.register_blueprint(management_intelligence_bp)
    app.register_blueprint(finance_bp)
    app.register_blueprint(worklog_bp)
    app.register_blueprint(labor_matrix_bp)
    app.register_blueprint(routesheet_bp)
    app.register_blueprint(calculators_bp)
    app.register_blueprint(onboarding_bp)
    app.register_blueprint(reconciliation_bp)
    app.register_blueprint(operator_bp)
    app.register_blueprint(users_bp)

    return app


# -------------------------------------------------
# Run directly (dev only)
# -------------------------------------------------
if __name__ == "__main__":
    app = create_app()
    app.run(debug=True)
