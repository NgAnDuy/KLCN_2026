
import json
import math
import os
import threading
import time
import uuid
import secrets
from functools import wraps

from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    logout_user,
)
import click

from auth import AUTH_MESSAGES, auth_blueprint
from models import AuditLog, HealthAnalysis, HealthProfile, User, db
from schema_upgrade import upgrade_existing_database
from expert_system.expert_system.allergy_rules import SUPPORTED_ALLERGENS

from src.analysis_profiles import CURRENT, VIETNAM_ASIA, validate_profile
from src.exercise_translation import translate_exercise
from src.expert_recommendation import (
    analyze_goal_conflict,
    build_detailed_analysis,
)
from src.feature_engineering import create_health_features
from src.health_status import analyze_health_status
from src.predictor import HealthGoalPredictor
from src.recommendation import generate_recommendations
from src.translator import translate
from src.weekly_planner import generate_weekly_plan




# ============================================================
# FLASK CONFIGURATION
# ============================================================

app = Flask(__name__)

app.config["SECRET_KEY"] = os.environ.get(
    "FLASK_SECRET_KEY",
    "health-recommendation-development-only",
)

app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "HEALTH_DATABASE_URI", "sqlite:///health.db"
)

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_HTTPS") == "1"

# Do not create persistent remember-me cookies.
app.config["REMEMBER_COOKIE_DURATION"] = 0


# ============================================================
# DATABASE CONFIGURATION
# ============================================================

db.init_app(app)

with app.app_context():
    upgrade_existing_database(db)
    db.create_all()


# ============================================================
# LOGIN CONFIGURATION
# ============================================================

login_manager = LoginManager()
login_manager.init_app(app)

login_manager.login_view = "auth.login"
login_manager.login_message = None

app.register_blueprint(auth_blueprint)


@login_manager.user_loader
def load_user(user_id):
    """Load the currently authenticated user."""

    try:
        user = db.session.get(User, int(user_id))
        return user if user and user.is_active_account else None
    except (TypeError, ValueError):
        return None


# ============================================================
# SERVER SESSION MANAGEMENT
# ============================================================

SERVER_OFFLINE_TIMEOUT = 30
HEARTBEAT_INTERVAL = 2

INSTANCE_DIRECTORY = Path(app.instance_path)

INSTANCE_DIRECTORY.mkdir(
    parents=True,
    exist_ok=True,
)

SERVER_STATE_FILE = Path(os.environ.get(
    "HEALTH_SERVER_STATE_FILE",
    str(INSTANCE_DIRECTORY / "server_session_state.json"),
))

SERVER_STATE_LOCK = threading.Lock()


def read_server_state():
    """Read the previous server heartbeat and session ID."""

    if not SERVER_STATE_FILE.exists():
        return None

    try:
        with SERVER_STATE_FILE.open(
            "r",
            encoding="utf-8",
        ) as state_file:
            state = json.load(state_file)

        if not isinstance(state, dict):
            return None

        return state

    except (OSError, ValueError, TypeError):
        return None


def write_server_state(server_session_id):
    """Write the latest server heartbeat atomically."""

    state = {
        "server_session_id": server_session_id,
        "last_heartbeat": time.time(),
    }

    temporary_file = SERVER_STATE_FILE.with_suffix(
        ".tmp"
    )

    with SERVER_STATE_LOCK:
        with temporary_file.open(
            "w",
            encoding="utf-8",
        ) as state_file:
            json.dump(state, state_file)

        os.replace(
            temporary_file,
            SERVER_STATE_FILE,
        )


def initialize_server_session():
    """Restore or replace the previous server session ID."""

    previous_state = read_server_state()
    current_time = time.time()

    if previous_state is not None:
        previous_session_id = previous_state.get(
            "server_session_id"
        )

        last_heartbeat = previous_state.get(
            "last_heartbeat"
        )

        if (
            isinstance(previous_session_id, str)
            and previous_session_id
            and isinstance(last_heartbeat, (int, float))
        ):
            offline_seconds = (
                current_time - last_heartbeat
            )

            if (
                0 <= offline_seconds
                <= SERVER_OFFLINE_TIMEOUT
            ):
                return previous_session_id

    return uuid.uuid4().hex


SERVER_SESSION_ID = initialize_server_session()

# Share the active server ID with the authentication blueprint.
auth_blueprint.server_session_id = SERVER_SESSION_ID


def server_heartbeat_worker():
    """Periodically record that the server is running."""

    while True:
        try:
            write_server_state(SERVER_SESSION_ID)
        except OSError as error:
            app.logger.error(
                "Unable to update server heartbeat: %s",
                error,
            )

        time.sleep(HEARTBEAT_INTERVAL)


heartbeat_thread = threading.Thread(
    target=server_heartbeat_worker,
    daemon=True,
    name="health-server-heartbeat",
)

if os.environ.get("HEALTH_DISABLE_HEARTBEAT") != "1":
    heartbeat_thread.start()


# ============================================================
# ROUTE ACCESS CONTROL
# ============================================================

PUBLIC_ENDPOINTS = {
    "home",
    "language",
    "select_language",
    "auth.login",
    "auth.register",
    "static",
}


@app.before_request
def protect_private_routes():
    """Reject expired sessions and protect private routes."""

    endpoint = request.endpoint

    if endpoint is None:
        return None

    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        expected = session.get("csrf_token")
        submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not expected or not submitted or not secrets.compare_digest(expected, submitted):
            abort(400)

    # Validate an existing authenticated session first.
    if current_user.is_authenticated:
        stored_session_id = session.get(
            "server_session_id"
        )

        if (stored_session_id != SERVER_SESSION_ID or
                session.get("user_session_version") != current_user.session_version or
                not current_user.is_active_account):
            language_code = session.get(
                "language",
                "vi",
            )

            if language_code not in {"vi", "en"}:
                language_code = "vi"

            logout_user()
            session.clear()

            session["language"] = language_code

            flash(
                AUTH_MESSAGES[language_code][
                    "session_expired"
                ],
                "error",
            )

            return redirect(url_for("auth.login"))

    # Public pages do not require authentication.
    if endpoint in PUBLIC_ENDPOINTS:
        return None

    # Everything else requires a valid login.
    if not current_user.is_authenticated:
        language_code = session.get(
            "language",
            "vi",
        )

        if language_code not in {"vi", "en"}:
            language_code = "vi"

        flash(
            AUTH_MESSAGES[language_code][
                "login_required"
            ],
            "error",
        )

        return redirect(url_for("auth.login"))

    return None


@app.context_processor
def inject_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["csrf_token"]}


# ============================================================
# CONSTANTS
# ============================================================

GOALS = [
    "weight_loss",
    "weight_gain",
    "maintenance",
    "fitness_improvement",
    "healthy_lifestyle",
]

ACTIVITY_LEVELS = [
    "Sedentary",
    "Light",
    "Moderate",
    "Active",
    "Very Active",
]


# ============================================================
# LOAD MODEL
# ============================================================

predictor = HealthGoalPredictor()


# ============================================================
# LANGUAGE
# ============================================================

def get_language():
    """Return the currently selected language."""

    language_code = session.get(
        "language",
        "en",
    )

    if language_code not in {"vi", "en"}:
        language_code = "en"

    return language_code


def translate_result_value(value):
    """Translate an internal value for Jinja templates."""

    return translate(
        value,
        get_language(),
    )


app.jinja_env.globals[
    "translate_value"
] = translate_result_value
app.jinja_env.globals["translate_exercise"] = translate_exercise


# ============================================================
# JSON SERIALIZATION
# ============================================================

def make_json_safe(value):
    """Convert analysis values into JSON-compatible data."""

    if isinstance(value, dict):
        return {
            str(key): make_json_safe(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [
            make_json_safe(item)
            for item in value
        ]

    if hasattr(value, "item"):
        return make_json_safe(value.item())

    if hasattr(value, "tolist"):
        return make_json_safe(value.tolist())

    if isinstance(value, bool):
        return value

    if isinstance(value, int):
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            return None

        return value

    if isinstance(value, str):
        return value

    if value is None:
        return None

    return str(value)


# ============================================================
# LANGUAGE PAGE
# ============================================================

@app.route("/")
def home():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login"))
    return redirect(url_for("admin_dashboard" if current_user.is_admin else "health_form"))


@app.route("/language")
def language():
    """Display the language selection page."""

    return render_template(
        "language.html"
    )


@app.route("/select-language/<language_code>")
def select_language(language_code):
    """Save the selected language."""

    if language_code not in {"vi", "en"}:
        language_code = "en"

    session["language"] = language_code

    if current_user.is_authenticated:
        return redirect(
            url_for("admin_dashboard" if current_user.is_admin else "health_form")
        )

    return redirect(
        url_for("auth.login")
    )


# ============================================================
# HEALTH INPUT FORM
# ============================================================

@app.route(
    "/health",
    methods=["GET", "POST"],
)
@login_required
def health_form():
    """Display and process the health input form."""

    language_code = get_language()
    profile = current_user.health_profile
    if profile:
        profile_data = profile.data
    else:
        previous = (HealthAnalysis.query.filter_by(user_id=current_user.id)
                    .order_by(HealthAnalysis.created_at.desc()).first())
        profile_data = previous.input_data if previous else {}

    if request.method == "POST":
        try:
            display_name = request.form.get("display_name", "").strip()
            if not display_name:
                display_name = current_user.display_name or current_user.username
            if not 2 <= len(display_name) <= 80:
                raise ValueError("Name must contain 2 to 80 characters.")

            selected_goal = request.form["goal"]

            if selected_goal not in GOALS:
                raise ValueError(
                    "Invalid selected goal."
                )

            analysis_profile = validate_profile(
                request.form.get("analysis_profile", CURRENT)
            )
            allergies = request.form.getlist("allergies")
            if not set(allergies).issubset(SUPPORTED_ALLERGENS):
                raise ValueError("Invalid food allergy.")

            activity_level = request.form[
                "activity_level"
            ]

            if activity_level not in ACTIVITY_LEVELS:
                raise ValueError(
                    "Invalid activity level."
                )

            gender = request.form["gender"]

            if gender not in {"Male", "Female"}:
                raise ValueError(
                    "Invalid gender."
                )

            health_input = {
                "selected_goal": selected_goal,
                "analysis_profile": analysis_profile,
                "allergies": sorted(set(allergies)),
                "age": int(request.form["age"]),
                "gender": gender,
                "height_cm": float(
                    request.form["height_cm"]
                ),
                "weight_kg": float(
                    request.form["weight_kg"]
                ),
                "activity_level": activity_level,
                "calories_consumed": float(
                    request.form["calories_consumed"]
                ),
                "avg_steps_7d": float(
                    request.form["avg_steps_7d"]
                ),
                "avg_sleep_hours_7d": float(
                    request.form["avg_sleep_hours_7d"]
                ),
                "water_intake_l": float(
                    request.form["water_intake_l"]
                ),
                "avg_exercise_minutes_7d": float(
                    request.form["avg_exercise_minutes_7d"]
                ),
                "exercise_sessions_7d": int(
                    request.form["exercise_sessions_7d"]
                ),
                "avg_calories_burned_7d": float(
                    request.form["avg_calories_burned_7d"]
                ),
            }

            if not 1 <= health_input["age"] <= 120:
                raise ValueError(
                    "Age must be between 1 and 120."
                )
            if analysis_profile == VIETNAM_ASIA and health_input["age"] < 18:
                raise ValueError("Asian BMI reference is for adults aged 18 or older.")

            if health_input["height_cm"] <= 0:
                raise ValueError(
                    "Height must be greater than zero."
                )

            if health_input["weight_kg"] <= 0:
                raise ValueError(
                    "Weight must be greater than zero."
                )

            if not 0 <= health_input[
                "avg_sleep_hours_7d"
            ] <= 24:
                raise ValueError(
                    "Sleep hours must be between 0 and 24."
                )

            non_negative_fields = [
                "calories_consumed",
                "avg_steps_7d",
                "water_intake_l",
                "avg_exercise_minutes_7d",
                "exercise_sessions_7d",
                "avg_calories_burned_7d",
            ]

            for field_name in non_negative_fields:
                field_value = health_input[field_name]

                if not math.isfinite(
                    float(field_value)
                ):
                    raise ValueError(
                        f"{field_name} must be finite."
                    )

                if field_value < 0:
                    raise ValueError(
                        f"{field_name} cannot be negative."
                    )

            for field_name in [
                "height_cm",
                "weight_kg",
                "avg_sleep_hours_7d",
            ]:
                if not math.isfinite(
                    float(health_input[field_name])
                ):
                    raise ValueError(
                        f"{field_name} must be finite."
                    )

            current_user.display_name = display_name
            if profile is None:
                profile = HealthProfile(user_id=current_user.id, data=health_input)
                db.session.add(profile)
            else:
                profile.data = health_input
            db.session.commit()

            session["health_input"] = health_input
            session.pop("analysis_result", None)
            session.pop("analysis_id", None)

            return redirect(
                url_for("analyzing")
            )

        except (ValueError, KeyError) as error:
            return render_template(
                "index.html",
                goals=GOALS,
                activities=ACTIVITY_LEVELS,
                language=language_code,
                translate=translate,
                error=str(error),
                profile_data=health_input if 'health_input' in locals() else profile_data,
                display_name=request.form.get("display_name", current_user.display_name or current_user.username),
            )

    return render_template(
        "index.html",
        goals=GOALS,
        activities=ACTIVITY_LEVELS,
        language=language_code,
        profile_data=profile_data,
        display_name=current_user.display_name or current_user.username,
        translate=translate,
        error=None,
    )


# ============================================================
# ANALYZING PAGE
# ============================================================

@app.route("/analyzing")
@login_required
def analyzing():
    """Display the analysis loading page."""

    if "health_input" not in session:
        return redirect(
            url_for("health_form")
        )

    return render_template(
        "analyzing.html",
        language=get_language(),
    )


# ============================================================
# PROCESS ANALYSIS
# ============================================================

@app.route("/process-analysis", methods=["POST"])
@login_required
def process_analysis():
    """Run feature engineering, MLP and expert analysis."""

    user_input = session.get(
        "health_input"
    )

    if not user_input:
        return redirect(
            url_for("health_form")
        )

    # Older sessions may still contain this retired form field.
    user_input = dict(user_input)
    user_input.pop("medical_conditions", None)

    selected_goal = user_input[
        "selected_goal"
    ]
    analysis_profile = validate_profile(
        user_input.get("analysis_profile", CURRENT)
    )
    allergies = user_input.get("allergies", [])

    # ========================================================
    # 1. FEATURE ENGINEERING
    # ========================================================

    features, calculated = create_health_features(
        age=user_input["age"],
        gender=user_input["gender"],
        height_cm=user_input["height_cm"],
        weight_kg=user_input["weight_kg"],
        activity_level=user_input["activity_level"],
        calories_consumed=user_input["calories_consumed"],
        avg_steps_7d=user_input["avg_steps_7d"],
        avg_sleep_hours_7d=user_input["avg_sleep_hours_7d"],
        water_intake_l=user_input["water_intake_l"],
        avg_exercise_minutes_7d=user_input[
            "avg_exercise_minutes_7d"
        ],
        exercise_sessions_7d=user_input[
            "exercise_sessions_7d"
        ],
        avg_calories_burned_7d=user_input[
            "avg_calories_burned_7d"
        ],
    )

    # ========================================================
    # 2. EXPORTED MLP + EXPERT + HYBRID
    # ========================================================

    mlp_result = predictor.predict(
        features,
        profile=analysis_profile,
    )

    # ========================================================
    # 3. APP SAFETY AND GOAL ANALYSIS
    # ========================================================

    expert_result = analyze_goal_conflict(
        selected_goal=selected_goal,
        predicted_goal=mlp_result["goal"],
        confidence=mlp_result["confidence"],
        features=features,
        profile=analysis_profile,
    )

    # ========================================================
    # 4. CURRENT HEALTH STATUS
    # ========================================================

    current_status = analyze_health_status(
        features,
        calculated,
        profile=analysis_profile,
    )

    # ========================================================
    # 5. DETAILED EXPERT EXPLANATION
    # ========================================================

    detailed_analysis = build_detailed_analysis(
        current_status,
        get_language(),
    )

    # ========================================================
    # 6. RECOMMENDATIONS
    # ========================================================

    recommendations = generate_recommendations(
        selected_goal=selected_goal,
        expert_result=expert_result,
        features=features,
        top_foods=5,
        top_exercises=5,
        allergies=allergies,
    )

    # ========================================================
    # 7. MLP PROBABILITIES
    # ========================================================

    probabilities = sorted(
        mlp_result["probabilities"].items(),
        key=lambda item: item[1],
        reverse=True,
    )

    probability_data = []

    for goal, probability in probabilities:
        probability_data.append(
            [goal, float(probability)]
        )

    # ========================================================
    # 8. CALCULATED FEATURES
    # ========================================================

    calculated_data = {}

    for key, value in calculated.items():
        if hasattr(value, "item"):
            calculated_data[key] = value.item()
        else:
            calculated_data[key] = value

    # ========================================================
    # 9. BUILD ANALYSIS RESULT
    # ========================================================

    analysis_result = {
        "selected_goal": selected_goal,
        "analysis_profile": analysis_profile,
        "allergies": allergies,
        "predicted_goal": mlp_result["goal"],
        "confidence": float(
            mlp_result["confidence"]
        ),
        "probabilities": probability_data,
        "hybrid": {
            "profile": mlp_result["profile"],
            "expert_goal": mlp_result["expert_goal"],
            "expert_scores": mlp_result["expert_scores"],
            "expert_reasons": mlp_result["expert_reasons"],
            "threshold": mlp_result["threshold"],
            "final_goal": mlp_result["final_goal"],
            "decision_reason": mlp_result["decision_reason"],
        },
        "calculated": calculated_data,
        "health_status": current_status,
        "detailed_analysis": detailed_analysis,
        "expert": expert_result,
        "recommendations": recommendations,
    }

    analysis_result = make_json_safe(
        analysis_result
    )

    # ========================================================
    # 10. SAVE RESULT TO SQLITE
    # ========================================================

    analysis_record = HealthAnalysis(
        user_id=current_user.id,
        selected_goal=selected_goal,
        predicted_goal=str(
            mlp_result["goal"]
        ),
        confidence=float(
            mlp_result["confidence"]
        ),
        input_data=make_json_safe(
            user_input
        ),
        result_data=analysis_result,
    )

    db.session.add(
        analysis_record
    )

    profile = HealthProfile.query.filter_by(user_id=current_user.id).first()
    if profile is None:
        profile = HealthProfile(user_id=current_user.id, data=make_json_safe(user_input))
        db.session.add(profile)
    else:
        profile.data = make_json_safe(user_input)

    db.session.commit()

    session["analysis_id"] = (
        analysis_record.id
    )

    session.pop(
        "analysis_result",
        None,
    )

    return redirect(
        url_for("result")
    )


# ============================================================
# RESULT PAGE
# ============================================================

@app.route("/result")
@login_required
def result():
    """Display the saved analysis result."""

    analysis_id = session.get(
        "analysis_id"
    )

    if not analysis_id:
        return redirect(
            url_for("health_form")
        )

    analysis_record = db.session.get(
        HealthAnalysis,
        analysis_id,
    )

    if analysis_record is None:
        return redirect(
            url_for("health_form")
        )

    if analysis_record.user_id != current_user.id:
        abort(404)

    return render_template(
        "result.html",
        result=analysis_record.result_data,
        language=get_language(),
        translate=translate,
    )


# ============================================================
# HEALTH STATUS PAGE
# ============================================================

@app.route("/health-status")
@login_required
def health_status():
    """Display detailed current health status."""

    analysis_id = session.get(
        "analysis_id"
    )

    if not analysis_id:
        return redirect(
            url_for("health_form")
        )

    analysis_record = db.session.get(
        HealthAnalysis,
        analysis_id,
    )

    if analysis_record is None:
        return redirect(
            url_for("health_form")
        )

    if analysis_record.user_id != current_user.id:
        abort(404)

    return render_template(
        "health_status.html",
        result=analysis_record.result_data,
        language=get_language(),
        translate=translate,
    )


# ============================================================
# NEW ANALYSIS
# ============================================================

@app.route("/new-analysis")
@login_required
def new_analysis():
    """Clear previous data and start a new analysis."""

    session.pop("health_input", None)
    session.pop("analysis_result", None)
    session.pop("analysis_id", None)

    return redirect(
        url_for("health_form")
    )


# ============================================================
# USER HISTORY
# ============================================================

@app.route("/history")
@login_required
def history():
    """Display the current user's analysis history."""

    analysis_records = (
        HealthAnalysis.query
        .filter_by(user_id=current_user.id)
        .order_by(
            HealthAnalysis.created_at.desc()
        )
        .all()
    )

    return render_template(
        "history.html",
        records=analysis_records,
        language=get_language(),
        translate=translate,
    )


# ============================================================
# HISTORY DETAIL
# ============================================================

@app.route("/history/<int:analysis_id>")
@login_required
def history_detail(analysis_id):
    """Open a saved analysis belonging to the user."""

    analysis_record = db.session.get(
        HealthAnalysis,
        analysis_id,
    )

    if analysis_record is None:
        abort(404)

    if analysis_record.user_id != current_user.id:
        abort(404)

    session["analysis_id"] = (
        analysis_record.id
    )

    return redirect(
        url_for("result")
    )


@app.route("/weekly-plan")
@login_required
def weekly_plan():
    analysis_id = session.get("analysis_id")
    record = db.session.get(HealthAnalysis, analysis_id) if analysis_id else None
    if record is None:
        return redirect(url_for("history"))
    if record.user_id != current_user.id:
        abort(404)
    result = record.result_data
    # Older analyses may still carry medical conditions; the weekly planner
    # has no condition-specific rules, so those keep the review page.
    if record.input_data.get("medical_conditions"):
        return render_template(
            "weekly_plan_review.html",
            language=get_language(),
            translate=translate,
            medical_conditions=record.input_data.get("medical_conditions", []),
            allergies=record.input_data.get("allergies", []),
        )
    allergies = record.input_data.get("allergies", [])
    if record.weekly_plan is None:
        calculated = result["calculated"]
        record.weekly_plan = make_json_safe(generate_weekly_plan(
            selected_goal=result["selected_goal"],
            expert_result=result["expert"],
            calculated=calculated,
            weight_kg=float(calculated.get("weight_kg", record.input_data["weight_kg"])),
            allergies=allergies,
        ))
        db.session.commit()
    return render_template("weekly_plan.html", plan=record.weekly_plan,
                           result=result, language=get_language(), translate=translate)


@app.route("/regenerate-weekly-plan", methods=["POST"])
@login_required
def regenerate_weekly_plan():
    analysis_id = session.get("analysis_id")
    record = db.session.get(HealthAnalysis, analysis_id) if analysis_id else None
    if record is None or record.user_id != current_user.id:
        abort(404)
    record.weekly_plan = None
    db.session.commit()
    return redirect(url_for("weekly_plan"))


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def audit_access(action, target_user_id, analysis_id=None):
    db.session.add(AuditLog(
        actor_user_id=current_user.id,
        target_user_id=target_user_id,
        action=action,
        analysis_id=analysis_id,
    ))
    db.session.commit()


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        old_password = request.form.get("old_password", "")
        new_password = request.form.get("new_password", "")
        if not current_user.check_password(old_password):
            flash("Mật khẩu hiện tại không đúng / Current password is incorrect.", "error")
        elif len(new_password) < 8:
            flash("Mật khẩu mới cần ít nhất 8 ký tự / Use at least 8 characters.", "error")
        elif new_password != request.form.get("confirm_password", ""):
            flash("Mật khẩu xác nhận không khớp / Passwords do not match.", "error")
        else:
            current_user.set_password(new_password)
            current_user.session_version += 1
            db.session.commit()
            logout_user()
            session.clear()
            flash("Đã đổi mật khẩu. Hãy đăng nhập lại / Password changed. Sign in again.", "success")
            return redirect(url_for("auth.login"))
    return render_template("account.html", language=get_language())


@app.route("/profile")
@login_required
def profile():
    return render_template("profile.html", language=get_language(),
                           profile=current_user.health_profile)


@app.route("/admin")
@admin_required
def admin_dashboard():
    total_users = User.query.count()
    total_analyses = HealthAnalysis.query.count()
    active_users = User.query.filter_by(is_active_account=True).count()
    return render_template("admin/dashboard.html", language=get_language(),
                           total_users=total_users, total_analyses=total_analyses,
                           active_users=active_users)


@app.route("/admin/users")
@admin_required
def admin_users():
    search = request.args.get("q", "").strip()[:80]
    page = request.args.get("page", 1, type=int)
    query = User.query
    if search:
        query = query.filter(User.username.ilike(f"%{search}%"))
    users = query.order_by(User.created_at.desc()).paginate(page=max(page, 1), per_page=20, error_out=False)
    return render_template("admin/users.html", language=get_language(), users=users, search=search)


@app.route("/admin/users/<int:user_id>")
@admin_required
def admin_user_detail(user_id):
    user = db.get_or_404(User, user_id)
    records = (HealthAnalysis.query.filter_by(user_id=user_id)
               .order_by(HealthAnalysis.created_at.desc()).limit(50).all())
    audit_access("view_user_health", user_id)
    return render_template("admin/user_detail.html", language=get_language(),
                           user=user, records=records, translate=translate)


def _result_view_data(record):
    """Fill fields older or partial records may lack, so result.html renders."""
    data = dict(record.result_data or {})
    data.setdefault("selected_goal", record.selected_goal)
    data.setdefault("predicted_goal", record.predicted_goal)
    data.setdefault("confidence", record.confidence or 0)
    data.setdefault("probabilities", [])
    data.setdefault("health_status", {"items": [], "stable_count": 0, "warning_count": 0})
    data.setdefault("recommendations", {})
    data.setdefault("expert", {})
    data.setdefault("calculated", {})
    return data


@app.route("/admin/analyses/<int:analysis_id>")
@admin_required
def admin_analysis_detail(analysis_id):
    """Show a user's saved result exactly as the user sees it, read-only."""
    record = db.get_or_404(HealthAnalysis, analysis_id)
    audit_access("view_analysis", record.user_id, analysis_id)
    return render_template(
        "result.html",
        result=_result_view_data(record),
        language=get_language(),
        translate=translate,
        admin_view=True,
        admin_record=record,
    )


@app.route("/admin/analyses/<int:analysis_id>/weekly-plan")
@admin_required
def admin_analysis_weekly_plan(analysis_id):
    """Show the weekly plan the user already generated. Never creates one."""
    record = db.get_or_404(HealthAnalysis, analysis_id)
    if record.weekly_plan is None:
        abort(404)
    audit_access("view_weekly_plan", record.user_id, analysis_id)
    return render_template(
        "weekly_plan.html",
        plan=record.weekly_plan,
        result=_result_view_data(record),
        language=get_language(),
        translate=translate,
        admin_view=True,
        admin_record=record,
    )


@app.route("/admin/users/<int:user_id>/status", methods=["POST"])
@admin_required
def admin_user_status(user_id):
    user = db.get_or_404(User, user_id)
    if user.is_admin or user.id == current_user.id:
        abort(403)
    user.is_active_account = not user.is_active_account
    user.session_version += 1
    db.session.add(AuditLog(actor_user_id=current_user.id,
                            target_user_id=user.id,
                            action="unlock_user" if user.is_active_account else "lock_user"))
    db.session.commit()
    return redirect(url_for("admin_user_detail", user_id=user.id))


@app.route("/admin/audit-logs")
@admin_required
def admin_audit_logs():
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(100).all()
    return render_template("admin/audit_logs.html", language=get_language(), logs=logs)


@app.cli.command("create-admin")
@click.argument("username")
@click.password_option()
def create_admin(username, password):
    """Create an administrator from a trusted local terminal."""
    username = username.strip()
    if not 3 <= len(username) <= 80 or len(password) < 8:
        raise click.ClickException("Username must be 3–80 characters; password at least 8.")
    if User.query.filter_by(username=username).first():
        raise click.ClickException("Username already exists.")
    user = User(username=username, role="admin")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    click.echo("Administrator created.")


# ============================================================
# STATIC VERSION, REFERENCES AND ERROR PAGES
# ============================================================

@app.context_processor
def inject_asset_version():
    """Append the stylesheet's modification time to static URLs so browsers fetch new CSS."""
    try:
        version = int(os.path.getmtime(os.path.join(app.static_folder, "style.css")))
    except OSError:
        version = 1
    return {"asset_version": version}


@app.route("/sources")
def sources():
    return render_template("sources.html", language=get_language())


@app.errorhandler(404)
def page_not_found(error):
    return render_template("errors/404.html", language=get_language()), 404


@app.errorhandler(500)
def internal_server_error(error):
    return render_template("errors/500.html", language=get_language()), 500


# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":
    app.run(
        debug=os.environ.get("FLASK_DEBUG") == "1",
        use_reloader=False,
        host="127.0.0.1",
        port=5000,
    )
