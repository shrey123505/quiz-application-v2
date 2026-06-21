import json
import re
import secrets
import urllib.parse
import urllib.request
from flask import Blueprint, current_app, render_template, request, redirect, url_for, session, flash, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from .database import get_db

main = Blueprint("main", __name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

def login_required(view):
    """Protect pages that require login."""
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Please login first.", "error")
            return redirect(url_for("main.login"))
        return view(*args, **kwargs)
    return wrapped_view

def google_oauth_configured():
    return bool(
        current_app.config.get("GOOGLE_CLIENT_ID")
        and current_app.config.get("GOOGLE_CLIENT_SECRET")
    )

def build_google_redirect_uri():
    return url_for("main.google_callback", _external=True)

def unique_google_username(db, preferred_name, email):
    base = re.sub(r"[^a-zA-Z0-9_]", "", (preferred_name or "").strip())
    if len(base) < 3:
        base = email.split("@")[0]
    base = re.sub(r"[^a-zA-Z0-9_]", "", base)[:20] or "google_user"

    candidate = base
    counter = 1
    while db.execute(
        "SELECT id FROM users WHERE username = ?",
        (candidate,)
    ).fetchone():
        suffix = str(counter)
        candidate = f"{base[:24 - len(suffix)]}{suffix}"
        counter += 1
    return candidate

def login_user(user, message="Login successful."):
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    flash(message, "success")
    return redirect(url_for("main.dashboard"))

@main.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("main.login"))

@main.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not username or not email or not password:
            flash("All fields are required.", "error")
            return redirect(url_for("main.register"))

        # 🔒 Strong password validation
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
            return redirect(url_for("main.register"))

        if not re.search(r"\d", password):
            flash("Password must contain at least 1 number.", "error")
            return redirect(url_for("main.register"))

        if not re.search(r"[!@#$%^&*(),.?\":{}|<>]", password):
            flash("Password must contain at least 1 special character.", "error")
            return redirect(url_for("main.register"))

        db = get_db()
        existing = db.execute(
            "SELECT id FROM users WHERE username = ? OR email = ?",
            (username, email)
        ).fetchone()

        if existing:
            flash("Username or email already exists.", "error")
            return redirect(url_for("main.register"))

        db.execute(
            "INSERT INTO users (username, email, password) VALUES (?, ?, ?)",
            (username, email, generate_password_hash(password))
        )
        db.commit()

        flash("Account created successfully. Please login.", "success")
        return redirect(url_for("main.login"))

    return render_template("register.html")

@main.route("/auth/google")
def google_login():
    if not google_oauth_configured():
        flash("Google login is not configured. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.", "error")
        return redirect(url_for("main.login"))

    state_token = secrets.token_urlsafe(32)
    session["google_oauth_state"] = state_token

    params = {
        "client_id": current_app.config["GOOGLE_CLIENT_ID"],
        "redirect_uri": build_google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state_token,
        "prompt": "select_account",
    }
    return redirect(f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}")

@main.route("/auth/google/callback")
def google_callback():
    if not google_oauth_configured():
        flash("Google login is not configured.", "error")
        return redirect(url_for("main.login"))

    expected_state = session.pop("google_oauth_state", None)
    received_state = request.args.get("state")
    if not expected_state or not received_state or not secrets.compare_digest(expected_state, received_state):
        flash("Google login security check failed. Please try again.", "error")
        return redirect(url_for("main.login"))

    code = request.args.get("code")
    if not code:
        flash("Google login was cancelled or failed.", "error")
        return redirect(url_for("main.login"))

    token_payload = urllib.parse.urlencode({
        "code": code,
        "client_id": current_app.config["GOOGLE_CLIENT_ID"],
        "client_secret": current_app.config["GOOGLE_CLIENT_SECRET"],
        "redirect_uri": build_google_redirect_uri(),
        "grant_type": "authorization_code",
    }).encode("utf-8")

    try:
        token_request = urllib.request.Request(
            GOOGLE_TOKEN_URL,
            data=token_payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(token_request, timeout=10) as response:
            token_data = json.loads(response.read().decode("utf-8"))

        access_token = token_data.get("access_token")
        if not access_token:
            raise ValueError("Google did not return an access token.")

        userinfo_request = urllib.request.Request(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(userinfo_request, timeout=10) as response:
            profile = json.loads(response.read().decode("utf-8"))
    except Exception:
        flash("Could not complete Google login. Please try again.", "error")
        return redirect(url_for("main.login"))

    google_id = profile.get("sub")
    email = (profile.get("email") or "").strip().lower()
    email_verified = profile.get("email_verified")
    display_name = (profile.get("name") or "").strip()

    if not google_id or not email or email_verified is not True:
        flash("Your Google email must be verified before login.", "error")
        return redirect(url_for("main.login"))

    db = get_db()
    user = db.execute(
        "SELECT * FROM users WHERE google_id = ?",
        (google_id,)
    ).fetchone()

    if not user:
        user = db.execute(
            "SELECT * FROM users WHERE email = ?",
            (email,)
        ).fetchone()

        if user:
            db.execute(
                "UPDATE users SET google_id = ?, auth_provider = ? WHERE id = ?",
                (google_id, "google", user["id"])
            )
            db.commit()
            user = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        else:
            username = unique_google_username(db, display_name, email)
            random_password = generate_password_hash(secrets.token_urlsafe(32))
            cursor = db.execute(
                "INSERT INTO users (username, email, password, google_id, auth_provider) VALUES (?, ?, ?, ?, ?)",
                (username, email, random_password, google_id, "google")
            )
            db.commit()
            user = db.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()

    return login_user(user, "Google login successful.")

@main.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username_or_email = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username_or_email or not password:
            flash("Username/email and password are required.", "error")
            return redirect(url_for("main.login"))

        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username = ? OR email = ?",
            (username_or_email, username_or_email.lower())
        ).fetchone()

        if user and check_password_hash(user["password"], password):
            return login_user(user)

        flash("Invalid login details.", "error")
        return redirect(url_for("main.login"))

    return render_template("login.html")

@main.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        new_password = request.form.get("new_password", "")

        if not email or not new_password:
            flash("Email and new password are required.", "error")
            return redirect(url_for("main.forgot_password"))

        if len(new_password) < 6:
            flash("New password must be at least 6 characters.", "error")
            return redirect(url_for("main.forgot_password"))

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if not user:
            flash("No account found with this email.", "error")
            return redirect(url_for("main.forgot_password"))

        db.execute(
            "UPDATE users SET password = ? WHERE email = ?",
            (generate_password_hash(new_password), email)
        )
        db.commit()

        flash("Password reset successful. Please login.", "success")
        return redirect(url_for("main.login"))

    return render_template("forgot_password.html")

@main.route("/logout")
@login_required
def logout():
    session.clear()
    flash("Logged out successfully.", "success")
    return redirect(url_for("main.login"))

@main.route("/dashboard")
@login_required
def dashboard():
    db = get_db()

    history = db.execute(
        "SELECT * FROM scores WHERE user_id = ? ORDER BY created_at DESC LIMIT 5",
        (session["user_id"],)
    ).fetchall()

    # 🔥 single source of truth (same list everywhere)
    categories = [
        "Advanced Java",
        "Data Mining",
        "TOC",
        "Artificial Intelligence",
        "Python",
        "DBMS",
        "Operating System",
        "Computer Networks"
    ]

    stats = db.execute("""
        SELECT
            COUNT(*) as total_quiz,
            AVG(score) as avg_score,
            MAX(score) as best_score
        FROM scores
        WHERE user_id = ?
    """, (session["user_id"],)).fetchone()

    return render_template("dashboard.html", categories=categories, history=history, stats=stats)


@main.route("/quiz/<category>")
@login_required
def quiz(category):

    categories = [
        "Advanced Java",
        "Data Mining",
        "TOC",
        "Artificial Intelligence",
        "Python",
        "DBMS",
        "Operating System",
        "Computer Networks"
    ]

    # 🔥 SAFE FIX (old cached questions clear)
    session.pop(f"quiz_{category}", None)

    if category.strip() not in categories:
        flash("Invalid quiz category.", "error")
        return redirect(url_for("main.dashboard"))

    return render_template("quiz.html", category=category)
@main.route("/api/questions/<category>")
@login_required
def api_questions(category):
    db = get_db()

    # 🔥 category wise session key
    session_key = f"quiz_{category}"

    # agar already stored hai → wahi return karo
    if session_key in session:
        return jsonify(session[session_key])

    # warna new random questions lo
    rows = db.execute(
        """
        SELECT id, question, option_a, option_b, option_c, option_d 
        FROM questions 
        WHERE category = ?
        ORDER BY RANDOM()
        LIMIT 10
        """,
        (category,)
    ).fetchall()

    questions = []
    for row in rows:
        questions.append({
            "id": row["id"],
            "question": row["question"],
            "options": {
                "A": row["option_a"],
                "B": row["option_b"],
                "C": row["option_c"],
                "D": row["option_d"],
            }
        })

    # 🔥 category wise save
    session[session_key] = questions

    return jsonify(questions)


@main.route("/submit-quiz", methods=["POST"])
@login_required
def submit_quiz():
    data = request.get_json()
    category = data.get("category")
    answers = data.get("answers", {})

    db = get_db()
    rows = db.execute(
        "SELECT * FROM questions WHERE category = ?",
        (category,)
    ).fetchall()

    score = 0
    review = []

    for row in rows:
        qid = str(row["id"])
        user_answer = answers.get(qid, "")
        correct = row["correct_option"]

        if user_answer == correct:
            score += 1

        review.append({
            "question": row["question"],
            "your_answer": user_answer if user_answer else "Not Answered",
            "correct_answer": correct,
            "correct_text": row[f"option_{correct.lower()}"],
            "is_correct": user_answer == correct
        })

    total = len(rows)
    percentage = round((score / total) * 100, 2) if total else 0

    db.execute(
        "INSERT INTO scores (user_id, category, score, total, percentage) VALUES (?, ?, ?, ?, ?)",
        (session["user_id"], category, score, total, percentage)
    )
    db.commit()

    session.pop(f"quiz_{category}", None)

    session["last_result"] = {
        "category": category,
        "score": score,
        "total": total,
        "percentage": percentage,
        "status": "PASS" if percentage >= 50 else "FAIL",
        "review": review
    }

    return jsonify({"redirect": url_for("main.result")})

@main.route("/result")
@login_required
def result():
    result_data = session.get("last_result")
    if not result_data:
        return redirect(url_for("main.dashboard"))
    return render_template("result.html", result=result_data)

@main.route("/leaderboard")
@login_required
def leaderboard():
    db = get_db()

    users = db.execute("""
    SELECT users.username, MAX(scores.score) as score
    FROM scores
    JOIN users ON users.id = scores.user_id
    GROUP BY users.id
    ORDER BY score DESC
    LIMIT 10
""").fetchall()

    return render_template("leaderboard.html", users=users)

@main.route("/profile")
@login_required
def profile():
    db = get_db()

    user = db.execute(
        "SELECT * FROM users WHERE id = ?",
        (session["user_id"],)
    ).fetchone()

    stats = db.execute("""
        SELECT 
            COUNT(*) as total_quiz,
            AVG(score) as avg_score
        FROM scores
        WHERE user_id = ?
    """, (session["user_id"],)).fetchone()

    return render_template("profile.html", user=user, stats=stats)